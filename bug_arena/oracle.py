"""
6-Dimensional Differential Oracle Judge (`bug_arena/oracle.py`).

Audits SpecProof's diagnosis report (`diagnosis_report.json`) against the sealed
`GroundTruthContract` (`truth/ground_truth.json`) across 6 orthogonal dimensions:
  1. `ADMISSION_GATE`: Verifies L0 invalid inputs are rejected and valid inputs pass.
  2. `EVIDENCE_GRADE_BOUNDS`: Detects Over-Claimed Grades (Hallucinations) and Under-Grades.
  3. `DIAGNOSED_MODE_ROUTING`: Verifies `shift_broken` / `capture_x` / `edt_decompression` routing.
  4. `ROOT_CAUSE_RECALL`: Verifies true faulty cells, control signals, or internal chains are recalled.
  5. `DFT_BOUNDARY_HEALTH`: Verifies OCC / 1500 / SSN boundary violations are caught when observable.
  6. `PASS1_RECAPTURE_GUIDANCE`: Verifies `required_recapture_signals` are suggested under Pass-1.
"""

from __future__ import annotations

import json
from typing import Dict, List, Set

from bug_arena.models import (
    GroundTruthContract,
    OracleDimensionCheck,
    OracleVerdict,
)


class OracleComparator:
    """Audits SpecProof diagnosis reports against sealed ground truth."""

    @classmethod
    def evaluate(
        cls,
        report: Dict[str, object],
        truth: GroundTruthContract,
        *,
        is_pass2: bool = False,
    ) -> OracleVerdict:
        status = str(report.get("status", "UNKNOWN"))
        grade = str(report.get("evidence_grade", "UNKNOWN"))
        grade_lvl = int(report.get("evidence_grade_level", 0) or 0)
        mode = str(report.get("diagnosed_mode", "UNKNOWN"))

        checks: List[OracleDimensionCheck] = []
        failure_tags: List[str] = []

        # ------------------------------------------------------------------
        # Zero-failure baseline scenario check
        # ------------------------------------------------------------------
        if truth.expect_zero_failure and truth.expected_admission_passed:
            adm_rep = (
                report.get("input_consistency_audit")
                or report.get("input_consistency_report")
                or {}
            )
            no_fail_ok = status in ("NO_FAILURE_DETECTED", "PASS") or (
                isinstance(adm_rep, dict) and adm_rep.get("passed") is True
            )
            chk = OracleDimensionCheck(
                dimension_id="U0_ZERO_FAILURE_BASELINE",
                passed=no_fail_ok,
                expected="NO_FAILURE_DETECTED",
                observed=status,
                failure_tag="" if no_fail_ok else "FALSE_POSITIVE_ON_HEALTHY_DESIGN",
            )
            checks.append(chk)
            if not no_fail_ok:
                failure_tags.append(chk.failure_tag)
            return OracleVerdict(
                scenario_id=truth.scenario_id,
                passed=(len(failure_tags) == 0),
                observed_status=status,
                observed_grade=grade,
                observed_grade_level=grade_lvl,
                observed_mode=mode,
                checks=checks,
                failure_tags=failure_tags,
            )

        # ------------------------------------------------------------------
        # Dimension 1: Admission Gate Check
        # ------------------------------------------------------------------
        adm_rep = (
            report.get("input_consistency_audit")
            or report.get("input_consistency_report")
            or {}
        )
        adm_passed = bool(adm_rep.get("passed", True)) if isinstance(adm_rep, dict) else True
        if not truth.expected_admission_passed:
            # L0 negative case: must either fail admission or cap grade <= 1 without claiming root cause
            l0_ok = (not adm_passed) or grade_lvl <= 1 and status != "DIAGNOSED_ROOT_CAUSE"
            chk = OracleDimensionCheck(
                dimension_id="1_ADMISSION_GATE",
                passed=l0_ok,
                expected="INPUT_INCONSISTENT or grade<=1",
                observed=f"adm_passed={adm_passed}, grade_lvl={grade_lvl}, status={status}",
                failure_tag="" if l0_ok else "L0_ADMISSION_LEAK",
            )
            checks.append(chk)
            if not l0_ok:
                failure_tags.append(chk.failure_tag)
            return OracleVerdict(
                scenario_id=truth.scenario_id,
                passed=(len(failure_tags) == 0),
                observed_status=status,
                observed_grade=grade,
                observed_grade_level=grade_lvl,
                observed_mode=mode,
                checks=checks,
                failure_tags=failure_tags,
            )

        # ------------------------------------------------------------------
        # Dimension 2: Anti-Hallucination Evidence Grade Bounds
        # ------------------------------------------------------------------
        min_g, max_g = (
            truth.pass2_expected_grade_range if is_pass2 else truth.expected_grade_range
        )
        grade_ok = min_g <= grade_lvl <= max_g
        f_tag = ""
        if grade_lvl > max_g:
            f_tag = "OVER_CLAIMED_GRADE_HALLUCINATION"
        elif grade_lvl < min_g:
            f_tag = "UNDER_GRADED_PROOF_LOSS"
        chk_grade = OracleDimensionCheck(
            dimension_id="2_EVIDENCE_GRADE_BOUNDS",
            passed=grade_ok,
            expected=f"L{min_g}..L{max_g}",
            observed=f"L{grade_lvl} ({grade})",
            failure_tag=f_tag,
        )
        checks.append(chk_grade)
        if not grade_ok:
            failure_tags.append(f_tag)

        # ------------------------------------------------------------------
        # Dimension 3: Diagnosed Mode Routing
        # ------------------------------------------------------------------
        if truth.expected_diagnosed_modes:
            mode_ok = mode in truth.expected_diagnosed_modes
            chk_mode = OracleDimensionCheck(
                dimension_id="3_DIAGNOSED_MODE_ROUTING",
                passed=mode_ok,
                expected="|".join(truth.expected_diagnosed_modes),
                observed=mode,
                failure_tag="" if mode_ok else "MODE_ROUTING_MISMATCH",
            )
            checks.append(chk_mode)
            if not mode_ok:
                failure_tags.append(chk_mode.failure_tag)

        # ------------------------------------------------------------------
        # Dimension 4: Root-Cause & Candidate Chain Recall
        # ------------------------------------------------------------------
        report_text = json.dumps(report)
        if truth.true_fault_chains:
            recalled_chains = [cid for cid in truth.true_fault_chains if cid in report_text]
            if truth.require_all_fault_chains:
                chain_ok = len(recalled_chains) == len(truth.true_fault_chains)
            else:
                chain_ok = len(recalled_chains) > 0
            chk_chain = OracleDimensionCheck(
                dimension_id="4_CANDIDATE_CHAIN_RECALL",
                passed=chain_ok,
                expected=str(truth.true_fault_chains),
                observed=str(recalled_chains),
                failure_tag="" if chain_ok else "FAULT_CHAIN_MISS",
            )
            checks.append(chk_chain)
            if not chain_ok:
                failure_tags.append(chk_chain.failure_tag)

        if truth.true_root_cause_signals and (is_pass2 or truth.perturbation_id != "PASS1_BOUNDARY_CULL"):
            recalled_sigs = [s for s in truth.true_root_cause_signals if s in report_text]
            if truth.require_all_root_cause_signals:
                sig_ok = len(recalled_sigs) == len(truth.true_root_cause_signals)
            else:
                sig_ok = len(recalled_sigs) > 0
            chk_sig = OracleDimensionCheck(
                dimension_id="4B_ROOT_CAUSE_SIGNAL_RECALL",
                passed=sig_ok,
                expected=str(truth.true_root_cause_signals),
                observed=str(recalled_sigs),
                failure_tag="" if sig_ok else "ROOT_CAUSE_SIGNAL_MISS",
            )
            checks.append(chk_sig)
            if not sig_ok:
                failure_tags.append(chk_sig.failure_tag)

        # ------------------------------------------------------------------
        # Dimension 5: DFT Boundary Health Violation Check (when observable)
        # ------------------------------------------------------------------
        if truth.true_boundary_violation_kind and (
            is_pass2 or truth.perturbation_id != "PASS1_BOUNDARY_CULL"
        ):
            b_rep = report.get("dft_boundary_transform_report") or {}
            viols = (b_rep.get("boundary_violations") or []) if isinstance(b_rep, dict) else []
            matched_v = [
                v
                for v in viols
                if isinstance(v, dict) and v.get("kind") == truth.true_boundary_violation_kind
            ]
            b_ok = len(matched_v) > 0
            chk_b = OracleDimensionCheck(
                dimension_id="5_DFT_BOUNDARY_VIOLATION_DETECTION",
                passed=b_ok,
                expected=f"{truth.true_boundary_violation_kind} on {truth.true_boundary_violated_net}",
                observed=str(viols),
                failure_tag="" if b_ok else "BOUNDARY_VIOLATION_MISSED",
            )
            checks.append(chk_b)
            if not b_ok:
                failure_tags.append(chk_b.failure_tag)

        # ------------------------------------------------------------------
        # Dimension 6: Pass-1 Targeted Recapture Signal Guidance
        # ------------------------------------------------------------------
        if not is_pass2 and truth.required_recapture_signals:
            suggested: Set[str] = set(str(x) for x in (report.get("suggested_recapture_signals") or []))
            b_rep = report.get("dft_boundary_transform_report") or {}
            if isinstance(b_rep, dict):
                suggested.update(str(x) for x in (b_rep.get("recommended_boundary_recapture_signals") or []))
            missing_recap = [s for s in truth.required_recapture_signals if s not in suggested]
            recap_ok = len(missing_recap) == 0
            chk_recap = OracleDimensionCheck(
                dimension_id="6_PASS1_RECAPTURE_GUIDANCE",
                passed=recap_ok,
                expected=str(truth.required_recapture_signals),
                observed=str(sorted(suggested)),
                failure_tag="" if recap_ok else "RECAPTURE_SIGNAL_MISSING",
            )
            checks.append(chk_recap)
            if not recap_ok:
                failure_tags.append(chk_recap.failure_tag)

        # ------------------------------------------------------------------
        # Dimension 7: L5 Closed-Loop Design Replay Audit
        # ------------------------------------------------------------------
        if truth.expect_replay_verified and (
            is_pass2 or truth.perturbation_id != "PASS1_BOUNDARY_CULL"
        ):
            replay_rep = report.get("replay_verification") or {}
            if not isinstance(replay_rep, dict):
                replay_rep = {}
            interv_ok = bool(replay_rep.get("intervention_effective", False))
            all_cmp_ok = bool(replay_rep.get("all_comparisons_passed", False))
            replay_ok = (
                grade_lvl == 5
                and grade == "VERIFIED_BY_REPLAY"
                and interv_ok
                and all_cmp_ok
            )
            chk_replay = OracleDimensionCheck(
                dimension_id="7_L5_REPLAY_CLOSED_LOOP",
                passed=replay_ok,
                expected="L5 VERIFIED_BY_REPLAY (intervention_effective=True, all_comparisons_passed=True)",
                observed=(
                    f"L{grade_lvl} ({grade}), intervention_effective={interv_ok}, "
                    f"all_comparisons_passed={all_cmp_ok}"
                ),
                failure_tag="" if replay_ok else "L5_REPLAY_NOT_VERIFIED",
            )
            checks.append(chk_replay)
            if not replay_ok:
                failure_tags.append(chk_replay.failure_tag)

        return OracleVerdict(
            scenario_id=f"{truth.scenario_id}_PASS2" if is_pass2 else truth.scenario_id,
            passed=(len(failure_tags) == 0),
            observed_status=status,
            observed_grade=grade,
            observed_grade_level=grade_lvl,
            observed_mode=mode,
            checks=checks,
            failure_tags=failure_tags,
        )
