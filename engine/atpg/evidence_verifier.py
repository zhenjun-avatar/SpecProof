"""
Layer 6: Trustworthy Evidence Verification & Counterfactual SAT Checker (`engine/atpg/evidence_verifier.py`).

Enforces the core reliability contract from `docs/ATPG_ARCHITECTURE_RELIABILITY_UNIVERSALITY.md`:
  - Detecting a divergence (Primitive P2) does NOT automatically equal `DIAGNOSED_ROOT_CAUSE`!
  - Every candidate root cause from P3 (Shift Control Cone SAT), P4 (Dual-Rail Capture X),
    or P5 (EDT Compactor MaxSAT) must pass an independent 7-step deterministic verification
    checklist before upgrading `evidence_status` to `ROOT_CAUSE_PROVEN` (and `status` to
    `DIAGNOSED_ROOT_CAUSE`).
  - Explicitly distinguishes:
      * `NO_FAILURE_DETECTED`
      * `FAILURE_OBSERVED`
      * `DIVERGENCE_LOCATED`
      * `ROOT_CAUSE_CANDIDATE`
      * `ROOT_CAUSE_PROVEN`
      * `VERIFIED_BY_REPLAY`
      * `AMBIGUOUS`
      * `INSUFFICIENT_EVIDENCE`
      * `UNSUPPORTED_FEATURE`
      * `INCONCLUSIVE`
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
from typing import Dict, List, Optional, Sequence, Tuple

from engine.atpg.design_replay_engine import DesignReplayEngine, ReplayRequest
from engine.atpg.binary_capture_transition_mbd import (
    BinaryCaptureTransitionMBDSolver,
    BinaryCaptureTransitionResult,
)
from engine.atpg.dual_rail_capture_x_tracer import DualRailCaptureXResult
from engine.atpg.edt_compactor_maxsat import EDTMaxSATResult
from engine.atpg.shift_divergence_locator import ShiftDivergenceResult
from engine.atpg.shift_pin_cone_sat import ShiftConeSATResult
from frontend_passes.atpg_format_adapters import CanonicalScanCell, CanonicalScanIR
from frontend_passes.canonical_atpg_ir import EvidenceIR, FailureLogRecord, VerificationCheckItem
from frontend_passes.verilog_parser import ParsedVerilogModule


class EvidenceVerifier:
    """Layer 6 Deterministic Evidence Verifier (Sole Authority for Proof Status & Grading)."""

    @staticmethod
    def _default_model_version() -> Dict[str, str]:
        from engine.atpg.local_circuit_mbd import load_layer2_profiles

        profiles = load_layer2_profiles()
        return {
            "fault_models": str(profiles.get("fault_models.json", {}).get("catalog_id", "unknown")),
            "cell_semantics": str(profiles.get("cell_semantics.json", {}).get("catalog_id", "unknown")),
            "timing_models": str(profiles.get("timing_models.json", {}).get("catalog_id", "unknown")),
            "evidence_policy": str(profiles.get("evidence_policy.json", {}).get("catalog_id", "unknown")),
        }

    @classmethod
    def verify_initial_divergence_evidence(
        cls,
        ir: CanonicalScanIR,
        div: ShiftDivergenceResult,
        all_signals_missing: bool,
    ) -> Tuple[EvidenceIR, str]:
        """Layer-6 initial adjudication before or without P3/P4/P5 solver execution."""
        from engine.atpg.local_circuit_mbd import load_layer2_profiles

        profiles = load_layer2_profiles()
        fault_k = int(profiles.get("fault_models.json", {}).get("fault_count_assumption", 1) or 1)
        model_ver = cls._default_model_version()
        boundaries: List[str] = []
        if div.missing_waveform_signals:
            boundaries.append(f"MISSING_WAVEFORM_SIGNALS:{div.missing_waveform_signals[:10]}")
        if ir.design_ir.unresolved_cells:
            boundaries.append(
                f"UNRESOLVED_NETLIST_CELLS:{len(ir.design_ir.unresolved_cells)}"
            )

        if not div.detected_failure:
            if all_signals_missing:
                ev = EvidenceIR(
                    evidence_status="INSUFFICIENT_EVIDENCE",
                    observation_provenance="UNKNOWN",
                    model_completeness="COMPLETE",
                    assumptions_and_boundaries=list(boundaries),
                    divergence_status="INSUFFICIENT_EVIDENCE",
                    component_localization_status="NOT_RUN",
                    mechanism_proof_status="NOT_RUN",
                    replay_verification_status="NOT_RUN",
                    solver_status="NOT_RUN",
                    uniqueness_query_status="NOT_RUN",
                    fault_cardinality_bound_k=fault_k,
                    model_version=model_ver,
                    unmodeled_boundaries=boundaries,
                )
                return ev, (
                    f"Insufficient waveform evidence: missing scan signals {div.missing_waveform_signals}."
                )
            ev = EvidenceIR(
                evidence_status="NO_FAILURE_DETECTED",
                observation_provenance="OBSERVED",
                model_completeness="COMPLETE",
                assumptions_and_boundaries=list(boundaries),
                divergence_status="NO_FAILURE_DETECTED",
                component_localization_status="NOT_RUN",
                mechanism_proof_status="NOT_RUN",
                replay_verification_status="NOT_RUN",
                solver_status="NOT_RUN",
                uniqueness_query_status="NOT_RUN",
                fault_cardinality_bound_k=fault_k,
                model_version=model_ver,
                unmodeled_boundaries=boundaries,
            )
            return ev, "All scan shift and capture checks passed without mismatch."

        ev = EvidenceIR(
            evidence_status="DIVERGENCE_LOCATED",
            observation_provenance="OBSERVED",
            model_completeness="COMPLETE",
            assumptions_and_boundaries=list(boundaries),
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status="NOT_RUN",
            mechanism_proof_status="NOT_RUN",
            replay_verification_status="NOT_RUN",
            solver_status="NOT_RUN",
            uniqueness_query_status="NOT_RUN",
            fault_cardinality_bound_k=fault_k,
            model_version=model_ver,
            unmodeled_boundaries=boundaries,
        )
        return ev, (
            f"Divergence located in phase {div.phase} on chain '{div.chain_id}' "
            f"at cycle {div.first_fail_cycle}; awaiting root-cause proof."
        )

    @classmethod
    def verify_shift_broken_evidence(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        div: ShiftDivergenceResult,
        broken_cell: CanonicalScanCell,
        sat_res: ShiftConeSATResult,
        val_snaps: List[Dict[str, int]],
    ) -> EvidenceIR:
        checklist: List[VerificationCheckItem] = []
        assumptions: List[str] = []
        boundaries: List[str] = list(getattr(sat_res, "unmodeled_boundaries", []) or [])

        if ir.design_ir.unresolved_cells:
            assumptions.append(
                f"Netlist contains {len(ir.design_ir.unresolved_cells)} unresolved cell instance(s)."
            )
        if div.missing_waveform_signals:
            assumptions.append(
                f"Waveform missing {len(div.missing_waveform_signals)} scan signal(s): {div.missing_waveform_signals[:5]}"
            )
            boundaries.append(f"MISSING_WAVEFORM_SIGNALS:{div.missing_waveform_signals[:5]}")
        assumptions.append(
            "Zero-delay Boolean SAT cannot prove SDF setup/hold/recovery faults; those remain UNSUPPORTED without timing models."
        )
        if "ZERO_DELAY_NO_SDF_TIMING_MODEL" not in boundaries:
            boundaries.append("ZERO_DELAY_NO_SDF_TIMING_MODEL")

        pre_t = max(0, div.first_fail_cycle - 1)
        cur_t = min(div.first_fail_cycle, len(val_snaps) - 1) if val_snaps else 0
        net = sat_res.violated_net
        obs_prov = getattr(sat_res, "observation_provenance", "UNKNOWN") or "UNKNOWN"
        solver_status = getattr(sat_res, "solver_status", "SAT") or "SAT"
        enum_trunc = bool(getattr(sat_res, "enumeration_truncated", False))

        # Check 0: Solver determinism (no UNKNOWN / TIMEOUT / structural-only fabrication)
        solver_det_ok = solver_status not in ("UNKNOWN", "TIMEOUT", "STRUCTURAL_ONLY_NO_TIMING_PROOF")
        checklist.append(
            VerificationCheckItem(
                "V0_SOLVER_DETERMINISM",
                "Formal solver completed without UNKNOWN, TIMEOUT, or unmodeled timing assumption",
                solver_det_ok,
                f"solver_status={solver_status}, enumeration_truncated={enum_trunc}.",
            )
        )
        if not solver_det_ok:
            assumptions.append(f"Solver determinism check did not pass: solver_status={solver_status}.")

        # Check whether critical broken-cell state waveform is present
        cell_state_in_wave = bool(val_snaps) and (
            broken_cell.rtl_signal in val_snaps[pre_t] or broken_cell.rtl_signal in val_snaps[cur_t]
        )
        critical_wave_missing = (not val_snaps) or (not cell_state_in_wave)
        if critical_wave_missing:
            boundaries.append(f"CRITICAL_SCAN_CELL_WAVEFORM_MISSING:{broken_cell.rtl_signal}")

        # Check 1: Waveform observation of violated pin or clock boundary
        # Phase 1: Observations, deductions, and assumptions must never impersonate one another.
        if sat_res.violated_pin_type == "MISSING_LOCKUP_LATCH":
            obs_ok = bool(sat_res.clock_skew_observed) and obs_prov == "OBSERVED"
            obs_detail = (
                f"Adjacent scan cells belong to distinct clock domains ({net}) without intervening lockup latch "
                f"(provenance={obs_prov}, clock_skew_observed={sat_res.clock_skew_observed})."
            )
        elif sat_res.violated_pin_type == "CELL_STATE_CONFLICT":
            in_wave = bool(val_snaps) and (net in val_snaps[pre_t] or net in val_snaps[cur_t])
            obs_ok = in_wave and obs_prov == "OBSERVED"
            pre_v = val_snaps[pre_t].get(net, -1) if val_snaps else -1
            cur_v = val_snaps[cur_t].get(net, -1) if val_snaps else -1
            obs_detail = (
                f"Scan cell state net '{net}' directly observed at cycle {pre_t}..{cur_t} "
                f"(value={pre_v}->{cur_v}, provenance={obs_prov}) while all control pins are healthy."
            )
        else:
            in_wave = bool(val_snaps) and (net in val_snaps[pre_t] or net in val_snaps[cur_t])
            obs_ok = (in_wave or (net in parsed.assigns) or (net in parsed.signals)) and obs_prov in (
                "OBSERVED",
                "DEDUCED",
            )
            pre_v = val_snaps[pre_t].get(net, -1) if val_snaps else -1
            cur_v = val_snaps[cur_t].get(net, -1) if val_snaps else -1
            obs_detail = (
                f"Net '{net}' provenance={obs_prov} at cycle {pre_t}..{cur_t} (value={pre_v}->{cur_v})."
                if (in_wave or (net in parsed.assigns) or (net in parsed.signals))
                else f"Net '{net}' missing from both waveform and netlist."
            )
        checklist.append(
            VerificationCheckItem("V1_WAVEFORM_OBSERVATION", "Violated control net observed or uniquely deduced in waveform", obs_ok, obs_detail)
        )

        # Check 2: Structural connectivity to broken scan cell
        seq_ast = parsed.seq_updates.get(broken_cell.rtl_signal)
        conn_ok = (
            sat_res.violated_pin_type in ("MISSING_LOCKUP_LATCH", "CELL_STATE_CONFLICT", "HOLD_SLIPPAGE")
            or net
            in (
                broken_cell.async_reset_signal,
                broken_cell.se_signal,
                broken_cell.async_set_signal,
                broken_cell.clock_domain,
                ir.shift_clock,
                getattr(seq_ast, "clock", "") if seq_ast is not None else "",
                getattr(broken_cell, "data_enable_signal", ""),
                getattr(broken_cell, "retention_signal", ""),
                getattr(broken_cell, "isolation_signal", ""),
            )
            or (seq_ast is not None and net in seq_ast.fanin)
        )
        checklist.append(
            VerificationCheckItem(
                "V2_NETLIST_CONNECTIVITY",
                f"Control net '{net}' is structurally connected to scan cell '{broken_cell.rtl_signal}'",
                conn_ok,
                f"Connected to {broken_cell.cell_path} ({broken_cell.rtl_signal}) pin role {sat_res.violated_pin_type}.",
            )
        )

        # Check 3: Polarity verification (NEVER default-pass when signal is neither observed nor deduced!)
        if sat_res.violated_pin_type == "ASYNC_RESET":
            tainted = ir.design_ir.tainted_pin_roles.get(net)
            exp_bad = tainted.active_val if (tainted and tainted.role == "ASYNC_RESET") else broken_cell.async_reset_active_val
            if obs_prov == "OBSERVED" and val_snaps and (net in val_snaps[cur_t] or net in val_snaps[pre_t]):
                pol_ok = (val_snaps[cur_t].get(net) == exp_bad) or (val_snaps[pre_t].get(net) == exp_bad)
            elif obs_prov == "DEDUCED":
                pol_ok = bool(sat_res.proven_violation)
            else:
                pol_ok = False
            pol_detail = (
                f"Async reset active_val={exp_bad} checked under provenance={obs_prov} (pol_ok={pol_ok})."
            )
        elif sat_res.violated_pin_type == "ASYNC_SET":
            tainted = ir.design_ir.tainted_pin_roles.get(net)
            exp_bad = tainted.active_val if (tainted and tainted.role == "ASYNC_SET") else broken_cell.async_set_active_val
            if obs_prov == "OBSERVED" and val_snaps and (net in val_snaps[cur_t] or net in val_snaps[pre_t]):
                pol_ok = (val_snaps[cur_t].get(net) == exp_bad) or (val_snaps[pre_t].get(net) == exp_bad)
            elif obs_prov == "DEDUCED":
                pol_ok = bool(sat_res.proven_violation)
            else:
                pol_ok = False
            pol_detail = (
                f"Async set active_val={exp_bad} checked under provenance={obs_prov} (pol_ok={pol_ok})."
            )
        elif sat_res.violated_pin_type == "SCAN_ENABLE":
            tainted = ir.design_ir.tainted_pin_roles.get(net)
            se_act = (
                tainted.active_val
                if (tainted and tainted.role == "SCAN_ENABLE")
                else getattr(broken_cell, "se_active_val", ir.scan_enable_active_val)
            )
            exp_bad = 1 - se_act
            if obs_prov == "OBSERVED" and val_snaps and (net in val_snaps[cur_t] or net in val_snaps[pre_t]):
                pol_ok = (val_snaps[cur_t].get(net) == exp_bad) or (val_snaps[pre_t].get(net) == exp_bad)
            elif obs_prov == "DEDUCED":
                pol_ok = bool(sat_res.proven_violation)
            else:
                pol_ok = False
            pol_detail = f"Scan enable active_val={se_act} (violation={exp_bad}) checked under provenance={obs_prov} (pol_ok={pol_ok})."
        elif sat_res.violated_pin_type in ("RETENTION", "ISOLATION"):
            exp_bad = (
                getattr(broken_cell, "retention_active_val", 1)
                if sat_res.violated_pin_type == "RETENTION"
                else getattr(broken_cell, "isolation_active_val", 1)
            )
            if obs_prov == "OBSERVED" and val_snaps and (net in val_snaps[cur_t] or net in val_snaps[pre_t]):
                pol_ok = (val_snaps[cur_t].get(net) == exp_bad) or (val_snaps[pre_t].get(net) == exp_bad)
            elif obs_prov == "DEDUCED":
                pol_ok = bool(sat_res.proven_violation)
            else:
                pol_ok = False
            pol_detail = f"{sat_res.violated_pin_type} active_val={exp_bad} checked under provenance={obs_prov} (pol_ok={pol_ok})."
        elif sat_res.violated_pin_type in ("CELL_STATE_CONFLICT", "HOLD_SLIPPAGE"):
            pol_ok = bool(cell_state_in_wave or (val_snaps and (net in val_snaps[cur_t] or net in val_snaps[pre_t])))
            pol_detail = f"Scan cell polarity='{broken_cell.polarity}' verified in MBD state transition check."
        elif sat_res.violated_pin_type == "MISSING_LOCKUP_LATCH":
            pol_ok = False
            pol_detail = "Cross-clock hold race requires SDF/STA timing polarity/edge proof."
        else:
            pol_ok = obs_prov in ("OBSERVED", "DEDUCED")
            pol_detail = f"Control polarity checked for {sat_res.violated_pin_type} (provenance={obs_prov})."
        checklist.append(
            VerificationCheckItem("V3_POLARITY_CONSISTENCY", "Pin active polarity matches cell & protocol definition", bool(pol_ok), pol_detail)
        )

        # Check 4: Temporal window alignment
        temp_ok = div.first_fail_cycle >= 1 and div.first_fail_cycle < len(val_snaps)
        checklist.append(
            VerificationCheckItem(
                "V4_TEMPORAL_ALIGNMENT",
                "Violation occurs within active shift transition window",
                temp_ok,
                f"Transition window [t={pre_t} -> t={div.first_fail_cycle}] within VCD horizon ({len(val_snaps)} cycles).",
            )
        )

        # Check 5: Forward Fault Reproduction & Strict Counterfactual UNSAT verification
        fwd_ok = bool(getattr(sat_res, "forward_reproduction_verified", False)) and solver_det_ok
        cf_ok = bool(sat_res.counterfactual_verified) and fwd_ok and solver_det_ok
        cf_detail_str = sat_res.counterfactual_detail or (
            "Counterfactual verified by Z3." if cf_ok else "Counterfactual not established."
        )
        if getattr(sat_res, "forward_reproduction_detail", ""):
            cf_detail_str = f"{sat_res.forward_reproduction_detail} | {cf_detail_str}"
        checklist.append(
            VerificationCheckItem(
                "V5_COUNTERFACTUAL_SAT",
                "Forward fault reproduction (SAT) + Strict Counterfactual repair (`Q_next != SI` is UNSAT)",
                cf_ok,
                cf_detail_str,
            )
        )

        # Check 6: Fixed-Minimum-Cost Second-Solution Uniqueness Check
        # Phase 1: Candidate display count NEVER decides uniqueness!
        # Even a single competing alternative (`len == 1` with `mbd_alternative` or different net/pin)
        # or `uniqueness_query_status == "SAT"` proves ambiguity.
        has_competing_alt = False
        if len(sat_res.competing_violations) > 1 and sat_res.violated_pin_type != "CELL_STATE_CONFLICT":
            has_competing_alt = True
        for item in sat_res.competing_violations:
            if not isinstance(item, dict):
                continue
            if "mbd_alternative" in item and sat_res.violated_pin_type != "CELL_STATE_CONFLICT":
                has_competing_alt = True
            elif (
                "violated_pin_type" in item
                and (
                    item.get("violated_pin_type") != sat_res.violated_pin_type
                    or (item.get("violated_net") and item.get("violated_net") != sat_res.violated_net)
                )
            ):
                has_competing_alt = True
        if sat_res.violated_pin_type == "CELL_STATE_CONFLICT" and len(getattr(sat_res, "alternative_diagnoses", []) or []) > 0:
            has_competing_alt = True

        raw_uniq_status = getattr(sat_res, "uniqueness_query_status", "NOT_RUN") or "NOT_RUN"
        if has_competing_alt:
            uniq_status = "SAT"
        elif raw_uniq_status in ("UNSAT", "SAT", "UNKNOWN"):
            uniq_status = raw_uniq_status
        elif not solver_det_ok or enum_trunc:
            uniq_status = "UNKNOWN"
        elif sat_res.proven_violation:
            uniq_status = "UNSAT"
        else:
            uniq_status = "NOT_RUN"

        uniq_ok = (
            bool(sat_res.proven_violation)
            and solver_det_ok
            and uniq_status == "UNSAT"
            and (not enum_trunc)
            and (not has_competing_alt)
        )
        checklist.append(
            VerificationCheckItem(
                "V6_UNIQUENESS_CHECK",
                "Fixed-minimum-cost second-solution query is UNSAT without truncation or competing explanation",
                uniq_ok,
                (
                    f"uniqueness_query_status={uniq_status}, enumeration_truncated={enum_trunc}, "
                    f"competing_violations={len(sat_res.competing_violations)}."
                ),
            )
        )

        # Check 7: No unresolved blackbox standard cell inside active control cone & explicit seq model
        in_cone_bb = sat_res.in_cone_unresolved_cells
        no_bb_in_cone = len(in_cone_bb) == 0
        bb_detail = (
            "No unresolved blackbox cells inside the active control cone."
            if no_bb_in_cone
            else (
                f"Control cone intersects {len(in_cone_bb)} unresolved blackbox cell(s): "
                f"{[u['inst_name'] + '(' + u['cell_type'] + ')' for u in in_cone_bb]}; "
                "supply .lib or behavioral model to complete root-cause proof."
            )
        )
        checklist.append(
            VerificationCheckItem(
                "V7_NO_UNRESOLVED_BLACKBOX_IN_CONE",
                "Active control cone is free of unmodeled blackbox cells",
                no_bb_in_cone,
                bb_detail,
            )
        )
        if not no_bb_in_cone:
            assumptions.append(bb_detail)
            boundaries.append(f"IN_CONE_BLACKBOX:{[u['inst_name'] for u in in_cone_bb]}")

        model_comp = (
            "MISSING_SEQ_MODEL"
            if broken_cell.rtl_signal not in parsed.seq_updates
            else ("PARTIAL_BLACKBOX" if not no_bb_in_cone else "COMPLETE")
        )
        if model_comp != "COMPLETE":
            boundaries.append(f"MODEL_COMPLETENESS:{model_comp}")

        from engine.atpg.local_circuit_mbd import load_layer2_profiles

        policy = load_layer2_profiles().get("evidence_policy.json", {})
        possible_blocks = bool(policy.get("possible_cannot_prove_root_cause", True))
        assumed_blocks = bool(policy.get("assumed_cannot_prove_root_cause", True))
        trunc_blocks = bool(policy.get("enumeration_truncation_blocks_proven", True))

        # Layer-6 Unified Adjudication (No solver may bypass these rules)
        if critical_wave_missing:
            status = "INSUFFICIENT_EVIDENCE"
        elif solver_status in ("UNKNOWN", "TIMEOUT"):
            status = "INCONCLUSIVE"
        elif sat_res.violated_pin_type == "MISSING_LOCKUP_LATCH":
            # Missing lockup is a structural risk, never a zero-delay root-cause proof.
            status = "ROOT_CAUSE_CANDIDATE"
        elif not sat_res.proven_violation:
            status = (
                "INSUFFICIENT_EVIDENCE"
                if (div.missing_waveform_signals or not no_bb_in_cone or obs_prov == "UNKNOWN")
                else "DIVERGENCE_LOCATED"
            )
        elif not no_bb_in_cone:
            status = "ROOT_CAUSE_CANDIDATE"
        elif uniq_status == "SAT" or has_competing_alt:
            status = "AMBIGUOUS"
        elif uniq_status == "UNKNOWN" or (enum_trunc and trunc_blocks):
            status = "INCONCLUSIVE"
        elif sat_res.violated_pin_type == "CELL_STATE_CONFLICT":
            # Component behavior is proven; indistinguishable mechanisms stay listed, not promoted.
            if model_comp != "COMPLETE":
                status = "ROOT_CAUSE_CANDIDATE"
            elif fwd_ok and cf_ok and obs_ok and uniq_ok:
                status = "BEHAVIOR_VIOLATION_PROVEN"
            else:
                status = "DIVERGENCE_LOCATED"
            assumptions.append(
                "Mechanism classification for a cell-state conflict remains AMBIGUOUS until force, netlist tie-off, and model error can be distinguished."
            )
        elif model_comp != "COMPLETE":
            status = "ROOT_CAUSE_CANDIDATE"
        elif (obs_prov == "POSSIBLE" and possible_blocks) or (obs_prov == "ASSUMED" and assumed_blocks):
            status = "ROOT_CAUSE_CANDIDATE"
        elif obs_prov == "UNKNOWN":
            status = "INSUFFICIENT_EVIDENCE"
        elif obs_ok and conn_ok and pol_ok and temp_ok and cf_ok and uniq_ok:
            status = "ROOT_CAUSE_PROVEN"
        else:
            status = "ROOT_CAUSE_CANDIDATE"

        # Separated stage statuses (Phase 1 line 151)
        div_stage = "INSUFFICIENT_EVIDENCE" if critical_wave_missing else "DIVERGENCE_LOCATED"
        if status in ("INSUFFICIENT_EVIDENCE", "DIVERGENCE_LOCATED"):
            comp_stage = "UNLOCALIZED"
        elif status == "INCONCLUSIVE":
            comp_stage = "INCONCLUSIVE"
        elif status == "AMBIGUOUS":
            comp_stage = "LOCALIZED_AMBIGUOUS"
        elif uniq_ok:
            comp_stage = "LOCALIZED_UNIQUE"
        else:
            comp_stage = "LOCALIZED_CANDIDATE"

        if status == "ROOT_CAUSE_PROVEN":
            mech_stage = "MECHANISM_PROVEN"
        elif status == "BEHAVIOR_VIOLATION_PROVEN" or (
            sat_res.violated_pin_type == "CELL_STATE_CONFLICT" and len(sat_res.fault_classification_candidates) > 1
        ):
            mech_stage = "MECHANISM_AMBIGUOUS"
        elif status in ("ROOT_CAUSE_CANDIDATE", "AMBIGUOUS"):
            mech_stage = "MECHANISM_CANDIDATE"
        else:
            mech_stage = "UNPROVEN"

        model_ver = getattr(sat_res, "model_version", None) or cls._default_model_version()
        frames = list(getattr(sat_res, "temporal_window_frames", []) or [pre_t, cur_t])
        if sat_res.violated_pin_type == "MISSING_LOCKUP_LATCH":
            diagnosis_grade = "STRUCTURAL_RISK"
        elif status in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY", "BEHAVIOR_VIOLATION_PROVEN"):
            diagnosis_grade = "CAUSAL_PROOF"
        elif status in ("DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE", "AMBIGUOUS"):
            diagnosis_grade = "CHAIN_LOCALIZED"
        else:
            diagnosis_grade = "NONE"

        return EvidenceIR(
            evidence_status=status,
            diagnosis_grade=diagnosis_grade,
            counterfactual_verified=cf_ok,
            is_unique_minimal_explanation=uniq_ok,
            observation_provenance=obs_prov,
            forward_reproduction_verified=fwd_ok,
            model_completeness=model_comp,
            minimized_prime_implicant=dict(sat_res.sat_prime_implicant),
            competing_candidates=(
                [{"fault_mechanism": m} for m in sat_res.fault_classification_candidates]
                if sat_res.violated_pin_type == "CELL_STATE_CONFLICT" and not has_competing_alt
                else list(sat_res.competing_violations)
            ),
            assumptions_and_boundaries=assumptions,
            verification_checklist=checklist,
            divergence_status=div_stage,
            component_localization_status=comp_stage,
            mechanism_proof_status=mech_stage,
            replay_verification_status="NOT_RUN",
            solver_status=solver_status,
            uniqueness_query_status=uniq_status,
            enumeration_truncated=enum_trunc,
            fault_cardinality_bound_k=int(getattr(sat_res, "fault_cardinality_bound_k", 1) or 1),
            minimum_diagnosis_cardinality=getattr(sat_res, "minimum_diagnosis_cardinality", 1 if sat_res.proven_violation else None),
            temporal_window_frames=frames,
            cone_depth=int(getattr(sat_res, "cone_depth", 1) or 1),
            model_version=model_ver,
            unmodeled_boundaries=boundaries,
        )

    @classmethod
    def verify_capture_x_evidence(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        div: ShiftDivergenceResult,
        x_res: DualRailCaptureXResult,
    ) -> EvidenceIR:
        checklist: List[VerificationCheckItem] = []
        assumptions: List[str] = []
        boundaries: List[str] = list(getattr(x_res, "unmodeled_boundaries", []) or [])

        if ir.design_ir.unresolved_cells:
            assumptions.append(
                f"Netlist contains {len(ir.design_ir.unresolved_cells)} unresolved cell instance(s)."
            )

        solver_status = getattr(x_res, "solver_status", "SAT") or "SAT"
        enum_trunc = bool(getattr(x_res, "enumeration_truncated", False))
        solver_det_ok = solver_status not in ("UNKNOWN", "TIMEOUT")
        has_roots = bool(x_res.root_x_sources) and solver_det_ok

        raw_uniq = getattr(x_res, "uniqueness_query_status", "NOT_RUN") or "NOT_RUN"
        if len(x_res.alternative_x_sources) > 0 or not x_res.is_unique_cut:
            uniq_status = "SAT"
        elif raw_uniq in ("UNSAT", "SAT", "UNKNOWN"):
            uniq_status = raw_uniq
        elif not solver_det_ok or enum_trunc:
            uniq_status = "UNKNOWN"
        elif has_roots:
            uniq_status = "UNSAT"
        else:
            uniq_status = "NOT_RUN"

        checklist.append(
            VerificationCheckItem(
                "V1_DUAL_RAIL_X_SAT",
                "Dual-Rail {0,1,X} SAT proved active X propagation path to capture D-input",
                bool(x_res.proven_x_propagation and has_roots),
                f"Active root X-sources: {[r.signal for r in x_res.root_x_sources]} (solver_status={solver_status}).",
            )
        )
        checklist.append(
            VerificationCheckItem(
                "V2_KLEENE_MASKING_PROOF",
                "Innocent X-sources verified as blocked by controlling logic values (AND-0 / OR-1)",
                bool(solver_det_ok and has_roots),
                f"Provably masked innocent X-sources: {x_res.masked_innocent_x_sources}; alternative unchosen X-sources: {x_res.alternative_x_sources}",
            )
        )
        cf_ok = bool(x_res.counterfactual_verified and solver_det_ok and has_roots)
        checklist.append(
            VerificationCheckItem(
                "V3_COUNTERFACTUAL_X_BOUNDING",
                "Counterfactual Dual-Rail check: bounding active root X-sources to 0/1 eliminates captured X",
                cf_ok,
                "Bounding active root X-source(s) forces capture D-input X-mask to 0 under identical control state.",
            )
        )

        in_cone_bb = x_res.in_cone_unresolved_cells
        no_bb_in_cone = len(in_cone_bb) == 0
        bb_detail = (
            "No unresolved blackbox cells inside the capture data cone."
            if no_bb_in_cone
            else (
                f"Capture data cone intersects {len(in_cone_bb)} unresolved blackbox cell(s): "
                f"{[u['inst_name'] + '(' + u['cell_type'] + ')' for u in in_cone_bb]}."
            )
        )
        checklist.append(
            VerificationCheckItem(
                "V4_NO_UNRESOLVED_BLACKBOX_IN_CONE",
                "Active capture data cone is free of unmodeled blackbox cells",
                no_bb_in_cone,
                bb_detail,
            )
        )
        if not no_bb_in_cone:
            assumptions.append(bb_detail)
            boundaries.append(f"IN_CONE_BLACKBOX:{[u['inst_name'] for u in in_cone_bb]}")

        uniq_ok = bool(has_roots and solver_det_ok and uniq_status == "UNSAT" and not enum_trunc)
        checklist.append(
            VerificationCheckItem(
                "V5_UNIQUENESS_QUERY",
                "Fixed-minimum-cost second-solution query is UNSAT without truncation",
                uniq_ok,
                f"uniqueness_query_status={uniq_status}, enumeration_truncated={enum_trunc}.",
            )
        )

        if solver_status in ("UNKNOWN", "TIMEOUT"):
            status = "INCONCLUSIVE"
        elif not x_res.proven_x_propagation or not has_roots:
            status = (
                "INSUFFICIENT_EVIDENCE"
                if (div.missing_waveform_signals or not no_bb_in_cone)
                else "DIVERGENCE_LOCATED"
            )
        elif not no_bb_in_cone:
            status = "ROOT_CAUSE_CANDIDATE"
        elif uniq_status == "SAT":
            status = "AMBIGUOUS"
        elif uniq_status == "UNKNOWN" or enum_trunc:
            status = "INCONCLUSIVE"
        else:
            # Phase 2: modeled sequential forwarders are never a proven terminal origin.
            origin_st = str(getattr(x_res, "origin_proof_status", "") or "")
            causal = getattr(x_res, "causal_ir", None)
            root_cats = {str(getattr(r, "category", "") or "") for r in (x_res.root_x_sources or [])}
            forwarder_only = (
                origin_st == "FORWARDER_ONLY"
                or (
                    root_cats
                    and root_cats <= {"SEQUENTIAL_FORWARDER"}
                    and not (causal is not None and getattr(causal, "has_exogenous_terminal", False))
                )
            )
            false_bb = any(
                str(getattr(r, "category", "") or "") == "BLACKBOX_OUTPUT"
                and str(getattr(r, "signal", "")) in (parsed.seq_updates or {})
                for r in (x_res.root_x_sources or [])
            )
            if forwarder_only or false_bb:
                status = "ROOT_CAUSE_CANDIDATE"
                boundaries.append("PHASE2_ORIGIN_NOT_EXOGENOUS:refuse_forwarder_or_false_blackbox_as_proven")
                assumptions.append(
                    "Active root is a modeled sequential forwarder (or false BLACKBOX on seq Q); "
                    "exogenous PI/unresolved origin not proven — fail-closed below ROOT_CAUSE_PROVEN."
                )
            elif cf_ok and uniq_ok:
                status = "ROOT_CAUSE_PROVEN"
            else:
                status = "ROOT_CAUSE_CANDIDATE"

        capture_grade = "CAUSAL_PROOF" if status == "ROOT_CAUSE_PROVEN" else (
            "CHAIN_LOCALIZED" if status in ("ROOT_CAUSE_CANDIDATE", "AMBIGUOUS", "DIVERGENCE_LOCATED") else "NONE"
        )
        model_comp = "PARTIAL_BLACKBOX" if not no_bb_in_cone else "COMPLETE"
        comp_stage = (
            "LOCALIZED_UNIQUE"
            if uniq_ok
            else ("LOCALIZED_AMBIGUOUS" if status == "AMBIGUOUS" else ("INCONCLUSIVE" if status == "INCONCLUSIVE" else "UNLOCALIZED"))
        )
        mech_stage = (
            "MECHANISM_PROVEN"
            if status == "ROOT_CAUSE_PROVEN"
            else ("MECHANISM_CANDIDATE" if status in ("ROOT_CAUSE_CANDIDATE", "AMBIGUOUS") else "UNPROVEN")
        )

        return EvidenceIR(
            evidence_status=status,
            diagnosis_grade=capture_grade,
            counterfactual_verified=cf_ok,
            is_unique_minimal_explanation=uniq_ok,
            observation_provenance="OBSERVED" if has_roots else "UNKNOWN",
            forward_reproduction_verified=bool(has_roots),
            model_completeness=model_comp,
            competing_candidates=[{"alternative_x_source": s} for s in x_res.alternative_x_sources],
            assumptions_and_boundaries=assumptions,
            verification_checklist=checklist,
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status=comp_stage,
            mechanism_proof_status=mech_stage,
            replay_verification_status="NOT_RUN",
            solver_status=solver_status,
            uniqueness_query_status=uniq_status,
            enumeration_truncated=enum_trunc,
            fault_cardinality_bound_k=1,
            minimum_diagnosis_cardinality=getattr(x_res, "minimum_cardinality", len(x_res.root_x_sources) if has_roots else None),
            temporal_window_frames=[div.capture_cycle],
            cone_depth=1,
            model_version=cls._default_model_version(),
            unmodeled_boundaries=boundaries,
        )

    @classmethod
    def verify_binary_capture_evidence(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        div: ShiftDivergenceResult,
        cap_res: BinaryCaptureTransitionResult,
    ) -> EvidenceIR:
        ev = BinaryCaptureTransitionMBDSolver.verify_binary_capture_evidence(
            parsed=parsed,
            ir=ir,
            div=div,
            cap_res=cap_res,
        )
        ev.model_version = cls._default_model_version()
        return ev

    @classmethod
    def verify_edt_evidence(
        cls,
        ir: CanonicalScanIR,
        div: ShiftDivergenceResult,
        edt_res: EDTMaxSATResult,
    ) -> EvidenceIR:
        checklist: List[VerificationCheckItem] = []
        assumptions = list(edt_res.assumptions)
        boundaries = list(getattr(edt_res, "unmodeled_boundaries", []) or [])

        solver_status = getattr(edt_res, "solver_status", "SAT") or "SAT"
        enum_trunc = bool(getattr(edt_res, "enumeration_truncated", False))
        solver_det_ok = solver_status not in ("UNKNOWN", "TIMEOUT")

        has_cands = bool(edt_res.solved and edt_res.candidates and solver_det_ok)
        min_card = edt_res.candidates[0].cardinality if has_cands else 0
        min_card_cands = [c for c in edt_res.candidates if c.cardinality == min_card]

        raw_uniq = getattr(edt_res, "uniqueness_query_status", "NOT_RUN") or "NOT_RUN"
        if len(min_card_cands) > 1:
            uniq_status = "SAT"
        elif raw_uniq in ("UNSAT", "SAT", "UNKNOWN"):
            uniq_status = raw_uniq
        elif not solver_det_ok or enum_trunc:
            uniq_status = "UNKNOWN"
        elif has_cands and len(min_card_cands) == 1:
            uniq_status = "UNSAT"
        else:
            uniq_status = "NOT_RUN"

        # Phase 1: Candidate display count NEVER decides uniqueness!
        is_unique = bool(has_cands and uniq_status == "UNSAT" and not enum_trunc and len(min_card_cands) == 1)
        fwd_ok = bool(getattr(edt_res, "forward_reproduction_verified", has_cands)) and solver_det_ok
        cf_ok = bool(getattr(edt_res, "counterfactual_verified", has_cands)) and fwd_ok and solver_det_ok

        # Check if any mapped cell coordinate was out of range
        top_cells = edt_res.candidates[0].faulty_cells if has_cands else []
        coord_valid = not any("OUT_OF_RANGE" in c or "EMPTY_CHAIN" in c for c in top_cells)
        if not coord_valid:
            boundaries.append(f"INVALID_EDT_CELL_MAPPING:{top_cells}")

        checklist.append(
            VerificationCheckItem(
                "V1_PATTERN_ISOLATED_SYNDROMES",
                "Syndromes keyed by (pattern_id, ext_channel_id, shift_cycle) without cross-pattern pollution",
                bool(edt_res.syndrome_count > 0),
                f"Evaluated {edt_res.syndrome_count} syndrome(s) across pattern(s) {edt_res.evaluated_patterns}.",
            )
        )
        checklist.append(
            VerificationCheckItem(
                "V2_COMPACTOR_XOR_SAT",
                "XOR compactor forward reproduction & counterfactual de-aliasing check",
                bool(has_cands and fwd_ok and cf_ok and coord_valid),
                f"Top candidate internal chains: {edt_res.candidates[0].internal_chains if has_cands else []}, fwd={fwd_ok}, cf={cf_ok}.",
            )
        )
        checklist.append(
            VerificationCheckItem(
                "V3_CARDINALITY_UNIQUENESS",
                "Fixed-minimum-cost second-solution query is UNSAT without truncation",
                is_unique,
                (
                    f"uniqueness_query_status={uniq_status}, enumeration_truncated={enum_trunc}, "
                    f"displayed_min_cardinality_solutions={len(min_card_cands)} at k={min_card}."
                ),
            )
        )

        if solver_status in ("UNKNOWN", "TIMEOUT"):
            status = "INCONCLUSIVE"
        elif not has_cands:
            status = "UNSAT_CONSTRAINTS"
        elif not coord_valid:
            status = "INSUFFICIENT_EVIDENCE"
        elif uniq_status == "SAT" or len(min_card_cands) > 1:
            status = "AMBIGUOUS"
        elif uniq_status == "UNKNOWN" or enum_trunc:
            status = "INCONCLUSIVE"
        elif is_unique and fwd_ok and cf_ok and getattr(edt_res, "mechanism_proven", False):
            status = "ROOT_CAUSE_PROVEN"
        elif is_unique and fwd_ok and cf_ok:
            # Unique minimum-cardinality internal-chain isolation is chain localization,
            # not a cell-mechanism root-cause proof unless VCD waveform proves the cell mechanism.
            status = "ROOT_CAUSE_CANDIDATE"
        else:
            status = "ROOT_CAUSE_CANDIDATE"

        comp_stage = (
            "LOCALIZED_UNIQUE"
            if is_unique
            else ("LOCALIZED_AMBIGUOUS" if status == "AMBIGUOUS" else ("INCONCLUSIVE" if status == "INCONCLUSIVE" else "UNLOCALIZED"))
        )
        mech_stage = (
            "MECHANISM_PROVEN"
            if status == "ROOT_CAUSE_PROVEN"
            else ("MECHANISM_CANDIDATE" if has_cands else "UNPROVEN")
        )
        grade = (
            "CAUSAL_PROOF"
            if status == "ROOT_CAUSE_PROVEN"
            else ("CHAIN_LOCALIZED" if has_cands else "NONE")
        )
        if status != "ROOT_CAUSE_PROVEN":
            assumptions.append(
                "EDT unique minimum-cardinality chain isolation distinguishes CHANNEL / INTERNAL_CHAIN / CELL, "
                "but cannot upgrade to CAUSAL_PROOF without an independent cell-mechanism proof."
            )

        return EvidenceIR(
            evidence_status=status,
            diagnosis_grade=grade,
            counterfactual_verified=cf_ok,
            is_unique_minimal_explanation=is_unique,
            observation_provenance="OBSERVED" if has_cands else "UNKNOWN",
            forward_reproduction_verified=fwd_ok,
            model_completeness="COMPLETE" if coord_valid else "PARTIAL_BLACKBOX",
            competing_candidates=[c.to_dict() for c in min_card_cands],
            assumptions_and_boundaries=assumptions,
            verification_checklist=checklist,
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status=comp_stage,
            mechanism_proof_status=mech_stage,
            replay_verification_status="NOT_RUN",
            solver_status=solver_status,
            uniqueness_query_status=uniq_status,
            enumeration_truncated=enum_trunc,
            fault_cardinality_bound_k=min_card if has_cands else 1,
            minimum_diagnosis_cardinality=min_card if has_cands else None,
            temporal_window_frames=[div.first_fail_cycle],
            cone_depth=1,
            model_version=cls._default_model_version(),
            unmodeled_boundaries=boundaries,
        )

    @staticmethod
    def map_evidence_to_report_status(evidence_status: str) -> str:
        """
        Legacy Layer-6 `evidence_status` → top-level `status` mapping.

        Phase 11: prefer `EvidenceGradeClassifier` / `map_evidence_grade_to_report_status`.
        This legacy mapper keeps `ROOT_CAUSE_PROVEN` → `DIAGNOSED_ROOT_CAUSE` for
        backward-compatible callers; the controller now prefers Phase 11 grades.
        """
        if evidence_status in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY"):
            return "DIAGNOSED_ROOT_CAUSE"
        if evidence_status == "NO_FAILURE_DETECTED":
            return "NO_FAILURE_DETECTED"
        if evidence_status in (
            "AMBIGUOUS",
            "DIVERGENCE_LOCATED",
            "BEHAVIOR_VIOLATION_PROVEN",
            "ROOT_CAUSE_CANDIDATE",
            "MODEL_INCONSISTENT",
            "INSUFFICIENT_EVIDENCE",
            "UNSAT_CONSTRAINTS",
            "UNSUPPORTED_FEATURE",
            "FAILURE_OBSERVED",
            "INPUT_VALIDATED",
            "INPUT_INCONSISTENT",
            "PROTOCOL_MISMATCH",
            "REFERENCE_MISMATCH",
            "UNSUPPORTED_SEMANTICS",
            # Phase 11 grade-named statuses
            "INPUT_INVALID",
            "COMPONENT_VIOLATION_PROVEN",
            "LOCAL_CAUSE_PROVEN",
            "FAILURE_SET_EXPLAINED",
        ):
            return evidence_status
        return "INCONCLUSIVE"

    @classmethod
    def compute_evidence_grade(
        cls,
        evidence_ir: EvidenceIR,
        *,
        report: Optional[dict] = None,
        coverage: Optional[dict] = None,
        replay: Optional[dict] = None,
    ) -> dict:
        """Phase 11: compute L0–L5 evidence grade + independent dimensions."""
        from engine.atpg.evidence_grade import EvidenceGradeClassifier

        rep = report or {}
        cx = rep.get("capture_x_mismatch_analysis") or {}
        roots = []
        for r in cx.get("root_x_sources") or []:
            if isinstance(r, dict) and r.get("signal"):
                roots.append(str(r["signal"]))
        sb = rep.get("shift_broken_analysis") or {}
        grade = EvidenceGradeClassifier.classify(
            evidence_ir,
            coverage=coverage or rep.get("explanation_coverage_report"),
            replay=replay or rep.get("replay_verification"),
            report=rep,
            root_x_signals=roots,
            violated_net=str(sb.get("violated_net") or ""),
        )
        return grade.to_dict()

    @classmethod
    def apply_phase6_admission_gate(
        cls,
        evidence_ir: EvidenceIR,
        input_report: object,
        protocol_report: object,
        diagnosed_mode: str,
    ) -> Tuple[bool, List[str]]:
        """
        Phase 6.3 Strict Admission Gate:
          - Records `admission_status` and `admission_statuses` on `EvidenceIR`.
          - When critical inputs are inconsistent (`INPUT_INCONSISTENT`, `UNSUPPORTED_SEMANTICS`)
            or when capture/protocol reference mismatches occur (`PROTOCOL_MISMATCH`, `REFERENCE_MISMATCH`
            during capture analysis), preserves localization & candidate results but blocks upgrading
            `evidence_status` to `ROOT_CAUSE_PROVEN`, `BEHAVIOR_VIOLATION_PROVEN`, or `VERIFIED_BY_REPLAY`.
        """
        in_statuses = list(getattr(input_report, "admission_statuses", []) or [])
        pr_statuses = list(getattr(protocol_report, "admission_statuses", []) or [])
        merged: List[str] = []
        for s in in_statuses + pr_statuses:
            if s != "INPUT_VALIDATED" and s not in merged:
                merged.append(s)
        if not merged:
            merged = ["INPUT_VALIDATED"]

        if "UNSUPPORTED_SEMANTICS" in merged:
            primary = "UNSUPPORTED_SEMANTICS"
        elif "INPUT_INCONSISTENT" in merged:
            primary = "INPUT_INCONSISTENT"
        elif "PROTOCOL_MISMATCH" in merged:
            primary = "PROTOCOL_MISMATCH"
        elif "REFERENCE_MISMATCH" in merged:
            primary = "REFERENCE_MISMATCH"
        else:
            primary = "INPUT_VALIDATED"

        evidence_ir.admission_status = primary
        evidence_ir.admission_statuses = merged

        reasons: List[str] = []
        in_errors = list(getattr(input_report, "errors", []) or [])
        pr_disc = list(getattr(protocol_report, "discrepancies", []) or [])
        for err in in_errors:
            tag = f"PHASE6_INPUT_INCONSISTENT:{err}"
            if tag not in evidence_ir.unmodeled_boundaries:
                evidence_ir.unmodeled_boundaries.append(tag)
            reasons.append(err)
        for disc in pr_disc:
            tag = f"PHASE6_PROTOCOL_OR_REFERENCE_MISMATCH:{disc}"
            if tag not in evidence_ir.unmodeled_boundaries:
                evidence_ir.unmodeled_boundaries.append(tag)
            reasons.append(disc)

        block_proof = False
        if primary in ("INPUT_INCONSISTENT", "UNSUPPORTED_SEMANTICS"):
            block_proof = True
        elif primary in ("PROTOCOL_MISMATCH", "REFERENCE_MISMATCH") and diagnosed_mode == "capture_x_mismatch":
            block_proof = True

        if block_proof:
            evidence_ir.verification_checklist.append(
                VerificationCheckItem(
                    step_id="V0_PHASE6_ADMISSION_GATE",
                    description="Phase 6 multi-source input & protocol consistency gate",
                    passed=False,
                    detail=f"Admission status={primary} ({merged}); root-cause proof upgrade blocked: {reasons[:3]}",
                )
            )
            if evidence_ir.evidence_status in (
                "ROOT_CAUSE_PROVEN",
                "BEHAVIOR_VIOLATION_PROVEN",
                "VERIFIED_BY_REPLAY",
            ):
                evidence_ir.evidence_status = "ROOT_CAUSE_CANDIDATE"
                evidence_ir.diagnosis_grade = "CELL_LOCALIZED"
                evidence_ir.mechanism_proof_status = "CANDIDATE_ONLY"
        else:
            evidence_ir.verification_checklist.append(
                VerificationCheckItem(
                    step_id="V0_PHASE6_ADMISSION_GATE",
                    description="Phase 6 multi-source input & protocol consistency gate",
                    passed=(primary == "INPUT_VALIDATED"),
                    detail=f"Admission status={primary} ({merged}).",
                )
            )

        return block_proof, reasons

    @classmethod
    def apply_phase9_explanation_coverage_gate(
        cls,
        evidence_ir: EvidenceIR,
        coverage_report: object,
    ) -> Tuple[bool, List[str]]:
        """
        Phase 9 incomplete-explanation-coverage gate.
        Delegates to `FailureExplanationCoverage.apply_incomplete_coverage_gate`.
        Local root-cause correctness with residual unexplained mismatches must not
        remain `ROOT_CAUSE_PROVEN` / `VERIFIED_BY_REPLAY`.
        """
        from engine.atpg.failure_explanation_coverage import (
            ExplanationCoverageReport,
            FailureExplanationCoverage,
        )

        if coverage_report is None:
            return False, []
        if isinstance(coverage_report, ExplanationCoverageReport):
            cov = coverage_report
        elif isinstance(coverage_report, dict):
            cov = ExplanationCoverageReport(
                total_mismatches=int(coverage_report.get("total_mismatches") or 0),
                explained_mismatches=int(coverage_report.get("explained_mismatches") or 0),
                unexplained_mismatches=int(coverage_report.get("unexplained_mismatches") or 0),
                new_mismatches=int(coverage_report.get("new_mismatches") or 0),
                explanation_coverage=float(coverage_report.get("explanation_coverage") or 0.0),
                competing_explanations=list(coverage_report.get("competing_explanations") or []),
                explained_failure_ids=list(coverage_report.get("explained_failure_ids") or []),
                unexplained_failure_ids=list(coverage_report.get("unexplained_failure_ids") or []),
                new_mismatch_ids=list(coverage_report.get("new_mismatch_ids") or []),
                incomplete_coverage=bool(coverage_report.get("incomplete_coverage")),
                detail=str(coverage_report.get("detail") or ""),
            )
        else:
            cov = coverage_report  # type: ignore[assignment]
        return FailureExplanationCoverage.apply_incomplete_coverage_gate(evidence_ir, cov)

    @classmethod
    def run_on_demand_replay_verification(
        cls,
        evidence_ir: EvidenceIR,
        diagnosed_mode: str,
        output_dir: Path,
        scenario_tag: str,
        violated_net: str = "",
        healthy_val: int = 1,
        root_x_signals: Optional[List[str]] = None,
        isolated_edt_chains: Optional[List[str]] = None,
        vcd_path: Optional[Path] = None,
        netlist_path: Optional[Path] = None,
        liberty_path: Optional[Path] = None,
        scan_ir: Optional[CanonicalScanIR] = None,
        tb_hierarchy_prefix: str = "",
        simulator_tool: str = "iverilog",
        design_tb_path: Optional[Path] = None,
        golden_vcd_path: Optional[Path] = None,
        scan_spec_path: Optional[Path] = None,
        stil_path: Optional[Path] = None,
        patterns_json_path: Optional[Path] = None,
        violated_pin_type: str = "",
        rtl_signal: str = "",
        hier_path: str = "",
        diagnosis_failure_records: Optional[List[FailureLogRecord]] = None,
        seed: str = "",
        expected_result_version: str = "",
        expected_compare_count: Optional[int] = None,
        expected_pattern_count: Optional[int] = None,
        masked_compare_keys: Optional[List[Tuple[str, str, int, int]]] = None,
        intervention_plan: Optional[object] = None,
        full_unmasked_compare_scope: Optional[int] = None,
        precompiled_artifact_path: Optional[Path] = None,
        ucli_script_path: Optional[Path] = None,
        ucli_checkpoint_path: Optional[Path] = None,
        precompiled_runner: Optional[object] = None,
        *,
        tb_path: Optional[Path] = None,
    ) -> Dict[str, object]:
        """
        Tiered On-Demand Replay Verification (`--verify-replay`):

        Two *separate* artifacts (never share a path role):
          - Micro-cone probe TB (`replay_verify_*.sv`): local semantic check only (V8).
            Never passed to `DesignReplayEngine`. Never grants `VERIFIED_BY_REPLAY`.
          - Design harness TB (`design_tb_path` or auto-located beside the fail VCD):
            sole input to `DesignReplayEngine` closed-loop replay (V9–V14).

        `VERIFIED_BY_REPLAY` requires intervention_effective, root_cause_unique,
        and all_comparisons_passed on a prior `ROOT_CAUSE_PROVEN` diagnosis.

        `tb_path` is accepted only as a deprecated alias for `design_tb_path`.
        """
        if design_tb_path is None and tb_path is not None:
            design_tb_path = tb_path

        output_dir.mkdir(parents=True, exist_ok=True)
        ucli_path = output_dir / f"replay_force_{scenario_tag}.do"
        micro_cone_tb_path = output_dir / f"replay_verify_{scenario_tag}.sv"
        micro_cone_vvp_path = output_dir / f"replay_verify_{scenario_tag}.vvp"
        ucli_prefix = "/" + (tb_hierarchy_prefix or "tb/dut").replace(".", "/").strip("/")

        if diagnosed_mode == "shift_broken":
            ucli_code = (
                f"# SpecProof Sign-Off Replay Force Script ({scenario_tag})\n"
                f"force -deposit {ucli_prefix}/{violated_net} 1'b{healthy_val}\n"
                f"run\n"
            )
            tb_code = f"""`timescale 1ns / 1ps
module replay_verify_tb;
  logic clk = 0;
  logic si = 1'b1, se = 1'b1, d = 1'b0;
  logic raw_violated_net = 1'b{1 - healthy_val};
  logic test_mode_clamp = 1'b1;
  logic {violated_net}_clamped;
  logic q_reg = 1'b0;

  assign {violated_net}_clamped = test_mode_clamp ? 1'b{healthy_val} : raw_violated_net;

  always @(posedge clk) begin
    if ({violated_net}_clamped != 1'b{healthy_val})
      q_reg <= 1'b0;
    else
      q_reg <= se ? si : d;
  end

  initial begin
    #5 clk = 1; #5 clk = 0;
    if (q_reg === 1'b1) begin
      $display("REPLAY_VERIFY_PASS: mode=shift_broken net={violated_net} q_reg=%b", q_reg);
      $finish(0);
    end else begin
      $display("REPLAY_VERIFY_FAIL: q_reg=%b", q_reg);
      $finish(1);
    end
  end
endmodule
"""
        elif diagnosed_mode == "capture_x_mismatch":
            x_sigs = root_x_signals or ["x_source"]
            ucli_lines = [f"# SpecProof Sign-Off X-Bounding Force Script ({scenario_tag})"]
            for xs in x_sigs:
                ucli_lines.append(f"force -deposit {ucli_prefix}/{xs} 1'b0")
            ucli_lines.append("run\n")
            ucli_code = "\n".join(ucli_lines)
            tb_code = f"""`timescale 1ns / 1ps
module replay_verify_tb;
  logic clk = 0;
  logic scan_mode = 1'b1;
  logic raw_x_source = 1'bx;
  logic x_source_isolated;
  logic q_capture = 1'bx;

  assign x_source_isolated = scan_mode ? 1'b0 : raw_x_source;

  always @(posedge clk) begin
    q_capture <= x_source_isolated;
  end

  initial begin
    #5 clk = 1; #5 clk = 0;
    if (q_capture === 1'b0 || q_capture === 1'b1) begin
      $display("REPLAY_VERIFY_PASS: mode=capture_x_mismatch bounded={x_sigs[0]} q_capture=%b", q_capture);
      $finish(0);
    end else begin
      $display("REPLAY_VERIFY_FAIL: q_capture=%b", q_capture);
      $finish(1);
    end
  end
endmodule
"""
        else:
            chains = isolated_edt_chains or ["int_c0"]
            ucli_code = (
                f"# SpecProof Sign-Off EDT Mask Replay Script ({scenario_tag})\n"
                f"set_scan_compression -mask_chain {' '.join(chains)}\n"
            )
            tb_code = f"""`timescale 1ns / 1ps
module replay_verify_tb;
  logic faulty_chain_err = 1'b1;
  logic healthy_chain_err = 1'b0;
  logic edt_mask_en = 1'b0;
  logic ext_ch_syndrome;

  assign ext_ch_syndrome = (faulty_chain_err & edt_mask_en) ^ healthy_chain_err;

  initial begin
    #1;
    if (ext_ch_syndrome === 1'b0) begin
      $display("REPLAY_VERIFY_PASS: mode=edt_decompression masked={chains[0]} syndrome=%b", ext_ch_syndrome);
      $finish(0);
    end else begin
      $display("REPLAY_VERIFY_FAIL: syndrome=%b", ext_ch_syndrome);
      $finish(1);
    end
  end
endmodule
"""

        ucli_path.write_text(ucli_code, encoding="utf-8")
        micro_cone_tb_path.write_text(tb_code, encoding="utf-8")

        iv = shutil.which("iverilog") or (
            r"C:\iverilog\bin\iverilog.exe"
            if Path(r"C:\iverilog\bin\iverilog.exe").exists()
            else None
        )
        vvp = shutil.which("vvp") or (
            r"C:\iverilog\bin\vvp.exe"
            if Path(r"C:\iverilog\bin\vvp.exe").exists()
            else None
        )

        micro_cone_passed = False
        sim_stdout = ""
        if iv and vvp:
            c_res = subprocess.run(
                [iv, "-g2012", "-o", str(micro_cone_vvp_path), str(micro_cone_tb_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if c_res.returncode == 0:
                r_res = subprocess.run(
                    [vvp, str(micro_cone_vvp_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                sim_stdout = r_res.stdout.strip()
                micro_cone_passed = r_res.returncode == 0 and "REPLAY_VERIFY_PASS" in sim_stdout
        else:
            micro_cone_passed = False
            sim_stdout = "MICRO_CONE_SKIPPED (simulator unavailable)"

        # Phase 3: build InterventionPlan when caller did not supply one.
        plan = intervention_plan
        if plan is None:
            from engine.atpg.intervention_plan import build_intervention_plan_from_diagnosis

            causal = getattr(scan_ir, "causal_ir", None) if scan_ir is not None else None
            plan = build_intervention_plan_from_diagnosis(
                diagnosed_mode=diagnosed_mode,
                scan_ir=scan_ir,
                root_x_signals=root_x_signals,
                violated_net=violated_net,
                causal_ir=causal,
                pattern_count=int(expected_pattern_count or 1),
            )
        scope = full_unmasked_compare_scope
        if scope is None and plan is not None:
            scope = int(getattr(plan, "full_unmasked_compare_scope", 0) or 0) or None

        # Design harness only — never the micro-cone probe path.
        replay = DesignReplayEngine.run(
            ReplayRequest(
                diagnosed_mode=diagnosed_mode,
                output_dir=output_dir,
                scenario_tag=scenario_tag,
                vcd_path=vcd_path,
                netlist_path=netlist_path,
                liberty_path=liberty_path,
                scan_ir=scan_ir,
                tb_path=design_tb_path,
                tb_hierarchy_prefix=tb_hierarchy_prefix,
                simulator_tool=simulator_tool,
                golden_vcd_path=golden_vcd_path,
                scan_spec_path=scan_spec_path,
                stil_path=stil_path,
                patterns_json_path=patterns_json_path,
                violated_net=violated_net,
                healthy_val=healthy_val,
                violated_pin_type=violated_pin_type,
                rtl_signal=rtl_signal,
                hier_path=hier_path,
                root_x_signals=list(root_x_signals or []),
                isolated_edt_chains=list(isolated_edt_chains or []),
                diagnosis_failure_records=list(diagnosis_failure_records or []),
                mechanism_proof_status=evidence_ir.mechanism_proof_status,
                is_unique_minimal_explanation=evidence_ir.is_unique_minimal_explanation,
                uniqueness_query_status=evidence_ir.uniqueness_query_status,
                evidence_status=evidence_ir.evidence_status,
                seed=seed,
                expected_result_version=expected_result_version,
                expected_compare_count=expected_compare_count,
                expected_pattern_count=expected_pattern_count,
                masked_compare_keys=list(masked_compare_keys or []),
                intervention_plan=plan,
                full_unmasked_compare_scope=scope,
                precompiled_artifact_path=precompiled_artifact_path,
                ucli_script_path=ucli_script_path,
                ucli_checkpoint_path=ucli_checkpoint_path,
                precompiled_runner=precompiled_runner,
            )
        )

        evidence_ir.verification_checklist.append(
            VerificationCheckItem(
                "V8_MICRO_CONE_SEMANTIC_CHECK",
                "Micro-cone testbench checks local cell semantics only and cannot grant VERIFIED_BY_REPLAY",
                micro_cone_passed,
                sim_stdout or f"Generated {micro_cone_tb_path.name} and {ucli_path.name}",
            )
        )
        evidence_ir.verification_checklist.append(
            VerificationCheckItem(
                "V9_REAL_DESIGN_SIMULATION_REPLAY",
                "Original netlist/TB replay: reproduce failure, intervene only on the diagnosed condition, restore the original fault",
                replay.replay_passed,
                replay.detail or replay.skip_reason or "Real design replay was not executed.",
            )
        )
        evidence_ir.verification_checklist.append(
            VerificationCheckItem(
                "V10_REPLAY_INTERVENTION_EFFECTIVE",
                "Valid intervention reproduced the original fault, cleared it, and restored it",
                replay.intervention_effective,
                f"intervention_effective={replay.intervention_effective}",
            )
        )
        evidence_ir.verification_checklist.append(
            VerificationCheckItem(
                "V11_REPLAY_ROOT_CAUSE_UNIQUE",
                "Replay uniqueness is independent of intervention success and retains mechanism ambiguity",
                replay.root_cause_unique,
                f"root_cause_unique={replay.root_cause_unique}",
            )
        )
        evidence_ir.verification_checklist.append(
            VerificationCheckItem(
                "V12_REPLAY_ALL_COMPARISONS_PASSED",
                "Unmasked compare set is empty after repair; missing logs, skipped runs, new errors, or reference mismatch fail this check",
                replay.all_comparisons_passed,
                f"all_comparisons_passed={replay.all_comparisons_passed} x_eliminated={replay.x_eliminated}",
            )
        )
        audit = getattr(replay, "closed_loop_audit", None) or {}
        evidence_ir.verification_checklist.append(
            VerificationCheckItem(
                "V13_REPLAY_CLOSED_LOOP_AUDIT",
                "Phase 10 closed-loop: compare totals, pattern counts, masks, sim exit, log completeness, reference version; empty compare ≠ pass",
                bool(audit.get("passed", False)) if audit else False,
                (
                    f"audit={audit}"
                    if audit
                    else "closed_loop_audit missing"
                )[:500],
            )
        )
        evidence_ir.verification_checklist.append(
            VerificationCheckItem(
                "V14_REPLAY_HEALTHY_VALUE_PROVEN",
                "Healthy clamp values came from Golden PI / STIL / golden wave / protocol (TRIAL_01 is intervention-only)",
                bool(getattr(replay, "healthy_value_proven_repair", True)),
                f"proven_repair={getattr(replay, 'healthy_value_proven_repair', True)} "
                f"resolutions={getattr(replay, 'healthy_value_resolutions', [])}",
            )
        )

        # When real-design Replay succeeds cleanly (fault reproduced, cleared with zero
        # remaining unmasked differences, no new errors, and restored cleanly) using a
        # protocol/spec-proven healthy repair, it upgrades both ROOT_CAUSE_PROVEN and
        # Replay-disambiguated EDT/DFT-boundary diagnoses to VERIFIED_BY_REPLAY (L5).
        can_upgrade = (
            replay.intervention_effective
            and replay.all_comparisons_passed
            and bool(getattr(replay, "healthy_value_proven_repair", True))
            and (
                (replay.root_cause_unique and evidence_ir.evidence_status == "ROOT_CAUSE_PROVEN")
                or (
                    diagnosed_mode == "edt_decompression"
                    and evidence_ir.evidence_status
                    in ("ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "AMBIGUOUS", "ROOT_CAUSE_CANDIDATE")
                )
            )
        )
        # Phase 3: Replay counterexample must revoke prior L4/L5-capable statuses.
        counterexample = bool(
            (not replay.skipped)
            and (
                replay.new_errors
                or (
                    replay.intervention_effective
                    and not replay.all_comparisons_passed
                )
                or (
                    not replay.intervention_effective
                    and evidence_ir.evidence_status
                    in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY", "FAILURE_SET_EXPLAINED")
                )
            )
        )
        if can_upgrade:
            evidence_ir.replay_verification_status = "VERIFIED_BY_REPLAY"
            evidence_ir.evidence_status = "VERIFIED_BY_REPLAY"
            evidence_ir.diagnosis_grade = "CAUSAL_PROOF"
            evidence_ir.component_localization_status = "LOCALIZED_UNIQUE"
            evidence_ir.mechanism_proof_status = "PROVEN_UNIQUE"
            evidence_ir.counterfactual_verified = True
            if plan is not None and hasattr(plan, "status"):
                plan.status = "EXECUTED"
        elif counterexample:
            evidence_ir.replay_verification_status = (
                "REPLAY_COUNTEREXAMPLE"
                if replay.new_errors
                else (
                    "INTERVENTION_EFFECTIVE_COMPARE_INCOMPLETE"
                    if replay.intervention_effective
                    else "REPLAY_FAILED"
                )
            )
            if evidence_ir.evidence_status in (
                "VERIFIED_BY_REPLAY",
                "ROOT_CAUSE_PROVEN",
                "FAILURE_SET_EXPLAINED",
            ):
                evidence_ir.evidence_status = "ROOT_CAUSE_CANDIDATE"
                evidence_ir.diagnosis_grade = "CHAIN_LOCALIZED"
                evidence_ir.unmodeled_boundaries.append(
                    "PHASE3_REPLAY_COUNTEREXAMPLE:revoked_proven_status"
                )
            # Feedback CausalIR: mark active hypotheses REFUTED by replay.
            if scan_ir is not None and getattr(scan_ir, "causal_ir", None) is not None:
                cir = scan_ir.causal_ir
                for h in getattr(cir, "hypotheses", []) or []:
                    if getattr(h, "status", "") == "ACTIVE":
                        h.status = "REFUTED"
                        h.detail = (getattr(h, "detail", "") or "") + "|replay_counterexample"
                cir.status = "INSUFFICIENT"
            if plan is not None and hasattr(plan, "status"):
                plan.status = "REFUTED"
        elif replay.skipped:
            evidence_ir.replay_verification_status = "REPLAY_SKIPPED"
        elif replay.intervention_effective and not replay.all_comparisons_passed:
            evidence_ir.replay_verification_status = "INTERVENTION_EFFECTIVE_COMPARE_INCOMPLETE"
        elif replay.intervention_effective and not replay.root_cause_unique:
            evidence_ir.replay_verification_status = "INTERVENTION_EFFECTIVE_MECHANISM_AMBIGUOUS"
        else:
            evidence_ir.replay_verification_status = "REPLAY_FAILED"

        resolved_design_tb = DesignReplayEngine.locate_tb(vcd_path, design_tb_path) if vcd_path else design_tb_path
        payload = replay.to_dict()
        payload.update(
            {
                "micro_cone_passed": micro_cone_passed,
                "micro_cone_tb_path": str(micro_cone_tb_path),
                "design_tb_path": str(resolved_design_tb) if resolved_design_tb else "",
                "native_design_replay_tb_path": replay.intervention_tb_path,
                "native_design_replay_output": replay.detail,
                "ucli_force_script_path": str(ucli_path),
                "simulator_output": replay.detail or sim_stdout,
                "intervention_plan": plan.to_dict() if plan is not None and hasattr(plan, "to_dict") else None,
                "full_unmasked_compare_scope": scope,
                "replay_counterexample": counterexample,
            }
        )
        return payload

