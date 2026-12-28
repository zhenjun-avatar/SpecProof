"""
Primitive P5: EDT / DFTMAX XOR Space-Time Compactor MaxSAT De-Aliasing Solver
(`engine/atpg/edt_compactor_maxsat.py`).

When scan compression (Siemens Tessent EDT or Synopsys DFTMAX Ultra) is enabled, `K` internal
scan sub-chains feed `M` external scan-out channels (`M << K`) through an XOR spatial compactor
(with optional per-chain X-masking gates).
Given external channel failure syndromes `Delta_ExtOut[p, m, c]` across `(pattern_id p, channel m, shift_cycle c)`:
  - Keys syndrome equations strictly by `(pattern_id, ext_channel_id, shift_cycle)` so multi-pattern
    failure logs never merge distinct patterns' syndromes into a false composite cycle!
  - Uses Z3 `Optimize` (MaxSMT minimum-cardinality diagnosis) to solve for the Top-N most
    parsimonious internal scan chain and scan cell fault candidates.
  - Refuses to clamp out-of-range `shift_cycle` coordinates to cell 0.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple

import z3

from frontend_passes.atpg_format_adapters import CanonicalScanIR


@dataclass
class EDTCandidateSolution:
    rank: int
    cardinality: int
    internal_chains: List[str] = field(default_factory=list)
    faulty_cells: List[str] = field(default_factory=list)
    failed_channels: List[str] = field(default_factory=list)
    diagnosis_granularity: str = "INTERNAL_CHAIN"
    mechanism: str = "UNPROVEN"

    def to_dict(self) -> dict:
        return {
            "rank": self.rank,
            "cardinality": self.cardinality,
            "internal_chains": self.internal_chains,
            "faulty_cells": self.faulty_cells,
            "failed_channels": self.failed_channels,
            "diagnosis_granularity": self.diagnosis_granularity,
            "mechanism": self.mechanism,
        }


@dataclass
class EDTMaxSATResult:
    solved: bool
    failed_external_channels: List[str] = field(default_factory=list)
    syndrome_count: int = 0
    evaluated_patterns: List[str] = field(default_factory=list)
    candidates: List[EDTCandidateSolution] = field(default_factory=list)
    assumptions: List[str] = field(default_factory=list)
    # Phase 1 unified proof metadata submitted to Layer 6
    solver_status: str = "SAT"  # "SAT" | "UNSAT" | "UNKNOWN" | "TIMEOUT"
    uniqueness_query_status: str = "NOT_RUN"  # "UNSAT" | "SAT" | "UNKNOWN" | "NOT_RUN"
    enumeration_truncated: bool = False
    forward_reproduction_verified: bool = False
    counterfactual_verified: bool = False
    minimum_cardinality: int | None = None
    fault_cardinality_bound_k: int = 1
    unmodeled_boundaries: List[str] = field(default_factory=list)
    diagnosis_granularity: str = "CHANNEL"
    mechanism_proven: bool = False
    xmask_applied: bool = False
    compression_levels: int = 1


class EDTCompactorMaxSATSolver:
    """Deterministic Primitive P5 (`solve-compactor-maxsat`)."""

    @classmethod
    def solve_edt_decompression(
        cls,
        ir: CanonicalScanIR,
        syndromes: List[Dict[str, object]],
        val_snaps: List[Dict[str, int]] | None = None,
        max_candidates: int = 2,
        unreported_channel_policy: str = "ASSUME_PASS",
        timeout_ms: int | None = None,
    ) -> EDTMaxSATResult:
        if timeout_ms is not None and timeout_ms <= 0:
            return EDTMaxSATResult(
                solved=False,
                solver_status="TIMEOUT",
                uniqueness_query_status="UNKNOWN",
                unmodeled_boundaries=["SOLVER_TIMEOUT"],
            )
        ext_channels = ir.compression_network.get("external_channels", [])
        if not ext_channels or not syndromes:
            return EDTMaxSATResult(
                solved=False,
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
                unmodeled_boundaries=["MISSING_COMPRESSION_NETWORK_OR_SYNDROMES"],
            )

        stages = list(ir.compression_network.get("stages") or [])
        compression_levels = 1 + len(stages) if stages else 1
        xmask_applied = any(bool(ch_obj.get("mask_enable_signals")) for ch_obj in ext_channels)
        all_internal_taps: List[str] = sorted(
            {
                tap
                for ch_obj in ext_channels
                for tap in cls._expand_channel_taps(ch_obj, stages)
            }
        )
        if not all_internal_taps:
            return EDTMaxSATResult(
                solved=False,
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
                unmodeled_boundaries=["EMPTY_INTERNAL_CHAIN_TAPS"],
            )

        # Group active `(pattern_id, shift_cycle)` pairs so distinct patterns are NEVER merged!
        pat_cycle_pairs: List[Tuple[str, int]] = sorted(
            {
                (str(s.get("pattern_id", "pattern_0")), int(s["shift_cycle"]))
                for s in syndromes
            }
        )
        evaluated_patterns = sorted({p for p, _ in pat_cycle_pairs})
        ext_ids = sorted({str(s["ext_channel_id"]) for s in syndromes})

        # Map `(pattern_id, ext_channel_id, shift_cycle) -> 1` if mismatch observed
        syndrome_matrix: Dict[Tuple[str, str, int], int] = {}
        for s in syndromes:
            p_id = str(s.get("pattern_id", "pattern_0"))
            e_id = str(s["ext_channel_id"])
            cyc = int(s["shift_cycle"])
            syndrome_matrix[(p_id, e_id, cyc)] = 1

        assumptions: List[str] = []
        boundaries: List[str] = []
        if unreported_channel_policy == "ASSUME_PASS":
            assumptions.append(
                "Unreported external channels at failing (pattern_id, shift_cycle) coordinates are assumed non-failing (Delta=0)."
            )
            boundaries.append("UNREPORTED_EXT_CHANNELS_ASSUMED_PASS")

        vcd_faulty, vcd_healthy = cls._observe_internal_shift_health(ir, val_snaps)
        vcd_faulty = [tap for tap in vcd_faulty if tap in all_internal_taps]
        vcd_healthy = [tap for tap in vcd_healthy if tap in all_internal_taps]
        if vcd_faulty:
            assumptions.append(
                "Internal chain shift observations mark faulty compressed chains "
                f"{vcd_faulty} and healthy siblings {vcd_healthy}."
            )

        def _build_compactor_constraints(
            target_solver: z3.Solver | z3.Optimize,
            expect_observed_syndromes: bool = True,
        ) -> Tuple[Dict[str, z3.BoolRef], Dict[Tuple[str, str, int], z3.BoolRef], List[z3.BoolRef]]:
            c_fault: Dict[str, z3.BoolRef] = {
                tap: z3.Bool(f"fault_chain_{tap}") for tap in all_internal_taps
            }
            c_err: Dict[Tuple[str, str, int], z3.BoolRef] = {}
            ext_err_exprs: List[z3.BoolRef] = []
            for tap in all_internal_taps:
                for p_id, c in pat_cycle_pairs:
                    v_err = z3.Bool(f"err_{p_id}_{tap}_cyc{c}")
                    c_err[(p_id, tap, c)] = v_err
                    target_solver.add(z3.Implies(v_err, c_fault[tap]))
            # Only pin VCD-healthy siblings when at least one internal chain is
            # observably shift-broken. A healthy internal shift with a failing
            # XOR unload is an outer tap/compactor fault, not a chain stuck-at.
            if vcd_faulty:
                for tap in vcd_faulty:
                    if tap in c_fault:
                        target_solver.add(c_fault[tap])
                for tap in vcd_healthy:
                    if tap in c_fault and tap not in vcd_faulty:
                        target_solver.add(z3.Not(c_fault[tap]))

            for p_id, c in pat_cycle_pairs:
                for ch_obj in ext_channels:
                    ext_id = ch_obj["ext_channel_id"]
                    taps = cls._expand_channel_taps(ch_obj, stages)
                    mask_map = ch_obj.get("mask_enable_signals", {})

                    active_tap_vars: List[z3.BoolRef] = []
                    for tap in taps:
                        mask_sig = mask_map.get(tap)
                        if mask_sig and val_snaps and 0 <= c < len(val_snaps):
                            if val_snaps[c].get(mask_sig, 1) == 0:
                                continue
                        active_tap_vars.append(c_err[(p_id, tap, c)])

                    observed_err = syndrome_matrix.get((p_id, ext_id, c), 0) == 1
                    if expect_observed_syndromes and (not observed_err) and unreported_channel_policy == "UNKNOWN_OPEN":
                        continue

                    if not active_tap_vars:
                        if expect_observed_syndromes and observed_err:
                            target_solver.add(z3.BoolVal(False))
                    else:
                        xor_expr = active_tap_vars[0]
                        for tv in active_tap_vars[1:]:
                            xor_expr = z3.Xor(xor_expr, tv)
                        if expect_observed_syndromes:
                            target_solver.add(xor_expr == z3.BoolVal(observed_err))
                        elif observed_err:
                            ext_err_exprs.append(xor_expr)
            return c_fault, c_err, ext_err_exprs

        candidates: List[EDTCandidateSolution] = []
        blocking_clauses: List[ Tuple[List[str], List[str]] ] = []
        solver_status = "SAT"
        truncated = False
        limit = max(1, int(max_candidates))

        for rank_idx in range(1, limit + 1):
            opt = z3.Optimize()
            if timeout_ms is not None and timeout_ms > 0:
                opt.set("timeout", int(timeout_ms))
            chain_fault, cell_err, _ = _build_compactor_constraints(opt, expect_observed_syndromes=True)

            for pos_taps, neg_taps in blocking_clauses:
                lits = [z3.Not(chain_fault[t]) for t in pos_taps] + [chain_fault[t] for t in neg_taps]
                if lits:
                    opt.add(z3.Or(*lits))

            # Primary soft objective: minimize number of faulty internal chains (weight 100)
            for tap in all_internal_taps:
                opt.add_soft(z3.Not(chain_fault[tap]), weight=100)
            # Secondary soft objective: minimize number of faulty `(pattern, tap, cycle)` events (weight 10)
            for _, v_err in cell_err.items():
                opt.add_soft(z3.Not(v_err), weight=10)

            chk = opt.check()
            if chk == z3.unknown:
                if rank_idx == 1:
                    return EDTMaxSATResult(
                        solved=False,
                        failed_external_channels=ext_ids,
                        syndrome_count=len(syndromes),
                        evaluated_patterns=evaluated_patterns,
                        assumptions=assumptions,
                        solver_status="TIMEOUT" if timeout_ms is not None else "UNKNOWN",
                        uniqueness_query_status="UNKNOWN",
                        unmodeled_boundaries=boundaries + ["EDT_MAXSAT_UNKNOWN"],
                    )
                truncated = True
                break
            if chk != z3.sat:
                break

            model = opt.model()
            chosen_chains: List[str] = []
            unchosen_chains: List[str] = []
            chosen_cells: List[str] = []

            for tap in all_internal_taps:
                if z3.is_true(model.eval(chain_fault[tap], model_completion=True)):
                    chosen_chains.append(tap)
                else:
                    unchosen_chains.append(tap)

            for tap in chosen_chains:
                for p_id, c in pat_cycle_pairs:
                    if z3.is_true(model.eval(cell_err[(p_id, tap, c)], model_completion=True)):
                        cell_desc = cls._resolve_internal_chain_cell(ir, tap, c, pattern_id=p_id)
                        if cell_desc not in chosen_cells:
                            chosen_cells.append(cell_desc)

            if not chosen_chains:
                break

            cell_resolved = bool(chosen_cells) and not any(
                "OUT_OF_RANGE" in c or "EMPTY_CHAIN" in c for c in chosen_cells
            )
            candidates.append(
                EDTCandidateSolution(
                    rank=rank_idx,
                    cardinality=len(chosen_chains),
                    internal_chains=chosen_chains,
                    faulty_cells=chosen_cells,
                    failed_channels=ext_ids,
                    diagnosis_granularity="CELL" if cell_resolved else "INTERNAL_CHAIN",
                    mechanism="UNPROVEN",
                )
            )
            blocking_clauses.append((chosen_chains, unchosen_chains))

        if not candidates:
            return EDTMaxSATResult(
                solved=False,
                failed_external_channels=ext_ids,
                syndrome_count=len(syndromes),
                evaluated_patterns=evaluated_patterns,
                candidates=[],
                assumptions=assumptions,
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
                unmodeled_boundaries=boundaries,
            )

        # Phase 1: Independent Fixed-Minimum-Cost Second-Solution Uniqueness Query
        # Candidate display count (`max_candidates`) NEVER decides uniqueness!
        top_cand = candidates[0]
        min_card = top_cand.cardinality
        uniq_solver = z3.Solver()
        if timeout_ms is not None and timeout_ms > 0:
            uniq_solver.set("timeout", int(timeout_ms))
        u_fault, _, _ = _build_compactor_constraints(uniq_solver, expect_observed_syndromes=True)
        uniq_solver.add(z3.PbLe([(u_fault[t], 1) for t in all_internal_taps], int(min_card)))
        uniq_solver.add(z3.PbGe([(u_fault[t], 1) for t in all_internal_taps], int(min_card)))
        uniq_solver.add(z3.Or([z3.Not(u_fault[t]) for t in top_cand.internal_chains]))
        u_chk = uniq_solver.check()
        if u_chk == z3.unsat:
            uniq_status = "UNSAT"
        elif u_chk == z3.unknown:
            uniq_status = "UNKNOWN"
        else:
            uniq_status = "SAT"
            min_cands_shown = [c for c in candidates if c.cardinality == min_card]
            if len(min_cands_shown) < 2:
                truncated = True
                boundaries.append(f"EDT_CANDIDATE_ENUMERATION_TRUNCATED:max_candidates={max_candidates}")

        # Phase 1: Independent Forward Syndrome Reproduction & Strict Counterfactual Repair Check
        fwd_solver = z3.Solver()
        if timeout_ms is not None and timeout_ms > 0:
            fwd_solver.set("timeout", int(timeout_ms))
        f_fault, _, _ = _build_compactor_constraints(fwd_solver, expect_observed_syndromes=True)
        for tap in all_internal_taps:
            if tap in top_cand.internal_chains:
                fwd_solver.add(f_fault[tap])
            else:
                fwd_solver.add(z3.Not(f_fault[tap]))
        fwd_ok = fwd_solver.check() == z3.sat

        cf_solver = z3.Solver()
        if timeout_ms is not None and timeout_ms > 0:
            cf_solver.set("timeout", int(timeout_ms))
        cf_fault, _, cf_ext_errs = _build_compactor_constraints(cf_solver, expect_observed_syndromes=False)
        for tap in all_internal_taps:
            cf_solver.add(z3.Not(cf_fault[tap]))
        if cf_ext_errs:
            cf_solver.add(z3.Or(*cf_ext_errs))
            cf_ok = fwd_ok and (cf_solver.check() == z3.unsat)
        else:
            cf_ok = False

        mech_proven = False
        if (
            uniq_status == "UNSAT"
            and fwd_ok
            and cf_ok
            and val_snaps
            and len(val_snaps) >= 2
            and top_cand.diagnosis_granularity == "CELL"
        ):
            mech_proven = cls._verify_internal_chain_vcd_mechanism(
                ir=ir,
                chosen_chains=top_cand.internal_chains,
                all_internal_taps=all_internal_taps,
                val_snaps=val_snaps,
            )
            if mech_proven:
                top_cand.mechanism = "PROVEN_BY_VCD_AND_COMPACTOR_MAXSAT"

        return EDTMaxSATResult(
            solved=True,
            failed_external_channels=ext_ids,
            syndrome_count=len(syndromes),
            evaluated_patterns=evaluated_patterns,
            candidates=candidates,
            assumptions=assumptions,
            solver_status=solver_status,
            uniqueness_query_status=uniq_status,
            enumeration_truncated=truncated,
            forward_reproduction_verified=fwd_ok,
            counterfactual_verified=cf_ok,
            minimum_cardinality=min_card,
            fault_cardinality_bound_k=min_card,
            unmodeled_boundaries=boundaries,
            diagnosis_granularity=top_cand.diagnosis_granularity,
            mechanism_proven=mech_proven,
            xmask_applied=xmask_applied,
            compression_levels=compression_levels,
        )

    @classmethod
    def _expand_channel_taps(cls, ch_obj: Dict[str, object], stages: List[Dict[str, object]]) -> List[str]:
        """Flatten multi-level XOR / EDT stages down to internal chain taps."""
        taps = [str(t) for t in (ch_obj.get("internal_chain_taps") or [])]
        if not stages:
            return taps
        stage_map = {
            str(st.get("output") or st.get("stage_id") or ""): [str(x) for x in (st.get("inputs") or st.get("taps") or [])]
            for st in stages
        }
        expanded: List[str] = []
        stack = list(taps)
        seen = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if cur in stage_map and stage_map[cur]:
                stack.extend(stage_map[cur])
            else:
                expanded.append(cur)
        return expanded or taps

    @classmethod
    def _resolve_internal_chain_cell(
        cls,
        ir: CanonicalScanIR,
        tap_name: str,
        shift_cycle: int,
        pattern_id: str = "",
    ) -> str:
        """
        Maps `(internal_chain_tap, shift_cycle)` back to the concrete RTL scan cell.
        Accounts for both `edt_configuration_cycles` and `tail_pipeline_stages` / `PIPELINE_SHIFT`
        transform offsets, and refuses to clamp out-of-range shift_cycle values to cell 0!
        """
        comp_net = ir.compression_network or {}
        tail_pipe = int(
            comp_net.get("tail_pipeline_stages", 0)
            or comp_net.get("pipeline_stages", 0)
            or (getattr(ir, "test_procedure", {}) or {}).get("edt_pipeline_latency", 0)
            or 0
        )
        from engine.atpg.dft_transform_pipeline import DFTTransformPipeline, ProjectedCoordinate

        dft_pipe = DFTTransformPipeline.from_ir(ir)
        if not dft_pipe.is_empty():
            proj = dft_pipe.project_coordinates(
                [ProjectedCoordinate(pattern_id=pattern_id or "pattern_0", channel_or_chain=tap_name, shift_cycle=shift_cycle)],
                ir,
            )
            if proj and proj[0].pipeline_offset_applied > 0:
                tail_pipe = proj[0].pipeline_offset_applied
        eff_cycle = shift_cycle - getattr(ir, "edt_configuration_cycles", 0) - tail_pipe
        for cid, chain in ir.scan_chains.items():
            if cid == tap_name or chain.scan_out_port == tap_name:
                n = len(chain.cells)
                if n == 0:
                    return f"{cid}[EMPTY_CHAIN @ shift_cycle={shift_cycle}]"
                if eff_cycle < 0 or eff_cycle >= n:
                    return f"{cid}[OUT_OF_RANGE_SHIFT_CYCLE={shift_cycle}, valid_range=0..{n-1}]"
                idx = (n - 1) - eff_cycle
                c = chain.cells[idx]
                return f"{cid}[cell={c.cell_index} / {c.rtl_signal} @ shift_cycle={shift_cycle}]"
        return f"{tap_name}[shift_cycle={shift_cycle}]"

    @classmethod
    def _observe_internal_shift_health(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]] | None,
    ) -> Tuple[List[str], List[str]]:
        """
        When compressed internal chain Q nets are present in the VCD, score the
        scan-shift invariant on cells k>0. Cell 0 vs SI is ignored because EDT
        head-pipeline / sample-edge alignment otherwise paints every chain broken.
        """
        faulty: List[str] = []
        healthy: List[str] = []
        if not val_snaps or len(val_snaps) < 3:
            return faulty, healthy
        se_sig = str(getattr(ir, "scan_enable_signal", "") or "")
        se_act = int(getattr(ir, "scan_enable_active_val", 1) or 1)
        for cid, chain in ir.scan_chains.items():
            cells = list(chain.cells or [])
            if len(cells) < 2:
                continue
            observed = False
            cell_viol = {idx: 0 for idx in range(1, len(cells))}
            cell_obs = {idx: 0 for idx in range(1, len(cells))}
            for t in range(1, len(val_snaps)):
                prev_s = val_snaps[t - 1]
                curr_s = val_snaps[t]
                if se_sig and (
                    int(curr_s.get(se_sig, se_act)) != se_act
                    or int(prev_s.get(se_sig, se_act)) != se_act
                ):
                    continue
                for idx in range(1, len(cells)):
                    q_sig = cells[idx].rtl_signal
                    pq_sig = cells[idx - 1].rtl_signal
                    if q_sig in curr_s:
                        observed = True
                    if q_sig not in curr_s or pq_sig not in prev_s:
                        continue
                    cell_obs[idx] += 1
                    exp_b = int(prev_s[pq_sig]) & 1
                    if getattr(cells[idx], "polarity", "+") != getattr(cells[idx - 1], "polarity", "+"):
                        exp_b = 1 - exp_b
                    if (int(curr_s[q_sig]) & 1) != exp_b:
                        cell_viol[idx] += 1
            if not observed:
                continue
            if any(cell_obs[idx] > 0 and cell_viol[idx] >= 5 for idx in cell_viol):
                faulty.append(cid)
            elif all(cell_viol[idx] <= 2 for idx in cell_viol):
                healthy.append(cid)
        return faulty, healthy

    @classmethod
    def _verify_internal_chain_vcd_mechanism(
        cls,
        ir: CanonicalScanIR,
        chosen_chains: List[str],
        all_internal_taps: List[str],
        val_snaps: List[Dict[str, int]],
    ) -> bool:
        """
        Check whether VCD waveform observations directly corroborate a physical
        shift/control mechanism on the uniquely isolated internal chain(s) while
        unchosen internal chains remain healthy in VCD.
        """
        if not chosen_chains or not val_snaps or len(val_snaps) < 2:
            return False

        def _chain_has_vcd_violation(tap: str) -> Tuple[bool, bool]:
            chain = None
            for cid, ch in ir.scan_chains.items():
                if cid == tap or ch.scan_out_port == tap:
                    chain = ch
                    break
            if chain is None or not chain.cells:
                return False, False
            observed_any = False
            violated = False
            cells = chain.cells
            for t in range(1, len(val_snaps)):
                prev_s = val_snaps[t - 1]
                curr_s = val_snaps[t]
                for idx, c in enumerate(cells):
                    q_sig = c.rtl_signal
                    if q_sig in curr_s:
                        observed_any = True
                    rst_sig = getattr(c, "async_reset_signal", "") or ""
                    if rst_sig and rst_sig in curr_s:
                        rst_act = int(getattr(c, "async_reset_active_val", 0))
                        if int(curr_s[rst_sig]) == rst_act and int(prev_s.get(rst_sig, 1 - rst_act)) != rst_act:
                            violated = True
                    se_sig = getattr(c, "se_signal", "") or ir.scan_enable_signal
                    se_act = int(getattr(c, "se_active_val", ir.scan_enable_active_val))
                    if idx > 0 and se_sig and curr_s.get(se_sig, se_act) == se_act and prev_s.get(se_sig, se_act) == se_act:
                        prev_c = cells[idx - 1]
                        pq_sig = prev_c.rtl_signal
                        if q_sig in curr_s and pq_sig in prev_s:
                            exp_b = int(prev_s[pq_sig])
                            if getattr(c, "polarity", "+") != getattr(prev_c, "polarity", "+"):
                                exp_b = 1 - exp_b
                            if int(curr_s[q_sig]) != exp_b:
                                violated = True
            return observed_any, violated

        for tap in chosen_chains:
            obs, viol = _chain_has_vcd_violation(tap)
            if not (obs and viol):
                return False
        for tap in all_internal_taps:
            if tap in chosen_chains:
                continue
            _obs, viol = _chain_has_vcd_violation(tap)
            if viol:
                return False
        return True
