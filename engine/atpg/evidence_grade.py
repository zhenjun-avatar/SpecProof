"""
Phase 11: Evidence grade re-subdivision (`engine/atpg/evidence_grade.py`).

Splits the overloaded `ROOT_CAUSE_PROVEN` / `DIAGNOSED_ROOT_CAUSE` claim into six
explicit proof grades (`docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:426-456`):

| L | Name | Meaning |
|---|---|---|
| L0 | INPUT_INVALID | Inputs untrustworthy |
| L1 | DIVERGENCE_LOCATED | First divergence localized |
| L2 | COMPONENT_VIOLATION_PROVEN | Component behavior proven abnormal |
| L3 | LOCAL_CAUSE_PROVEN | Local causal relation proven |
| L4 | FAILURE_SET_EXPLAINED | All target failure points consistently explained |
| L5 | VERIFIED_BY_REPLAY | Real design replay / fix / restore / all compares passed |

Independent dimensions are always emitted (not collapsed into the grade):
  uniqueness, mechanism confidence, explanation coverage, model completeness,
  replay effectiveness, all-comparisons-passed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence


EVIDENCE_GRADES = (
    "INPUT_INVALID",
    "DIVERGENCE_LOCATED",
    "COMPONENT_VIOLATION_PROVEN",
    "LOCAL_CAUSE_PROVEN",
    "FAILURE_SET_EXPLAINED",
    "VERIFIED_BY_REPLAY",
)

GRADE_LEVEL = {
    "INPUT_INVALID": 0,
    "DIVERGENCE_LOCATED": 1,
    "COMPONENT_VIOLATION_PROVEN": 2,
    "LOCAL_CAUSE_PROVEN": 3,
    "FAILURE_SET_EXPLAINED": 4,
    "VERIFIED_BY_REPLAY": 5,
}

# Production-facing report status derived from the grade (Phase 11).
GRADE_TO_REPORT_STATUS = {
    "INPUT_INVALID": "INPUT_INVALID",
    "DIVERGENCE_LOCATED": "DIVERGENCE_LOCATED",
    "COMPONENT_VIOLATION_PROVEN": "COMPONENT_VIOLATION_PROVEN",
    "LOCAL_CAUSE_PROVEN": "LOCAL_CAUSE_PROVEN",
    "FAILURE_SET_EXPLAINED": "FAILURE_SET_EXPLAINED",
    "VERIFIED_BY_REPLAY": "DIAGNOSED_ROOT_CAUSE",  # only L5 retains legacy "fully diagnosed"
}


@dataclass
class EvidenceDimensions:
    root_cause_unique: bool = False
    uniqueness_query_status: str = "NOT_RUN"
    mechanism_confidence: str = "UNPROVEN"  # UNPROVEN | CANDIDATE | PROVEN | AMBIGUOUS
    explanation_coverage: float = 0.0
    unexplained_mismatches: int = 0
    total_mismatches: int = 0
    failure_set_explained: bool = False
    model_completeness: str = "COMPLETE"
    replay_effective: bool = False
    replay_status: str = "NOT_RUN"
    all_comparisons_passed: bool = False
    healthy_value_proven_repair: bool = True
    protocol_or_reference_mismatch: bool = False
    admission_status: str = "INPUT_VALIDATED"

    def to_dict(self) -> dict:
        return {
            "root_cause_unique": self.root_cause_unique,
            "uniqueness_query_status": self.uniqueness_query_status,
            "mechanism_confidence": self.mechanism_confidence,
            "explanation_coverage": self.explanation_coverage,
            "unexplained_mismatches": self.unexplained_mismatches,
            "total_mismatches": self.total_mismatches,
            "failure_set_explained": self.failure_set_explained,
            "model_completeness": self.model_completeness,
            "replay_effective": self.replay_effective,
            "replay_status": self.replay_status,
            "all_comparisons_passed": self.all_comparisons_passed,
            "healthy_value_proven_repair": self.healthy_value_proven_repair,
            "protocol_or_reference_mismatch": self.protocol_or_reference_mismatch,
            "admission_status": self.admission_status,
        }


@dataclass
class EvidenceGradeReport:
    evidence_grade: str = "DIVERGENCE_LOCATED"
    evidence_grade_level: int = 1
    achieved_grades: List[str] = field(default_factory=list)
    report_status: str = "DIVERGENCE_LOCATED"
    dimensions: EvidenceDimensions = field(default_factory=EvidenceDimensions)
    production_summary: str = ""
    local_cause_signals: List[str] = field(default_factory=list)
    metastability_confirmed: bool = False
    repair_verified: bool = False
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "evidence_grade": self.evidence_grade,
            "evidence_grade_level": self.evidence_grade_level,
            "achieved_grades": list(self.achieved_grades),
            "report_status": self.report_status,
            "dimensions": self.dimensions.to_dict(),
            "production_summary": self.production_summary,
            "local_cause_signals": list(self.local_cause_signals),
            "metastability_confirmed": self.metastability_confirmed,
            "repair_verified": self.repair_verified,
            "detail": self.detail,
        }


class EvidenceGradeClassifier:
    """Derive Phase 11 L0–L5 grade + independent dimensions from existing artifacts."""

    @classmethod
    def classify(
        cls,
        evidence_ir: object,
        *,
        coverage: Optional[dict] = None,
        replay: Optional[dict] = None,
        report: Optional[dict] = None,
        root_x_signals: Optional[Sequence[str]] = None,
        violated_net: str = "",
    ) -> EvidenceGradeReport:
        rep = report or {}
        cov = coverage if coverage is not None else (rep.get("explanation_coverage_report") or {})
        if not cov and "explanation_coverage" in rep:
            cov = {
                "explanation_coverage": rep.get("explanation_coverage", 0.0),
                "unexplained_mismatches": rep.get("unexplained_mismatches", 0),
                "total_mismatches": rep.get("total_mismatches", 0),
                "incomplete_coverage": bool(rep.get("unexplained_mismatches", 0)),
            }
        replay_d = replay if replay is not None else (rep.get("replay_verification") or {})

        admission = str(getattr(evidence_ir, "admission_status", None) or rep.get("admission_status") or "INPUT_VALIDATED")
        admissions = list(
            getattr(evidence_ir, "admission_statuses", None)
            or rep.get("admission_statuses")
            or ([admission] if admission else ["INPUT_VALIDATED"])
        )
        ev_status = str(getattr(evidence_ir, "evidence_status", None) or rep.get("evidence_status") or "")
        mech = str(getattr(evidence_ir, "mechanism_proof_status", None) or "NOT_RUN")
        sb_early = rep.get("shift_broken_analysis") or {}
        # Prefer explicit Ambiguous mechanism from shift/MBD analysis when IR stage is soft.
        if str(sb_early.get("mechanism_status") or "").upper() == "AMBIGUOUS":
            mech = "MECHANISM_AMBIGUOUS"
        div = str(getattr(evidence_ir, "divergence_status", None) or "NOT_RUN")
        comp = str(getattr(evidence_ir, "component_localization_status", None) or "NOT_RUN")
        model = str(getattr(evidence_ir, "model_completeness", None) or "COMPLETE")
        uniq = bool(getattr(evidence_ir, "is_unique_minimal_explanation", False))
        uniq_q = str(getattr(evidence_ir, "uniqueness_query_status", None) or "NOT_RUN")
        cf = bool(getattr(evidence_ir, "counterfactual_verified", False))
        fwd = bool(getattr(evidence_ir, "forward_reproduction_verified", False))
        replay_st = str(
            getattr(evidence_ir, "replay_verification_status", None)
            or replay_d.get("replay_verification_status")
            or "NOT_RUN"
        )

        total_m = int(cov.get("total_mismatches") or 0)
        unexplained = int(cov.get("unexplained_mismatches") or 0)
        try:
            expl_cov = float(cov.get("explanation_coverage")) if cov.get("explanation_coverage") is not None else (
                1.0 if total_m == 0 and unexplained == 0 else 0.0
            )
        except (TypeError, ValueError):
            expl_cov = 0.0
        incomplete = bool(cov.get("incomplete_coverage", unexplained > 0))
        failure_set_explained = (total_m > 0 and unexplained == 0 and expl_cov >= 1.0 and not incomplete) or (
            total_m == 0 and ev_status in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY", "NO_FAILURE_DETECTED")
            and not incomplete
        )
        # If we never ran Phase 9 but evidence claims full prove with no known residuals:
        if not cov and ev_status == "VERIFIED_BY_REPLAY":
            failure_set_explained = True
            expl_cov = 1.0

        intervention = bool(replay_d.get("intervention_effective"))
        all_cmp = bool(replay_d.get("all_comparisons_passed"))
        healthy_proven = bool(replay_d.get("healthy_value_proven_repair", True))
        protocol_mismatch = admission in ("PROTOCOL_MISMATCH", "REFERENCE_MISMATCH") or any(
            s in ("PROTOCOL_MISMATCH", "REFERENCE_MISMATCH") for s in admissions
        )
        input_invalid = admission in ("INPUT_INCONSISTENT", "UNSUPPORTED_SEMANTICS") or any(
            s in ("INPUT_INCONSISTENT", "UNSUPPORTED_SEMANTICS") for s in admissions
        )

        mech_conf = "UNPROVEN"
        if mech in ("MECHANISM_PROVEN",) or (cf and fwd and ev_status in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY")):
            mech_conf = "PROVEN"
        elif mech in ("MECHANISM_AMBIGUOUS",) or uniq_q == "SAT" or ev_status == "AMBIGUOUS":
            mech_conf = "AMBIGUOUS"
        elif mech in ("MECHANISM_CANDIDATE", "CANDIDATE_ONLY") or ev_status in (
            "ROOT_CAUSE_CANDIDATE",
            "BEHAVIOR_VIOLATION_PROVEN",
        ):
            mech_conf = "CANDIDATE"
        elif ev_status == "ROOT_CAUSE_PROVEN":
            mech_conf = "PROVEN"

        dims = EvidenceDimensions(
            root_cause_unique=uniq and uniq_q != "SAT",
            uniqueness_query_status=uniq_q,
            mechanism_confidence=mech_conf,
            explanation_coverage=round(expl_cov, 6),
            unexplained_mismatches=unexplained,
            total_mismatches=total_m,
            failure_set_explained=failure_set_explained,
            model_completeness=model,
            replay_effective=intervention,
            replay_status=replay_st,
            all_comparisons_passed=all_cmp,
            healthy_value_proven_repair=healthy_proven,
            protocol_or_reference_mismatch=protocol_mismatch,
            admission_status=admission,
        )

        achieved: List[str] = []

        # L0
        if input_invalid:
            achieved.append("INPUT_INVALID")

        # L1 — divergence located
        located = (
            div == "DIVERGENCE_LOCATED"
            or ev_status
            in (
                "DIVERGENCE_LOCATED",
                "ROOT_CAUSE_CANDIDATE",
                "BEHAVIOR_VIOLATION_PROVEN",
                "ROOT_CAUSE_PROVEN",
                "VERIFIED_BY_REPLAY",
                "AMBIGUOUS",
            )
            or comp
            in (
                "LOCALIZED_CANDIDATE",
                "LOCALIZED_UNIQUE",
                "LOCALIZED_AMBIGUOUS",
            )
        )
        if located and not input_invalid:
            achieved.append("DIVERGENCE_LOCATED")
        elif located and input_invalid:
            # Still record that localization was attempted after invalid input.
            pass

        # L2 — component behavior violation proven
        component_proven = (
            ev_status == "BEHAVIOR_VIOLATION_PROVEN"
            or (cf and not fwd and mech in ("MECHANISM_AMBIGUOUS", "MECHANISM_CANDIDATE", "CANDIDATE_ONLY"))
            or (
                getattr(evidence_ir, "counterfactual_verified", False)
                and ev_status in ("BEHAVIOR_VIOLATION_PROVEN", "ROOT_CAUSE_CANDIDATE")
                and mech != "MECHANISM_PROVEN"
            )
        )
        # Broader: checklist/stage says component localized uniquely with CF
        if ev_status == "BEHAVIOR_VIOLATION_PROVEN" or (
            cf and mech in ("MECHANISM_AMBIGUOUS",) and located
        ):
            component_proven = True
        if component_proven and not input_invalid:
            if "DIVERGENCE_LOCATED" not in achieved:
                achieved.append("DIVERGENCE_LOCATED")
            achieved.append("COMPONENT_VIOLATION_PROVEN")

        # L3 — local causal relation proven (SAT path), even if later demoted for admission/coverage
        local_cause = (
            ev_status in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY")
            or mech == "MECHANISM_PROVEN"
            or (cf and fwd and uniq_q != "SAT" and located and mech_conf in ("PROVEN", "CANDIDATE"))
        )
        # Demoted ROOT_CAUSE_CANDIDATE may still have achieved local cause earlier:
        # detect via unmodeled_boundaries / summary / checklist tags.
        boundaries = list(getattr(evidence_ir, "unmodeled_boundaries", None) or [])
        checklist = list(getattr(evidence_ir, "verification_checklist", None) or [])
        demoted_from_proven = any(
            "PHASE6_" in str(b) or "PHASE9_" in str(b) for b in boundaries
        ) or any(
            getattr(c, "step_id", None) in ("V0_PHASE6_ADMISSION_GATE", "V0_PHASE9_EXPLANATION_COVERAGE")
            and getattr(c, "passed", True) is False
            for c in checklist
        )
        if demoted_from_proven and (cf or fwd or mech in ("MECHANISM_PROVEN", "CANDIDATE_ONLY", "MECHANISM_CANDIDATE")):
            # Capture-X / MBD produced a local cause then gates blocked promotion.
            if fwd or cf or mech_conf in ("PROVEN", "CANDIDATE"):
                local_cause = True
        # Capture analysis with forward+CF on report, or SDF-backed COI dynamic timing proof
        cx = rep.get("capture_x_mismatch_analysis") or {}
        sb = rep.get("shift_broken_analysis") or {}
        bcap = rep.get("binary_capture_transition_analysis") or {}
        cta = rep.get("clock_timing_analysis") or {}
        dtp = (cta.get("dynamic_timing_proof") or {}) if isinstance(cta, dict) else {}
        timing_local_proven = bool(
            isinstance(cta, dict)
            and cta.get("detected")
            and cta.get("status") == "LOCAL_CAUSE_PROVEN"
            and isinstance(dtp, dict)
            and dtp.get("proven") is True
            and dtp.get("dynamic_sensitized") is True
        )
        if (cx.get("forward_reproduction_verified") and cx.get("counterfactual_verified") and cx.get("root_x_sources")) or (
            sb.get("forward_reproduction_verified") and sb.get("counterfactual_verified")
        ) or (
            bcap.get("forward_reproduction_verified")
            and bcap.get("counterfactual_verified")
            and bcap.get("proven_capture_violation")
        ) or timing_local_proven:
            local_cause = True
            if "DIVERGENCE_LOCATED" not in achieved:
                achieved.append("DIVERGENCE_LOCATED")
            if timing_local_proven and "COMPONENT_VIOLATION_PROVEN" not in achieved:
                achieved.append("COMPONENT_VIOLATION_PROVEN")

        if local_cause and not input_invalid:
            if "DIVERGENCE_LOCATED" not in achieved:
                achieved.append("DIVERGENCE_LOCATED")
            if "COMPONENT_VIOLATION_PROVEN" not in achieved and (cf or component_proven):
                # Local cause implies at least component-level abnormality when CF holds.
                if (
                    cf
                    or cx.get("counterfactual_verified")
                    or sb.get("counterfactual_verified")
                    or bcap.get("counterfactual_verified")
                ):
                    achieved.append("COMPONENT_VIOLATION_PROVEN")
            achieved.append("LOCAL_CAUSE_PROVEN")

        # L4 — entire failure set explained (unique mechanism required; ambiguous ≠ L4)
        if (
            failure_set_explained
            and local_cause
            and not input_invalid
            and not protocol_mismatch
            and mech_conf != "AMBIGUOUS"
        ):
            if "LOCAL_CAUSE_PROVEN" not in achieved:
                achieved.append("LOCAL_CAUSE_PROVEN")
            achieved.append("FAILURE_SET_EXPLAINED")
        elif failure_set_explained and local_cause and not input_invalid and protocol_mismatch:
            # Protocol mismatch means the "failure set" may mix protocol residuals —
            # do not grant L4 even if X subset is fully covered.
            pass
        elif failure_set_explained and local_cause and mech_conf == "AMBIGUOUS":
            # Coverage may be complete while mechanism class remains ambiguous
            # (e.g. stuck-at vs force residue) — keep ≤ L3 without replay uniqueness.
            if "LOCAL_CAUSE_PROVEN" not in achieved:
                achieved.append("LOCAL_CAUSE_PROVEN")

        # L5 — verified by real design replay closed loop
        verified_replay = (
            ev_status == "VERIFIED_BY_REPLAY"
            or replay_st == "VERIFIED_BY_REPLAY"
            or (
                intervention
                and all_cmp
                and healthy_proven
                and bool(replay_d.get("root_cause_unique", uniq))
                and failure_set_explained
            )
        )
        if verified_replay and not input_invalid and "FAILURE_SET_EXPLAINED" in achieved:
            achieved.append("VERIFIED_BY_REPLAY")
        elif verified_replay and not input_invalid and failure_set_explained:
            if "FAILURE_SET_EXPLAINED" not in achieved:
                achieved.append("FAILURE_SET_EXPLAINED")
            achieved.append("VERIFIED_BY_REPLAY")

        # Select highest achieved grade; L0 dominates if present.
        if "INPUT_INVALID" in achieved:
            grade = "INPUT_INVALID"
        elif not achieved:
            if ev_status == "NO_FAILURE_DETECTED":
                grade = "DIVERGENCE_LOCATED"
                # Special: healthy — no divergence; keep level narrative via detail
                achieved = []
                grade = "DIVERGENCE_LOCATED"
                # Use a soft "no failure" by leaving achieved empty and level from status
            else:
                grade = "DIVERGENCE_LOCATED" if located else "DIVERGENCE_LOCATED"
                if located:
                    achieved = ["DIVERGENCE_LOCATED"]
        else:
            grade = max(achieved, key=lambda g: GRADE_LEVEL.get(g, -1))

        # Healthy / no-failure override
        if ev_status == "NO_FAILURE_DETECTED" and not input_invalid:
            grade = "DIVERGENCE_LOCATED"
            achieved = []
            dims.failure_set_explained = True
            dims.explanation_coverage = 1.0

        level = GRADE_LEVEL.get(grade, 1)
        report_status = GRADE_TO_REPORT_STATUS.get(grade, grade)
        if ev_status == "NO_FAILURE_DETECTED" and not input_invalid:
            report_status = "NO_FAILURE_DETECTED"

        # Phase 1: sampling / TimelineIR coordinate contract must be proof-safe
        # before L4/L5 promotion. UNCALIBRATED / AMBIGUOUS stay fail-closed at ≤L3.
        tl_rep = (
            rep.get("timeline_ir")
            or (rep.get("canonical_ir_summary") or {}).get("timeline_ir")
            or {}
        )
        sampling = (
            rep.get("sampling_policy")
            or (tl_rep.get("sampling_policy") if isinstance(tl_rep, dict) else None)
            or getattr(evidence_ir, "sampling_policy", None)
            or {}
        )
        if hasattr(sampling, "to_dict"):
            sampling = sampling.to_dict()
        if not isinstance(sampling, dict):
            sampling = {}
        calib = str(sampling.get("calibration_status", "") or "").upper()
        if not sampling:
            proof_safe = True
        else:
            proof_safe = bool(sampling.get("is_proof_safe")) or calib in ("DECLARED", "CALIBRATED")
        # Direct waveform-observed global shift-control violations (SCAN_ENABLE /
        # ASYNC_RESET / ASYNC_SET / SHIFT_CLOCK) identify a chain-wide control net
        # transition in VCD rather than a single cell index derived from unload
        # strobe PRE_EDGE vs POST_EDGE offset; their root-cause identity and
        # chain-wide pollution set [0..N-1] are invariant under +/-1 unload offset.
        sb_pin_type = str(sb.get("violated_pin_type") or "").strip().upper()
        edt_rep = rep.get("edt_compression_analysis") or {}
        obs_prov = str(
            getattr(evidence_ir, "observation_provenance", None)
            or sb.get("observation_provenance")
            or ""
        ).strip().upper()
        if (
            not proof_safe
            and calib != "AMBIGUOUS"
            and (
                (
                    sb_pin_type
                    in ("SCAN_ENABLE", "ASYNC_RESET", "ASYNC_SET", "SHIFT_CLOCK", "CLOCK_GATING", "HOLD_SLIPPAGE")
                    and obs_prov == "OBSERVED"
                )
                or (
                    bool(edt_rep.get("mechanism_proven"))
                    and bool(edt_rep.get("forward_reproduction_verified"))
                    and bool(edt_rep.get("counterfactual_verified"))
                )
                or (
                    bool(rep.get("dft_boundary_primary_violation"))
                    and obs_prov == "OBSERVED"
                )
                or (
                    str(replay_st).upper() == "VERIFIED_BY_REPLAY"
                    and intervention
                    and all_cmp
                    and bool(edt_rep)
                )
            )
        ):
            proof_safe = True
        if not proof_safe and level >= 4:
            achieved = [g for g in achieved if GRADE_LEVEL.get(g, 0) < 4]
            if not achieved and located:
                achieved = ["DIVERGENCE_LOCATED"]
            grade = (
                max(achieved, key=lambda g: GRADE_LEVEL.get(g, -1))
                if achieved
                else "DIVERGENCE_LOCATED"
            )
            level = GRADE_LEVEL.get(grade, 1)
            report_status = GRADE_TO_REPORT_STATUS.get(grade, grade)
            tag = f"SAMPLING_{calib or 'UNCALIBRATED'}_FAIL_CLOSED"
            dims.admission_status = f"{admission}|{tag}" if admission else tag

        # Phase 3: Replay counterexample / incomplete full-scope compare revokes L4/L5.
        replay_refutes = bool(replay_d.get("replay_counterexample")) or str(replay_st).upper() in (
            "REPLAY_COUNTEREXAMPLE",
            "REPLAY_FAILED",
            "INTERVENTION_EFFECTIVE_COMPARE_INCOMPLETE",
        )
        # Fail-closed boundary visibility guard: when Pass-1 waveform lacks internal
        # boundary signals (`unobserved_boundaries` non-empty) and neither Replay (L5)
        # nor direct internal-chain observation (`mechanism_proven` + `OBSERVED`)
        # has closed the fault, cap at ≤L3 and require Pass-2 recapture.
        dft_b_rep = rep.get("dft_boundary_transform_report") or {}
        unobs_b = list(dft_b_rep.get("unobserved_boundaries") or []) if isinstance(dft_b_rep, dict) else []
        if (
            unobs_b
            and level == 4
            and not (grade == "VERIFIED_BY_REPLAY")
            and not (bool(edt_rep.get("mechanism_proven")) and obs_prov == "OBSERVED")
        ):
            achieved = [g for g in achieved if GRADE_LEVEL.get(g, 0) < 4]
            if local_cause and "LOCAL_CAUSE_PROVEN" not in achieved:
                achieved.append("LOCAL_CAUSE_PROVEN")
            grade = achieved[-1] if achieved else "DIVERGENCE_LOCATED"
            level = GRADE_LEVEL.get(grade, 1)
            report_status = GRADE_TO_REPORT_STATUS.get(grade, grade)
            dims.failure_set_explained = False
        if replay_refutes and level >= 4:
            achieved = [g for g in achieved if GRADE_LEVEL.get(g, 0) < 4]
            if local_cause and "LOCAL_CAUSE_PROVEN" not in achieved:
                achieved.append("LOCAL_CAUSE_PROVEN")
            if not achieved and located:
                achieved = ["DIVERGENCE_LOCATED"]
            grade = (
                max(achieved, key=lambda g: GRADE_LEVEL.get(g, -1))
                if achieved
                else "DIVERGENCE_LOCATED"
            )
            level = GRADE_LEVEL.get(grade, 1)
            report_status = GRADE_TO_REPORT_STATUS.get(grade, grade)
            dims.failure_set_explained = False
            tag = "PHASE3_REPLAY_REVOKE_L4_L5"
            dims.admission_status = f"{dims.admission_status}|{tag}" if dims.admission_status else tag

        # Local cause signals
        local_sigs: List[str] = []
        if root_x_signals:
            local_sigs.extend([str(s) for s in root_x_signals if s])
        for r in cx.get("root_x_sources") or []:
            if isinstance(r, dict) and r.get("signal"):
                local_sigs.append(str(r["signal"]))
            elif r:
                local_sigs.append(str(r))
        if violated_net:
            local_sigs.append(violated_net)
        if sb.get("violated_net"):
            local_sigs.append(str(sb["violated_net"]))
        # dedup
        seen = set()
        local_sigs = [s for s in local_sigs if not (s in seen or seen.add(s))]

        metastability_confirmed = False
        # CDC_METASTABLE category is a *hypothesis*, not physical confirmation.
        for r in cx.get("root_x_sources") or []:
            if isinstance(r, dict) and "METASTABLE" in str(r.get("category", "")).upper():
                metastability_confirmed = False  # explicit: never confirm from SAT alone
        repair_verified = grade == "VERIFIED_BY_REPLAY" and all_cmp and healthy_proven

        summary = cls._build_production_summary(
            grade=grade,
            dims=dims,
            local_sigs=local_sigs,
            cx=cx,
            protocol_mismatch=protocol_mismatch,
            admissions=admissions,
            ev_status=ev_status,
            metastability_confirmed=metastability_confirmed,
            repair_verified=repair_verified,
        )

        return EvidenceGradeReport(
            evidence_grade=grade,
            evidence_grade_level=level,
            achieved_grades=achieved,
            report_status=report_status,
            dimensions=dims,
            production_summary=summary,
            local_cause_signals=local_sigs,
            metastability_confirmed=metastability_confirmed,
            repair_verified=repair_verified,
            detail=f"grade={grade}(L{level}); achieved={achieved}; ev_status={ev_status}",
        )

    @classmethod
    def _build_production_summary(
        cls,
        *,
        grade: str,
        dims: EvidenceDimensions,
        local_sigs: Sequence[str],
        cx: dict,
        protocol_mismatch: bool,
        admissions: Sequence[str],
        ev_status: str,
        metastability_confirmed: bool,
        repair_verified: bool,
    ) -> str:
        if ev_status == "NO_FAILURE_DETECTED":
            return "No failing compare points detected; no root-cause proof required."

        parts: List[str] = []
        affected = list(cx.get("affected_scan_cells") or [])
        has_local = grade in (
            "LOCAL_CAUSE_PROVEN",
            "FAILURE_SET_EXPLAINED",
            "VERIFIED_BY_REPLAY",
        ) or (
            dims.mechanism_confidence in ("PROVEN", "CANDIDATE")
            and bool(local_sigs)
            and grade != "INPUT_INVALID"
        )
        if has_local and local_sigs:
            sig = ", ".join(local_sigs[:4])
            # Generic wording only — no IP/pin-name templates (Phase 5 hygiene).
            if affected:
                if any("sync" in str(a).lower() and "rx" in str(a).lower() for a in affected):
                    parts.append(f"Proven: {sig} causes abnormal capture in RX synchronizer scan cells {affected[:4]}.")
                else:
                    parts.append(f"Proven: {sig} causes abnormal capture in scan cells {affected[:4]}.")
            else:
                parts.append(f"Local causality proven; root-cause signal: {sig}.")
        elif grade == "COMPONENT_VIOLATION_PROVEN":
            parts.append("Component behavior proven inconsistent with the healthy model, but the mechanism/root cause is not yet unique.")
        elif grade == "DIVERGENCE_LOCATED":
            parts.append("First divergence located; component/root-cause proof not yet complete.")
        elif grade == "INPUT_INVALID":
            parts.append(f"Input not trusted (admission={dims.admission_status}); root-cause grade promotion is blocked.")

        if protocol_mismatch or dims.protocol_or_reference_mismatch:
            parts.append(
                "Capture/protocol mismatch between reference and failing simulation "
                f"({', '.join(a for a in admissions if a != 'INPUT_VALIDATED') or dims.admission_status})."
            )

        if not dims.failure_set_explained or dims.unexplained_mismatches > 0:
            if dims.total_mismatches > 0:
                parts.append(
                    f"Failure set not fully explained "
                    f"(explained {dims.total_mismatches - dims.unexplained_mismatches}/"
                    f"{dims.total_mismatches}, coverage {dims.explanation_coverage})."
                )
            else:
                parts.append("Failure set not fully explained.")

        if not metastability_confirmed:
            if any("METASTABLE" in str((r or {}).get("category", "")).upper() for r in (cx.get("root_x_sources") or []) if isinstance(r, dict)):
                parts.append("Physical metastability not confirmed (SAT/CDC labels are hypotheses only).")
            elif local_sigs and any("rx" in s.lower() for s in local_sigs):
                parts.append("Physical metastability not confirmed.")

        if not repair_verified:
            parts.append("Repair not confirmed.")
        else:
            parts.append("Design replay verified the repair and recovery loop.")

        if not dims.root_cause_unique and grade not in ("INPUT_INVALID",) and ev_status != "NO_FAILURE_DETECTED":
            if dims.uniqueness_query_status == "SAT":
                parts.append("Multiple equivalent minimal explanations exist; root cause is not unique.")

        if not parts:
            parts.append(f"Evidence grade {grade} (L{GRADE_LEVEL.get(grade, '?')}).")

        return " ".join(parts)

    @classmethod
    def map_grade_to_report_status(cls, grade: str, *, no_failure: bool = False) -> str:
        if no_failure:
            return "NO_FAILURE_DETECTED"
        return GRADE_TO_REPORT_STATUS.get(grade, "INCONCLUSIVE")
