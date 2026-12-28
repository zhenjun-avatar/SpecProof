"""
Primitives P3A/P3B/P3C/P3D/P8: local multi-timeframe Model-Based Diagnosis.

The solver first asks which local circuit components cannot satisfy their healthy
equations together with protocol-expected behavior and waveform observations.
Fault classification happens only after abnormal components are localized.
MaxSAT owns the primary diagnosis; classification never overwrites that set.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

import z3

from frontend_passes.atpg_format_adapters import CanonicalScanCell, CanonicalScanIR
from frontend_passes.verilog_parser import ParsedVerilogModule, VerilogASTCompiler


try:
    from rules import rules_dir

    RULES_ROOT = rules_dir()
except Exception:
    RULES_ROOT = Path(__file__).resolve().parents[2] / "rules"


def load_layer2_profiles() -> Dict[str, dict]:
    profiles: Dict[str, dict] = {}
    for name in ("fault_models.json", "cell_semantics.json", "timing_models.json", "evidence_policy.json"):
        path = RULES_ROOT / name
        if path.exists():
            profiles[name] = json.loads(path.read_text(encoding="utf-8"))
    return profiles


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", text) or "sig"


@dataclass
class AbnormalComponent:
    comp_id: str
    kind: str
    net: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {"comp_id": self.comp_id, "kind": self.kind, "net": self.net, "detail": self.detail}


@dataclass
class MBDDiagnosisResult:
    all_healthy_unsat: bool
    abnormal_components: List[AbnormalComponent] = field(default_factory=list)
    alternative_diagnoses: List[List[str]] = field(default_factory=list)
    classified_pin_type: str = "CELL_STATE_CONFLICT"
    classified_net: str = ""
    classified_mechanisms: List[str] = field(default_factory=list)
    window_radius: int = 2
    cone_depth: int = 1
    observation_provenance: str = "UNKNOWN"
    forward_reproduction_verified: bool = False
    counterfactual_verified: bool = False
    ambiguous: bool = False
    mechanism_ambiguous: bool = False
    suggested_missing_signals: List[str] = field(default_factory=list)
    causal_path: List[str] = field(default_factory=list)
    detail: str = ""
    model_complete: bool = True
    frames: List[int] = field(default_factory=list)
    solver_status: str = "SAT"  # "SAT" | "UNSAT" | "UNKNOWN" | "TIMEOUT"
    uniqueness_query_status: str = "NOT_RUN"  # "UNSAT" | "SAT" | "UNKNOWN" | "NOT_RUN"
    enumeration_truncated: bool = False
    fault_cardinality_bound_k: int = 1
    minimum_diagnosis_cardinality: Optional[int] = None
    model_version: Dict[str, str] = field(default_factory=dict)
    unmodeled_boundaries: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "all_healthy_unsat": self.all_healthy_unsat,
            "abnormal_components": [c.to_dict() for c in self.abnormal_components],
            "alternative_diagnoses": self.alternative_diagnoses,
            "classified_pin_type": self.classified_pin_type,
            "classified_net": self.classified_net,
            "classified_mechanisms": self.classified_mechanisms,
            "window_radius": self.window_radius,
            "cone_depth": self.cone_depth,
            "observation_provenance": self.observation_provenance,
            "forward_reproduction_verified": self.forward_reproduction_verified,
            "counterfactual_verified": self.counterfactual_verified,
            "ambiguous": self.ambiguous,
            "mechanism_ambiguous": self.mechanism_ambiguous,
            "suggested_missing_signals": self.suggested_missing_signals,
            "causal_path": self.causal_path,
            "detail": self.detail,
            "model_complete": self.model_complete,
            "frames": self.frames,
            "solver_status": self.solver_status,
            "uniqueness_query_status": self.uniqueness_query_status,
            "enumeration_truncated": self.enumeration_truncated,
            "fault_cardinality_bound_k": self.fault_cardinality_bound_k,
            "minimum_diagnosis_cardinality": self.minimum_diagnosis_cardinality,
            "model_version": self.model_version,
            "unmodeled_boundaries": self.unmodeled_boundaries,
        }


class _FrameModel:
    """Time-indexed local circuit with health-guarded component equations."""

    def __init__(
        self,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_cell: CanonicalScanCell,
        prev_cell: Optional[CanonicalScanCell],
        frames: Sequence[int],
        val_snaps: List[Dict[str, int]],
        si_src_sig: str,
        cone_depth: int,
        profiles: Dict[str, dict],
        fail_cycle: Optional[int] = None,
    ) -> None:
        self.parsed = parsed
        self.ir = ir
        self.broken_cell = broken_cell
        self.prev_cell = prev_cell
        self.frames = list(frames)
        self.val_snaps = val_snaps
        self.si_src_sig = si_src_sig
        self.cone_depth = cone_depth
        self.profiles = profiles
        self.fail_cycle = fail_cycle
        self.se_net = broken_cell.se_signal or ir.scan_enable_signal
        self.rst_net = broken_cell.async_reset_signal
        self.set_net = broken_cell.async_set_signal
        self.de_net = getattr(broken_cell, "data_enable_signal", "")
        self.ret_net = getattr(broken_cell, "retention_signal", "")
        self.iso_net = getattr(broken_cell, "isolation_signal", "")
        self.ck_net = broken_cell.clock_domain or ir.shift_clock
        self.q_net = broken_cell.rtl_signal
        self.d_net = ""
        self.rst_nets: Dict[str, int] = {}
        self.set_nets: Dict[str, int] = {}
        self.se_nets: Dict[str, int] = {}
        self.de_nets: Dict[str, int] = {}
        self.ret_nets: Dict[str, int] = {}
        self.iso_nets: Dict[str, int] = {}
        self.signals: Set[str] = set()
        self.assign_lhs: List[str] = []
        self.health_ids: List[str] = []
        self.model_complete = True
        self.unmodeled_boundaries: List[str] = []
        self._collect_signals()

    def _width(self, sig: str) -> int:
        return self.parsed.signals[sig].width if sig in self.parsed.signals else 1

    def _d_wire_name(self) -> str:
        q_sig = self.q_net
        if q_sig.endswith("_q"):
            return f"{q_sig[:-2]}_d"
        return f"{q_sig}_d" if q_sig else ""

    def _is_scan_cell_reg(self) -> bool:
        return any(
            c.rtl_signal == self.q_net
            for ch in self.ir.scan_chains.values()
            for c in ch.cells
        )

    def _collect_cone(self, root: str, depth: int, ordered: List[str], visited: Set[str]) -> None:
        if not root or root in visited or depth < 0:
            return
        visited.add(root)
        self.signals.add(root)
        if root in self.parsed.assigns:
            if depth > 0:
                for fan in self.parsed.assigns[root].fanin:
                    self._collect_cone(fan, depth - 1, ordered, visited)
            if root not in ordered:
                ordered.append(root)

    def _collect_signals(self) -> None:
        if self.rst_net:
            self.rst_nets[self.rst_net] = self.broken_cell.async_reset_active_val
        if self.set_net:
            self.set_nets[self.set_net] = self.broken_cell.async_set_active_val
        if self.se_net:
            self.se_nets[self.se_net] = getattr(
                self.broken_cell, "se_active_val", self.ir.scan_enable_active_val
            )
        if self.de_net:
            self.de_nets[self.de_net] = getattr(self.broken_cell, "data_enable_active_val", 1)
        if self.ret_net:
            self.ret_nets[self.ret_net] = getattr(self.broken_cell, "retention_active_val", 1)
        if self.iso_net:
            self.iso_nets[self.iso_net] = getattr(self.broken_cell, "isolation_active_val", 1)

        seq = self.parsed.seq_updates.get(self.q_net)
        scan_cell_regs = {
            c.rtl_signal
            for ch in self.ir.scan_chains.values()
            for c in ch.cells
        }
        has_gates = bool(getattr(self.parsed, "gate_instances", []))
        if seq is not None:
            for f_sig in sorted(seq.fanin):
                if f_sig in (self.q_net, self.si_src_sig) or f_sig in scan_cell_regs:
                    continue
                low = f_sig.lower()
                tainted = self.ir.design_ir.tainted_pin_roles.get(f_sig)
                if tainted and tainted.role == "ASYNC_RESET":
                    self.rst_nets.setdefault(f_sig, tainted.active_val)
                elif tainted and tainted.role == "ASYNC_SET":
                    self.set_nets.setdefault(f_sig, tainted.active_val)
                elif tainted and tainted.role == "SCAN_ENABLE":
                    self.se_nets.setdefault(f_sig, tainted.active_val)
                elif tainted and tainted.role == "DATA_ENABLE":
                    self.de_nets.setdefault(f_sig, tainted.active_val)
                elif tainted and tainted.role == "RETENTION":
                    self.ret_nets.setdefault(f_sig, tainted.active_val)
                elif tainted and tainted.role == "ISOLATION":
                    self.iso_nets.setdefault(f_sig, tainted.active_val)
                elif not has_gates:
                    if any(k in low for k in ("rst", "clr", "reset")):
                        act_v = 0 if low.endswith(("n", "ni", "b")) else 1
                        self.rst_nets.setdefault(f_sig, act_v)
                    elif any(k in low for k in ("set_n", "preset", "pre", "sn", "sdn")):
                        act_v = 0 if low.endswith(("n", "ni", "b")) else 1
                        self.set_nets.setdefault(f_sig, act_v)
                    elif any(k in low for k in ("scan_en", "shift_en", "sce", "test_en")) or bool(
                        re.search(r"(?:^|_)(?:se|te)(?:$|_|\d)", low)
                    ):
                        self.se_nets.setdefault(
                            f_sig,
                            getattr(self.broken_cell, "se_active_val", self.ir.scan_enable_active_val),
                        )

        self.d_net = self._d_wire_name()
        if self.d_net and (
            self.d_net in self.parsed.signals
            or self.d_net in self.parsed.assigns
            or any(
                self.d_net in (self.val_snaps[t] if 0 <= t < len(self.val_snaps) else {})
                for t in self.frames
            )
        ):
            self.signals.add(self.d_net)
        else:
            self.d_net = ""

        visited: Set[str] = set()
        control_roots = (
            list(self.se_nets.keys())
            + list(self.rst_nets.keys())
            + list(self.set_nets.keys())
            + list(self.de_nets.keys())
            + list(self.ret_nets.keys())
            + list(self.iso_nets.keys())
            + [self.si_src_sig, self.q_net, self.ck_net, self.d_net]
        )
        for root in control_roots:
            self._collect_cone(root, self.cone_depth, self.assign_lhs, visited)
        if seq is not None:
            for fan in seq.fanin:
                self.signals.add(fan)
                if (
                    fan in self.se_nets
                    or fan in self.rst_nets
                    or fan in self.set_nets
                    or fan in self.de_nets
                    or fan in self.ret_nets
                    or fan in self.iso_nets
                    or fan == self.si_src_sig
                ):
                    self._collect_cone(fan, max(0, self.cone_depth - 1), self.assign_lhs, visited)
        else:
            self.unmodeled_boundaries.append(f"MISSING_SEQ_MODEL:{self.q_net}")
            self.model_complete = False
        # Sequential elements are not combinational assigns. A lockup latch modeled as an
        # assign would otherwise become a false abnormal component.
        self.assign_lhs = [lhs for lhs in self.assign_lhs if lhs not in self.parsed.seq_updates]
        self.latch_lhs = [
            lhs
            for lhs in list(self.assign_lhs)
            if "LOCKUP" in self.parsed.assigns[lhs].snippet.upper()
            or "LATCH" in self.parsed.assigns[lhs].snippet.upper()
        ]
        self.assign_lhs = [lhs for lhs in self.assign_lhs if lhs not in self.latch_lhs]
        if self.prev_cell is not None:
            self.signals.add(self.prev_cell.rtl_signal)
        self.signals.add(self.si_src_sig)
        self.signals.discard("")

        for u_rec in self.ir.design_ir.unresolved_cells:
            u_outs = set(u_rec.output_nets or u_rec.connected_pins.values())
            hit = u_outs & self.signals
            if hit:
                self.model_complete = False
                self.unmodeled_boundaries.append(
                    f"UNRESOLVED_BLACKBOX:{u_rec.inst_name}({u_rec.cell_type})->{sorted(hit)}"
                )

        if self.ck_net and all(self._obs_bit(t, self.ck_net) is None for t in self.frames):
            self.unmodeled_boundaries.append(
                f"LOCAL_CLOCK_NOT_DUMPED:{self.ck_net}(posedge_sampling_assumed)"
            )

        ids: List[str] = []
        for se_sig in self.se_nets:
            ids.append(f"ENV_SE:{se_sig}")
        for rst_sig in self.rst_nets:
            ids.append(f"ENV_RST:{rst_sig}")
        for set_sig in self.set_nets:
            ids.append(f"ENV_SET:{set_sig}")
        for de_sig in self.de_nets:
            ids.append(f"ENV_DE:{de_sig}")
        for ret_sig in self.ret_nets:
            ids.append(f"ENV_RET:{ret_sig}")
        for iso_sig in self.iso_nets:
            ids.append(f"ENV_ISO:{iso_sig}")
        if self.ck_net:
            ids.append(f"CK:{self.ck_net}")
        ids.append(f"CELL:{self.q_net}")
        if self.prev_cell is not None and self.si_src_sig and not getattr(self, "latch_lhs", []):
            ids.append(f"CONN:{self.prev_cell.rtl_signal}->{self.q_net}.SI")
        for lhs in self.assign_lhs:
            ids.append(f"ASSIGN:{lhs}")
        for lhs in self.latch_lhs:
            ids.append(f"LATCH:{lhs}")
        max_comp = 80
        if len(ids) > max_comp:
            self.unmodeled_boundaries.append(f"COMPONENT_SET_TRUNCATED:{len(ids)}->{max_comp}")
        self.health_ids = ids[:max_comp]

    def _var(self, sig: str, t: int) -> z3.BitVecRef:
        return z3.BitVec(f"{_safe_name(sig)}@{t}", max(1, self._width(sig)))

    def _bit(self, expr: z3.BitVecRef, bit: int) -> z3.BitVecRef:
        if expr.size() <= 1:
            return expr
        return z3.Extract(bit, bit, expr)

    def _obs_bit(self, t: int, sig: str, bit: int = 0) -> Optional[int]:
        if t < 0 or t >= len(self.val_snaps) or not sig:
            return None
        snap = self.val_snaps[t]
        if sig not in snap:
            return None
        val = (int(snap[sig]) >> bit) & 1
        # Ignore a trailing VCD falling-edge flush on the primary shift clock at EOF
        if (
            sig == self.ir.shift_clock
            and val == 0
            and t == len(self.val_snaps) - 1
            and t > 0
            and int(self.val_snaps[t - 1].get(sig, 0)) == 1
        ):
            return 1
        return val

    def _expected_phase(self, t: int) -> str:
        ph = self.ir.timeline_ir.expected_phase_at(t)
        if ph == "CAPTURE_STROBE":
            return ph
        # When no STIL patterns are loaded (scan_spec + VCD flow), a background frame
        # `t < fail_cycle` where protocol SE is inactive before an SE-active unload
        # `fail_cycle` is the capture pulse edge, not a shift cycle.
        if (
            not getattr(self.ir, "patterns", None)
            and self.fail_cycle is not None
            and t < self.fail_cycle
        ):
            top_se = getattr(self.ir, "scan_enable_signal", "") or ""
            se_act = int(getattr(self.ir, "scan_enable_active_val", 1) or 1)
            if top_se and top_se != "UNKNOWN":
                obs_t = self._obs_bit(t, top_se)
                obs_f = self._obs_bit(self.fail_cycle, top_se)
                if obs_t == (1 - se_act) and obs_f == se_act:
                    return "CAPTURE_STROBE"
        return ph

    def _expected_se(self, t: int) -> int:
        g = self.ir.timeline_ir.cycle_offset + t
        if g in self.ir.timeline_ir.expected_se_by_cycle:
            return int(self.ir.timeline_ir.expected_se_by_cycle[g])
        if self._expected_phase(t) == "CAPTURE_STROBE":
            return 1 - self.ir.scan_enable_active_val
        return self.ir.scan_enable_active_val

    def _pre_edge_sig(self, sig: str) -> bool:
        if sig in getattr(self, "latch_lhs", []):
            return False
        if (
            getattr(self.broken_cell, "has_preceding_lockup_latch", False)
            and self.prev_cell is not None
            and sig == self.si_src_sig
            and sig != self.prev_cell.rtl_signal
        ):
            return False
        return (
            sig == self.q_net
            or sig == self.si_src_sig
            or sig.endswith("scan_in")
            or "scan_in" in sig.lower()
            or (self.prev_cell is not None and sig == self.prev_cell.rtl_signal)
        )

    def build(
        self,
        force_healthy: bool = False,
        relaxed: Optional[Set[str]] = None,
        repair_ids: Optional[Set[str]] = None,
        free_q_at_fail: Optional[int] = None,
        bind_observations: bool = True,
        unbind_signals: Optional[Set[str]] = None,
        free_q_from: Optional[int] = None,
    ) -> Tuple[z3.Solver, Dict[Tuple[str, int], z3.BitVecRef], Dict[str, z3.BoolRef]]:
        solver = z3.Solver()
        vars_map: Dict[Tuple[str, int], z3.BitVecRef] = {}
        for t in self.frames:
            for sig in self.signals:
                vars_map[(sig, t)] = self._var(sig, t)

        for lhs in getattr(self, "latch_lhs", []):
            hid = f"LATCH:{lhs}"
            if hid not in self.health_ids:
                self.health_ids.append(hid)
        health = {cid: z3.Bool(f"H_{_safe_name(cid)}") for cid in self.health_ids}
        relaxed = set(relaxed or [])
        repair_ids = set(repair_ids or [])
        for cid, hv in health.items():
            if force_healthy or cid in repair_ids:
                solver.add(hv)
            elif cid in relaxed:
                solver.add(z3.Not(hv))

        unbind_signals = set(unbind_signals or [])
        if bind_observations:
            for t in self.frames:
                snap = self.val_snaps[t] if 0 <= t < len(self.val_snaps) else {}
                for sig in self.signals:
                    if sig not in snap:
                        continue
                    if sig in unbind_signals:
                        continue
                    if free_q_at_fail is not None and sig == self.q_net and t == free_q_at_fail:
                        continue
                    if free_q_from is not None and sig == self.q_net and t >= free_q_from:
                        continue
                    w = self._width(sig)
                    raw_v = int(snap[sig])
                    if w <= 1 and sig == self.ir.shift_clock:
                        obs_b = self._obs_bit(t, sig, 0)
                        if obs_b is not None:
                            raw_v = obs_b
                    solver.add(vars_map[(sig, t)] == z3.BitVecVal(raw_v, max(1, w)))

        for t in self.frames:
            for lhs in self.assign_lhs:
                assign = self.parsed.assigns[lhs]
                step_vars = {sig: vars_map[(sig, t)] for sig in assign.fanin | {lhs} if (sig, t) in vars_map}
                for sig in assign.fanin | {lhs}:
                    if sig not in step_vars:
                        step_vars[sig] = vars_map.setdefault((sig, t), self._var(sig, t))
                rhs = VerilogASTCompiler.compile_ast_to_z3(assign.expr, step_vars, max(1, self._width(lhs)))
                eq = vars_map[(lhs, t)] == rhs
                hid = f"ASSIGN:{lhs}"
                if hid in health:
                    solver.add(z3.Implies(health[hid], eq))
                else:
                    solver.add(eq)

        fail_frames = [t for t in self.frames if t >= 1 and (t - 1) in self.frames]
        for t in fail_frames:
            is_bg_capture = (
                self.fail_cycle is not None
                and t != self.fail_cycle
                and self._expected_phase(t) == "CAPTURE_STROBE"
            )
            if not is_bg_capture:
                self._add_cell_equation(solver, vars_map, health, t)
                self._add_connection(solver, vars_map, health, t)
            self._add_environment(solver, vars_map, health, t)
            self._add_clock(solver, vars_map, health, t)
            if not is_bg_capture:
                self._add_latches(solver, vars_map, health, t)
        return solver, vars_map, health

    def _add_latches(
        self,
        solver: z3.Solver,
        vars_map: Dict[Tuple[str, int], z3.BitVecRef],
        health: Dict[str, z3.BoolRef],
        t: int,
    ) -> None:
        for lhs in getattr(self, "latch_lhs", []):
            hid = f"LATCH:{lhs}"
            if hid not in health:
                continue
            assign = self.parsed.assigns[lhs]
            d_sig = next(iter(assign.fanin - {self.ck_net, "clk", "CK"}), "")
            q_t = self._bit(self._lookup(vars_map, lhs, t), 0)
            q_prev = self._bit(self._lookup(vars_map, lhs, t - 1), 0)
            if d_sig:
                d_prev = self._bit(self._lookup(vars_map, d_sig, t - 1), 0)
            else:
                d_prev = q_prev
            ck_obs_t = self._obs_bit(t, self.ck_net)
            # Negative lockup: transparent while clock is low; holds while clock is high.
            # Posedge snapshots see the held value, so Q[t] follows D[t-1] captured while CK was low.
            eq = q_t == d_prev
            if ck_obs_t == 1:
                eq = q_t == d_prev
            solver.add(z3.Implies(health[hid], eq))

    def _lookup(self, vars_map: Dict[Tuple[str, int], z3.BitVecRef], sig: str, t: int) -> z3.BitVecRef:
        key = (sig, t)
        if key not in vars_map:
            vars_map[key] = self._var(sig, t)
        return vars_map[key]

    def _add_cell_equation(
        self,
        solver: z3.Solver,
        vars_map: Dict[Tuple[str, int], z3.BitVecRef],
        health: Dict[str, z3.BoolRef],
        t: int,
    ) -> None:
        from frontend_passes.declarative_model_compiler import DeclarativeModelCompiler

        hid = f"CELL:{self.q_net}"
        if hid not in health:
            return
        seq = self.parsed.seq_updates.get(self.q_net)
        q_t = self._bit(self._lookup(vars_map, self.q_net, t), self.broken_cell.reg_bit)
        q_prev = self._bit(self._lookup(vars_map, self.q_net, t - 1), self.broken_cell.reg_bit)
        ck = self.ck_net
        clock_present = bool(ck) and any((ck, ft) in vars_map or self._obs_bit(ft, ck) is not None for ft in (t, t - 1))
        clk_edge = getattr(self.broken_cell, "clock_active_edge", "posedge")
        inactive_clk_val = 1 if clk_edge == "negedge" else 0
        hold_if_no_clock = None
        if ck and clock_present:
            ck_var = self._lookup(vars_map, ck, t)
            hold_if_no_clock = self._bit(ck_var, 0) == z3.BitVecVal(inactive_clk_val, 1)

        # Scan-cell health is protocol/cell-semantics, not DUT seq_updates. The parsed
        # always-block is the implementation under diagnosis and may encode stuck-at /
        # transition defects; using it as F_c would make H_cell SAT on the faulty dump.
        if seq is not None and not self._is_scan_cell_reg():
            step_vars: Dict[str, z3.BitVecRef] = {}
            for sig in seq.fanin | {self.q_net}:
                use_t = t - 1 if self._pre_edge_sig(sig) else t
                if use_t not in self.frames:
                    use_t = t if t in self.frames else t - 1
                step_vars[sig] = self._lookup(vars_map, sig, use_t)
            nxt = VerilogASTCompiler.compile_ast_to_z3(seq.expr, step_vars, max(1, self._width(self.q_net)))
            pred = self._bit(nxt, self.broken_cell.reg_bit)
            eq = q_t == pred
            if hold_if_no_clock is not None:
                eq = z3.If(hold_if_no_clock, q_t == q_prev, q_t == pred)
            solver.add(z3.Implies(health[hid], eq))
            return

        # No sequential AST present in netlist: compile directly from `cell_semantics.json` via
        # `DeclarativeModelCompiler` and mark `model_complete = False` if uncompilable.
        sem_catalog = self.profiles.get("cell_semantics.json") or DeclarativeModelCompiler.load_catalog()
        cell_prof = getattr(
            self.broken_cell,
            "cell_semantics_profile",
            getattr(self.ir.design_ir, "active_foundry_profile", "generic_foundry_v1"),
        )
        spec = DeclarativeModelCompiler.resolve_spec(
            catalog=sem_catalog,
            profile_name=cell_prof,
            cell_override={
                "rn_active_val": self.broken_cell.async_reset_active_val,
                "sn_active_val": self.broken_cell.async_set_active_val,
                "se_active_val": getattr(self.broken_cell, "se_active_val", self.ir.scan_enable_active_val),
                "de_active_val": getattr(self.broken_cell, "data_enable_active_val", 1),
                "ret_active_val": getattr(self.broken_cell, "retention_active_val", 1),
                "iso_active_val": getattr(self.broken_cell, "isolation_active_val", 1),
                "iso_clamp_val": getattr(self.broken_cell, "isolation_clamp_val", 0),
                "clock_active_edge": clk_edge,
                "q_polarity": self.broken_cell.polarity,
                "next_state_priority": list(
                    getattr(self.broken_cell, "next_state_priority", ("RN", "SN", "RET", "ISO", "SE", "DE", "D"))
                ),
            },
        )
        si_src_bit = self.prev_cell.reg_bit if self.prev_cell is not None else 0
        si_t = (t - 1) if (self.si_src_sig and self._pre_edge_sig(self.si_src_sig)) else t
        si_bv = (
            self._bit(self._lookup(vars_map, self.si_src_sig, si_t), si_src_bit)
            if self.si_src_sig
            else None
        )
        se_bv = self._bit(self._lookup(vars_map, self.se_net, t), 0) if self.se_net else None
        rn_bv = self._bit(self._lookup(vars_map, self.rst_net, t), 0) if self.rst_net else None
        sn_bv = self._bit(self._lookup(vars_map, self.set_net, t), 0) if self.set_net else None
        de_bv = self._bit(self._lookup(vars_map, self.de_net, t), 0) if self.de_net else None
        ret_bv = self._bit(self._lookup(vars_map, self.ret_net, t), 0) if self.ret_net else None
        iso_bv = self._bit(self._lookup(vars_map, self.iso_net, t), 0) if self.iso_net else None
        ck_bv = self._bit(self._lookup(vars_map, ck, t), 0) if (ck and clock_present) else None

        d_bv = q_prev
        if self.d_net:
            d_t = t - 1 if (t - 1) in self.frames else t
            d_bv = self._bit(self._lookup(vars_map, self.d_net, d_t), 0)
        pred = DeclarativeModelCompiler.compile_z3_cell_next_state(
            spec=spec,
            q_prev=q_prev,
            si_bit=si_bv if si_bv is not None else q_prev,
            d_bit=d_bv,
            se_bit=se_bv,
            de_bit=de_bv,
            rn_bit=rn_bv,
            sn_bit=sn_bv,
            ret_bit=ret_bv,
            iso_bit=iso_bv,
            ck_bit=ck_bv,
            cell_polarity=self.broken_cell.polarity,
        )
        solver.add(z3.Implies(health[hid], q_t == pred))
        if not self.se_net or not self.si_src_sig:
            self.model_complete = False
            if f"UNCOMPILABLE_CELL_MODEL:{self.q_net}" not in self.unmodeled_boundaries:
                self.unmodeled_boundaries.append(f"UNCOMPILABLE_CELL_MODEL:{self.q_net}")

    def _add_connection(
        self,
        solver: z3.Solver,
        vars_map: Dict[Tuple[str, int], z3.BitVecRef],
        health: Dict[str, z3.BoolRef],
        t: int,
    ) -> None:
        if self.prev_cell is None:
            return
        hid = f"CONN:{self.prev_cell.rtl_signal}->{self.q_net}.SI"
        if hid not in health:
            return
        src = self._bit(
            self._lookup(vars_map, self.prev_cell.rtl_signal, t - 1),
            self.prev_cell.reg_bit,
        )
        dst_sig = self.si_src_sig or self.prev_cell.rtl_signal
        dst = self._bit(self._lookup(vars_map, dst_sig, t - 1), self.prev_cell.reg_bit)
        solver.add(z3.Implies(health[hid], dst == src))

    def _add_environment(
        self,
        solver: z3.Solver,
        vars_map: Dict[Tuple[str, int], z3.BitVecRef],
        health: Dict[str, z3.BoolRef],
        t: int,
    ) -> None:
        for se_sig, se_act in self.se_nets.items():
            hid = f"ENV_SE:{se_sig}"
            if se_sig and hid in health:
                se = self._bit(self._lookup(vars_map, se_sig, t), 0)
                exp_v = (
                    (1 - se_act)
                    if self._expected_phase(t) == "CAPTURE_STROBE"
                    else se_act
                )
                solver.add(
                    z3.Implies(
                        health[hid],
                        se == z3.BitVecVal(exp_v, 1),
                    )
                )
        phase = self._expected_phase(t)
        for rst_sig, rst_act in self.rst_nets.items():
            hid = f"ENV_RST:{rst_sig}"
            if rst_sig and hid in health and phase == "SHIFT_LOAD_UNLOAD":
                rst = self._bit(self._lookup(vars_map, rst_sig, t), 0)
                inactive = 1 - rst_act
                solver.add(
                    z3.Implies(
                        health[hid],
                        rst == z3.BitVecVal(inactive, 1),
                    )
                )
        for set_sig, set_act in self.set_nets.items():
            hid = f"ENV_SET:{set_sig}"
            if set_sig and hid in health and phase == "SHIFT_LOAD_UNLOAD":
                sn = self._bit(self._lookup(vars_map, set_sig, t), 0)
                inactive = 1 - set_act
                solver.add(
                    z3.Implies(
                        health[hid],
                        sn == z3.BitVecVal(inactive, 1),
                    )
                )
        for ret_sig, ret_act in self.ret_nets.items():
            hid = f"ENV_RET:{ret_sig}"
            if ret_sig and hid in health and phase == "SHIFT_LOAD_UNLOAD":
                rv = self._bit(self._lookup(vars_map, ret_sig, t), 0)
                solver.add(z3.Implies(health[hid], rv == z3.BitVecVal(1 - ret_act, 1)))
        for iso_sig, iso_act in self.iso_nets.items():
            hid = f"ENV_ISO:{iso_sig}"
            if iso_sig and hid in health and phase == "SHIFT_LOAD_UNLOAD":
                iv = self._bit(self._lookup(vars_map, iso_sig, t), 0)
                solver.add(z3.Implies(health[hid], iv == z3.BitVecVal(1 - iso_act, 1)))

    def _add_clock(
        self,
        solver: z3.Solver,
        vars_map: Dict[Tuple[str, int], z3.BitVecRef],
        health: Dict[str, z3.BoolRef],
        t: int,
    ) -> None:
        hid = f"CK:{self.ck_net}"
        if not self.ck_net or hid not in health:
            return
        expected_event = True
        events = getattr(self.ir.timeline_ir, "expected_clock_event_by_cycle", {})
        g = self.ir.timeline_ir.cycle_offset + t
        if g in events:
            expected_event = bool(events[g])
        observed = self._obs_bit(t, self.ck_net)
        if observed is None:
            # Snapshots are posedge-sampled. An undumped clock is assumed to have fired,
            # recorded as ASSUMED rather than a proven clock event.
            return
        ck = self._bit(self._lookup(vars_map, self.ck_net, t), 0)
        if expected_event:
            solver.add(z3.Implies(health[hid], ck == z3.BitVecVal(1, 1)))
        else:
            solver.add(z3.Implies(health[hid], ck == z3.BitVecVal(0, 1)))


class LocalCircuitMBDSolver:
    """P3A complete cell check + P3B multi-timeframe cone + P3C MaxSAT + P3D classify + P8 alternatives."""

    @classmethod
    def _model_version_dict(cls, profiles: Dict[str, dict]) -> Dict[str, str]:
        return {
            "fault_models": str(profiles.get("fault_models.json", {}).get("catalog_id", "unknown")),
            "cell_semantics": str(profiles.get("cell_semantics.json", {}).get("catalog_id", "unknown")),
            "timing_models": str(profiles.get("timing_models.json", {}).get("catalog_id", "unknown")),
            "evidence_policy": str(profiles.get("evidence_policy.json", {}).get("catalog_id", "unknown")),
        }

    @classmethod
    def diagnose(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_cell: CanonicalScanCell,
        prev_cell: Optional[CanonicalScanCell],
        fail_cycle: int,
        val_snaps: List[Dict[str, int]],
        expected_shift_val: int,
        observed_q_val: int,
        prev_q_val: int,
        si_src_sig: str,
        max_solutions: int = 12,
        timeout_ms: Optional[int] = None,
    ) -> MBDDiagnosisResult:
        profiles = load_layer2_profiles()
        last_result: Optional[MBDDiagnosisResult] = None
        for radius in (2, 4, 8):
            for depth in (1, 2, 3):
                result = cls._diagnose_window(
                    parsed=parsed,
                    ir=ir,
                    broken_cell=broken_cell,
                    prev_cell=prev_cell,
                    fail_cycle=fail_cycle,
                    val_snaps=val_snaps,
                    expected_shift_val=expected_shift_val,
                    observed_q_val=observed_q_val,
                    prev_q_val=prev_q_val,
                    si_src_sig=si_src_sig,
                    window_radius=radius,
                    cone_depth=depth,
                    profiles=profiles,
                    max_solutions=max_solutions,
                    timeout_ms=timeout_ms,
                )
                last_result = result
                if result.solver_status in ("UNKNOWN", "TIMEOUT"):
                    return result
                if result.all_healthy_unsat and result.abnormal_components:
                    return result
        return last_result or MBDDiagnosisResult(
            all_healthy_unsat=False,
            classified_net=broken_cell.rtl_signal,
            detail="Local MBD found no contradiction in the expanded window.",
            model_complete=False,
            solver_status="SAT",
            uniqueness_query_status="NOT_RUN",
            model_version=cls._model_version_dict(profiles),
        )

    @classmethod
    def _frames(
        cls,
        fail_cycle: int,
        n_snaps: int,
        radius: int,
        val_snaps: Optional[List[Dict[str, int]]] = None,
        clock_net: str = "",
        clock_edge: str = "posedge",
    ) -> List[int]:
        start = max(0, fail_cycle - radius)
        end = min(n_snaps - 1, fail_cycle + radius)
        frames = list(range(start, end + 1))
        if not val_snaps or not clock_net:
            return frames
        kept: List[int] = []
        for t in frames:
            if t == fail_cycle or t == max(0, fail_cycle - 1):
                kept.append(t)
                continue
            snap = val_snaps[t] if 0 <= t < len(val_snaps) else {}
            prev = val_snaps[t - 1] if t > 0 else snap
            if clock_net not in snap and clock_net not in prev:
                kept.append(t)
                continue
            prev_v = int(prev.get(clock_net, snap.get(clock_net, 0))) & 1
            curr_v = int(snap.get(clock_net, prev_v)) & 1
            if clock_edge == "negedge":
                fired = curr_v == 0 or (prev_v == 1 and curr_v == 0)
            else:
                fired = curr_v == 1 or (prev_v == 0 and curr_v == 1)
            if fired:
                kept.append(t)
        return kept or frames

    @classmethod
    def _diagnose_window(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_cell: CanonicalScanCell,
        prev_cell: Optional[CanonicalScanCell],
        fail_cycle: int,
        val_snaps: List[Dict[str, int]],
        expected_shift_val: int,
        observed_q_val: int,
        prev_q_val: int,
        si_src_sig: str,
        window_radius: int,
        cone_depth: int,
        profiles: Dict[str, dict],
        max_solutions: int = 12,
        timeout_ms: Optional[int] = None,
    ) -> MBDDiagnosisResult:
        frames = cls._frames(
            fail_cycle,
            len(val_snaps),
            window_radius,
            val_snaps=val_snaps,
            clock_net=broken_cell.clock_domain or ir.shift_clock,
            clock_edge=getattr(broken_cell, "clock_active_edge", "posedge") or "posedge",
        )
        model = _FrameModel(
            parsed=parsed,
            ir=ir,
            broken_cell=broken_cell,
            prev_cell=prev_cell,
            frames=frames,
            val_snaps=val_snaps,
            si_src_sig=si_src_sig,
            cone_depth=cone_depth,
            profiles=profiles,
            fail_cycle=fail_cycle,
        )
        fault_card = int(profiles.get("fault_models.json", {}).get("fault_count_assumption", 1) or 1)
        eff_timeout = timeout_ms
        if eff_timeout is None:
            pol_t = profiles.get("evidence_policy.json", {}).get("solver_timeout_ms")
            if isinstance(pol_t, int) and pol_t > 0:
                eff_timeout = pol_t
        model_ver = cls._model_version_dict(profiles)

        if eff_timeout is not None and eff_timeout <= 0:
            return MBDDiagnosisResult(
                all_healthy_unsat=False,
                classified_net=broken_cell.rtl_signal,
                window_radius=window_radius,
                cone_depth=cone_depth,
                frames=frames,
                detail="Solver timeout budget exhausted (timeout_ms <= 0); diagnosis downgraded.",
                model_complete=False,
                solver_status="TIMEOUT",
                uniqueness_query_status="UNKNOWN",
                fault_cardinality_bound_k=fault_card,
                model_version=model_ver,
                unmodeled_boundaries=list(model.unmodeled_boundaries) + ["SOLVER_TIMEOUT"],
            )

        healthy_solver, _, _ = model.build(force_healthy=True, bind_observations=True)
        if eff_timeout is not None and eff_timeout > 0:
            healthy_solver.set("timeout", int(eff_timeout))
        healthy_check = healthy_solver.check()
        all_healthy_unsat = healthy_check == z3.unsat
        if healthy_check == z3.unknown:
            return MBDDiagnosisResult(
                all_healthy_unsat=False,
                classified_net=broken_cell.rtl_signal,
                window_radius=window_radius,
                cone_depth=cone_depth,
                frames=frames,
                detail="All-healthy SAT query returned UNKNOWN; diagnosis cannot default-pass.",
                model_complete=False,
                solver_status="TIMEOUT" if timeout_ms is not None else "UNKNOWN",
                uniqueness_query_status="UNKNOWN",
                fault_cardinality_bound_k=fault_card,
                model_version=model_ver,
                unmodeled_boundaries=list(model.unmodeled_boundaries) + ["HEALTHY_CHECK_UNKNOWN"],
            )
        if not all_healthy_unsat:
            return MBDDiagnosisResult(
                all_healthy_unsat=False,
                classified_net=broken_cell.rtl_signal,
                window_radius=window_radius,
                cone_depth=cone_depth,
                frames=frames,
                detail="All-healthy local model remains SAT; expand window/cone or evidence is insufficient.",
                model_complete=model.model_complete,
                solver_status="SAT",
                uniqueness_query_status="NOT_RUN",
                fault_cardinality_bound_k=fault_card,
                model_version=model_ver,
                unmodeled_boundaries=list(model.unmodeled_boundaries),
            )

        diagnoses, maxsat_status, truncated = cls._maxsat_diagnoses(
            model,
            max_card=max(fault_card, 2),
            max_solutions=max_solutions,
            timeout_ms=eff_timeout,
        )
        if maxsat_status in ("UNKNOWN", "TIMEOUT"):
            return MBDDiagnosisResult(
                all_healthy_unsat=True,
                classified_net=broken_cell.rtl_signal,
                window_radius=window_radius,
                cone_depth=cone_depth,
                frames=frames,
                detail=f"MaxSAT diagnosis query returned {maxsat_status}; cannot upgrade proof.",
                model_complete=False,
                solver_status=maxsat_status,
                uniqueness_query_status="UNKNOWN",
                enumeration_truncated=truncated,
                fault_cardinality_bound_k=fault_card,
                model_version=model_ver,
                unmodeled_boundaries=list(model.unmodeled_boundaries) + [f"MAXSAT_{maxsat_status}"],
            )
        if not diagnoses:
            return MBDDiagnosisResult(
                all_healthy_unsat=True,
                classified_net=broken_cell.rtl_signal,
                window_radius=window_radius,
                cone_depth=cone_depth,
                frames=frames,
                detail="Healthy model is UNSAT, but MaxSAT found no diagnosis inside the local component set.",
                model_complete=model.model_complete,
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
                fault_cardinality_bound_k=fault_card,
                model_version=model_ver,
                unmodeled_boundaries=list(model.unmodeled_boundaries),
            )

        primary = diagnoses[0]
        min_card = len(primary)
        alt = list(diagnoses[1:])

        # Phase 1: Fixed-minimum-cost independent second-solution uniqueness query
        uniq_status, second_sol = cls._query_fixed_cost_second_solution(
            model=model,
            primary=primary,
            min_card=min_card,
            timeout_ms=eff_timeout,
        )
        if uniq_status == "SAT":
            if max_solutions <= 1:
                truncated = True
            elif second_sol is not None and second_sol not in alt:
                alt.insert(0, second_sol)

        classified_pin, classified_net, mechanisms, mech_ambig = cls._classify(
            model=model,
            primary=primary,
            broken_cell=broken_cell,
            prev_q_val=prev_q_val,
            observed_q_val=observed_q_val,
            expected_shift_val=expected_shift_val,
            fail_cycle=fail_cycle,
            profiles=profiles,
        )
        # Phase 1: Any distinct minimum-cardinality diagnosis (including same-kind different-net)
        # means the component diagnosis is not unique (`ambiguous = True`).
        ambiguous = (uniq_status == "SAT") or bool(alt)

        suggested = cls._missing_signals(model, fail_cycle, si_src_sig)
        provenance = cls._provenance(model, classified_pin, classified_net, fail_cycle)
        fwd, cf, proof_detail = cls._prove(
            model=model,
            classified_pin=classified_pin,
            classified_net=classified_net,
            primary=primary,
            fail_cycle=fail_cycle,
            expected_shift_val=expected_shift_val,
            observed_q_val=observed_q_val,
            timeout_ms=eff_timeout,
        )

        abnormal = []
        for cid in primary:
            kind, _, net = cid.partition(":")
            abnormal.append(AbnormalComponent(cid, kind, net, detail=f"MaxSAT relaxed {cid}"))

        path = [
            f"P3A frames={frames[0]}..{frames[-1]} fail_cycle={fail_cycle}",
            f"P3B window_radius={window_radius} cone_depth={cone_depth} components={len(model.health_ids)}",
            f"P3C all_healthy=UNSAT primary_diagnosis={primary} alternatives={alt} uniqueness_query={uniq_status} truncated={truncated}",
            f"P3D class={classified_pin} net={classified_net} mechanisms={mechanisms}",
            f"P8 mechanism_ambiguous={mech_ambig} diagnosis_ambiguous={ambiguous}",
            proof_detail,
        ]
        boundaries = list(model.unmodeled_boundaries)
        if suggested:
            boundaries.append(f"MISSING_WAVEFORM_SIGNALS:{suggested}")
        if truncated:
            boundaries.append(f"DIAGNOSIS_ENUMERATION_TRUNCATED:max_solutions={max_solutions}")
        if uniq_status == "UNKNOWN":
            boundaries.append("UNIQUENESS_QUERY_UNKNOWN")

        return MBDDiagnosisResult(
            all_healthy_unsat=True,
            abnormal_components=abnormal,
            alternative_diagnoses=alt,
            classified_pin_type=classified_pin,
            classified_net=classified_net,
            classified_mechanisms=mechanisms,
            window_radius=window_radius,
            cone_depth=cone_depth,
            observation_provenance=provenance,
            forward_reproduction_verified=fwd,
            counterfactual_verified=cf,
            ambiguous=ambiguous,
            mechanism_ambiguous=mech_ambig,
            suggested_missing_signals=suggested,
            causal_path=path,
            detail=(
                f"Healthy local model contradicted observations at T={fail_cycle}; "
                f"minimum abnormal component set {primary} (k_min={min_card}, uniq={uniq_status})."
            ),
            model_complete=model.model_complete and not suggested,
            frames=frames,
            solver_status="SAT",
            uniqueness_query_status=uniq_status,
            enumeration_truncated=truncated,
            fault_cardinality_bound_k=fault_card,
            minimum_diagnosis_cardinality=min_card,
            model_version=model_ver,
            unmodeled_boundaries=boundaries,
        )

    @classmethod
    def _maxsat_diagnoses(
        cls,
        model: _FrameModel,
        max_card: int,
        max_solutions: int = 12,
        timeout_ms: Optional[int] = None,
    ) -> Tuple[List[List[str]], str, bool]:
        if timeout_ms is not None and timeout_ms <= 0:
            return [], "TIMEOUT", False
        opt = z3.Optimize()
        if timeout_ms is not None and timeout_ms > 0:
            opt.set("timeout", int(timeout_ms))
        solver, _, health = model.build(force_healthy=False, bind_observations=True)
        for assertion in solver.assertions():
            opt.add(assertion)
        for hv in health.values():
            opt.add_soft(hv, 1)

        diagnoses: List[List[str]] = []
        best_card: Optional[int] = None
        truncated = False
        limit = max(1, int(max_solutions))
        for idx in range(limit + 1):
            chk = opt.check()
            if chk == z3.unknown:
                if idx == 0:
                    return [], ("TIMEOUT" if timeout_ms is not None else "UNKNOWN"), False
                truncated = True
                break
            if chk != z3.sat:
                break
            sat_model = opt.model()
            failed = sorted(
                cid for cid, hv in health.items() if z3.is_false(sat_model.eval(hv, model_completion=True))
            )
            if not failed:
                break
            card = len(failed)
            if best_card is None:
                best_card = card
            if card > best_card or card > max_card:
                break
            if idx >= limit:
                truncated = True
                break
            if failed not in diagnoses:
                diagnoses.append(failed)
            opt.add(z3.Or([health[cid] for cid in failed]))
        return diagnoses, ("SAT" if diagnoses else "UNSAT"), truncated

    @classmethod
    def _query_fixed_cost_second_solution(
        cls,
        model: _FrameModel,
        primary: List[str],
        min_card: int,
        timeout_ms: Optional[int] = None,
    ) -> Tuple[str, Optional[List[str]]]:
        """
        Phase 1 uniqueness proof:
          1. Fix cardinality <= min_card (and >= min_card).
          2. Block the primary explanation `Or([H[cid] for cid in primary])`.
          3. Query a fresh Z3 Solver:
               - UNSAT   -> unique minimum-cardinality explanation within the declared model
               - SAT     -> alternative minimum-cardinality explanation exists (ambiguous)
               - UNKNOWN -> inconclusive (cannot claim uniqueness)
        """
        if timeout_ms is not None and timeout_ms <= 0:
            return "UNKNOWN", None
        uniq_solver, _, health = model.build(force_healthy=False, bind_observations=True)
        if timeout_ms is not None and timeout_ms > 0:
            uniq_solver.set("timeout", int(timeout_ms))
        if not health or not primary:
            return "UNKNOWN", None
        not_healthy_terms = [(z3.Not(hv), 1) for hv in health.values()]
        uniq_solver.add(z3.PbLe(not_healthy_terms, int(min_card)))
        uniq_solver.add(z3.PbGe(not_healthy_terms, int(min_card)))
        block_terms = [health[cid] for cid in primary if cid in health]
        if not block_terms:
            return "UNKNOWN", None
        uniq_solver.add(z3.Or(block_terms))
        chk = uniq_solver.check()
        if chk == z3.unsat:
            return "UNSAT", None
        if chk == z3.unknown:
            return "UNKNOWN", None
        sat_model = uniq_solver.model()
        second = sorted(
            cid for cid, hv in health.items() if z3.is_false(sat_model.eval(hv, model_completion=True))
        )
        return "SAT", second

    @classmethod
    def _control_can_reproduce(
        cls,
        model: _FrameModel,
        pin: str,
        fail_cycle: int,
        observed_q_val: int,
        target_net: str = "",
        primary: Optional[Sequence[str]] = None,
    ) -> bool:
        unbind: Set[str] = set()
        relaxed: Set[str] = set(primary or [])
        rst_sig = target_net if (pin == "ASYNC_RESET" and target_net) else model.rst_net
        set_sig = target_net if (pin == "ASYNC_SET" and target_net) else model.set_net
        se_sig = target_net if (pin == "SCAN_ENABLE" and target_net) else model.se_net
        ret_sig = target_net if (pin == "RETENTION" and target_net) else model.ret_net
        iso_sig = target_net if (pin == "ISOLATION" and target_net) else model.iso_net
        if pin == "ASYNC_RESET" and rst_sig:
            unbind.add(rst_sig)
            relaxed.add(f"ENV_RST:{rst_sig}")
            relaxed.add(f"ASSIGN:{rst_sig}")
        elif pin == "ASYNC_SET" and set_sig:
            unbind.add(set_sig)
            relaxed.add(f"ENV_SET:{set_sig}")
            relaxed.add(f"ASSIGN:{set_sig}")
        elif pin == "SCAN_ENABLE" and se_sig:
            unbind.add(se_sig)
            relaxed.add(f"ENV_SE:{se_sig}")
            relaxed.add(f"ASSIGN:{se_sig}")
        elif pin == "RETENTION" and ret_sig:
            unbind.add(ret_sig)
            relaxed.add(f"ENV_RET:{ret_sig}")
            relaxed.add(f"ASSIGN:{ret_sig}")
        elif pin == "ISOLATION" and iso_sig:
            unbind.add(iso_sig)
            relaxed.add(f"ENV_ISO:{iso_sig}")
            relaxed.add(f"ASSIGN:{iso_sig}")
        elif pin == "CLOCK_GATING" and model.ck_net:
            unbind.add(model.ck_net)
            relaxed.add(f"CK:{model.ck_net}")
        solver, vars_map, health = model.build(
            force_healthy=False,
            repair_ids={cid for cid in model.health_ids if cid not in relaxed},
            relaxed=relaxed,
            bind_observations=True,
            free_q_at_fail=fail_cycle,
            unbind_signals=unbind,
        )
        _ = health
        if pin == "ASYNC_RESET" and rst_sig:
            rst_act = model.rst_nets.get(rst_sig, model.broken_cell.async_reset_active_val)
            rst = model._bit(model._lookup(vars_map, rst_sig, fail_cycle), 0)
            solver.add(rst == z3.BitVecVal(rst_act, 1))
        elif pin == "ASYNC_SET" and set_sig:
            set_act = model.set_nets.get(set_sig, model.broken_cell.async_set_active_val)
            sn = model._bit(model._lookup(vars_map, set_sig, fail_cycle), 0)
            solver.add(sn == z3.BitVecVal(set_act, 1))
        elif pin == "SCAN_ENABLE" and se_sig:
            se_act = model.se_nets.get(
                se_sig, getattr(model.broken_cell, "se_active_val", model.ir.scan_enable_active_val)
            )
            se = model._bit(model._lookup(vars_map, se_sig, fail_cycle), 0)
            solver.add(se == z3.BitVecVal(1 - se_act, 1))
        elif pin == "RETENTION" and ret_sig:
            ret_act = model.ret_nets.get(ret_sig, getattr(model.broken_cell, "retention_active_val", 1))
            rv = model._bit(model._lookup(vars_map, ret_sig, fail_cycle), 0)
            solver.add(rv == z3.BitVecVal(ret_act, 1))
        elif pin == "ISOLATION" and iso_sig:
            iso_act = model.iso_nets.get(iso_sig, getattr(model.broken_cell, "isolation_active_val", 1))
            iv = model._bit(model._lookup(vars_map, iso_sig, fail_cycle), 0)
            solver.add(iv == z3.BitVecVal(iso_act, 1))
        elif pin == "CLOCK_GATING" and model.ck_net:
            ck = model._bit(model._lookup(vars_map, model.ck_net, fail_cycle), 0)
            inactive_ck = 1 if getattr(model.broken_cell, "clock_active_edge", "posedge") == "negedge" else 0
            solver.add(ck == z3.BitVecVal(inactive_ck, 1))
        q = model._bit(model._lookup(vars_map, model.q_net, fail_cycle), model.broken_cell.reg_bit)
        solver.add(q == z3.BitVecVal(observed_q_val, 1))
        if pin == "ASYNC_RESET":
            exp_rst_q = 1 if model.broken_cell.polarity == "!" else 0
            if observed_q_val != exp_rst_q:
                return False
        elif pin == "ASYNC_SET":
            exp_set_q = 0 if model.broken_cell.polarity == "!" else 1
            if observed_q_val != exp_set_q:
                return False
        return solver.check() == z3.sat

    @classmethod
    def _classify(
        cls,
        model: _FrameModel,
        primary: List[str],
        broken_cell: CanonicalScanCell,
        prev_q_val: int,
        observed_q_val: int,
        expected_shift_val: int,
        fail_cycle: int,
        profiles: Dict[str, dict],
    ) -> Tuple[str, str, List[str], bool]:
        kinds = {cid.split(":", 1)[0] for cid in primary}
        prim_rst_nets = [cid.split(":", 1)[1] for cid in primary if cid.startswith("ENV_RST:")]
        prim_set_nets = [cid.split(":", 1)[1] for cid in primary if cid.startswith("ENV_SET:")]
        prim_se_nets = [cid.split(":", 1)[1] for cid in primary if cid.startswith("ENV_SE:")]
        prim_ret_nets = [cid.split(":", 1)[1] for cid in primary if cid.startswith("ENV_RET:")]
        prim_iso_nets = [cid.split(":", 1)[1] for cid in primary if cid.startswith("ENV_ISO:")]
        chosen_rst = prim_rst_nets[0] if prim_rst_nets else model.rst_net
        chosen_set = prim_set_nets[0] if prim_set_nets else model.set_net
        chosen_se = prim_se_nets[0] if prim_se_nets else model.se_net
        chosen_ret = prim_ret_nets[0] if prim_ret_nets else model.ret_net
        chosen_iso = prim_iso_nets[0] if prim_iso_nets else model.iso_net

        fault_classes = profiles.get("fault_models.json", {}).get("classes", {})
        rst_explains = cls._control_can_reproduce(
            model, "ASYNC_RESET", fail_cycle, observed_q_val, target_net=chosen_rst, primary=primary
        )
        set_explains = cls._control_can_reproduce(
            model, "ASYNC_SET", fail_cycle, observed_q_val, target_net=chosen_set, primary=primary
        )
        se_explains = cls._control_can_reproduce(
            model, "SCAN_ENABLE", fail_cycle, observed_q_val, target_net=chosen_se, primary=primary
        )
        ret_explains = cls._control_can_reproduce(
            model, "RETENTION", fail_cycle, observed_q_val, target_net=chosen_ret, primary=primary
        )
        iso_explains = cls._control_can_reproduce(
            model, "ISOLATION", fail_cycle, observed_q_val, target_net=chosen_iso, primary=primary
        )

        control_kinds = kinds & {"ENV_SE", "ENV_RST", "ENV_SET", "ENV_RET", "ENV_ISO", "CK"}
        cell_needed = "CELL" in kinds or not control_kinds
        if "CELL" in kinds and "ENV_RST" in kinds and not rst_explains:
            cell_needed = True
        if "CELL" in kinds and "ENV_SET" in kinds and not set_explains:
            cell_needed = True
        if "CELL" in kinds and "ENV_SE" in kinds and not se_explains:
            cell_needed = True
        se_obs_inactive = bool(
            chosen_se
            and model._obs_bit(fail_cycle, chosen_se)
            == (1 - model.se_nets.get(chosen_se, getattr(broken_cell, "se_active_val", model.ir.scan_enable_active_val)))
        )
        if cell_needed and not (
            ("ENV_RST" in kinds and rst_explains and "CELL" not in kinds)
            or ("ENV_SET" in kinds and set_explains and "CELL" not in kinds)
            or ("ENV_SE" in kinds and se_explains and ("CELL" not in kinds or se_obs_inactive))
            or ("ENV_RET" in kinds and ret_explains and "CELL" not in kinds)
            or ("ENV_ISO" in kinds and iso_explains and "CELL" not in kinds)
        ):
            mechs = ["UNKNOWN_MECHANISM"]
            data_mechs = list(fault_classes.get("SCAN_DATA_PATH", []))
            env_mechs = list(fault_classes.get("SIM_ENV_AND_MODEL", []))
            if prev_q_val == observed_q_val and observed_q_val != expected_shift_val:
                mechs = [
                    "SIGNAL_FORCED_OR_STUCK_IN_SIM",
                    "FORCE_RELEASE_RESIDUE",
                    "CELL_MODEL_OR_HOLD_TIMING_MISMATCH",
                    "UNKNOWN_MECHANISM",
                ]
            else:
                mechs = [
                    "SCAN_CHAIN_ORDER_OR_POLARITY_MISMATCH",
                    "SCAN_MUX_PORT_OR_SELECT_ERROR",
                    "CELL_MODEL_OR_HOLD_TIMING_MISMATCH",
                    "UNKNOWN_MECHANISM",
                ]
            mechs = [m for m in mechs if m in data_mechs or m in env_mechs or m.startswith("CELL_") or m == "UNKNOWN_MECHANISM"] or mechs
            return "CELL_STATE_CONFLICT", broken_cell.rtl_signal, mechs, len(mechs) > 1

        # Shift Hold 1-bit Shoot-Through / Missing Lockup Latch invariant:
        # On a cross-domain / lockup boundary, if `Q(t)` actually toggled across the
        # shift window (`len(q_window_vals) >= 2`), its clock is NOT frozen (cannot be
        # MISSING_CLOCK_PULSE); seeing either same-cycle shoot-through (`Q(t)==SI(t)`)
        # or phase-skewed clock inactivity at the primary-clock edge proves
        # SHIFT_HOLD_SHOOT_THROUGH / MISSING_LOCKUP_LATCH.
        si_curr_obs = model._obs_bit(fail_cycle, model.si_src_sig) if model.si_src_sig else None
        si_prev_obs = model._obs_bit(max(0, fail_cycle - 1), model.si_src_sig) if model.si_src_sig else None
        prev_dom = (getattr(model.prev_cell, "clock_domain", "") or "") if model.prev_cell is not None else ""
        curr_dom = getattr(broken_cell, "clock_domain", "") or ""
        is_cross_dom_or_lockup = bool(
            getattr(broken_cell, "has_preceding_lockup_latch", False)
            or (prev_dom and curr_dom and prev_dom != curr_dom)
        )
        inactive_ck = 1 if getattr(broken_cell, "clock_active_edge", "posedge") == "negedge" else 0
        q_window_vals = {
            model._obs_bit(ft, model.q_net)
            for ft in range(max(0, fail_cycle - 4), min(len(model.val_snaps), fail_cycle + 5))
            if model._obs_bit(ft, model.q_net) is not None
        }
        same_cycle_shoot = (
            si_curr_obs is not None
            and si_prev_obs is not None
            and observed_q_val == si_curr_obs
            and observed_q_val != si_prev_obs
        )
        skewed_active_domain = (
            "CK" in kinds
            and model._obs_bit(fail_cycle, model.ck_net) == inactive_ck
            and len(q_window_vals) >= 2
        )
        if model.prev_cell is not None and is_cross_dom_or_lockup and (
            (same_cycle_shoot and len(q_window_vals) >= 2) or skewed_active_domain
        ):
            return (
                "HOLD_SLIPPAGE",
                broken_cell.rtl_signal,
                ["SHIFT_HOLD_SHOOT_THROUGH", "MISSING_LOCKUP_LATCH"],
                False,
            )

        if "CK" in kinds and model._obs_bit(fail_cycle, model.ck_net) == inactive_ck:
            return "CLOCK_GATING", model.ck_net, ["MISSING_CLOCK_PULSE"], False

        # Respect cell's declarative `next_state_priority` when multiple control pins are active!
        prio_order = list(getattr(broken_cell, "next_state_priority", ("RN", "SN", "RET", "ISO", "SE", "DE", "D")))
        for token in prio_order:
            if token == "RN" and "ENV_RST" in kinds and rst_explains:
                return "ASYNC_RESET", chosen_rst, ["ASYNC_RESET_GLITCH_DURING_SHIFT"], False
            if token == "SN" and "ENV_SET" in kinds and set_explains:
                return "ASYNC_SET", chosen_set, ["ASYNC_SET_GLITCH_DURING_SHIFT"], False
            if token == "RET" and "ENV_RET" in kinds and ret_explains:
                return "RETENTION", chosen_ret, ["RETENTION_HOLD_DURING_SHIFT"], False
            if token == "ISO" and "ENV_ISO" in kinds and iso_explains:
                return "ISOLATION", chosen_iso, ["ISOLATION_CLAMP_DURING_SHIFT"], False
            if token == "SE" and "ENV_SE" in kinds and se_explains:
                return "SCAN_ENABLE", chosen_se, ["SCAN_ENABLE_DROPPED_DURING_SHIFT"], False

        if "CONN" in kinds and "ENV_RST" not in kinds and "ENV_SET" not in kinds and "ENV_SE" not in kinds:
            return "CELL_STATE_CONFLICT", broken_cell.rtl_signal, ["SCAN_CHAIN_OPEN_OR_DISCONNECT"], True
        if ("ASSIGN" in kinds or "LATCH" in kinds or "CONN" in kinds):
            for token in prio_order:
                if token == "RN" and rst_explains and chosen_rst:
                    return "ASYNC_RESET", chosen_rst, ["ASYNC_RESET_GLITCH_DURING_SHIFT"], False
                if token == "SN" and set_explains and chosen_set:
                    return "ASYNC_SET", chosen_set, ["ASYNC_SET_GLITCH_DURING_SHIFT"], False
                if token == "SE" and se_explains and chosen_se and model._obs_bit(fail_cycle, chosen_se) == (
                    1 - model.se_nets.get(chosen_se, getattr(broken_cell, "se_active_val", model.ir.scan_enable_active_val))
                ):
                    return "SCAN_ENABLE", chosen_se, ["SCAN_ENABLE_DROPPED_DURING_SHIFT"], False
        return "CELL_STATE_CONFLICT", broken_cell.rtl_signal, ["UNKNOWN_MECHANISM"], True

    @classmethod
    def _missing_signals(cls, model: _FrameModel, fail_cycle: int, si_src_sig: str) -> List[str]:
        missing: List[str] = []
        for sig in (si_src_sig, model.q_net, model.se_net, model.rst_net, model.ck_net):
            if not sig:
                continue
            if model._obs_bit(fail_cycle, sig) is None and model._obs_bit(max(0, fail_cycle - 1), sig) is None:
                if sig == model.ck_net:
                    continue
                missing.append(sig)
        return missing

    @classmethod
    def _provenance(cls, model: _FrameModel, pin: str, net: str, fail_cycle: int) -> str:
        if not net:
            return "UNKNOWN"
        if pin == "CLOCK_GATING" and model._obs_bit(fail_cycle, net) is None and model._obs_bit(max(0, fail_cycle - 1), net) is None:
            return "ASSUMED"
        if model._obs_bit(fail_cycle, net) is not None or model._obs_bit(max(0, fail_cycle - 1), net) is not None:
            return "OBSERVED"
        t = fail_cycle
        if pin in ("ASYNC_RESET", "SCAN_ENABLE", "CLOCK_GATING"):
            if pin == "ASYNC_RESET":
                bad = model.rst_nets.get(net, model.broken_cell.async_reset_active_val)
            elif pin == "SCAN_ENABLE":
                bad = 1 - model.se_nets.get(net, model.ir.scan_enable_active_val)
            else:
                bad = 0
            healthy, hvars, _ = model.build(force_healthy=True, bind_observations=True)
            target = hvars.get((net, t))
            if target is None:
                t = max(0, fail_cycle - 1)
                target = hvars.get((net, t))
            if target is None:
                return "UNKNOWN"
            rev = z3.Solver()
            for assertion in healthy.assertions():
                rev.add(assertion)
            rev.add(model._bit(target, 0) != z3.BitVecVal(bad, 1))
            # Reverse query uses observations plus the combinational cone. Protocol ENV
            # constraints are omitted so a deduced internal net is not forced healthy.
            cone_only, cone_vars, _ = model.build(force_healthy=False, bind_observations=True)
            if cone_only.check() != z3.unknown:
                rev2 = z3.Solver()
                for assertion in cone_only.assertions():
                    rev2.add(assertion)
                tgt2 = cone_vars.get((net, t))
                if tgt2 is not None:
                    rev2.add(model._bit(tgt2, 0) != z3.BitVecVal(bad, 1))
                    if cone_only.check() == z3.sat and rev2.check() == z3.unsat:
                        return "DEDUCED"
                    sat0 = z3.Solver()
                    sat1 = z3.Solver()
                    for assertion in cone_only.assertions():
                        sat0.add(assertion)
                        sat1.add(assertion)
                    sat0.add(model._bit(tgt2, 0) == z3.BitVecVal(0, 1))
                    sat1.add(model._bit(tgt2, 0) == z3.BitVecVal(1, 1))
                    if sat0.check() == z3.sat and sat1.check() == z3.sat:
                        return "POSSIBLE"
                    if sat0.check() == z3.sat or sat1.check() == z3.sat:
                        return "DEDUCED"
            if healthy.check() == z3.sat and rev.check() == z3.unsat:
                return "DEDUCED"
            return "POSSIBLE"
        return "POSSIBLE"

    @classmethod
    def _prove(
        cls,
        model: _FrameModel,
        classified_pin: str,
        classified_net: str,
        primary: List[str],
        fail_cycle: int,
        expected_shift_val: int,
        observed_q_val: int,
        timeout_ms: Optional[int] = None,
    ) -> Tuple[bool, bool, str]:
        if timeout_ms is not None and timeout_ms <= 0:
            return False, False, "Proof queries skipped: timeout_ms <= 0."
        if model.q_net not in model.parsed.seq_updates and classified_pin != "CLOCK_GATING":
            # Semantic fallback still allows a Boolean proof, but mark incomplete if neither exists.
            if not model.se_net:
                return False, False, "Missing sequential model; proofs cannot default-pass."

        if classified_pin == "HOLD_SLIPPAGE":
            # Forward: skewed / missing lockup boundary reproduces observed_q_val (either
            # same-cycle shoot-through `SI(t)==Q(t)` or skewed-phase hold `Q(t)==Q(t-1)`).
            # Counterfactual: restoring the negative-level lockup latch delivers `SI(t-1)`
            # == expected_shift_val, making Q_next != expected_shift_val UNSAT.
            si_curr = model._obs_bit(fail_cycle, model.si_src_sig) if model.si_src_sig else None
            si_prev = model._obs_bit(max(0, fail_cycle - 1), model.si_src_sig) if model.si_src_sig else None
            q_prev_obs = model._obs_bit(max(0, fail_cycle - 1), model.q_net)
            fwd_ok = bool(
                (si_curr is not None and si_curr == observed_q_val)
                or (q_prev_obs is not None and q_prev_obs == observed_q_val)
            )
            cf_ok = bool(fwd_ok and si_prev is not None and si_prev == expected_shift_val and si_prev != observed_q_val)
            return (
                fwd_ok,
                cf_ok,
                f"forward_sat={fwd_ok}(hold_slippage:si_curr={si_curr},q_prev={q_prev_obs},q_obs={observed_q_val}) "
                f"counterfactual_lockup={cf_ok}(si_prev={si_prev}==exp={expected_shift_val}) "
                f"class=HOLD_SLIPPAGE net={classified_net}",
            )

        rst_sig = classified_net if (classified_pin == "ASYNC_RESET" and classified_net) else model.rst_net
        set_sig = classified_net if (classified_pin == "ASYNC_SET" and classified_net) else model.set_net
        se_sig = classified_net if (classified_pin == "SCAN_ENABLE" and classified_net) else model.se_net
        ret_sig = classified_net if (classified_pin == "RETENTION" and classified_net) else model.ret_net
        iso_sig = classified_net if (classified_pin == "ISOLATION" and classified_net) else model.iso_net

        # Standard 2: fault model + observations + Q_next == Q_observed is SAT.
        fault_solver, fault_vars, fault_health = model.build(
            force_healthy=False,
            relaxed=set(primary),
            repair_ids={cid for cid in model.health_ids if cid not in set(primary)},
            bind_observations=True,
            free_q_at_fail=fail_cycle,
            free_q_from=fail_cycle,
        )
        if timeout_ms is not None and timeout_ms > 0:
            fault_solver.set("timeout", int(timeout_ms))
        q = model._bit(model._lookup(fault_vars, model.q_net, fail_cycle), model.broken_cell.reg_bit)
        fault_solver.add(q == z3.BitVecVal(observed_q_val, 1))
        if classified_pin == "ASYNC_RESET" and rst_sig:
            rst_act = model.rst_nets.get(rst_sig, model.broken_cell.async_reset_active_val)
            fault_solver.add(
                model._bit(model._lookup(fault_vars, rst_sig, fail_cycle), 0)
                == z3.BitVecVal(rst_act, 1)
            )
        elif classified_pin == "ASYNC_SET" and set_sig:
            set_act = model.set_nets.get(set_sig, model.broken_cell.async_set_active_val)
            fault_solver.add(
                model._bit(model._lookup(fault_vars, set_sig, fail_cycle), 0)
                == z3.BitVecVal(set_act, 1)
            )
        elif classified_pin == "SCAN_ENABLE" and se_sig:
            se_act = model.se_nets.get(
                se_sig, getattr(model.broken_cell, "se_active_val", model.ir.scan_enable_active_val)
            )
            fault_solver.add(
                model._bit(model._lookup(fault_vars, se_sig, fail_cycle), 0)
                == z3.BitVecVal(1 - se_act, 1)
            )
        elif classified_pin == "RETENTION" and ret_sig:
            ret_act = model.ret_nets.get(ret_sig, getattr(model.broken_cell, "retention_active_val", 1))
            fault_solver.add(
                model._bit(model._lookup(fault_vars, ret_sig, fail_cycle), 0)
                == z3.BitVecVal(ret_act, 1)
            )
        elif classified_pin == "ISOLATION" and iso_sig:
            iso_act = model.iso_nets.get(iso_sig, getattr(model.broken_cell, "isolation_active_val", 1))
            fault_solver.add(
                model._bit(model._lookup(fault_vars, iso_sig, fail_cycle), 0)
                == z3.BitVecVal(iso_act, 1)
            )
        elif classified_pin == "CELL_STATE_CONFLICT":
            if f"CELL:{model.q_net}" in fault_health:
                fault_solver.add(z3.Not(fault_health[f"CELL:{model.q_net}"]))
        fwd_chk = fault_solver.check()
        fwd = fwd_chk == z3.sat

        expected_rst_q = 1 if model.broken_cell.polarity == "!" else 0
        expected_set_q = 0 if model.broken_cell.polarity == "!" else 1
        if classified_pin == "ASYNC_RESET" and observed_q_val != expected_rst_q:
            fwd = False
        if classified_pin == "ASYNC_SET" and observed_q_val != expected_set_q:
            fwd = False

        # Standard 3: repair only the classified cause; Q_next != Q_expected must be UNSAT,
        # and the repaired model must itself be SAT.
        unbind_repair: Set[str] = set()
        relax_repair: Set[str] = set()
        if classified_pin in ("ASYNC_RESET", "ASYNC_SET", "SCAN_ENABLE", "RETENTION", "ISOLATION", "CLOCK_GATING") and classified_net:
            unbind_repair.add(classified_net)
            relax_repair.add(f"ASSIGN:{classified_net}")
            for cid in primary:
                if cid.startswith("ENV_") and not cid.endswith(f":{classified_net}"):
                    relax_repair.add(cid)
        elif classified_pin == "CELL_STATE_CONFLICT":
            # Keep co-anomalous protocol pins observed; only restore the cell equation.
            for cid in primary:
                if not cid.startswith("CELL:"):
                    relax_repair.add(cid)
        repair_ids = {cid for cid in model.health_ids if cid not in relax_repair}
        repaired, rep_vars, _ = model.build(
            force_healthy=False,
            repair_ids=repair_ids,
            relaxed=relax_repair,
            bind_observations=True,
            free_q_at_fail=fail_cycle,
            unbind_signals=unbind_repair,
            free_q_from=fail_cycle,
        )
        if classified_pin == "ASYNC_RESET" and rst_sig:
            rst_act = model.rst_nets.get(rst_sig, model.broken_cell.async_reset_active_val)
            inactive = 1 - rst_act
            repaired.add(
                model._bit(model._lookup(rep_vars, rst_sig, fail_cycle), 0) == z3.BitVecVal(inactive, 1)
            )
        elif classified_pin == "ASYNC_SET" and set_sig:
            set_act = model.set_nets.get(set_sig, model.broken_cell.async_set_active_val)
            inactive = 1 - set_act
            repaired.add(
                model._bit(model._lookup(rep_vars, set_sig, fail_cycle), 0) == z3.BitVecVal(inactive, 1)
            )
        elif classified_pin == "SCAN_ENABLE" and se_sig:
            se_act = model.se_nets.get(
                se_sig, getattr(model.broken_cell, "se_active_val", model.ir.scan_enable_active_val)
            )
            repaired.add(
                model._bit(model._lookup(rep_vars, se_sig, fail_cycle), 0)
                == z3.BitVecVal(se_act, 1)
            )
        elif classified_pin == "RETENTION" and ret_sig:
            ret_act = model.ret_nets.get(ret_sig, getattr(model.broken_cell, "retention_active_val", 1))
            repaired.add(
                model._bit(model._lookup(rep_vars, ret_sig, fail_cycle), 0)
                == z3.BitVecVal(1 - ret_act, 1)
            )
        elif classified_pin == "ISOLATION" and iso_sig:
            iso_act = model.iso_nets.get(iso_sig, getattr(model.broken_cell, "isolation_active_val", 1))
            repaired.add(
                model._bit(model._lookup(rep_vars, iso_sig, fail_cycle), 0)
                == z3.BitVecVal(1 - iso_act, 1)
            )
        elif classified_pin == "CLOCK_GATING" and model.ck_net:
            active_ck = 0 if getattr(model.broken_cell, "clock_active_edge", "posedge") == "negedge" else 1
            repaired.add(model._bit(model._lookup(rep_vars, model.ck_net, fail_cycle), 0) == z3.BitVecVal(active_ck, 1))
        q_rep = model._bit(model._lookup(rep_vars, model.q_net, fail_cycle), model.broken_cell.reg_bit)
        repaired_sat_solver = z3.Solver()
        if timeout_ms is not None and timeout_ms > 0:
            repaired_sat_solver.set("timeout", int(timeout_ms))
        for assertion in repaired.assertions():
            repaired_sat_solver.add(assertion)
        repaired_sat_solver.add(q_rep == z3.BitVecVal(expected_shift_val, 1))
        rep_sat_chk = repaired_sat_solver.check()
        repaired_sat = rep_sat_chk == z3.sat
        repaired_unsat_solver = z3.Solver()
        if timeout_ms is not None and timeout_ms > 0:
            repaired_unsat_solver.set("timeout", int(timeout_ms))
        for assertion in repaired.assertions():
            repaired_unsat_solver.add(assertion)
        repaired_unsat_solver.add(q_rep != z3.BitVecVal(expected_shift_val, 1))
        rep_unsat_chk = repaired_unsat_solver.check()
        mismatch_unsat = rep_unsat_chk == z3.unsat
        cf = bool(fwd and repaired_sat and mismatch_unsat)
        detail = (
            f"forward_sat={fwd}({fwd_chk}) repaired_sat={repaired_sat}({rep_sat_chk}) "
            f"mismatch_after_repair_unsat={mismatch_unsat}({rep_unsat_chk}) "
            f"class={classified_pin} net={classified_net}"
        )
        return fwd, cf, detail


def si_src_alias(cell: CanonicalScanCell, sig: str) -> str:
    return sig
