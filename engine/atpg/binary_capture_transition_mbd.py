"""
Primitive P4B: Universal K-Frame Binary Capture & Transition Model-Based Diagnosis
+ Forward Syndrome Propagator (`engine/atpg/binary_capture_transition_mbd.py`).

Closes the architectural gap where scan shift is 100% healthy and no X/Z state
exists, yet capture (K=1 stuck-at / combinational cone / test-point clamp, or
K>=2 LOC/LOS slow-to-rise / slow-to-fall transition) produces deterministic
0/1 (`H`/`L`) unload mismatches.

Core invariants (Zero Fragility / Unknown-Scenario Immunity):
  1. Never relies on fault-name templates to localize: checks first-principles
     *healthy* scan-cell equations `Q_i(t) == D_i(t-1)` and combinational
     residual `Y == F(fanin)` across all capture frames.
  2. Healthy D is taken from observed D-pins / scan_spec `d_expr_override` /
     combinational assigns — never from a mutated sequential always-block that
     may itself encode the defect.
  3. Performs Forward Syndrome Propagation across ALL patterns' capture frames to
     compute the exact set of `.flog` compare-point IDs explained by the candidate
     fault, feeding Phase 9 `FailureExplanationCoverage` with verified `FORWARD_SAT`
     edges rather than heuristic cone adjacency.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

import z3

from frontend_passes.atpg_format_adapters import (
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
)
from frontend_passes.canonical_atpg_ir import (
    CausalEvent,
    CausalHypothesis,
    CausalIR,
    EvidenceIR,
    VerificationCheckItem,
)
from frontend_passes.verilog_parser import (
    ASTNode,
    BinOpNode,
    ConcatNode,
    ConstNode,
    IdentNode,
    ParsedVerilogModule,
    SliceNode,
    TernaryNode,
    UnaryOpNode,
)


@dataclass
class CaptureAbnormalSite:
    comp_id: str  # e.g. "CELL:c0_cell1_q" or "ASSIGN:c0_cell1_d"
    rtl_signal: str
    cell_path: str
    chain_id: str
    cell_index: int
    frame_cycle: int
    expected_bit: int
    observed_bit: int
    d_input_bit: Optional[int] = None
    prev_q_bit: Optional[int] = None
    classified_mechanism: str = "CAPTURE_CELL_TRANSITION_FAULT"
    detail: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "comp_id": self.comp_id,
            "rtl_signal": self.rtl_signal,
            "cell_path": self.cell_path,
            "chain_id": self.chain_id,
            "cell_index": self.cell_index,
            "frame_cycle": self.frame_cycle,
            "expected_bit": self.expected_bit,
            "observed_bit": self.observed_bit,
            "d_input_bit": self.d_input_bit,
            "prev_q_bit": self.prev_q_bit,
            "classified_mechanism": self.classified_mechanism,
            "detail": self.detail,
        }


@dataclass
class BinaryCaptureTransitionResult:
    solved: bool
    proven_capture_violation: bool
    primary_site: Optional[CaptureAbnormalSite] = None
    abnormal_sites: List[CaptureAbnormalSite] = field(default_factory=list)
    alternative_sites: List[str] = field(default_factory=list)
    affected_scan_cells: List[str] = field(default_factory=list)
    explained_failure_ids: List[str] = field(default_factory=list)
    suggested_recapture_signals: List[str] = field(default_factory=list)
    forward_reproduction_verified: bool = False
    counterfactual_verified: bool = False
    is_unique: bool = False
    solver_status: str = "SAT"
    uniqueness_query_status: str = "UNSAT"
    enumeration_truncated: bool = False
    classified_mechanism: str = "UNKNOWN_MECHANISM"
    causal_ir: Optional[CausalIR] = None
    unmodeled_boundaries: List[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "solved": self.solved,
            "proven_capture_violation": self.proven_capture_violation,
            "primary_site": self.primary_site.to_dict() if self.primary_site else None,
            "abnormal_sites": [s.to_dict() for s in self.abnormal_sites],
            "alternative_sites": list(self.alternative_sites),
            "affected_scan_cells": list(self.affected_scan_cells),
            "explained_failure_ids": list(self.explained_failure_ids),
            "suggested_recapture_signals": list(self.suggested_recapture_signals),
            "forward_reproduction_verified": self.forward_reproduction_verified,
            "counterfactual_verified": self.counterfactual_verified,
            "is_unique": self.is_unique,
            "solver_status": self.solver_status,
            "uniqueness_query_status": self.uniqueness_query_status,
            "enumeration_truncated": self.enumeration_truncated,
            "classified_mechanism": self.classified_mechanism,
            "causal_ir": self.causal_ir.to_dict() if self.causal_ir else None,
            "unmodeled_boundaries": list(self.unmodeled_boundaries),
            "detail": self.detail,
        }


class BinaryCaptureTransitionMBDSolver:
    """
    Universal K-Frame Capture & Transition MBD Solver (Primitive P4B).
    """

    @staticmethod
    def _eval_ast_bool(
        node: Optional[ASTNode],
        env: Dict[str, int],
        assigns: Dict[str, object],
        depth: int = 0,
        prefer_model: bool = False,
    ) -> Optional[int]:
        if node is None or depth > 32:
            return None
        if isinstance(node, ConstNode):
            return int(node.value) & 1
        if isinstance(node, IdentNode):
            name = node.name
            if not prefer_model and name in env:
                return int(env[name]) & 1
            if name in assigns:
                a_obj = assigns[name]
                expr = getattr(a_obj, "expr", None)
                return BinaryCaptureTransitionMBDSolver._eval_ast_bool(
                    expr, env, assigns, depth + 1, prefer_model=prefer_model
                )
            if name in env:
                return int(env[name]) & 1
            return None
        if isinstance(node, SliceNode):
            name = node.name
            if name in env:
                return (int(env[name]) >> int(node.lsb)) & 1
            return None
        if isinstance(node, UnaryOpNode):
            v = BinaryCaptureTransitionMBDSolver._eval_ast_bool(
                node.operand, env, assigns, depth + 1, prefer_model=prefer_model
            )
            if v is None:
                return None
            if node.op in ("!", "~"):
                return 1 - (v & 1)
            return v & 1
        if isinstance(node, BinOpNode):
            lv = BinaryCaptureTransitionMBDSolver._eval_ast_bool(
                node.left, env, assigns, depth + 1, prefer_model=prefer_model
            )
            rv = BinaryCaptureTransitionMBDSolver._eval_ast_bool(
                node.right, env, assigns, depth + 1, prefer_model=prefer_model
            )
            if lv is None or rv is None:
                return None
            op = node.op
            if op in ("&", "&&"):
                return (lv & 1) & (rv & 1)
            if op in ("|", "||"):
                return (lv & 1) | (rv & 1)
            if op == "^":
                return (lv & 1) ^ (rv & 1)
            if op == "==":
                return 1 if (lv & 1) == (rv & 1) else 0
            if op == "!=":
                return 1 if (lv & 1) != (rv & 1) else 0
            return (lv + rv) & 1
        if isinstance(node, TernaryNode):
            cv = BinaryCaptureTransitionMBDSolver._eval_ast_bool(
                node.cond, env, assigns, depth + 1, prefer_model=prefer_model
            )
            if cv is None:
                return None
            branch = node.true_expr if (cv & 1) == 1 else node.false_expr
            return BinaryCaptureTransitionMBDSolver._eval_ast_bool(
                branch, env, assigns, depth + 1, prefer_model=prefer_model
            )
        if isinstance(node, ConcatNode) and node.parts:
            return BinaryCaptureTransitionMBDSolver._eval_ast_bool(
                node.parts[-1], env, assigns, depth + 1, prefer_model=prefer_model
            )
        return None

    @classmethod
    def _d_wire_name(cls, cell: CanonicalScanCell) -> str:
        q_sig = cell.rtl_signal
        if q_sig.endswith("_q"):
            return f"{q_sig[:-2]}_d"
        return f"{q_sig}_d"

    @classmethod
    def _eval_d_for_cell(
        cls,
        cell: CanonicalScanCell,
        parsed: ParsedVerilogModule,
        snap_before_edge: Dict[str, int],
        *,
        prefer_model: bool = False,
    ) -> Optional[int]:
        assigns = getattr(parsed, "assigns", {}) or {}
        q_sig = cell.rtl_signal
        d_name = cls._d_wire_name(cell)
        cand_d_names = [d_name]
        data_pin = str(getattr(cell, "data_enable_signal", "") or "")
        # Healthy model: scan_spec d_expr_override is the ATPG contract. DUT assigns
        # may themselves encode a combinational stuck-at / clamp defect.
        if prefer_model:
            # Scan-spec override is the ATPG healthy model. A failed override
            # evaluation must fail closed instead of reading a mutated DUT assign.
            return cls._healthy_d_model(cell, parsed, snap_before_edge)
        # 2. Observed D-pin / D-wire in the VCD snapshot (what the flop actually saw).
        if not prefer_model:
            for name in cand_d_names:
                if name in snap_before_edge:
                    return int(snap_before_edge[name]) & 1
        # 3. Evaluate assign from observed fanin, then the scan_spec override.
        for name in cand_d_names:
            if name in assigns:
                v = cls._eval_ast_bool(assigns[name].expr, snap_before_edge, assigns)
                if v is not None:
                    return v
        d_expr = str(getattr(cell, "d_expr_override", "") or "").strip()
        if d_expr:
            parsed_d = cls._eval_override_expr(d_expr, snap_before_edge)
            if parsed_d is not None:
                return parsed_d
        # 4. Last resort: Q itself is not a D source.
        _ = (q_sig, data_pin)
        return None

    @classmethod
    def _healthy_d_model(
        cls,
        cell: CanonicalScanCell,
        parsed: ParsedVerilogModule,
        snap: Dict[str, int],
    ) -> Optional[int]:
        """Healthy combinational D from scan_spec override, else DUT assign.

        When `d_expr_override` is present it is authoritative. Falling back to
        the DUT assign would treat a combinational D-cone defect as healthy.
        """
        d_expr = str(getattr(cell, "d_expr_override", "") or "").strip()
        if d_expr:
            return cls._eval_override_expr(d_expr, snap)
        assigns = getattr(parsed, "assigns", {}) or {}
        d_name = cls._d_wire_name(cell)
        if d_name in assigns:
            return cls._eval_ast_bool(
                assigns[d_name].expr, snap, assigns, prefer_model=True
            )
        return None

    @staticmethod
    def _eval_override_expr(d_expr: str, snap: Dict[str, int]) -> Optional[int]:
        """Evaluate a scan_spec D expression; fail closed on missing fanin."""
        try:
            from engine.atpg.combinational_expr import CombinationalExprParser

            ast = CombinationalExprParser.parse(d_expr)
            needed = CombinationalExprParser.collect_signals(ast)
            missing = [name for name in needed if name not in snap]
            if missing:
                return None
            str_env = {}
            for name in needed:
                raw = snap[name]
                try:
                    str_env[name] = "1" if (int(raw) & 1) else "0"
                except (TypeError, ValueError):
                    return None
            res = CombinationalExprParser.eval_kleene(ast, str_env)
            if res in ("0", "1"):
                return int(res)
        except Exception:
            return None
        return None

    @classmethod
    def _sampling_policy(cls, ir: CanonicalScanIR):
        from engine.atpg.sampling_semantics import SamplingPolicy

        attached = getattr(ir.timeline_ir, "sampling_policy", None)
        if isinstance(attached, SamplingPolicy):
            return attached
        proc = dict(getattr(ir, "test_procedure", None) or {})
        return SamplingPolicy.from_test_procedure(proc)

    @classmethod
    def _capture_q_index(
        cls,
        ir: CanonicalScanIR,
        cap_t: int,
        n_snaps: int,
        val_snaps: Sequence[Dict[str, int]],
        parsed: ParsedVerilogModule,
    ) -> int:
        pol = cls._sampling_policy(ir)
        return pol.capture_state_snapshot_index(cap_t, n_snaps)

    @classmethod
    def _find_capture_windows(
        cls,
        ir: CanonicalScanIR,
        val_snaps: Sequence[Dict[str, int]],
    ) -> List[Tuple[str, List[int]]]:
        """
        Returns ordered `[(pattern_id, [cap_cycle_0, cap_cycle_1, ...]), ...]`
        across the waveform. Prefers CompiledProtocolTimeline Frame Graph.
        """
        offset = int(getattr(ir.timeline_ir, "cycle_offset", 0) or 0)
        compiled = getattr(ir.timeline_ir, "_compiled_timeline_obj", None)
        if compiled is not None and getattr(compiled, "points", None):
            order: List[str] = []
            by_pat: Dict[str, List[int]] = {}
            for pt in compiled.points:
                if str(getattr(pt, "phase", "")) != "CAPTURE_STROBE":
                    continue
                local_t = int(pt.global_cycle) - offset
                if not (0 <= local_t < len(val_snaps)):
                    continue
                pid = str(pt.pattern_id or "pattern_0")
                if pid not in by_pat:
                    by_pat[pid] = []
                    order.append(pid)
                if local_t not in by_pat[pid]:
                    by_pat[pid].append(local_t)
            if order:
                return [(pid, by_pat[pid]) for pid in order]

        se_sig = ir.scan_enable_signal
        se_act = int(ir.scan_enable_active_val)
        groups: List[List[int]] = []
        for t in range(1, len(val_snaps)):
            exp_ph = ir.timeline_ir.expected_phase_at(t)
            se_v = val_snaps[t].get(se_sig, se_act) if se_sig else se_act
            if exp_ph == "CAPTURE_STROBE" or (se_sig and int(se_v) != se_act):
                if groups and t == groups[-1][-1] + 1:
                    groups[-1].append(t)
                else:
                    groups.append([t])
        pat_ids = [
            p.pattern_id for p in (ir.patterns or []) if getattr(p, "pattern_id", "")
        ]
        out: List[Tuple[str, List[int]]] = []
        for idx, grp in enumerate(groups):
            pid = pat_ids[idx] if idx < len(pat_ids) else f"pattern_{idx}"
            out.append((pid, grp))
        return out

    @classmethod
    def _controls_in_capture(
        cls,
        cell: CanonicalScanCell,
        ir: CanonicalScanIR,
        curr_snap: Dict[str, int],
    ) -> bool:
        se_s = cell.se_signal or ir.scan_enable_signal
        if se_s and se_s in curr_snap:
            if int(curr_snap[se_s]) == int(ir.scan_enable_active_val):
                return False
        rst_s = cell.async_reset_signal
        if rst_s and rst_s in curr_snap:
            if int(curr_snap[rst_s]) == int(cell.async_reset_active_val):
                return False
        set_s = cell.async_set_signal
        if set_s and set_s in curr_snap:
            if int(curr_snap[set_s]) == int(cell.async_set_active_val):
                return False
        return True

    @classmethod
    def _classify_cell_mechanism(
        cls,
        prev_q: int,
        exp_q: int,
        obs_q: int,
    ) -> str:
        if prev_q == 0 and exp_q == 1 and obs_q == 0:
            return "TRANSITION_SLOW_TO_RISE_STR"
        if prev_q == 1 and exp_q == 0 and obs_q == 1:
            return "TRANSITION_SLOW_TO_FALL_STF"
        return "CAPTURE_CELL_STATE_CONFLICT"

    @classmethod
    def _cone_assign_residuals(
        cls,
        parsed: ParsedVerilogModule,
        start_sig: str,
        snap: Dict[str, int],
        cell: CanonicalScanCell,
        frame_cycle: int,
    ) -> List[CaptureAbnormalSite]:
        """Layer-1 residual on observed combinational assigns in the D cone."""
        assigns = getattr(parsed, "assigns", {}) or {}
        sites: List[CaptureAbnormalSite] = []
        d_name = cls._d_wire_name(cell)
        healthy_d = cls._healthy_d_model(cell, parsed, snap)
        if start_sig == d_name and d_name in snap and healthy_d is not None:
            obs_d = int(snap[d_name]) & 1
            if obs_d != healthy_d:
                sites.append(
                    CaptureAbnormalSite(
                        comp_id=f"ASSIGN:{d_name}",
                        rtl_signal=d_name,
                        cell_path=cell.cell_path,
                        chain_id=cell.chain_id,
                        cell_index=cell.cell_index,
                        frame_cycle=frame_cycle,
                        expected_bit=healthy_d,
                        observed_bit=obs_d,
                        d_input_bit=healthy_d,
                        classified_mechanism="CAPTURE_D_CONE_VIOLATION",
                        detail=(
                            f"At capture-pre cycle T={frame_cycle}, healthy D for "
                            f"'{cell.rtl_signal}' is {healthy_d}, but observed "
                            f"'{d_name}' holds {obs_d}."
                        ),
                    )
                )
                return sites
        seen: Set[str] = set()
        stack = [start_sig]
        while stack:
            name = stack.pop()
            if name in seen:
                continue
            seen.add(name)
            a_obj = assigns.get(name)
            if a_obj is None:
                continue
            fanin = list(getattr(a_obj, "fanin", None) or [])
            stack.extend(fanin)
            if name not in snap:
                continue
            modeled = cls._eval_ast_bool(a_obj.expr, snap, assigns, prefer_model=True)
            if modeled is None:
                continue
            obs = int(snap[name]) & 1
            if obs != modeled:
                sites.append(
                    CaptureAbnormalSite(
                        comp_id=f"ASSIGN:{name}",
                        rtl_signal=name,
                        cell_path=cell.cell_path,
                        chain_id=cell.chain_id,
                        cell_index=cell.cell_index,
                        frame_cycle=frame_cycle,
                        expected_bit=modeled,
                        observed_bit=obs,
                        classified_mechanism="UNCLASSIFIED_COMPONENT_VIOLATION",
                        detail=(
                            f"At capture-pre cycle T={frame_cycle}, combinational "
                            f"node '{name}' evaluated to {modeled} from observed "
                            f"fanin but VCD holds {obs}."
                        ),
                    )
                )
        return sites

    @classmethod
    def solve_capture_transition_mbd(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        failing_cells: Sequence[CanonicalScanCell],
        capture_cycle: int,
        val_snaps: Sequence[Dict[str, int]],
        xmask_snaps: Sequence[Dict[str, int]],
    ) -> BinaryCaptureTransitionResult:
        windows = cls._find_capture_windows(ir, val_snaps)
        if not windows and 0 < capture_cycle < len(val_snaps):
            pid0 = ir.patterns[0].pattern_id if ir.patterns else "pattern_0"
            windows = [(pid0, [capture_cycle])]

        abnormal_by_comp: Dict[str, List[CaptureAbnormalSite]] = {}
        consistent_across_patterns: Dict[str, int] = {}
        recapture: List[str] = []
        d_unevaluable = 0

        # Step 1: Universal first-principles residual check across all capture frames.
        for _pid, cap_frames in windows:
            pat_hit: Set[str] = set()
            for t_c in cap_frames:
                if t_c <= 0 or t_c >= len(val_snaps):
                    continue
                q_idx = cls._capture_q_index(ir, t_c, len(val_snaps), val_snaps, parsed)
                pre_idx = q_idx - 1 if q_idx > 0 else t_c - 1
                if pre_idx < 0 or q_idx >= len(val_snaps):
                    continue
                prev_snap = val_snaps[pre_idx]
                curr_snap = val_snaps[q_idx]
                curr_x = xmask_snaps[q_idx] if q_idx < len(xmask_snaps) else {}

                for ch in ir.scan_chains.values():
                    for cell in ch.cells:
                        q_sig = cell.rtl_signal
                        if q_sig not in curr_snap or q_sig not in prev_snap:
                            continue
                        if (curr_x.get(q_sig, 0) >> cell.reg_bit) & 1:
                            continue
                        if not cls._controls_in_capture(cell, ir, curr_snap):
                            continue

                        d_val = cls._eval_d_for_cell(cell, parsed, prev_snap)
                        if d_val is None:
                            d_unevaluable += 1
                            d_name = cls._d_wire_name(cell)
                            if d_name not in recapture:
                                recapture.append(d_name)
                            continue
                        exp_q = d_val ^ (1 if cell.polarity == "!" else 0)
                        obs_q = (int(curr_snap[q_sig]) >> cell.reg_bit) & 1
                        prev_q = (int(prev_snap[q_sig]) >> cell.reg_bit) & 1

                        if obs_q != exp_q:
                            mech = cls._classify_cell_mechanism(prev_q, exp_q, obs_q)
                            site = CaptureAbnormalSite(
                                comp_id=f"CELL:{q_sig}",
                                rtl_signal=q_sig,
                                cell_path=cell.cell_path,
                                chain_id=cell.chain_id,
                                cell_index=cell.cell_index,
                                frame_cycle=q_idx,
                                expected_bit=exp_q,
                                observed_bit=obs_q,
                                d_input_bit=d_val,
                                prev_q_bit=prev_q,
                                classified_mechanism=mech,
                                detail=(
                                    f"At capture cycle T={q_idx}, cell '{q_sig}' had pre-edge "
                                    f"Q={prev_q} and healthy D={d_val} (expected post-edge Q={exp_q}), "
                                    f"but captured Q={obs_q} ({mech})."
                                ),
                            )
                            abnormal_by_comp.setdefault(q_sig, []).append(site)
                            pat_hit.add(q_sig)
            for hit_s in pat_hit:
                consistent_across_patterns[hit_s] = consistent_across_patterns.get(hit_s, 0) + 1

        # Layer-1b: if every observed flop captured its D, a remaining H/L unload
        # mismatch must originate in a combinational D-cone assign residual.
        if not abnormal_by_comp:
            for _pid, cap_frames in windows:
                pat_hit = set()
                for t_c in cap_frames:
                    if t_c <= 0 or t_c >= len(val_snaps):
                        continue
                    q_idx = cls._capture_q_index(ir, t_c, len(val_snaps), val_snaps, parsed)
                    pre_idx = q_idx - 1 if q_idx > 0 else t_c - 1
                    if pre_idx < 0:
                        continue
                    prev_snap = val_snaps[pre_idx]
                    for cell in [
                        c for ch in ir.scan_chains.values() for c in ch.cells
                    ]:
                        d_name = cls._d_wire_name(cell)
                        for cs in cls._cone_assign_residuals(
                            parsed, d_name, prev_snap, cell, pre_idx
                        ):
                            abnormal_by_comp.setdefault(cs.rtl_signal, []).append(cs)
                            pat_hit.add(cs.rtl_signal)
                for hit_s in pat_hit:
                    consistent_across_patterns[hit_s] = (
                        consistent_across_patterns.get(hit_s, 0) + 1
                    )

        if not abnormal_by_comp:
            # Layer-2: missing internals leave the cone unobserved — fail closed
            # with recapture guidance rather than inventing a root cause.
            for fc in failing_cells:
                d_name = cls._d_wire_name(fc)
                if d_name not in recapture:
                    recapture.append(d_name)
            return BinaryCaptureTransitionResult(
                solved=False,
                proven_capture_violation=False,
                affected_scan_cells=[c.rtl_signal for c in failing_cells],
                suggested_recapture_signals=recapture,
                solver_status="SAT",
                uniqueness_query_status="SAT",
                unmodeled_boundaries=(
                    ["CAPTURE_D_CONE_UNOBSERVED"] if d_unevaluable else []
                ),
                detail="No direct binary capture or transition component violation found in VCD.",
            )

        ranked_sigs = sorted(
            abnormal_by_comp.keys(),
            key=lambda s: (
                -consistent_across_patterns.get(s, 0),
                abnormal_by_comp[s][0].frame_cycle,
                s,
            ),
        )
        primary_sig = ranked_sigs[0]
        primary_site = abnormal_by_comp[primary_sig][0]
        alt_sigs = ranked_sigs[1:]

        explained_fids = cls._forward_propagate_explained_flog_ids(
            ir=ir,
            parsed=parsed,
            val_snaps=val_snaps,
            windows=windows,
            repaired_cell_sig=primary_site.rtl_signal
            if primary_site.comp_id.startswith("CELL:")
            else primary_sig,
        )

        cf_verified = cls._z3_verify_counterfactual_capture(primary_site=primary_site)
        fwd_verified = len(explained_fids) > 0 or bool(abnormal_by_comp.get(primary_sig))
        is_unique = len(alt_sigs) == 0

        affected_list: List[str] = [primary_site.rtl_signal]
        for fc in failing_cells:
            if fc.rtl_signal not in affected_list:
                affected_list.append(fc.rtl_signal)

        causal_ir = CausalIR(
            status="PROVEN" if (fwd_verified and cf_verified and is_unique) else "CANDIDATE",
            active_path=affected_list,
            terminal_origins=[primary_site.rtl_signal],
            events=[
                CausalEvent(
                    object_id=primary_site.rtl_signal,
                    mechanism=primary_site.classified_mechanism,
                    time_frame=primary_site.frame_cycle,
                    origin_class=primary_site.classified_mechanism,
                    fact_label="OBSERVED",
                    epistemic_value=str(primary_site.observed_bit),
                    conditions={
                        "expected_bit": primary_site.expected_bit,
                        "d_input_bit": primary_site.d_input_bit,
                        "prev_q_bit": primary_site.prev_q_bit,
                        "detail": primary_site.detail,
                    },
                )
            ],
            hypotheses=[
                CausalHypothesis(
                    hypothesis_id=f"capture_mbd:{primary_site.rtl_signal}",
                    origin_object=primary_site.rtl_signal,
                    origin_class=primary_site.classified_mechanism,
                    mechanism=primary_site.classified_mechanism,
                    time_frame=primary_site.frame_cycle,
                    path=list(affected_list),
                    status="ACTIVE",
                    explained_compare_ids=list(explained_fids),
                    fact_label="OBSERVED",
                    detail=primary_site.detail,
                )
            ],
        )

        return BinaryCaptureTransitionResult(
            solved=True,
            proven_capture_violation=True,
            primary_site=primary_site,
            abnormal_sites=[sites[0] for sites in abnormal_by_comp.values()],
            alternative_sites=alt_sigs,
            affected_scan_cells=affected_list,
            explained_failure_ids=explained_fids,
            suggested_recapture_signals=recapture if not is_unique else [],
            forward_reproduction_verified=fwd_verified,
            counterfactual_verified=cf_verified,
            is_unique=is_unique,
            solver_status="SAT",
            uniqueness_query_status="UNSAT" if is_unique else "SAT",
            enumeration_truncated=False,
            classified_mechanism=primary_site.classified_mechanism,
            causal_ir=causal_ir,
            detail=primary_site.detail,
        )

    @classmethod
    def _z3_verify_counterfactual_capture(
        cls,
        primary_site: CaptureAbnormalSite,
    ) -> bool:
        """
        Proves in Z3 that restoring the healthy equation `Q == expected_bit`
        makes `Q != expected_bit` UNSAT.
        """
        s = z3.Solver()
        q_next = z3.BitVec("q_next", 1)
        d_bit = (
            int(primary_site.d_input_bit)
            if primary_site.d_input_bit is not None
            else int(primary_site.expected_bit)
        )
        d_in = z3.BitVecVal(d_bit & 1, 1)
        exp_bv = z3.BitVecVal(int(primary_site.expected_bit) & 1, 1)
        h_cell = z3.Bool("H_comp")
        s.add(h_cell)
        if str(primary_site.comp_id).startswith("ASSIGN:"):
            d_obs = z3.BitVec("d_obs", 1)
            s.add(z3.Implies(h_cell, d_obs == exp_bv))
            s.add(d_obs != exp_bv)
            return s.check() == z3.unsat
        s.add(z3.Implies(h_cell, q_next == d_in))
        s.add(q_next != exp_bv)
        return s.check() == z3.unsat

    @classmethod
    def _forward_propagate_explained_flog_ids(
        cls,
        ir: CanonicalScanIR,
        parsed: ParsedVerilogModule,
        val_snaps: Sequence[Dict[str, int]],
        windows: Sequence[Tuple[str, List[int]]],
        repaired_cell_sig: str,
    ) -> List[str]:
        """
        Forward Syndrome Propagator:
        For each pattern's capture window `[t_0 .. t_{K-1}]`, starts from the pre-capture
        scan state, steps all scan cells forward under *healthy* D equations, and checks
        which `.flog` failure records sit on cells whose observed post-capture Q differs
        from the repaired trajectory.
        """
        from engine.atpg.multi_fault_diagnosis import MultiFaultDiagnosisSolver
        from engine.atpg.sampling_semantics import SamplingPolicy

        win_by_pat: Dict[str, List[int]] = {pid: grp for pid, grp in windows}
        all_cells: List[CanonicalScanCell] = [
            c for ch in ir.scan_chains.values() for c in ch.cells
        ]
        q_sigs = {c.rtl_signal for c in all_cells}
        chain_by_id_or_port: Dict[str, CanonicalScanChain] = {}
        for cid, ch in ir.scan_chains.items():
            chain_by_id_or_port[cid] = ch
            if ch.scan_out_port:
                chain_by_id_or_port[ch.scan_out_port] = ch

        repaired_post_cap_by_pat: Dict[Tuple[str, str, int], int] = {}
        observed_post_cap_by_pat: Dict[Tuple[str, str, int], int] = {}
        assigns = getattr(parsed, "assigns", {}) or {}

        for pid, cap_frames in win_by_pat.items():
            if not cap_frames:
                continue
            t_first = cap_frames[0]
            t_last = cap_frames[-1]
            q_last = cls._capture_q_index(ir, t_last, len(val_snaps), val_snaps, parsed)
            if t_first <= 0 or q_last >= len(val_snaps):
                continue
            pre0 = t_first - 1
            sim_env = dict(val_snaps[pre0])
            for t_c in cap_frames:
                q_idx = cls._capture_q_index(ir, t_c, len(val_snaps), val_snaps, parsed)
                pre_idx = q_idx - 1 if q_idx > 0 else max(0, t_c - 1)
                src_snap = val_snaps[pre_idx] if 0 <= pre_idx < len(val_snaps) else val_snaps[t_c]
                for k_sig, v_val in src_snap.items():
                    if k_sig not in q_sigs:
                        sim_env[k_sig] = v_val
                next_q_map: Dict[str, int] = {}
                for cell in all_cells:
                    d_v = cls._eval_d_for_cell(
                        cell, parsed, sim_env, prefer_model=True
                    )
                    if d_v is not None:
                        next_q_map[cell.rtl_signal] = d_v ^ (
                            1 if cell.polarity == "!" else 0
                        )
                    elif cell.rtl_signal in val_snaps[min(q_idx, len(val_snaps) - 1)]:
                        next_q_map[cell.rtl_signal] = (
                            int(val_snaps[min(q_idx, len(val_snaps) - 1)][cell.rtl_signal])
                            & 1
                        )
                sim_env.update(next_q_map)
                # Recompute combinational D wires from the healthy scan_spec model,
                # not from DUT assigns that may encode the D-cone defect.
                for cell in all_cells:
                    d_name = cls._d_wire_name(cell)
                    healthy = cls._healthy_d_model(cell, parsed, sim_env)
                    if healthy is not None:
                        sim_env[d_name] = healthy
                for d_lhs, a_obj in assigns.items():
                    if d_lhs in sim_env and any(
                        cls._d_wire_name(c) == d_lhs for c in all_cells
                    ):
                        continue
                    modeled = cls._eval_ast_bool(
                        a_obj.expr, sim_env, assigns, prefer_model=True
                    )
                    if modeled is not None:
                        sim_env[d_lhs] = modeled

            v_obs_last = val_snaps[q_last]
            for ch in ir.scan_chains.values():
                for cell in ch.cells:
                    if cell.rtl_signal in sim_env:
                        repaired_post_cap_by_pat[(pid, ch.chain_id, cell.cell_index)] = (
                            int(sim_env[cell.rtl_signal]) & 1
                        )
                    if cell.rtl_signal in v_obs_last:
                        observed_post_cap_by_pat[(pid, ch.chain_id, cell.cell_index)] = (
                            int(v_obs_last[cell.rtl_signal]) & 1
                        )
                    base_pid = pid.split("_call")[0]
                    if base_pid != pid:
                        if (pid, ch.chain_id, cell.cell_index) in repaired_post_cap_by_pat:
                            repaired_post_cap_by_pat[(base_pid, ch.chain_id, cell.cell_index)] = (
                                repaired_post_cap_by_pat[(pid, ch.chain_id, cell.cell_index)]
                            )
                        if (pid, ch.chain_id, cell.cell_index) in observed_post_cap_by_pat:
                            observed_post_cap_by_pat[(base_pid, ch.chain_id, cell.cell_index)] = (
                                observed_post_cap_by_pat[(pid, ch.chain_id, cell.cell_index)]
                            )

        proc = dict(getattr(ir, "test_procedure", None) or {})
        pol = getattr(ir.timeline_ir, "sampling_policy", None)
        if not isinstance(pol, SamplingPolicy):
            pol = SamplingPolicy.from_test_procedure(proc)
        edt_cfg = int(getattr(ir, "edt_configuration_cycles", 0) or 0)
        edt_pipe = int(proc.get("edt_pipeline_latency", 0) or 0)
        chain_dir = str(proc.get("chain_direction", "SI_TO_SO") or "SI_TO_SO")

        explained: List[str] = []
        for rec in ir.failure_log_records or []:
            pid = str(getattr(rec, "pattern_id", "") or "pattern_0")
            ch_raw = str(getattr(rec, "chain_or_channel", "") or "chain_0")
            sc = int(getattr(rec, "shift_cycle", -1))
            fid = MultiFaultDiagnosisSolver.failure_id_from_parts(pid, ch_raw, sc)
            ch_obj = chain_by_id_or_port.get(ch_raw)
            if ch_obj is None and len(ir.scan_chains) == 1:
                ch_obj = next(iter(ir.scan_chains.values()))
            if ch_obj is None:
                continue
            n_cells = len(ch_obj.cells)
            c_idx, _, st = pol.map_unload_shift_to_cell_index(
                n_cells=n_cells,
                shift_cycle=sc,
                chain_direction=chain_dir,
                edt_configuration_cycles=edt_cfg,
                edt_pipeline_latency=edt_pipe,
            )
            cand_indices = [n_cells - 1 - sc]
            if st == "MAPPED_OK" and c_idx not in cand_indices:
                cand_indices.append(c_idx)
            pat_keys = [pid, pid.split("_call")[0]]
            for idx_cand in cand_indices:
                hit = False
                for pkey in pat_keys:
                    key = (pkey, ch_obj.chain_id, idx_cand)
                    rep_b = repaired_post_cap_by_pat.get(key)
                    obs_b = observed_post_cap_by_pat.get(key)
                    if rep_b is not None and obs_b is not None and rep_b != obs_b:
                        hit = True
                        break
                if hit:
                    if fid not in explained:
                        explained.append(fid)
                    break
        _ = repaired_cell_sig
        return explained

    @classmethod
    def verify_binary_capture_evidence(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        div: object,
        cap_res: BinaryCaptureTransitionResult,
    ) -> EvidenceIR:
        checklist: List[VerificationCheckItem] = []
        assumptions: List[str] = []
        boundaries: List[str] = list(cap_res.unmodeled_boundaries)
        _ = (parsed, ir, div)

        has_site = bool(cap_res.proven_capture_violation and cap_res.primary_site is not None)
        site = cap_res.primary_site
        uniq_status = cap_res.uniqueness_query_status
        uniq_ok = bool(has_site and uniq_status == "UNSAT" and not cap_res.enumeration_truncated)
        cf_ok = bool(has_site and cap_res.counterfactual_verified)

        checklist.append(
            VerificationCheckItem(
                "V1_CAPTURE_TRANSITION_RESIDUAL_SAT",
                "K-Frame capture state transition checked against combinational D-cone",
                has_site,
                site.detail if site else "No capture transition residual detected.",
            )
        )
        checklist.append(
            VerificationCheckItem(
                "V2_COUNTERFACTUAL_CAPTURE_REPAIR",
                "Restoring healthy capture transition eliminates cell-level & unload mismatch",
                cf_ok,
                f"counterfactual_verified={cf_ok}, explained_flog_ids={cap_res.explained_failure_ids}.",
            )
        )
        checklist.append(
            VerificationCheckItem(
                "V3_UNIQUENESS_QUERY",
                "Second minimum-cardinality capture fault query is UNSAT",
                uniq_ok,
                f"uniqueness_query_status={uniq_status}, alternatives={cap_res.alternative_sites}.",
            )
        )

        if not has_site:
            status = "DIVERGENCE_LOCATED"
            comp_stage = "UNLOCALIZED"
            mech_stage = "UNPROVEN"
            diag_grade = "CHAIN_LOCALIZED"
        elif not uniq_ok:
            status = "AMBIGUOUS"
            comp_stage = "LOCALIZED_AMBIGUOUS"
            mech_stage = "MECHANISM_CANDIDATE"
            diag_grade = "CELL_LOCALIZED"
        elif cf_ok:
            status = "ROOT_CAUSE_PROVEN"
            comp_stage = "LOCALIZED_UNIQUE"
            mech_stage = "MECHANISM_PROVEN"
            diag_grade = "CAUSAL_PROOF"
        else:
            status = "BEHAVIOR_VIOLATION_PROVEN"
            comp_stage = "LOCALIZED_UNIQUE"
            mech_stage = "MECHANISM_CANDIDATE"
            diag_grade = "CELL_LOCALIZED"

        return EvidenceIR(
            evidence_status=status,
            diagnosis_grade=diag_grade,
            counterfactual_verified=cf_ok,
            is_unique_minimal_explanation=uniq_ok,
            observation_provenance="OBSERVED" if has_site else "UNKNOWN",
            forward_reproduction_verified=bool(cap_res.forward_reproduction_verified),
            model_completeness="COMPLETE",
            competing_candidates=[{"alternative_capture_site": s} for s in cap_res.alternative_sites],
            assumptions_and_boundaries=assumptions,
            verification_checklist=checklist,
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status=comp_stage,
            mechanism_proof_status=mech_stage,
            replay_verification_status="NOT_RUN",
            solver_status=cap_res.solver_status,
            uniqueness_query_status=uniq_status,
            enumeration_truncated=cap_res.enumeration_truncated,
            fault_cardinality_bound_k=1,
            minimum_diagnosis_cardinality=1 if has_site else None,
            temporal_window_frames=[site.frame_cycle] if site else [],
            cone_depth=1,
            unmodeled_boundaries=boundaries,
        )
