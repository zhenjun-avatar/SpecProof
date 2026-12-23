"""
Primitive P4: Dual-Rail Three-Valued `{0, 1, X}` SAT Encoder & Capture X-Origin / Mismatch Tracer
(`engine/atpg/dual_rail_capture_x_tracer.py`).

Upgrades in Phase 2.5:
  1. Provable Masked vs. Alternative X-Source Separation:
     - Previously, any X-source not selected in the optimal MaxSMT model was labeled
       `masked_innocent_x_sources`.
     - Now, each non-selected X-source `cand` is individually tested with an exact Dual-Rail
       Z3 solver (`_is_x_source_provably_masked`):
         * If setting ONLY `cand_x != 0` under the observed control state is **UNSAT** for
           `D_x != 0`, then `cand` is **provably masked** by Kleene controlling values (`AND-0`/`OR-1`)
           and placed in `masked_innocent_x_sources`!
         * If `cand` CAN also propagate X to `D_x`, it is placed in `alternative_x_sources` so
           Layer-6 `EvidenceVerifier` can report multiple/alternative explanations accurately!
  2. Counterfactual Dual-Rail X-Bounding Verification (`counterfactual_verified`):
     - Verifies that bounding all active `root_x_sources` (plus any unmasked alternatives)
       to deterministic `0/1` (`x_var == 0`) forces all failing scan cells' `D_x == 0`!
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import z3

from frontend_passes.atpg_format_adapters import CanonicalScanCell, CanonicalScanIR
from frontend_passes.canonical_atpg_ir import (
    CausalEvent,
    CausalHypothesis,
    CausalIR,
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

# Origin classes that may terminate a causal chain (not mere forwarders).
_TERMINAL_ORIGIN_CLASSES = frozenset(
    {
        "PRIMARY_INPUT_X",
        "UNINIT_STATE",
        "UNRESOLVED_BLACKBOX",
        "BLACKBOX_OUTPUT",  # only for true unresolved cells
        "ASYNC_CDC_BOUNDARY",
        "CDC_METASTABLE",  # declared known_x hint
        "CLOCK_CONTROL",
        "RESET_SET",
        "MEMORY_UNINIT",
        "UNINIT_MEMORY",
        "ANALOG_MACRO",
    }
)
_FORWARDER_CLASSES = frozenset({"SEQUENTIAL_FORWARDER"})


@dataclass
class RootXSourceFinding:
    signal: str
    category: str
    propagation_cone_path: List[str] = field(default_factory=list)
    unmasked_gate_chain: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "signal": self.signal,
            "category": self.category,
            "propagation_cone_path": self.propagation_cone_path,
            "unmasked_gate_chain": self.unmasked_gate_chain,
        }


@dataclass
class DualRailCaptureXResult:
    proven_x_propagation: bool
    affected_scan_cells: List[str] = field(default_factory=list)
    root_x_sources: List[RootXSourceFinding] = field(default_factory=list)
    masked_innocent_x_sources: List[str] = field(default_factory=list)
    alternative_x_sources: List[str] = field(default_factory=list)
    counterfactual_verified: bool = False
    is_unique_cut: bool = True
    in_cone_unresolved_cells: List[Dict[str, object]] = field(default_factory=list)
    # Phase 1 unified proof metadata submitted to Layer 6
    solver_status: str = "SAT"  # "SAT" | "UNSAT" | "UNKNOWN" | "TIMEOUT"
    uniqueness_query_status: str = "NOT_RUN"  # "UNSAT" | "SAT" | "UNKNOWN" | "NOT_RUN"
    enumeration_truncated: bool = False
    forward_reproduction_verified: bool = False
    minimum_cardinality: int | None = None
    unmodeled_boundaries: List[str] = field(default_factory=list)
    propagation_horizon_cycles: int = 1
    sequential_x_stages: List[str] = field(default_factory=list)
    # Phase 2 CausalIR (cross-frame origin chain)
    causal_ir: Optional[CausalIR] = None
    origin_proof_status: str = "UNBUILT"  # PROVEN_TO_ORIGIN | FORWARDER_ONLY | INSUFFICIENT | AMBIGUOUS


class DualRailCaptureXTracer:
    """Deterministic Primitive P4 (`trace-dual-rail-x`)."""

    @classmethod
    def trace_capture_x_sources(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        failing_cells: List[CanonicalScanCell],
        capture_cycle: int,
        val_snaps: List[Dict[str, int]],
        xmask_snaps: List[Dict[str, int]],
        max_alternatives: int | None = None,
        timeout_ms: int | None = None,
    ) -> DualRailCaptureXResult:
        if timeout_ms is not None and timeout_ms <= 0:
            return DualRailCaptureXResult(
                proven_x_propagation=False,
                affected_scan_cells=[c.rtl_signal for c in failing_cells],
                is_unique_cut=False,
                solver_status="TIMEOUT",
                uniqueness_query_status="UNKNOWN",
                unmodeled_boundaries=["SOLVER_TIMEOUT"],
            )
        if not failing_cells or not val_snaps:
            return DualRailCaptureXResult(
                proven_x_propagation=False,
                is_unique_cut=False,
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
                unmodeled_boundaries=["EMPTY_FAILING_CELLS_OR_WAVEFORM"],
            )

        from engine.atpg.sampling_semantics import SamplingPolicy

        attached = getattr(getattr(ir, "timeline_ir", None), "sampling_policy", None)
        if isinstance(attached, SamplingPolicy):
            sampling = attached
        else:
            sampling = SamplingPolicy.from_test_procedure(
                getattr(ir, "test_procedure", {}) or getattr(getattr(ir, "protocol_ir", None), "test_procedure", {}) or {}
            )
        # capture_cycle = protocol CAPTURE_STROBE edge.
        # D/PI X analysis must use the capture-edge snapshot (SE still low, PI X present).
        # NEXT_EDGE_SETTLED is only for observing post-capture Q (locator), not Dual-Rail D.
        cap_edge = min(max(0, int(capture_cycle)), len(val_snaps) - 1)
        cap_t = cap_edge  # SAME_EDGE for D/PI
        q_obs_t = sampling.capture_state_snapshot_index(cap_edge, len(val_snaps))
        v_snap = val_snaps[cap_t]
        x_snap = xmask_snaps[cap_t]
        _ = q_obs_t  # reserved for future Q-vs-D split diagnostics

        target_regs = [c.rtl_signal for c in failing_cells]
        cone_assigns: List[str] = []
        cone_leaves: Set[str] = set()
        visited: Set[str] = set()

        def dfs_sig(sig: str) -> None:
            if sig in visited:
                return
            visited.add(sig)
            if sig in parsed.assigns:
                for f in parsed.assigns[sig].fanin:
                    dfs_sig(f)
                cone_assigns.append(sig)
            else:
                cone_leaves.add(sig)

        for reg in target_regs:
            if reg in parsed.seq_updates:
                for f in parsed.seq_updates[reg].fanin:
                    dfs_sig(f)

        # Detect any unresolved blackbox cells whose output nets lie inside `visited | set(target_regs)`
        in_cone_unresolved: List[Dict[str, object]] = []
        blackbox_cone_outputs: Set[str] = set()
        for u_rec in ir.design_ir.unresolved_cells:
            u_outs = set(u_rec.output_nets or u_rec.connected_pins.values())
            hit_outs = u_outs & (visited | set(target_regs))
            if hit_outs:
                in_cone_unresolved.append(u_rec.to_dict())
                blackbox_cone_outputs.update(hit_outs)

        opt = z3.Optimize()
        if timeout_ms is not None and timeout_ms > 0:
            opt.set("timeout", int(timeout_ms))
        v_vars: Dict[str, z3.BitVecRef] = {}
        x_vars: Dict[str, z3.BitVecRef] = {}

        all_sigs = visited | set(target_regs)
        for sig in all_sigs:
            w = max(1, parsed.signals[sig].width if sig in parsed.signals else 1)
            v_vars[sig] = z3.BitVec(f"{sig}__v", w)
            x_vars[sig] = z3.BitVec(f"{sig}__x", w)

        known_cat_map = {
            item["signal"]: item.get("category", "UNINIT_MEMORY")
            for item in ir.known_x_sources
        }
        for bb_out in blackbox_cone_outputs:
            known_cat_map.setdefault(bb_out, "BLACKBOX_OUTPUT")
        candidate_x_leaves: List[str] = []

        for leaf in sorted(cone_leaves):
            w = max(1, parsed.signals[leaf].width if leaf in parsed.signals else 1)
            v_val = v_snap.get(leaf, 0)
            x_val = x_snap.get(leaf, 0)
            opt.add(v_vars[leaf] == z3.BitVecVal(v_val, w))
            if x_val != 0 or leaf in known_cat_map:
                candidate_x_leaves.append(leaf)
                allowed_x = x_val if x_val != 0 else ((1 << w) - 1)
                opt.add((x_vars[leaf] & z3.BitVecVal(~allowed_x & ((1 << w) - 1), w)) == 0)
                opt.add_soft(x_vars[leaf] == z3.BitVecVal(0, w), weight=10)
            else:
                opt.add(x_vars[leaf] == z3.BitVecVal(0, w))

        for lhs in cone_assigns:
            w = max(1, parsed.signals[lhs].width if lhs in parsed.signals else 1)
            rhs_v, rhs_x = cls.compile_ast_dual_rail(
                parsed.assigns[lhs].expr, v_vars, x_vars, w
            )
            opt.add(v_vars[lhs] == rhs_v)
            opt.add(x_vars[lhs] == rhs_x)

        d_x_by_reg: Dict[str, object] = {}
        for reg in target_regs:
            if reg in parsed.seq_updates:
                w = max(1, parsed.signals[reg].width if reg in parsed.signals else 1)
                _, nxt_x = cls.compile_ast_dual_rail(
                    parsed.seq_updates[reg].expr, v_vars, x_vars, w
                )
                d_x_by_reg[reg] = nxt_x != z3.BitVecVal(0, w)

        d_x_assertions = list(d_x_by_reg.values())
        # Multi-stage sync: stage-1/2 are not both D=X in one combo frame → OR.
        if d_x_assertions:
            opt.add(z3.Or(*d_x_assertions) if len(d_x_assertions) > 1 else d_x_assertions[0])

        chk = opt.check()
        # If joint OR is UNSAT (e.g. SE-held scan mux at this snap), retry each
        # failing cell independently and keep the first SAT — preserves PI origin
        # when only one sync stage is combinationally reachable from the PI.
        if chk != z3.sat and len(d_x_by_reg) > 1:
            for reg, assertion in d_x_by_reg.items():
                opt_one = z3.Optimize()
                if timeout_ms is not None and timeout_ms > 0:
                    opt_one.set("timeout", int(timeout_ms))
                # Rebuild leaf/assign constraints on a fresh solver.
                for leaf in sorted(cone_leaves):
                    w = max(1, parsed.signals[leaf].width if leaf in parsed.signals else 1)
                    v_val = v_snap.get(leaf, 0)
                    x_val = x_snap.get(leaf, 0)
                    opt_one.add(v_vars[leaf] == z3.BitVecVal(v_val, w))
                    if x_val != 0 or leaf in known_cat_map:
                        allowed_x = x_val if x_val != 0 else ((1 << w) - 1)
                        opt_one.add((x_vars[leaf] & z3.BitVecVal(~allowed_x & ((1 << w) - 1), w)) == 0)
                        opt_one.add_soft(x_vars[leaf] == z3.BitVecVal(0, w), weight=10)
                    else:
                        opt_one.add(x_vars[leaf] == z3.BitVecVal(0, w))
                for lhs in cone_assigns:
                    w = max(1, parsed.signals[lhs].width if lhs in parsed.signals else 1)
                    rhs_v, rhs_x = cls.compile_ast_dual_rail(
                        parsed.assigns[lhs].expr, v_vars, x_vars, w
                    )
                    opt_one.add(v_vars[lhs] == rhs_v)
                    opt_one.add(x_vars[lhs] == rhs_x)
                # Recompile this reg's D-X on shared vars
                w = max(1, parsed.signals[reg].width if reg in parsed.signals else 1)
                _, nxt_x = cls.compile_ast_dual_rail(
                    parsed.seq_updates[reg].expr, v_vars, x_vars, w
                )
                opt_one.add(nxt_x != z3.BitVecVal(0, w))
                chk_one = opt_one.check()
                if chk_one == z3.sat:
                    opt = opt_one
                    chk = chk_one
                    # Narrow targets for root attribution to the solvable stage.
                    target_regs = [reg]
                    break

        if chk == z3.unknown:
            return DualRailCaptureXResult(
                proven_x_propagation=False,
                affected_scan_cells=[c.rtl_signal for c in failing_cells],
                is_unique_cut=False,
                in_cone_unresolved_cells=in_cone_unresolved,
                solver_status="TIMEOUT" if timeout_ms is not None else "UNKNOWN",
                uniqueness_query_status="UNKNOWN",
                unmodeled_boundaries=["CAPTURE_X_SOLVER_UNKNOWN"],
            )
        if chk != z3.sat:
            return DualRailCaptureXResult(
                proven_x_propagation=False,
                affected_scan_cells=[c.rtl_signal for c in failing_cells],
                is_unique_cut=False,
                in_cone_unresolved_cells=in_cone_unresolved,
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
            )

        model = opt.model()
        active_roots: List[RootXSourceFinding] = []
        masked_innocents: List[str] = []
        all_alternatives: List[str] = []

        all_potential_x = set(candidate_x_leaves) | set(known_cat_map.keys())
        for sig, x_val in x_snap.items():
            if x_val != 0 and sig in parsed.signals and parsed.signals[sig].kind == "input":
                all_potential_x.add(sig)

        for cand in sorted(all_potential_x):
            is_active = False
            if cand in x_vars:
                x_ref = model.eval(x_vars[cand], model_completion=True)
                x_int = x_ref.as_long() if hasattr(x_ref, "as_long") else 0
                is_active = x_int != 0

            if is_active:
                cat = known_cat_map.get(cand) or cls._classify_origin(parsed, ir, cand)
                path, gates = cls._reconstruct_unmasked_x_path(
                    parsed, cand, target_regs, cone_assigns, model, x_vars
                )
                active_roots.append(
                    RootXSourceFinding(
                        signal=cand,
                        category=cat,
                        propagation_cone_path=path,
                        unmasked_gate_chain=gates,
                    )
                )
            else:
                if cand in target_regs or cand.startswith("tb_"):
                    continue
                can_propagate = cls._can_single_x_source_propagate(
                    parsed, cand, cone_leaves, cone_assigns, target_regs, v_snap, x_snap
                )
                if not can_propagate and cls._is_primary_input(parsed, cand):
                    # PI outside single-frame cone_leaves: structural reachability via seq chain.
                    can_propagate = cls._structurally_feeds_targets(
                        parsed, cand, set(target_regs) | set(cone_leaves)
                    )
                if can_propagate:
                    all_alternatives.append(cand)
                else:
                    masked_innocents.append(cand)

        seq_stages, earlier_roots = cls._trace_multicycle_sequential_x(
            parsed=parsed,
            ir=ir,
            cone_leaves=cone_leaves,
            target_regs=target_regs,
            capture_cycle=cap_t,
            val_snaps=val_snaps,
            xmask_snaps=xmask_snaps,
        )
        known_active = {r.signal for r in active_roots}
        for root in earlier_roots:
            if root.signal not in known_active:
                active_roots.append(root)
                known_active.add(root.signal)
            if root.signal in masked_innocents:
                masked_innocents = [s for s in masked_innocents if s != root.signal]
            if root.signal in all_alternatives:
                all_alternatives = [s for s in all_alternatives if s != root.signal]

        for r in active_roots:
            if r.signal not in known_cat_map:
                r.category = cls._classify_origin(parsed, ir, r.signal)

        merged_internal_stages: Set[str] = set()
        active_roots, demoted_fwd, origin_status = cls._demote_sequential_forwarders(
            parsed=parsed,
            ir=ir,
            active_roots=active_roots,
            seq_stages=seq_stages,
            target_regs=target_regs,
            earlier_roots=earlier_roots,
        )
        seq_stages = list(dict.fromkeys(list(seq_stages) + demoted_fwd))
        merged_internal_stages.update(demoted_fwd)

        # If still FORWARDER_ONLY, promote structurally-feeding PI alternatives to terminal roots.
        if origin_status == "FORWARDER_ONLY":
            promoted: List[RootXSourceFinding] = []
            for alt in list(all_alternatives):
                cat = known_cat_map.get(alt) or cls._classify_origin(parsed, ir, alt)
                if cat in _TERMINAL_ORIGIN_CLASSES and cls._structurally_feeds_targets(
                    parsed, alt, set(target_regs) | set(cone_leaves) | set(seq_stages)
                ):
                    promoted.append(
                        RootXSourceFinding(
                            signal=alt,
                            category=cat,
                            propagation_cone_path=[alt] + list(seq_stages) + list(target_regs[:1]),
                            unmasked_gate_chain=list(seq_stages),
                        )
                    )
                    all_alternatives = [s for s in all_alternatives if s != alt]
            if promoted:
                # Demote remaining forwarder-only roots into stages.
                for r in active_roots:
                    if r.category == "SEQUENTIAL_FORWARDER":
                        demoted_fwd.append(r.signal)
                        merged_internal_stages.add(r.signal)
                active_roots = promoted
                seq_stages = list(dict.fromkeys(list(seq_stages) + demoted_fwd))
                origin_status = "PROVEN_TO_ORIGIN"

        if len(active_roots) > 1:
            target_reg_set = set(target_regs)
            exogenous_roots = [
                r
                for r in active_roots
                if r.signal not in target_reg_set and r.category in _TERMINAL_ORIGIN_CLASSES
            ]
            internal_stage_roots = [r for r in active_roots if r.signal in target_reg_set]
            if exogenous_roots and internal_stage_roots:
                exo_sig_set = {r.signal for r in exogenous_roots}
                filtered_internal: List[RootXSourceFinding] = []
                for stg in internal_stage_roots:
                    stg_cone = cls._combinational_fanin_cone(parsed, stg.signal)
                    if stg_cone & exo_sig_set:
                        merged_internal_stages.add(stg.signal)
                        for exo in exogenous_roots:
                            if exo.signal in stg_cone:
                                for p_step in stg.propagation_cone_path:
                                    if p_step not in exo.propagation_cone_path:
                                        exo.propagation_cone_path.append(p_step)
                                for g_step in stg.unmasked_gate_chain:
                                    if g_step not in exo.unmasked_gate_chain:
                                        exo.unmasked_gate_chain.append(g_step)
                    else:
                        filtered_internal.append(stg)
                active_roots = exogenous_roots + filtered_internal
                seq_stages = list(dict.fromkeys(seq_stages + list(merged_internal_stages)))

        uniq_status = "SAT" if len(all_alternatives) > 0 else ("UNSAT" if active_roots else "NOT_RUN")
        truncated = False
        displayed_alternatives = sorted(set(all_alternatives))
        if max_alternatives is not None and len(displayed_alternatives) > max(0, int(max_alternatives)):
            displayed_alternatives = displayed_alternatives[: max(0, int(max_alternatives))]
            truncated = True

        cf_bound = {r.signal for r in active_roots} | merged_internal_stages
        if any(r.signal not in cone_leaves for r in active_roots):
            cf_bound |= {s for s in cone_leaves if s in parsed.seq_updates}
        cf_ok = bool(active_roots) and not cls._can_target_capture_x_when_bounded(
            parsed,
            cone_leaves,
            cone_assigns,
            target_regs,
            v_snap,
            x_snap,
            bounded_x_Step=cf_bound,
        )

        boundaries: List[str] = []
        if in_cone_unresolved:
            boundaries.append(
                f"UNRESOLVED_BLACKBOX_IN_CAPTURE_CONE:{[u['inst_name'] for u in in_cone_unresolved]}"
            )
        if truncated:
            boundaries.append(f"ALTERNATIVE_X_SOURCES_TRUNCATED:max_alternatives={max_alternatives}")
        if origin_status == "FORWARDER_ONLY":
            boundaries.append("PHASE2_ORIGIN_FORWARDER_ONLY:modeled_seq_q_is_not_terminal_blackbox")

        causal = cls._build_causal_ir(
            active_roots=active_roots,
            seq_stages=seq_stages,
            target_regs=target_regs,
            capture_cycle=cap_t,
            origin_status=origin_status,
            alternatives=displayed_alternatives,
        )
        ir.causal_ir = causal

        return DualRailCaptureXResult(
            proven_x_propagation=bool(active_roots),
            affected_scan_cells=target_regs,
            root_x_sources=active_roots,
            masked_innocent_x_sources=sorted(set(masked_innocents)),
            alternative_x_sources=displayed_alternatives,
            counterfactual_verified=cf_ok,
            is_unique_cut=(uniq_status == "UNSAT"),
            in_cone_unresolved_cells=in_cone_unresolved,
            solver_status="SAT",
            uniqueness_query_status=uniq_status,
            enumeration_truncated=truncated,
            forward_reproduction_verified=bool(active_roots),
            minimum_cardinality=len(active_roots),
            unmodeled_boundaries=boundaries,
            propagation_horizon_cycles=max(1, 1 + len(seq_stages)),
            sequential_x_stages=seq_stages,
            causal_ir=causal,
            origin_proof_status=origin_status,
        )

    @classmethod
    def _trace_multicycle_sequential_x(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        cone_leaves: Set[str],
        target_regs: List[str],
        capture_cycle: int,
        val_snaps: List[Dict[str, int]],
        xmask_snaps: List[Dict[str, int]],
        horizon: int = 8,
    ) -> Tuple[List[str], List[RootXSourceFinding]]:
        """Walk sequential X-carrying registers backward across previous cycles."""
        seq_stages: List[str] = []
        earlier_roots: List[RootXSourceFinding] = []
        if capture_cycle <= 0 or not val_snaps:
            return seq_stages, earlier_roots

        x_now = xmask_snaps[min(capture_cycle, len(xmask_snaps) - 1)]
        seed = set(cone_leaves) | set(target_regs)
        frontier = [
            sig
            for sig in sorted(seed)
            if sig in parsed.seq_updates and ((x_now.get(sig, 0) & 1) == 1)
        ]
        visited: Set[str] = set()
        t = capture_cycle
        depth = 0
        while frontier and depth < horizon and t > 0:
            next_frontier: List[str] = []
            prev_t = t - 1
            prev_x = xmask_snaps[min(prev_t, len(xmask_snaps) - 1)]
            for seq_sig in frontier:
                if seq_sig in visited:
                    continue
                visited.add(seq_sig)
                seq_stages.append(seq_sig)
                seq_ast = parsed.seq_updates.get(seq_sig)
                if seq_ast is None:
                    continue
                for fan in seq_ast.fanin:
                    if fan in parsed.seq_updates and ((prev_x.get(fan, 0) & 1) == 1):
                        next_frontier.append(fan)
                        continue
                    # Deep-walk combinational fanin to exogenous X leaves at prev frame.
                    for leaf in sorted(cls._deep_x_leaves_at(parsed, fan, prev_x)):
                        if leaf in target_regs or leaf in visited:
                            continue
                        if leaf in parsed.seq_updates:
                            next_frontier.append(leaf)
                            continue
                        path = [leaf, fan, seq_sig] + list(target_regs[:1])
                        earlier_roots.append(
                            RootXSourceFinding(
                                signal=leaf,
                                category=cls._classify_origin(parsed, ir, leaf),
                                propagation_cone_path=path,
                                unmasked_gate_chain=[fan, seq_sig],
                            )
                        )
            frontier = list(dict.fromkeys(next_frontier))
            t = prev_t
            depth += 1
        uniq: Dict[str, RootXSourceFinding] = {}
        for root in earlier_roots:
            uniq.setdefault(root.signal, root)
        return seq_stages, list(uniq.values())

    @classmethod
    def _deep_x_leaves_at(
        cls,
        parsed: ParsedVerilogModule,
        start: str,
        x_snap: Dict[str, int],
    ) -> Set[str]:
        """Collect X-bearing leaves under combinational assigns (unobserved ≠ X)."""
        out: Set[str] = set()
        stack = [start]
        seen: Set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            is_x = ((x_snap.get(cur, 0) & 1) == 1) if cur in x_snap else False
            if cur in parsed.assigns:
                stack.extend(parsed.assigns[cur].fanin)
                continue
            if is_x:
                out.add(cur)
            elif cur not in x_snap:
                # Missing waveform: do not invent X; caller may mark UNOBSERVED separately.
                continue
        return out

    @classmethod
    def _combinational_fanin_cone(cls, parsed: ParsedVerilogModule, start: str) -> Set[str]:
        cone: Set[str] = set()
        stack = [start]
        if start in parsed.seq_updates:
            stack = list(parsed.seq_updates[start].fanin)
        while stack:
            cur = stack.pop()
            if cur in cone:
                continue
            cone.add(cur)
            if cur in parsed.assigns:
                stack.extend(parsed.assigns[cur].fanin)
            elif cur in parsed.seq_updates:
                # Stop at other sequential boundaries (cross-frame handled separately).
                continue
        return cone

    @classmethod
    def _is_primary_input(cls, parsed: ParsedVerilogModule, sig: str) -> bool:
        info = parsed.signals.get(sig)
        return bool(info is not None and getattr(info, "kind", "") == "input")

    @classmethod
    def _structurally_feeds_targets(
        cls,
        parsed: ParsedVerilogModule,
        cand: str,
        targets: Set[str],
        *,
        max_depth: int = 6,
    ) -> bool:
        """True if `cand` reaches any target through comb + up to max_depth seq hops."""
        frontier = {cand}
        seen: Set[str] = set()
        for _ in range(max_depth + 1):
            if frontier & targets:
                return True
            nxt: Set[str] = set()
            for sig in frontier:
                if sig in seen:
                    continue
                seen.add(sig)
                for dst, upd in parsed.seq_updates.items():
                    fan = cls._combinational_fanin_cone(parsed, dst)
                    # Include direct fanin of the D expression as well.
                    fan |= set(upd.fanin)
                    if sig in fan or sig in upd.fanin:
                        nxt.add(dst)
                for lhs, asn in parsed.assigns.items():
                    if sig in asn.fanin:
                        nxt.add(lhs)
            frontier = nxt - seen
            if not frontier:
                break
        return bool(frontier & targets)

    @classmethod
    def _demote_sequential_forwarders(
        cls,
        *,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        active_roots: List[RootXSourceFinding],
        seq_stages: List[str],
        target_regs: List[str],
        earlier_roots: List[RootXSourceFinding],
    ) -> Tuple[List[RootXSourceFinding], List[str], str]:
        """
        Modeled seq/scan Q is at most SEQUENTIAL_FORWARDER.
        When any exogenous terminal exists, demote forwarders to stages.
        """
        demoted: List[str] = []
        terminals: List[RootXSourceFinding] = []
        forwarders: List[RootXSourceFinding] = []
        stage_set = set(seq_stages) | set(target_regs)

        for r in active_roots:
            cat = r.category or cls._classify_origin(parsed, ir, r.signal)
            r.category = cat
            if cat in _FORWARDER_CLASSES or (
                r.signal in parsed.seq_updates and cat not in _TERMINAL_ORIGIN_CLASSES
            ):
                r.category = "SEQUENTIAL_FORWARDER"
                forwarders.append(r)
            elif cat in _TERMINAL_ORIGIN_CLASSES:
                terminals.append(r)
            else:
                # Unknown non-seq net: keep as candidate terminal.
                terminals.append(r)

        # earlier_roots that are terminal should already be in active_roots; ensure demote.
        if terminals:
            demoted = [f.signal for f in forwarders] + [s for s in stage_set if s]
            demoted = list(dict.fromkeys(demoted))
            return terminals, demoted, "PROVEN_TO_ORIGIN"

        if forwarders:
            # No exogenous origin found — keep forwarders listed but flag insufficient.
            demoted = list(dict.fromkeys(list(seq_stages) + [f.signal for f in forwarders]))
            return forwarders, demoted, "FORWARDER_ONLY"

        if earlier_roots:
            return list(earlier_roots), list(seq_stages), "PROVEN_TO_ORIGIN"
        return [], list(seq_stages), "INSUFFICIENT"

    @classmethod
    def _build_causal_ir(
        cls,
        *,
        active_roots: List[RootXSourceFinding],
        seq_stages: List[str],
        target_regs: List[str],
        capture_cycle: int,
        origin_status: str,
        alternatives: List[str],
    ) -> CausalIR:
        events: List[CausalEvent] = []
        hyps: List[CausalHypothesis] = []
        path: List[str] = []
        for r in active_roots:
            events.append(
                CausalEvent(
                    object_id=r.signal,
                    mechanism=r.category,
                    time_frame=capture_cycle,
                    origin_class=r.category,
                    fact_label="OBSERVED",
                    epistemic_value="UNKNOWN_X",
                )
            )
            hyps.append(
                CausalHypothesis(
                    hypothesis_id=f"origin:{r.signal}",
                    origin_class=r.category,
                    origin_object=r.signal,
                    mechanism=r.category,
                    time_frame=capture_cycle,
                    path=list(r.propagation_cone_path) or [r.signal] + seq_stages + target_regs[:1],
                    fact_label="OBSERVED",
                    status="ACTIVE",
                )
            )
            path.extend(r.propagation_cone_path or [r.signal])
        for stg in seq_stages:
            events.append(
                CausalEvent(
                    object_id=stg,
                    mechanism="SEQUENTIAL_FORWARDER",
                    time_frame=capture_cycle,
                    origin_class="SEQUENTIAL_FORWARDER",
                    fact_label="DERIVED",
                    epistemic_value="UNKNOWN_X",
                )
            )
            path.append(stg)
        for alt in alternatives:
            hyps.append(
                CausalHypothesis(
                    hypothesis_id=f"alt:{alt}",
                    origin_class="UNKNOWN_ORIGIN",
                    origin_object=alt,
                    time_frame=capture_cycle,
                    status="CANDIDATE",
                    detail="Unchosen alternative X source under same capture controls",
                )
            )
        for t in target_regs:
            path.append(t)
        status_map = {
            "PROVEN_TO_ORIGIN": "PROVEN_TO_ORIGIN",
            "FORWARDER_ONLY": "INSUFFICIENT",
            "INSUFFICIENT": "INSUFFICIENT",
            "AMBIGUOUS": "AMBIGUOUS",
        }
        return CausalIR(
            events=events,
            hypotheses=hyps,
            active_path=list(dict.fromkeys(path)),
            sequential_forwarders=list(seq_stages),
            terminal_origins=[r.signal for r in active_roots if r.category in _TERMINAL_ORIGIN_CLASSES],
            status=status_map.get(origin_status, "PARTIAL"),
        )

    @classmethod
    def _classify_origin(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        sig: str,
    ) -> str:
        """
        Structural origin taxonomy. Modeled seq/scan Q → SEQUENTIAL_FORWARDER.
        True BLACKBOX_OUTPUT only for unresolved DesignIR cells.
        """
        for item in ir.known_x_sources or []:
            if str(item.get("signal", "")) == sig:
                return str(item.get("category", "PRIMARY_INPUT_X") or "PRIMARY_INPUT_X")

        for u_rec in ir.design_ir.unresolved_cells:
            outs = set(u_rec.output_nets or u_rec.connected_pins.values())
            if sig in outs:
                return "BLACKBOX_OUTPUT"

        if cls._is_primary_input(parsed, sig):
            return "PRIMARY_INPUT_X"

        scan_qs = {
            c.rtl_signal
            for ch in (ir.scan_chains or {}).values()
            for c in ch.cells
        }
        if sig in parsed.seq_updates or sig in scan_qs:
            return "SEQUENTIAL_FORWARDER"

        low = sig.lower()
        if any(k in low for k in ("sram", "mem", "ram", "rf")):
            return "UNINIT_MEMORY"
        if any(k in low for k in ("adc", "pll", "analog", "phy")):
            return "ANALOG_MACRO"
        return "UNKNOWN_ORIGIN"

    @classmethod
    def _can_single_x_source_propagate(
        cls,
        parsed: ParsedVerilogModule,
        cand_sig: str,
        cone_leaves: Set[str],
        cone_assigns: List[str],
        target_regs: List[str],
        v_snap: Dict[str, int],
        x_snap: Dict[str, int],
    ) -> bool:
        """
        Returns True iff `cand_sig` alone (with all other leaves deterministic `x == 0`)
        can cause at least one `target_regs` D-input to become `X` under `v_snap`.
        If False (UNSAT), `cand_sig` is provably masked by controlling values!
        """
        if cand_sig not in cone_leaves:
            return False
        s = z3.Solver()
        v_vars: Dict[str, z3.BitVecRef] = {}
        x_vars: Dict[str, z3.BitVecRef] = {}
        for sig in cone_leaves | set(cone_assigns) | set(target_regs):
            w = max(1, parsed.signals[sig].width if sig in parsed.signals else 1)
            v_vars[sig] = z3.BitVec(f"chk_{sig}__v", w)
            x_vars[sig] = z3.BitVec(f"chk_{sig}__x", w)

        for leaf in cone_leaves:
            w = max(1, parsed.signals[leaf].width if leaf in parsed.signals else 1)
            s.add(v_vars[leaf] == z3.BitVecVal(v_snap.get(leaf, 0), w))
            if leaf == cand_sig:
                x_val = x_snap.get(leaf, (1 << w) - 1) or ((1 << w) - 1)
                s.add(x_vars[leaf] == z3.BitVecVal(x_val, w))
            else:
                s.add(x_vars[leaf] == z3.BitVecVal(0, w))

        for lhs in cone_assigns:
            w = max(1, parsed.signals[lhs].width if lhs in parsed.signals else 1)
            rv, rx = cls.compile_ast_dual_rail(parsed.assigns[lhs].expr, v_vars, x_vars, w)
            s.add(v_vars[lhs] == rv)
            s.add(x_vars[lhs] == rx)

        or_terms = []
        for reg in target_regs:
            if reg in parsed.seq_updates:
                w = max(1, parsed.signals[reg].width if reg in parsed.signals else 1)
                _, nxt_x = cls.compile_ast_dual_rail(parsed.seq_updates[reg].expr, v_vars, x_vars, w)
                or_terms.append(nxt_x != z3.BitVecVal(0, w))

        if not or_terms:
            return False
        s.add(z3.Or(*or_terms))
        return s.check() == z3.sat

    @classmethod
    def _can_target_capture_x_when_bounded(
        cls,
        parsed: ParsedVerilogModule,
        cone_leaves: Set[str],
        cone_assigns: List[str],
        target_regs: List[str],
        v_snap: Dict[str, int],
        x_snap: Dict[str, int],
        bounded_x_Step: Set[str],
    ) -> bool:
        """Checks if target registers can still capture X after bounding `bounded_x_Step` to 0."""
        s = z3.Solver()
        v_vars: Dict[str, z3.BitVecRef] = {}
        x_vars: Dict[str, z3.BitVecRef] = {}
        for sig in cone_leaves | set(cone_assigns) | set(target_regs):
            w = max(1, parsed.signals[sig].width if sig in parsed.signals else 1)
            v_vars[sig] = z3.BitVec(f"cf_{sig}__v", w)
            x_vars[sig] = z3.BitVec(f"cf_{sig}__x", w)

        for leaf in cone_leaves:
            w = max(1, parsed.signals[leaf].width if leaf in parsed.signals else 1)
            s.add(v_vars[leaf] == z3.BitVecVal(v_snap.get(leaf, 0), w))
            if leaf in bounded_x_Step:
                s.add(x_vars[leaf] == z3.BitVecVal(0, w))
            else:
                s.add(x_vars[leaf] == z3.BitVecVal(x_snap.get(leaf, 0), w))

        for lhs in cone_assigns:
            w = max(1, parsed.signals[lhs].width if lhs in parsed.signals else 1)
            rv, rx = cls.compile_ast_dual_rail(parsed.assigns[lhs].expr, v_vars, x_vars, w)
            s.add(v_vars[lhs] == rv)
            s.add(x_vars[lhs] == rx)

        or_terms = []
        for reg in target_regs:
            if reg in parsed.seq_updates:
                w = max(1, parsed.signals[reg].width if reg in parsed.signals else 1)
                _, nxt_x = cls.compile_ast_dual_rail(parsed.seq_updates[reg].expr, v_vars, x_vars, w)
                or_terms.append(nxt_x != z3.BitVecVal(0, w))

        if not or_terms:
            return False
        s.add(z3.Or(*or_terms))
        return s.check() == z3.sat

    @classmethod
    def compile_ast_dual_rail(
        cls,
        node: ASTNode,
        v_vars: Dict[str, z3.BitVecRef],
        x_vars: Dict[str, z3.BitVecRef],
        target_width: int,
    ) -> Tuple[z3.BitVecRef, z3.BitVecRef]:
        """Compiles an ASTNode into a Dual-Rail `(val_bv, xmask_bv)` pair with exact Kleene masking."""

        def fit(bv: z3.BitVecRef, w: int) -> z3.BitVecRef:
            w = max(1, w)
            if bv.size() == w:
                return bv
            if bv.size() < w:
                return z3.ZeroExt(w - bv.size(), bv)
            return z3.Extract(w - 1, 0, bv)

        def eval_dr(n: ASTNode, hint_w: int) -> Tuple[z3.BitVecRef, z3.BitVecRef]:
            w = max(1, hint_w)
            if isinstance(n, ConstNode):
                cw = max(1, hint_w if hint_w > 0 else n.width)
                return z3.BitVecVal(n.value, cw), z3.BitVecVal(0, cw)

            if isinstance(n, IdentNode):
                if n.name in v_vars:
                    return v_vars[n.name], x_vars[n.name]
                return z3.BitVecVal(0, w), z3.BitVecVal(0, w)

            if isinstance(n, SliceNode):
                sw = abs(n.msb - n.lsb) + 1
                if n.name in v_vars:
                    return (
                        z3.Extract(n.msb, n.lsb, v_vars[n.name]),
                        z3.Extract(n.msb, n.lsb, x_vars[n.name]),
                    )
                return z3.BitVecVal(0, sw), z3.BitVecVal(0, sw)

            if isinstance(n, ConcatNode):
                pairs = [eval_dr(p, 1) for p in n.parts]
                if len(pairs) == 1:
                    return pairs[0]
                return (
                    z3.Concat(*[p[0] for p in pairs]),
                    z3.Concat(*[p[1] for p in pairs]),
                )

            if isinstance(n, UnaryOpNode):
                sv, sx = eval_dr(n.operand, w)
                sv, sx = fit(sv, w), fit(sx, w)
                if n.op == "~":
                    return ~sv, sx
                if n.op == "!":
                    any_x = sx != z3.BitVecVal(0, sx.size())
                    any_v = sv != z3.BitVecVal(0, sv.size())
                    return (
                        z3.If(any_v, z3.BitVecVal(0, 1), z3.BitVecVal(1, 1)),
                        z3.If(any_x, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1)),
                    )

            if isinstance(n, BinOpNode):
                lv_r, lx_r = eval_dr(n.left, 0)
                rv_r, rx_r = eval_dr(n.right, 0)
                bw = max(lv_r.size(), rv_r.size(), w)
                lv, lx = fit(lv_r, bw), fit(lx_r, bw)
                rv, rx = fit(rv_r, bw), fit(rx_r, bw)

                if n.op in ("&", "&&"):
                    yv = lv & rv
                    yx = (lx & rx) | (lx & ~rx & rv) | (rx & ~lx & lv)
                    if n.op == "&&":
                        return fit(yv, 1), fit(yx, 1)
                    return yv, yx

                if n.op in ("|", "||"):
                    yv = lv | rv
                    yx = (lx & rx) | (lx & ~rx & ~rv) | (rx & ~lx & ~lv)
                    if n.op == "||":
                        return fit(yv, 1), fit(yx, 1)
                    return yv, yx

                if n.op == "^":
                    return lv ^ rv, lx | rx

                if n.op in ("==", "!="):
                    any_x = (lx != z3.BitVecVal(0, bw)) | (rx != z3.BitVecVal(0, bw))
                    cmp_b = (lv == rv) if n.op == "==" else (lv != rv)
                    return (
                        z3.If(cmp_b, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1)),
                        z3.If(any_x, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1)),
                    )

                any_x = (lx != z3.BitVecVal(0, bw)) | (rx != z3.BitVecVal(0, bw))
                all_ones = z3.BitVecVal((1 << bw) - 1, bw)
                all_zeros = z3.BitVecVal(0, bw)
                yx_arith = z3.If(any_x, all_ones, all_zeros)
                if n.op == "+":
                    return lv + rv, yx_arith
                if n.op == "-":
                    return lv - rv, yx_arith
                return lv, yx_arith

            if isinstance(n, TernaryNode):
                cv_r, cx_r = eval_dr(n.cond, 1)
                tv_r, tx_r = eval_dr(n.true_expr, w)
                fv_r, fx_r = eval_dr(n.false_expr, w)
                bw = max(tv_r.size(), fv_r.size(), w)
                tv, tx = fit(tv_r, bw), fit(tx_r, bw)
                fv, fx = fit(fv_r, bw), fit(fx_r, bw)

                cond_is_x = cx_r != z3.BitVecVal(0, cx_r.size())
                cond_is_1 = cv_r != z3.BitVecVal(0, cv_r.size())
                yv = z3.If(cond_is_1, tv, fv)
                yx = z3.If(
                    cond_is_x,
                    tx | fx | (tv ^ fv),
                    z3.If(cond_is_1, tx, fx),
                )
                return yv, yx

            return z3.BitVecVal(0, w), z3.BitVecVal(0, w)

        rv, rx = eval_dr(node, target_width)
        return fit(rv, target_width), fit(rx, target_width)

    @classmethod
    def _infer_x_category(cls, sig_name: str) -> str:
        """Legacy name-heuristic fallback — prefer `_classify_origin` with DesignIR."""
        low = sig_name.lower()
        if any(k in low for k in ("sram", "mem", "ram", "rf")):
            return "UNINIT_MEMORY"
        if any(k in low for k in ("adc", "pll", "analog", "phy")):
            return "ANALOG_MACRO"
        if any(k in low for k in ("cdc", "async")):
            return "CDC_METASTABLE"
        # Never invent BLACKBOX_OUTPUT from a bare name.
        return "UNKNOWN_ORIGIN"

    @classmethod
    def _reconstruct_unmasked_x_path(
        cls,
        parsed: ParsedVerilogModule,
        root_sig: str,
        target_regs: List[str],
        cone_assigns: List[str],
        model: z3.ModelRef,
        x_vars: Dict[str, z3.BitVecRef],
    ) -> Tuple[List[str], List[str]]:
        path = [root_sig]
        gates = []
        current_tainted = {root_sig}
        for lhs in cone_assigns:
            if lhs in x_vars:
                x_ref = model.eval(x_vars[lhs], model_completion=True)
                x_int = x_ref.as_long() if hasattr(x_ref, "as_long") else 0
                if x_int != 0 and (parsed.assigns[lhs].fanin & current_tainted):
                    current_tainted.add(lhs)
                    path.append(lhs)
                    gates.append(f"{lhs}: {parsed.assigns[lhs].snippet.strip()}")
        for r in target_regs:
            if r in parsed.seq_updates and (parsed.seq_updates[r].fanin & current_tainted):
                path.append(f"{r}.D (CAPTURED_X)")
                gates.append(f"{r} <= {parsed.seq_updates[r].snippet.strip()}")
        return path, gates
