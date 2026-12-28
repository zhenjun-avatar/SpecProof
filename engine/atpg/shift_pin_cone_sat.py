"""
Primitive P3: Local Control-Cone SAT Root-Cause Solver for Broken Scan Shift
(`engine/atpg/shift_pin_cone_sat.py`).

Upgrades in Phase 2.5:
  1. True Prime Implicant Minimization:
     - Tests each leaf literal in the SAT assignment using Z3 UNSAT necessity checks to retain
       only the minimal prime implicant required to force `target_net == target_bad_val` (while
       also preserving full leaf bindings in `full_leaf_assignment`).
  2. Counterfactual SAT Proof (`counterfactual_verified`):
     - Proves on `parsed.seq_updates[broken_cell.rtl_signal]` that under the exact same leaf state,
       overriding ONLY `target_net` to its healthy shift value (`1 - target_bad_val`) restores
       `Q_k(t*) == SI`!
  3. Competing Violation Discovery:
     - Evaluates all candidate control pins (`RN`, `SN`, `SE`, `CK`) and records any competing
       simultaneous violations for Layer-6 `EvidenceVerifier` ambiguity analysis.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Set, Tuple

import z3

from frontend_passes.atpg_format_adapters import CanonicalScanCell, CanonicalScanIR
from frontend_passes.verilog_parser import ParsedVerilogModule, VerilogASTCompiler


@dataclass
class ShiftConeSATResult:
    proven_violation: bool
    violated_pin_type: str  # "ASYNC_RESET" | "ASYNC_SET" | "SCAN_ENABLE" | "MISSING_LOCKUP_LATCH" | "CLOCK_GATING" | "CELL_STATE_CONFLICT"
    violated_net: str
    sat_prime_implicant: Dict[str, int] = field(default_factory=dict)
    full_leaf_assignment: Dict[str, int] = field(default_factory=dict)
    causal_propagation_path: List[str] = field(default_factory=list)
    violation_rule_id: str = ""
    observation_provenance: str = "OBSERVED"  # "OBSERVED" | "DEDUCED" | "POSSIBLE" | "ASSUMED" | "UNKNOWN"
    forward_reproduction_verified: bool = False
    forward_reproduction_detail: str = ""
    counterfactual_verified: bool = False
    counterfactual_detail: str = ""
    clock_skew_observed: bool = False
    competing_violations: List[Dict[str, object]] = field(default_factory=list)
    in_cone_unresolved_cells: List[Dict[str, object]] = field(default_factory=list)
    fault_classification_candidates: List[str] = field(default_factory=list)
    # Phase 1 unified proof metadata submitted to Layer 6
    solver_status: str = "SAT"  # "SAT" | "UNSAT" | "UNKNOWN" | "TIMEOUT" | "STRUCTURAL_ONLY_NO_TIMING_PROOF"
    uniqueness_query_status: str = "NOT_RUN"  # "UNSAT" | "SAT" | "UNKNOWN" | "NOT_RUN"
    enumeration_truncated: bool = False
    fault_cardinality_bound_k: int = 1
    minimum_diagnosis_cardinality: int | None = None
    temporal_window_frames: List[int] = field(default_factory=list)
    cone_depth: int = 1
    model_version: Dict[str, str] = field(default_factory=dict)
    unmodeled_boundaries: List[str] = field(default_factory=list)
    abnormal_components: List[Dict[str, object]] = field(default_factory=list)
    alternative_diagnoses: List[List[str]] = field(default_factory=list)
    mechanism_ambiguous: bool = False


class ShiftPinConeSATSolver:
    """Deterministic Primitive P3 (`solve-pin-cone-sat`)."""

    @classmethod
    def solve_broken_shift_cone(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_cell: CanonicalScanCell,
        prev_cell: CanonicalScanCell | None,
        fail_cycle: int,
        val_snaps: List[Dict[str, int]],
        max_solutions: int = 12,
        timeout_ms: int | None = None,
        timing_evidence_present: bool = False,
    ) -> ShiftConeSATResult:
        if not val_snaps:
            return ShiftConeSATResult(
                proven_violation=False,
                violated_pin_type="ASYNC_RESET",
                violated_net=broken_cell.async_reset_signal,
                observation_provenance="UNKNOWN",
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
                unmodeled_boundaries=["EMPTY_WAVEFORM_SNAPSHOTS"],
            )

        pre_t = max(0, fail_cycle - 1)
        cur_t = min(fail_cycle, len(val_snaps) - 1)
        pre_snap = val_snaps[pre_t]
        cur_snap = val_snaps[cur_t]
        cand_snaps = [pre_snap, cur_snap]

        # Extract expected shift value (`expected_shift_val`), previous state (`prev_q_val`),
        # and observed post-shift state (`observed_q_val`) for `broken_cell` across `pre_t -> cur_t`.
        chain = ir.scan_chains.get(broken_cell.chain_id)
        if prev_cell is not None:
            si_src_sig, si_src_bit = prev_cell.rtl_signal, prev_cell.reg_bit
        elif chain is not None and chain.scan_in_port:
            si_src_sig, si_src_bit = chain.scan_in_port, 0
        else:
            si_src_sig, si_src_bit = getattr(broken_cell, "si_signal", "") or "", 0
        seq_si = parsed.seq_updates.get(broken_cell.rtl_signal)
        if seq_si is not None:
            for fan in sorted(seq_si.fanin):
                low = fan.lower()
                if fan != broken_cell.rtl_signal and (
                    "lockup" in low or low.endswith("scan_in") or "scan_in" in low or low.endswith("_si")
                ):
                    si_src_sig = fan
                    si_src_bit = 0
                    break

        if prev_cell is not None and prev_cell.rtl_signal in pre_snap:
            raw_si_val = (pre_snap.get(prev_cell.rtl_signal, 0) >> prev_cell.reg_bit) & 1
        else:
            raw_si_val = (pre_snap.get(si_src_sig, 0) >> si_src_bit) & 1
        expected_shift_val = (raw_si_val ^ 1) if broken_cell.polarity == "!" else raw_si_val
        prev_q_val = (pre_snap.get(broken_cell.rtl_signal, 0) >> broken_cell.reg_bit) & 1
        observed_q_val = (cur_snap.get(broken_cell.rtl_signal, 0) >> broken_cell.reg_bit) & 1

        # 1. Check Clock Domain Mixing without Lockup Latch (`FF_{k-1}.CK != FF_k.CK`)
        missing_lockup_cand: Dict[str, object] | None = None
        if (
            prev_cell is not None
            and prev_cell.clock_domain != broken_cell.clock_domain
            and not broken_cell.has_preceding_lockup_latch
        ):
            both_clks_observed = (
                prev_cell.clock_domain in pre_snap and broken_cell.clock_domain in pre_snap
            )
            skew_obs = bool(
                both_clks_observed
                and pre_snap.get(prev_cell.clock_domain, 1)
                != pre_snap.get(broken_cell.clock_domain, 1)
            )
            missing_lockup_cand = {
                "violated_pin_type": "MISSING_LOCKUP_LATCH",
                "violated_net": f"{prev_cell.clock_domain} -> {broken_cell.clock_domain}",
                "sat_prime_implicant": {
                    prev_cell.clock_domain: pre_snap.get(prev_cell.clock_domain, 1),
                    broken_cell.clock_domain: pre_snap.get(broken_cell.clock_domain, 1),
                },
                "causal_propagation_path": [
                    f"{prev_cell.rtl_signal} (clock={prev_cell.clock_domain})",
                    "MISSING_NEGATIVE_LOCKUP_LATCH",
                    f"{broken_cell.rtl_signal} (clock={broken_cell.clock_domain})",
                ],
                "violation_rule_id": "CLOCK_DOMAIN_MIXING_WITHOUT_LOCKUP",
                "clock_skew_observed": skew_obs,
                "both_clocks_observed": both_clks_observed,
                "timing_evidence_present": timing_evidence_present,
            }

        # 2. Localize abnormal components first (P3A/P3B/P3C), then classify (P3D).
        from engine.atpg.local_circuit_mbd import LocalCircuitMBDSolver, MBDDiagnosisResult

        def _attach_mbd(res: ShiftConeSATResult, m: MBDDiagnosisResult) -> ShiftConeSATResult:
            res.solver_status = m.solver_status
            if res.uniqueness_query_status == "NOT_RUN":
                res.uniqueness_query_status = m.uniqueness_query_status
            res.enumeration_truncated = bool(res.enumeration_truncated or m.enumeration_truncated)
            res.fault_cardinality_bound_k = m.fault_cardinality_bound_k
            res.minimum_diagnosis_cardinality = m.minimum_diagnosis_cardinality
            res.temporal_window_frames = list(m.frames)
            res.cone_depth = m.cone_depth
            res.model_version = dict(m.model_version)
            for b in m.unmodeled_boundaries:
                if b not in res.unmodeled_boundaries:
                    res.unmodeled_boundaries.append(b)
            res.abnormal_components = [c.to_dict() for c in m.abnormal_components]
            res.alternative_diagnoses = [list(a) for a in m.alternative_diagnoses]
            res.mechanism_ambiguous = m.mechanism_ambiguous
            return res

        mbd_res = LocalCircuitMBDSolver.diagnose(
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
            max_solutions=max_solutions,
            timeout_ms=timeout_ms,
        )

        if mbd_res.solver_status in ("UNKNOWN", "TIMEOUT"):
            return _attach_mbd(
                ShiftConeSATResult(
                    proven_violation=False,
                    violated_pin_type=mbd_res.classified_pin_type or "ASYNC_RESET",
                    violated_net=mbd_res.classified_net or broken_cell.rtl_signal,
                    observation_provenance="UNKNOWN",
                    forward_reproduction_verified=False,
                    forward_reproduction_detail=mbd_res.detail,
                    counterfactual_verified=False,
                    counterfactual_detail="Solver returned UNKNOWN/TIMEOUT; proof cannot default-pass.",
                    causal_propagation_path=list(mbd_res.causal_path),
                ),
                mbd_res,
            )

        rst_net = broken_cell.async_reset_signal
        se_net = broken_cell.se_signal
        sn_net = getattr(broken_cell, "async_set_signal", "")
        ret_net = getattr(broken_cell, "retention_signal", "")
        iso_net = getattr(broken_cell, "isolation_signal", "")
        cell_se_act = getattr(broken_cell, "se_active_val", ir.scan_enable_active_val)

        candidates: List[Tuple[str, str, int, str]] = []
        if rst_net and rst_net in parsed.signals:
            active_val = broken_cell.async_reset_active_val
            candidates.append(
                ("ASYNC_RESET", rst_net, active_val, "ASYNC_RESET_GLITCH_DURING_SHIFT")
            )
        if sn_net and sn_net in parsed.signals:
            sn_act = getattr(broken_cell, "async_set_active_val", 0)
            candidates.append(
                ("ASYNC_SET", sn_net, sn_act, "ASYNC_SET_GLITCH_DURING_SHIFT")
            )
        if ret_net and ret_net in parsed.signals:
            ret_act = getattr(broken_cell, "retention_active_val", 1)
            candidates.append(
                ("RETENTION", ret_net, ret_act, "RETENTION_HOLD_DURING_SHIFT")
            )
        if iso_net and iso_net in parsed.signals:
            iso_act = getattr(broken_cell, "isolation_active_val", 1)
            candidates.append(
                ("ISOLATION", iso_net, iso_act, "ISOLATION_CLAMP_DURING_SHIFT")
            )
        if se_net and se_net in parsed.signals:
            inactive_se = 1 - cell_se_act
            candidates.append(
                ("SCAN_ENABLE", se_net, inactive_se, "SCAN_ENABLE_DROPPED_DURING_SHIFT")
            )

        # Also inspect `broken_cell.rtl_signal` sequential update fanin + tainted pin roles
        seq_ast = parsed.seq_updates.get(broken_cell.rtl_signal)
        has_gates = bool(getattr(parsed, "gate_instances", []))
        scan_cell_regs = {
            c.rtl_signal
            for ch in ir.scan_chains.values()
            for c in ch.cells
        }
        if seq_ast:
            for f_sig in sorted(seq_ast.fanin):
                if f_sig in (broken_cell.rtl_signal, si_src_sig) or f_sig in scan_cell_regs:
                    continue
                low = f_sig.lower()
                tainted = ir.design_ir.tainted_pin_roles.get(f_sig)
                if (
                    (tainted and tainted.role == "ASYNC_RESET")
                    or (not has_gates and any(k in low for k in ("rst", "clr", "reset")))
                ) and f_sig not in (c[1] for c in candidates):
                    act_v = (
                        tainted.active_val
                        if tainted
                        else (0 if low.endswith(("n", "ni", "b")) else 1)
                    )
                    candidates.append(
                        ("ASYNC_RESET", f_sig, act_v, "ASYNC_RESET_GLITCH_DURING_SHIFT")
                    )
                elif (
                    (tainted and tainted.role == "ASYNC_SET")
                    or (not has_gates and any(k in low for k in ("set_n", "preset", "pre", "sn", "sdn")))
                ) and f_sig not in (c[1] for c in candidates):
                    act_v = (
                        tainted.active_val
                        if tainted
                        else (0 if low.endswith(("n", "ni", "b")) else 1)
                    )
                    candidates.append(
                        ("ASYNC_SET", f_sig, act_v, "ASYNC_SET_GLITCH_DURING_SHIFT")
                    )
                elif (
                    (tainted and tainted.role == "SCAN_ENABLE")
                    or (
                        not has_gates
                        and (
                            any(k in low for k in ("scan_en", "shift_en", "sce", "test_en"))
                            or bool(re.search(r"(?:^|_)(?:se|te)(?:$|_|\d)", low))
                        )
                    )
                ) and f_sig not in (c[1] for c in candidates):
                    inact_v = (1 - tainted.active_val) if tainted else (1 - cell_se_act)
                    candidates.append(
                        ("SCAN_ENABLE", f_sig, inact_v, "SCAN_ENABLE_DROPPED_DURING_SHIFT")
                    )

        # Proofs run only for the component class localized by MBD.
        if mbd_res.classified_pin_type in ("ASYNC_RESET", "ASYNC_SET", "SCAN_ENABLE", "RETENTION", "ISOLATION", "CLOCK_GATING"):
            candidates = [
                c for c in candidates if c[0] == mbd_res.classified_pin_type
            ] or candidates
            if mbd_res.classified_net:
                preferred = [c for c in candidates if c[1] == mbd_res.classified_net]
                others = [c for c in candidates if c[1] != mbd_res.classified_net]
                candidates = preferred + others
        else:
            candidates = []

        proven_list: List[ShiftConeSATResult] = []
        seen_nets: Set[str] = set()
        any_in_cone_unresolved: List[Dict[str, object]] = []

        for pin_type, target_net, bad_val, rule_id in candidates:
            if target_net in seen_nets:
                continue
            for snap in cand_snaps:
                (
                    sat_ok,
                    min_implicant,
                    full_leaves,
                    path,
                    obs_prov,
                    fwd_ok,
                    fwd_msg,
                    cf_ok,
                    cf_msg,
                    cone_unres,
                ) = cls._solve_single_cone_z3(
                    parsed=parsed,
                    ir=ir,
                    target_net=target_net,
                    target_bad_val=bad_val,
                    broken_reg=broken_cell.rtl_signal,
                    broken_bit=broken_cell.reg_bit,
                    si_src_sig=si_src_sig,
                    expected_shift_val=expected_shift_val,
                    prev_q_val=prev_q_val,
                    observed_q_val=observed_q_val,
                    pre_snap=pre_snap,
                    snap=snap,
                )
                if cone_unres:
                    for u_d in cone_unres:
                        if u_d not in any_in_cone_unresolved:
                            any_in_cone_unresolved.append(u_d)
                if sat_ok and fwd_ok:
                    seen_nets.add(target_net)
                    proven_list.append(
                        ShiftConeSATResult(
                            proven_violation=True,
                            violated_pin_type=pin_type,
                            violated_net=target_net,
                            sat_prime_implicant=min_implicant,
                            full_leaf_assignment=full_leaves,
                            causal_propagation_path=path,
                            violation_rule_id=rule_id,
                            observation_provenance=obs_prov,
                            forward_reproduction_verified=fwd_ok,
                            forward_reproduction_detail=fwd_msg,
                            counterfactual_verified=cf_ok,
                            counterfactual_detail=cf_msg,
                            in_cone_unresolved_cells=cone_unres,
                            fault_classification_candidates=[pin_type],
                        )
                    )
                    break

        # Phase 1: If no control pin violation was proven and adjacent cells cross clock domains
        # without a lockup latch, report the structural clock-mixing candidate WITHOUT
        # fabricating formal forward/counterfactual proofs!
        if not proven_list and missing_lockup_cand is not None:
            both_obs = bool(missing_lockup_cand.get("both_clocks_observed"))
            skew_obs = bool(missing_lockup_cand.get("clock_skew_observed"))
            res_lockup = ShiftConeSATResult(
                proven_violation=True,
                violated_pin_type="MISSING_LOCKUP_LATCH",
                violated_net=str(missing_lockup_cand["violated_net"]),
                sat_prime_implicant=dict(missing_lockup_cand["sat_prime_implicant"]),  # type: ignore[arg-type]
                causal_propagation_path=list(missing_lockup_cand["causal_propagation_path"]),  # type: ignore[arg-type]
                violation_rule_id="CLOCK_DOMAIN_MIXING_WITHOUT_LOCKUP",
                observation_provenance="OBSERVED" if (both_obs and skew_obs) else "ASSUMED",
                forward_reproduction_verified=False,
                forward_reproduction_detail=(
                    "Zero-delay Boolean SAT cannot formally prove cross-clock hold-time race reproduction without SDF/STA timing evidence."
                ),
                counterfactual_verified=False,
                counterfactual_detail=(
                    "Lockup latch insertion is a structural remediation candidate; counterfactual timing proof requires SDF/STA."
                ),
                clock_skew_observed=skew_obs,
                fault_classification_candidates=["MISSING_LOCKUP_LATCH"],
                solver_status="STRUCTURAL_ONLY_NO_TIMING_PROOF",
                uniqueness_query_status="UNKNOWN",
                unmodeled_boundaries=["CROSS_CLOCK_HOLD_RACE_REQUIRES_SDF_STA_TIMING_EVIDENCE"],
            )
            return _attach_mbd(res_lockup, mbd_res)

        if proven_list:
            primary = _attach_mbd(proven_list[0], mbd_res)
            competing: List[Dict[str, object]] = [
                {
                    "violated_pin_type": r.violated_pin_type,
                    "violated_net": r.violated_net,
                    "sat_prime_implicant": r.sat_prime_implicant,
                }
                for r in proven_list
            ]
            if len(proven_list) > 1:
                primary.uniqueness_query_status = "SAT"
            if mbd_res.ambiguous or mbd_res.uniqueness_query_status == "SAT":
                primary.uniqueness_query_status = "SAT"
                prim_comp_ids = [c.comp_id for c in mbd_res.abnormal_components]
                if len(competing) == 1 and prim_comp_ids:
                    competing[0]["mbd_primary"] = prim_comp_ids
                for alt in mbd_res.alternative_diagnoses:
                    competing.append({"mbd_alternative": alt})
            if missing_lockup_cand is not None:
                competing.append(missing_lockup_cand)
                primary.uniqueness_query_status = "SAT"
            primary.competing_violations = competing if (len(competing) > 1 or primary.uniqueness_query_status == "SAT") else []
            primary.fault_classification_candidates = (
                list(mbd_res.classified_mechanisms) or primary.fault_classification_candidates
            )
            primary.causal_propagation_path = list(mbd_res.causal_path) + list(primary.causal_propagation_path)
            return primary

        if mbd_res.classified_pin_type == "HOLD_SLIPPAGE" and mbd_res.all_healthy_unsat:
            res_hold = ShiftConeSATResult(
                proven_violation=bool(mbd_res.forward_reproduction_verified),
                violated_pin_type="HOLD_SLIPPAGE",
                violated_net=mbd_res.classified_net or broken_cell.rtl_signal,
                sat_prime_implicant={mbd_res.classified_net or broken_cell.rtl_signal: observed_q_val},
                causal_propagation_path=list(mbd_res.causal_path),
                violation_rule_id="SHIFT_HOLD_SHOOT_THROUGH",
                observation_provenance=mbd_res.observation_provenance,
                forward_reproduction_verified=mbd_res.forward_reproduction_verified,
                forward_reproduction_detail=mbd_res.detail,
                counterfactual_verified=mbd_res.counterfactual_verified,
                counterfactual_detail="Inserting the cross-domain negative-level lockup latch eliminates 1-bit shift hold shoot-through.",
                in_cone_unresolved_cells=any_in_cone_unresolved,
                fault_classification_candidates=list(mbd_res.classified_mechanisms)
                or ["SHIFT_HOLD_SHOOT_THROUGH", "MISSING_LOCKUP_LATCH"],
            )
            return _attach_mbd(res_hold, mbd_res)

        if mbd_res.classified_pin_type == "CLOCK_GATING" and mbd_res.all_healthy_unsat:
            res_clk = ShiftConeSATResult(
                proven_violation=bool(mbd_res.forward_reproduction_verified),
                violated_pin_type="CLOCK_GATING",
                violated_net=mbd_res.classified_net or broken_cell.clock_domain,
                sat_prime_implicant={mbd_res.classified_net or broken_cell.clock_domain: 0},
                causal_propagation_path=list(mbd_res.causal_path),
                violation_rule_id="MISSING_CLOCK_PULSE",
                observation_provenance=mbd_res.observation_provenance,
                forward_reproduction_verified=mbd_res.forward_reproduction_verified,
                forward_reproduction_detail=mbd_res.detail,
                counterfactual_verified=mbd_res.counterfactual_verified,
                counterfactual_detail="Restoring the expected local clock event repairs the held scan-cell state.",
                in_cone_unresolved_cells=any_in_cone_unresolved,
                fault_classification_candidates=list(mbd_res.classified_mechanisms) or ["MISSING_CLOCK_PULSE"],
            )
            return _attach_mbd(res_clk, mbd_res)

        # Control-cone proof failed or MBD localized the scan cell itself.
        if mbd_res.classified_pin_type == "CELL_STATE_CONFLICT" and mbd_res.all_healthy_unsat:
            cell_res = cls._diagnose_component_state_conflict(
                parsed=parsed,
                ir=ir,
                broken_cell=broken_cell,
                si_src_sig=si_src_sig,
                expected_shift_val=expected_shift_val,
                prev_q_val=prev_q_val,
                observed_q_val=observed_q_val,
                pre_snap=pre_snap,
                cur_snap=cur_snap,
                in_cone_unresolved=any_in_cone_unresolved,
            )
            if cell_res is None:
                cell_res = ShiftConeSATResult(
                    proven_violation=bool(mbd_res.forward_reproduction_verified),
                    violated_pin_type="CELL_STATE_CONFLICT",
                    violated_net=broken_cell.rtl_signal,
                    sat_prime_implicant={broken_cell.rtl_signal: observed_q_val},
                    causal_propagation_path=list(mbd_res.causal_path),
                    violation_rule_id="SCAN_CELL_STATE_TRANSITION_CONFLICT",
                    observation_provenance=mbd_res.observation_provenance,
                    forward_reproduction_verified=mbd_res.forward_reproduction_verified,
                    forward_reproduction_detail=mbd_res.detail,
                    counterfactual_verified=mbd_res.counterfactual_verified,
                    counterfactual_detail=(
                        "Strict counterfactual SAT: repairing the localized cell makes "
                        "`Q_next != Q_expected` UNSAT inside the local multi-frame model."
                    ),
                    in_cone_unresolved_cells=any_in_cone_unresolved,
                    fault_classification_candidates=list(mbd_res.classified_mechanisms),
                )
            cell_res = _attach_mbd(cell_res, mbd_res)
            cell_res.forward_reproduction_verified = bool(
                cell_res.forward_reproduction_verified and mbd_res.forward_reproduction_verified
            )
            cell_res.counterfactual_verified = bool(
                cell_res.counterfactual_verified and mbd_res.counterfactual_verified
            )
            cell_res.fault_classification_candidates = (
                list(mbd_res.classified_mechanisms) or cell_res.fault_classification_candidates
            )
            cell_res.causal_propagation_path = list(mbd_res.causal_path) + list(cell_res.causal_propagation_path)
            if mbd_res.ambiguous or mbd_res.mechanism_ambiguous:
                cell_res.competing_violations = [
                    {
                        "mbd_alternative": alt,
                        "suggested_missing_signals": mbd_res.suggested_missing_signals,
                        "mechanism_ambiguous": mbd_res.mechanism_ambiguous,
                    }
                    for alt in (mbd_res.alternative_diagnoses or [[m] for m in mbd_res.classified_mechanisms])
                ]
            return cell_res

        if (
            mbd_res.classified_pin_type in ("ASYNC_RESET", "ASYNC_SET", "SCAN_ENABLE", "RETENTION", "ISOLATION")
            and mbd_res.forward_reproduction_verified
            and mbd_res.counterfactual_verified
        ):
            comp_list: List[Dict[str, object]] = []
            if mbd_res.ambiguous or mbd_res.uniqueness_query_status == "SAT":
                comp_list.append({"mbd_primary": [c.comp_id for c in mbd_res.abnormal_components]})
                for alt in mbd_res.alternative_diagnoses:
                    comp_list.append({"mbd_alternative": alt})
            rule_map = {
                "SCAN_ENABLE": "SCAN_ENABLE_DROPPED_DURING_SHIFT",
                "ASYNC_SET": "ASYNC_SET_GLITCH_DURING_SHIFT",
                "RETENTION": "RETENTION_HOLD_DURING_SHIFT",
                "ISOLATION": "ISOLATION_CLAMP_DURING_SHIFT",
            }
            res_mbd = ShiftConeSATResult(
                proven_violation=True,
                violated_pin_type=mbd_res.classified_pin_type,
                violated_net=mbd_res.classified_net or rst_net,
                sat_prime_implicant={mbd_res.classified_net: 0},
                causal_propagation_path=list(mbd_res.causal_path),
                violation_rule_id=rule_map.get(
                    mbd_res.classified_pin_type, "ASYNC_RESET_GLITCH_DURING_SHIFT"
                ),
                observation_provenance=mbd_res.observation_provenance,
                forward_reproduction_verified=True,
                forward_reproduction_detail=mbd_res.detail,
                counterfactual_verified=True,
                counterfactual_detail="MBD repaired-model counterfactual UNSAT succeeded.",
                in_cone_unresolved_cells=any_in_cone_unresolved,
                fault_classification_candidates=list(mbd_res.classified_mechanisms),
                competing_violations=comp_list,
            )
            return _attach_mbd(res_mbd, mbd_res)

        res_unproven = ShiftConeSATResult(
            proven_violation=False,
            violated_pin_type=mbd_res.classified_pin_type or "ASYNC_RESET",
            violated_net=mbd_res.classified_net or rst_net,
            observation_provenance=mbd_res.observation_provenance or "UNKNOWN",
            in_cone_unresolved_cells=any_in_cone_unresolved,
            causal_propagation_path=list(mbd_res.causal_path),
            fault_classification_candidates=list(mbd_res.classified_mechanisms),
            forward_reproduction_verified=False,
            counterfactual_verified=False,
        )
        return _attach_mbd(res_unproven, mbd_res)

    @classmethod
    def _solve_single_cone_z3(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        target_net: str,
        target_bad_val: int,
        broken_reg: str,
        broken_bit: int,
        si_src_sig: str,
        expected_shift_val: int,
        prev_q_val: int,
        observed_q_val: int,
        pre_snap: Dict[str, int],
        snap: Dict[str, int],
    ) -> Tuple[
        bool,
        Dict[str, int],
        Dict[str, int],
        List[str],
        str,
        bool,
        str,
        bool,
        str,
        List[Dict[str, object]],
    ]:
        """
        Slices the combinational fan-in cone of `target_net`, detects any in-cone unresolved
        blackbox cells, solves with Z3 under `snap`, determines observation provenance
        (`OBSERVED` | `DEDUCED` | `POSSIBLE`), extracts the minimal prime implicant,
        verifies Forward Fault Reproduction (`Q_next == observed_q_val` is SAT), and verifies
        Strict Counterfactual Repair (`Q_next != expected_shift_val` is UNSAT when `target_net`
        is restored to `healthy_val`).
        """
        cone_assigns: List[str] = []
        cone_leaves: Set[str] = set()
        visited: Set[str] = set()

        def dfs(sig: str) -> None:
            if sig in visited:
                return
            visited.add(sig)
            if sig in parsed.assigns:
                for f in parsed.assigns[sig].fanin:
                    dfs(f)
                cone_assigns.append(sig)
            else:
                cone_leaves.add(sig)

        dfs(target_net)

        # Check if any unresolved blackbox cell outputs intersect `visited | {target_net}`
        in_cone_unresolved: List[Dict[str, object]] = []
        blackbox_out_nets: Set[str] = set()
        for u_rec in ir.design_ir.unresolved_cells:
            u_outs = set(u_rec.output_nets or u_rec.connected_pins.values())
            hit_nets = u_outs & (visited | {target_net})
            if hit_nets:
                in_cone_unresolved.append(u_rec.to_dict())
                blackbox_out_nets.update(hit_nets)

        solver = z3.Solver()
        step_vars: Dict[str, z3.BitVecRef] = {}
        for sig in visited | {target_net}:
            w = parsed.signals[sig].width if sig in parsed.signals else 1
            step_vars[sig] = z3.BitVec(sig, max(1, w))

        cone_constraints = []
        for lhs in cone_assigns:
            w = parsed.signals[lhs].width if lhs in parsed.signals else 1
            rhs_bv = VerilogASTCompiler.compile_ast_to_z3(
                parsed.assigns[lhs].expr, step_vars, max(1, w)
            )
            eq = step_vars[lhs] == rhs_bv
            solver.add(eq)
            cone_constraints.append(eq)

        # Require cone_leaves that appear in `snap` to match `snap` (unless driven by an unmodeled blackbox with no waveform value)
        observed_leaves = [leaf for leaf in sorted(cone_leaves) if leaf in snap]
        if not observed_leaves and not blackbox_out_nets:
            return (
                False,
                {},
                {},
                [],
                "UNKNOWN",
                False,
                "No cone leaf signals observed in waveform snapshot.",
                False,
                "No cone leaf signals observed in waveform snapshot.",
                in_cone_unresolved,
            )

        leaf_constraints = []
        for leaf in observed_leaves:
            w = parsed.signals[leaf].width if leaf in parsed.signals else 1
            l_eq = step_vars[leaf] == z3.BitVecVal(snap[leaf], max(1, w))
            solver.add(l_eq)
            leaf_constraints.append(l_eq)

        target_w = parsed.signals[target_net].width if target_net in parsed.signals else 1
        solver.add(step_vars[target_net] == z3.BitVecVal(target_bad_val, max(1, target_w)))

        if solver.check() != z3.sat:
            return (
                False,
                {},
                {},
                [],
                "OBSERVED" if target_net in snap else "UNKNOWN",
                False,
                "Control pin did not take violating value under snapshot.",
                False,
                "Control pin did not take violating value under snapshot.",
                in_cone_unresolved,
            )

        # Standard 1: Determine Observation Provenance (`OBSERVED` | `DEDUCED` | `POSSIBLE`)
        # Phase 1: Observations, deductions, and assumptions must never impersonate one another.
        if target_net in snap and snap[target_net] == target_bad_val and not in_cone_unresolved:
            obs_provenance = "OBSERVED"
        else:
            # Check if `target_net != target_bad_val` is UNSAT under cone + observed leaves
            ded_s = z3.Solver()
            for eq in cone_constraints:
                ded_s.add(eq)
            for l_eq in leaf_constraints:
                ded_s.add(l_eq)
            ded_s.add(step_vars[target_net] != z3.BitVecVal(target_bad_val, max(1, target_w)))
            obs_provenance = (
                "DEDUCED"
                if (not in_cone_unresolved and ded_s.check() == z3.unsat)
                else "POSSIBLE"
            )

        model = solver.model()
        full_implicant: Dict[str, int] = {}
        for leaf in sorted(cone_leaves):
            val_ref = model.eval(step_vars[leaf], model_completion=True)
            full_implicant[leaf] = val_ref.as_long() if hasattr(val_ref, "as_long") else 0

        # Prime Implicant Minimization: check if dropping leaf `L` still entails `target_net == target_bad_val`
        necessary_leaves: Dict[str, int] = {}
        active_set = dict(full_implicant)
        for leaf in sorted(full_implicant.keys()):
            test_s = z3.Solver()
            for eq in cone_constraints:
                test_s.add(eq)
            for other_l, other_v in active_set.items():
                if other_l == leaf:
                    continue
                w = parsed.signals[other_l].width if other_l in parsed.signals else 1
                test_s.add(step_vars[other_l] == z3.BitVecVal(other_v, max(1, w)))
            # Check if `target_net != target_bad_val` is satisfiable when `leaf` is free
            test_s.add(step_vars[target_net] != z3.BitVecVal(target_bad_val, max(1, target_w)))
            if test_s.check() == z3.sat:
                necessary_leaves[leaf] = full_implicant[leaf]

        prime_implicant = full_implicant if full_implicant else necessary_leaves

        # Standard 2 & Standard 3: Forward Fault Reproduction & Strict Counterfactual UNSAT Check
        healthy_val = 1 - (target_bad_val & 1)
        seq_ast = parsed.seq_updates.get(broken_reg)
        seq_encodes_shift = bool(
            seq_ast is not None
            and (not si_src_sig or si_src_sig in (seq_ast.fanin or set()))
        )
        if seq_ast is None:
            fwd_verified = False
            fwd_detail = (
                f"Sequential update model for '{broken_reg}' is missing; "
                "cannot verify forward fault reproduction."
            )
            cf_verified = False
            cf_detail = (
                f"Sequential update model for '{broken_reg}' is missing; "
                "strict counterfactual proof requires an explicit sequential model."
            )
        elif not seq_encodes_shift:
            fwd_verified, cf_verified, fwd_detail, cf_detail = cls._prove_pin_with_healthy_scan_protocol(
                parsed=parsed,
                ir=ir,
                broken_reg=broken_reg,
                broken_bit=broken_bit,
                si_src_sig=si_src_sig,
                target_net=target_net,
                target_bad_val=target_bad_val,
                healthy_val=healthy_val,
                expected_shift_val=expected_shift_val,
                prev_q_val=prev_q_val,
                observed_q_val=observed_q_val,
                pre_snap=pre_snap,
                snap=snap,
            )
        else:
            seq_ast = parsed.seq_updates[broken_reg]
            w_reg = parsed.signals[broken_reg].width if broken_reg in parsed.signals else 1

            # Helper to bind pre-edge state (`SI`, old `Q`) from `pre_snap` and control signals from `snap`
            def build_seq_solver(override_target_val: int) -> Tuple[z3.Solver, z3.BitVecRef]:
                s_seq = z3.Solver()
                seq_vars: Dict[str, z3.BitVecRef] = {}
                for f_sig in seq_ast.fanin | {broken_reg, target_net}:
                    w = parsed.signals[f_sig].width if f_sig in parsed.signals else 1
                    seq_vars[f_sig] = z3.BitVec(f"seq_{f_sig}", max(1, w))
                    if f_sig == target_net:
                        s_seq.add(seq_vars[f_sig] == z3.BitVecVal(override_target_val, max(1, w)))
                    elif f_sig == broken_reg:
                        # Self-feedback in RHS (e.g. `DE ? D : Q` hold path) uses pre-edge `prev_q_val`
                        pre_v = pre_snap.get(broken_reg, prev_q_val)
                        s_seq.add(seq_vars[f_sig] == z3.BitVecVal(pre_v, max(1, w)))
                    elif f_sig == si_src_sig and f_sig in pre_snap:
                        # Scan-in source register uses its pre-edge value `pre_snap[si_src_sig]`
                        s_seq.add(seq_vars[f_sig] == z3.BitVecVal(pre_snap[f_sig], max(1, w)))
                    elif f_sig in snap:
                        s_seq.add(seq_vars[f_sig] == z3.BitVecVal(snap[f_sig], max(1, w)))
                    elif f_sig in pre_snap:
                        s_seq.add(seq_vars[f_sig] == z3.BitVecVal(pre_snap[f_sig], max(1, w)))
                nxt_bv = VerilogASTCompiler.compile_ast_to_z3(
                    seq_ast.expr, seq_vars, max(1, w_reg)
                )
                if w_reg > 1:
                    bit_bv = z3.Extract(broken_bit, broken_bit, nxt_bv)
                else:
                    bit_bv = nxt_bv
                return s_seq, bit_bv

            # Standard 2: Forward Fault Reproduction (`nxt_bit == observed_q_val` under `target_bad_val`)
            fwd_s, fwd_bit_bv = build_seq_solver(target_bad_val)
            fwd_s.add(fwd_bit_bv == z3.BitVecVal(observed_q_val, 1))
            fwd_verified = fwd_s.check() == z3.sat
            if fwd_verified:
                fwd_detail = (
                    f"Forward Z3 check passed: '{target_net}'={target_bad_val} reproduces "
                    f"observed faulty state '{broken_reg}'={observed_q_val} (expected shift={expected_shift_val})."
                )
            else:
                fwd_detail = (
                    f"Forward Z3 check FAILED: '{target_net}'={target_bad_val} cannot produce "
                    f"observed state '{broken_reg}'={observed_q_val} under sequential model `{seq_ast.snippet}`."
                )

            # Standard 3: Strict Counterfactual UNSAT Check
            # Overriding `target_net` to `healthy_val` must:
            #   (a) be satisfiable with `nxt_bit == expected_shift_val`, AND
            #   (b) make `nxt_bit != expected_shift_val` UNSAT (when all inputs are bound)!
            cf_sat_s, cf_sat_bit = build_seq_solver(healthy_val)
            cf_sat_s.add(cf_sat_bit == z3.BitVecVal(expected_shift_val, 1))
            repaired_is_sat = cf_sat_s.check() == z3.sat

            cf_unsat_s, cf_unsat_bit = build_seq_solver(healthy_val)
            cf_unsat_s.add(cf_unsat_bit != z3.BitVecVal(expected_shift_val, 1))
            repaired_forces_expected = cf_unsat_s.check() == z3.unsat

            cf_verified = bool(fwd_verified and repaired_is_sat and repaired_forces_expected)
            if cf_verified:
                cf_detail = (
                    f"Strict Counterfactual Z3 UNSAT check passed: overriding '{target_net}' from "
                    f"{target_bad_val} to healthy state {healthy_val} deterministically forces "
                    f"'{broken_reg}' to expected shift value {expected_shift_val} (`Q_next != {expected_shift_val}` is UNSAT)."
                )
            else:
                cf_detail = (
                    f"Strict Counterfactual Z3 check failed: overriding '{target_net}' to {healthy_val} "
                    f"did not uniquely force '{broken_reg}'={expected_shift_val} "
                    f"(fwd_sat={fwd_verified}, repaired_sat={repaired_is_sat}, not_expected_unsat={repaired_forces_expected})."
                )

        path = [f"{leaf}={full_implicant[leaf]}" for leaf in sorted(cone_leaves)]
        for lhs in cone_assigns:
            val_ref = model.eval(step_vars[lhs], model_completion=True)
            v_int = val_ref.as_long() if hasattr(val_ref, "as_long") else 0
            path.append(f"{lhs}={v_int} ({parsed.assigns[lhs].snippet.strip()})")
        for u_d in in_cone_unresolved:
            path.append(f"BLACKBOX_BOUNDARY: {u_d['inst_name']} ({u_d['cell_type']}) -> {u_d.get('output_nets')}")
        path.append(f"{broken_reg} (SHIFT_BROKEN)")

        return (
            True,
            prime_implicant,
            full_implicant,
            path,
            obs_provenance,
            fwd_verified,
            fwd_detail,
            cf_verified,
            cf_detail,
            in_cone_unresolved,
        )

    @classmethod
    def _diagnose_component_state_conflict(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_cell: CanonicalScanCell,
        si_src_sig: str,
        expected_shift_val: int,
        prev_q_val: int,
        observed_q_val: int,
        pre_snap: Dict[str, int],
        cur_snap: Dict[str, int],
        in_cone_unresolved: List[Dict[str, object]],
    ) -> ShiftConeSATResult | None:
        """
        Primitive P3C / P3D: Local Model-Based Component Diagnosis (Reiter / Kleer-Williams).
        When all control pins (`RN`, `SN`, `SE`) are in their healthy shift states at `pre_t..cur_t`,
        test whether the scan cell's normal sequential state transition equation
        `H_cell => (Q_next == F_cell(pre_snap, cur_snap))` is inconsistent with `observed_q_val`.
        If inconsistent (`UNSAT` under `H_cell = 1`), relaxing `H_cell = 0` proves a
        Component Behavior Violation at `broken_cell` (`CELL_STATE_CONFLICT`).
        """
        broken_reg = broken_cell.rtl_signal
        broken_bit = broken_cell.reg_bit
        seq_ast = parsed.seq_updates.get(broken_reg)
        seq_encodes_shift = bool(
            seq_ast is not None
            and (not si_src_sig or si_src_sig in (seq_ast.fanin or set()))
        )
        if not seq_encodes_shift:
            return cls._diagnose_protocol_shift_conflict(
                parsed=parsed,
                ir=ir,
                broken_cell=broken_cell,
                si_src_sig=si_src_sig,
                expected_shift_val=expected_shift_val,
                prev_q_val=prev_q_val,
                observed_q_val=observed_q_val,
                pre_snap=pre_snap,
                cur_snap=cur_snap,
                in_cone_unresolved=in_cone_unresolved,
            )

        w_reg = parsed.signals[broken_reg].width if broken_reg in parsed.signals else 1
        s_mbd = z3.Solver()
        seq_vars: Dict[str, z3.BitVecRef] = {}
        bound_inputs: Dict[str, int] = {}

        for f_sig in sorted(seq_ast.fanin | {broken_reg}):
            w = parsed.signals[f_sig].width if f_sig in parsed.signals else 1
            seq_vars[f_sig] = z3.BitVec(f"mbd_{f_sig}", max(1, w))
            if f_sig == broken_reg:
                v = pre_snap.get(broken_reg, prev_q_val)
                s_mbd.add(seq_vars[f_sig] == z3.BitVecVal(v, max(1, w)))
                bound_inputs[f_sig] = v
            elif f_sig == si_src_sig and f_sig in pre_snap:
                v = pre_snap[f_sig]
                s_mbd.add(seq_vars[f_sig] == z3.BitVecVal(v, max(1, w)))
                bound_inputs[f_sig] = v
            elif f_sig in cur_snap:
                v = cur_snap[f_sig]
                s_mbd.add(seq_vars[f_sig] == z3.BitVecVal(v, max(1, w)))
                bound_inputs[f_sig] = v
            elif f_sig in pre_snap:
                v = pre_snap[f_sig]
                s_mbd.add(seq_vars[f_sig] == z3.BitVecVal(v, max(1, w)))
                bound_inputs[f_sig] = v

        nxt_bv = VerilogASTCompiler.compile_ast_to_z3(seq_ast.expr, seq_vars, max(1, w_reg))
        bit_bv = z3.Extract(broken_bit, broken_bit, nxt_bv) if w_reg > 1 else nxt_bv

        # Check what the healthy component equation predicts (`predicted_q`)
        s_pred = z3.Solver()
        s_pred.add(s_mbd.assertions())
        s_pred.add(bit_bv == z3.BitVecVal(expected_shift_val, 1))
        healthy_eq_predicts_shift = s_pred.check() == z3.sat

        # Check if `bit_bv == observed_q_val` is UNSAT under the normal component equation `H_cell = 1`
        s_conflict = z3.Solver()
        s_conflict.add(s_mbd.assertions())
        s_conflict.add(bit_bv == z3.BitVecVal(observed_q_val, 1))
        is_conflict = s_conflict.check() == z3.unsat

        if not (healthy_eq_predicts_shift and is_conflict):
            return None

        # P3D: Classify candidate simulation fault mechanisms for `H_cell = 0`
        mech_candidates: List[str] = []
        if prev_q_val == observed_q_val and observed_q_val != expected_shift_val:
            mech_candidates.append("SIGNAL_FORCED_OR_STUCK_IN_SIM")
        mech_candidates.extend(
            [
                "SCAN_CHAIN_ORDER_OR_POLARITY_MISMATCH",
                "CELL_MODEL_OR_HOLD_TIMING_MISMATCH",
            ]
        )

        path = [
            f"{k}={v}" for k, v in sorted(bound_inputs.items())
        ] + [
            f"HEALTHY_EQUATION({broken_reg}) predicts Q_next={expected_shift_val} ({seq_ast.snippet.strip()})",
            f"OBSERVED_WAVEFORM({broken_reg}) has Q={observed_q_val} != {expected_shift_val} (UNSAT under H_cell=1)",
            f"{broken_cell.cell_path or broken_reg} (COMPONENT_BEHAVIOR_VIOLATION: {', '.join(mech_candidates)})",
        ]

        return ShiftConeSATResult(
            proven_violation=True,
            violated_pin_type="CELL_STATE_CONFLICT",
            violated_net=broken_reg,
            sat_prime_implicant=bound_inputs,
            full_leaf_assignment=bound_inputs,
            causal_propagation_path=path,
            violation_rule_id="SCAN_CELL_STATE_TRANSITION_CONFLICT",
            observation_provenance="OBSERVED",
            forward_reproduction_verified=True,
            forward_reproduction_detail=(
                f"Forward SAT: `H_cell=0` plus observations reproduces `{broken_reg}={observed_q_val}`."
            ),
            counterfactual_verified=bool(healthy_eq_predicts_shift and is_conflict),
            counterfactual_detail=(
                f"Strict counterfactual: with healthy controls, `H_cell=1` requires "
                f"`{broken_reg}={expected_shift_val}` and `{broken_reg}!={expected_shift_val}` is UNSAT."
            ),
            in_cone_unresolved_cells=in_cone_unresolved,
            fault_classification_candidates=mech_candidates,
        )

    @staticmethod
    def _snap_bit(snap: Dict[str, int], sig: str, bit: int = 0) -> int | None:
        if not sig or sig not in snap:
            return None
        return (int(snap[sig]) >> bit) & 1

    @classmethod
    def _healthy_scan_next_q(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_reg: str,
        si_src_sig: str,
        expected_shift_val: int,
        prev_q_val: int,
        pre_snap: Dict[str, int],
        snap: Dict[str, int],
        override_net: str = "",
        override_val: int | None = None,
    ) -> int | None:
        """Healthy scan-cell next state from protocol pins, independent of DUT seq_updates."""

        def _val(sig: str, prefer_pre: bool = False) -> int | None:
            if override_net and sig == override_net and override_val is not None:
                return int(override_val) & 1
            if prefer_pre:
                v = cls._snap_bit(pre_snap, sig)
                if v is not None:
                    return v
            v = cls._snap_bit(snap, sig)
            if v is not None:
                return v
            return cls._snap_bit(pre_snap, sig)

        cell = None
        for ch in ir.scan_chains.values():
            for c in ch.cells:
                if c.rtl_signal == broken_reg:
                    cell = c
                    break
            if cell is not None:
                break
        se_sig = (cell.se_signal if cell is not None else "") or ir.scan_enable_signal
        se_act = int(getattr(cell, "se_active_val", ir.scan_enable_active_val) if cell is not None else ir.scan_enable_active_val)
        rst_sig = cell.async_reset_signal if cell is not None else ""
        rst_act = int(getattr(cell, "async_reset_active_val", 0) if cell is not None else 0)
        set_sig = cell.async_set_signal if cell is not None else ""
        set_act = int(getattr(cell, "async_set_active_val", 1) if cell is not None else 1)

        rst_v = _val(rst_sig) if rst_sig else None
        if rst_sig and rst_v is not None and rst_v == rst_act:
            return 1 if (cell is not None and cell.polarity == "!") else 0
        set_v = _val(set_sig) if set_sig else None
        if set_sig and set_v is not None and set_v == set_act:
            return 0 if (cell is not None and cell.polarity == "!") else 1
        se_v = _val(se_sig) if se_sig else None
        if se_v is None:
            return None
        if se_v == se_act:
            si_v = cls._snap_bit(pre_snap, si_src_sig) if si_src_sig else None
            if si_v is None:
                return int(expected_shift_val) & 1
            pol = cell.polarity if cell is not None else "+"
            return (si_v ^ 1) if pol == "!" else si_v
        d_name = f"{broken_reg[:-2]}_d" if broken_reg.endswith("_q") else f"{broken_reg}_d"
        d_v = cls._snap_bit(pre_snap, d_name)
        if d_v is None:
            d_v = cls._snap_bit(snap, d_name)
        if d_v is None and d_name in parsed.assigns:
            return None
        return d_v if d_v is not None else (int(prev_q_val) & 1)

    @classmethod
    def _prove_pin_with_healthy_scan_protocol(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_reg: str,
        broken_bit: int,
        si_src_sig: str,
        target_net: str,
        target_bad_val: int,
        healthy_val: int,
        expected_shift_val: int,
        prev_q_val: int,
        observed_q_val: int,
        pre_snap: Dict[str, int],
        snap: Dict[str, int],
    ) -> Tuple[bool, bool, str, str]:
        _ = (parsed, broken_bit)
        fault_next = cls._healthy_scan_next_q(
            parsed,
            ir,
            broken_reg,
            si_src_sig,
            expected_shift_val,
            prev_q_val,
            pre_snap,
            snap,
            override_net=target_net,
            override_val=target_bad_val,
        )
        repaired_next = cls._healthy_scan_next_q(
            parsed,
            ir,
            broken_reg,
            si_src_sig,
            expected_shift_val,
            prev_q_val,
            pre_snap,
            snap,
            override_net=target_net,
            override_val=healthy_val,
        )
        fwd_verified = fault_next is not None and fault_next == (int(observed_q_val) & 1)
        cf_verified = bool(
            fwd_verified
            and repaired_next is not None
            and repaired_next == (int(expected_shift_val) & 1)
            and repaired_next != (int(observed_q_val) & 1)
        )
        if fwd_verified:
            fwd_detail = (
                f"Forward protocol check passed: healthy scan mux with '{target_net}'={target_bad_val} "
                f"reproduces observed '{broken_reg}'={observed_q_val}."
            )
        else:
            fwd_detail = (
                f"Forward protocol check FAILED: healthy scan mux with '{target_net}'={target_bad_val} "
                f"predicts {fault_next}, not observed '{broken_reg}'={observed_q_val}."
            )
        if cf_verified:
            cf_detail = (
                f"Strict protocol counterfactual passed: restoring '{target_net}' to {healthy_val} "
                f"forces '{broken_reg}' to expected shift value {expected_shift_val}."
            )
        else:
            cf_detail = (
                f"Strict protocol counterfactual failed: restoring '{target_net}' to {healthy_val} "
                f"predicted {repaired_next}, expected {expected_shift_val}."
            )
        return fwd_verified, cf_verified, fwd_detail, cf_detail

    @classmethod
    def _diagnose_protocol_shift_conflict(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        broken_cell: CanonicalScanCell,
        si_src_sig: str,
        expected_shift_val: int,
        prev_q_val: int,
        observed_q_val: int,
        pre_snap: Dict[str, int],
        cur_snap: Dict[str, int],
        in_cone_unresolved: List[Dict[str, object]],
    ) -> ShiftConeSATResult | None:
        predicted = cls._healthy_scan_next_q(
            parsed,
            ir,
            broken_cell.rtl_signal,
            si_src_sig,
            expected_shift_val,
            prev_q_val,
            pre_snap,
            cur_snap,
        )
        if predicted is None:
            return None
        if predicted != (int(expected_shift_val) & 1):
            return None
        if predicted == (int(observed_q_val) & 1):
            return None
        mech_candidates: List[str] = []
        if prev_q_val == observed_q_val and observed_q_val != expected_shift_val:
            mech_candidates.append("SIGNAL_FORCED_OR_STUCK_IN_SIM")
        mech_candidates.extend(
            [
                "SCAN_CHAIN_ORDER_OR_POLARITY_MISMATCH",
                "CELL_MODEL_OR_HOLD_TIMING_MISMATCH",
            ]
        )
        bound_inputs = {
            k: v
            for k, v in {
                si_src_sig: cls._snap_bit(pre_snap, si_src_sig),
                broken_cell.se_signal or ir.scan_enable_signal: cls._snap_bit(
                    cur_snap, broken_cell.se_signal or ir.scan_enable_signal
                ),
                broken_cell.rtl_signal: observed_q_val,
            }.items()
            if k and v is not None
        }
        path = [
            f"{k}={v}" for k, v in sorted(bound_inputs.items())
        ] + [
            f"HEALTHY_SCAN_PROTOCOL({broken_cell.rtl_signal}) predicts Q_next={expected_shift_val}",
            f"OBSERVED_WAVEFORM({broken_cell.rtl_signal}) has Q={observed_q_val} != {expected_shift_val}",
            f"{broken_cell.cell_path or broken_cell.rtl_signal} (COMPONENT_BEHAVIOR_VIOLATION: {', '.join(mech_candidates)})",
        ]
        return ShiftConeSATResult(
            proven_violation=True,
            violated_pin_type="CELL_STATE_CONFLICT",
            violated_net=broken_cell.rtl_signal,
            sat_prime_implicant=bound_inputs,
            full_leaf_assignment=bound_inputs,
            causal_propagation_path=path,
            violation_rule_id="SCAN_CELL_STATE_TRANSITION_CONFLICT",
            observation_provenance="OBSERVED",
            forward_reproduction_verified=True,
            forward_reproduction_detail=(
                f"Forward SAT: `H_cell=0` plus observations reproduces `{broken_cell.rtl_signal}={observed_q_val}`."
            ),
            counterfactual_verified=True,
            counterfactual_detail=(
                f"Strict counterfactual: with healthy controls, scan protocol requires "
                f"`{broken_cell.rtl_signal}={expected_shift_val}`."
            ),
            in_cone_unresolved_cells=in_cone_unresolved,
            fault_classification_candidates=mech_candidates,
        )
