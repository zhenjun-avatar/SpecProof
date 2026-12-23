"""
Phase 9: Failure Explanation Coverage (`engine/atpg/failure_explanation_coverage.py`).

Tracks which compare-point mismatches are *verified* explained vs residual, and gates
complete debug claims when unexplained failures remain.

Contract (`docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:309-363`):
  - A mismatch enters `explained_mismatches` ONLY after forward SAT propagation or
    independent Replay confirms the candidate fixes/reproduces it.
  - Logic-cone adjacency alone MUST NOT inflate coverage.
  - Local root-cause correctness with residual unexplained failures MUST NOT report
    overall Debug complete (`ROOT_CAUSE_PROVEN` / `DIAGNOSED_ROOT_CAUSE`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from frontend_passes.canonical_atpg_ir import EvidenceIR, VerificationCheckItem


@dataclass
class CandidateCoverageView:
    candidate_id: str
    kind: str
    explained_failure_ids: List[str] = field(default_factory=list)
    unexplained_failure_ids: List[str] = field(default_factory=list)
    conflicting_pass_ids: List[str] = field(default_factory=list)
    equivalent_alternatives: List[str] = field(default_factory=list)
    repair_introduces_new_errors: bool = False
    new_mismatch_ids: List[str] = field(default_factory=list)
    attribution_method: str = "NONE"  # FORWARD_SAT | REPLAY | UNVERIFIED_CONE | PROTOCOL | NONE
    proof_scope: Dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "kind": self.kind,
            "explained_failure_ids": list(self.explained_failure_ids),
            "unexplained_failure_ids": list(self.unexplained_failure_ids),
            "conflicting_pass_ids": list(self.conflicting_pass_ids),
            "equivalent_alternatives": list(self.equivalent_alternatives),
            "repair_introduces_new_errors": self.repair_introduces_new_errors,
            "new_mismatch_ids": list(self.new_mismatch_ids),
            "attribution_method": self.attribution_method,
            "proof_scope": dict(self.proof_scope),
        }


@dataclass
class ExplanationCoverageReport:
    total_mismatches: int = 0
    explained_mismatches: int = 0
    unexplained_mismatches: int = 0
    new_mismatches: int = 0
    explanation_coverage: float = 0.0
    competing_explanations: List[List[str]] = field(default_factory=list)
    explained_failure_ids: List[str] = field(default_factory=list)
    unexplained_failure_ids: List[str] = field(default_factory=list)
    new_mismatch_ids: List[str] = field(default_factory=list)
    per_candidate: List[CandidateCoverageView] = field(default_factory=list)
    attribution_policy: str = "FORWARD_OR_REPLAY_ONLY"
    incomplete_coverage: bool = False
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "total_mismatches": self.total_mismatches,
            "explained_mismatches": self.explained_mismatches,
            "unexplained_mismatches": self.unexplained_mismatches,
            "new_mismatches": self.new_mismatches,
            "explanation_coverage": self.explanation_coverage,
            "competing_explanations": [list(x) for x in self.competing_explanations],
            "explained_failure_ids": list(self.explained_failure_ids),
            "unexplained_failure_ids": list(self.unexplained_failure_ids),
            "new_mismatch_ids": list(self.new_mismatch_ids),
            "per_candidate": [c.to_dict() for c in self.per_candidate],
            "attribution_policy": self.attribution_policy,
            "incomplete_coverage": self.incomplete_coverage,
            "detail": self.detail,
        }


class FailureExplanationCoverage:
    """Compute verified explanation coverage and apply the incomplete-coverage gate."""

    VERIFIED_METHODS = frozenset({"FORWARD_SAT", "REPLAY"})

    @classmethod
    def build_report(
        cls,
        failure_ids: Sequence[str],
        per_candidate: Sequence[CandidateCoverageView],
        competing_explanations: Optional[Sequence[Sequence[str]]] = None,
        new_mismatch_ids: Optional[Sequence[str]] = None,
        detail: str = "",
    ) -> ExplanationCoverageReport:
        """
        Union verified per-candidate explained IDs. Unexplained = failures never
        verified-attributed by any candidate. Cone-only attributions are ignored.
        """
        all_fails = [str(f) for f in failure_ids]
        verified_explained: Set[str] = set()
        for cand in per_candidate:
            if cand.attribution_method not in cls.VERIFIED_METHODS:
                continue
            for fid in cand.explained_failure_ids:
                if fid in all_fails:
                    verified_explained.add(fid)

        unexplained = [fid for fid in all_fails if fid not in verified_explained]
        explained_list = [fid for fid in all_fails if fid in verified_explained]
        new_ids = [str(x) for x in (new_mismatch_ids or [])]
        total = len(all_fails)
        explained_n = len(explained_list)
        coverage = (float(explained_n) / float(total)) if total > 0 else 1.0
        incomplete = bool(unexplained) or bool(new_ids)

        return ExplanationCoverageReport(
            total_mismatches=total,
            explained_mismatches=explained_n,
            unexplained_mismatches=len(unexplained),
            new_mismatches=len(new_ids),
            explanation_coverage=round(coverage, 6),
            competing_explanations=[list(x) for x in (competing_explanations or [])],
            explained_failure_ids=explained_list,
            unexplained_failure_ids=unexplained,
            new_mismatch_ids=new_ids,
            per_candidate=list(per_candidate),
            incomplete_coverage=incomplete,
            detail=detail
            or (
                f"verified_explained={explained_n}/{total}; "
                f"unexplained={len(unexplained)}; new={len(new_ids)}"
            ),
        )

    @classmethod
    def apply_incomplete_coverage_gate(
        cls,
        evidence_ir: EvidenceIR,
        coverage: ExplanationCoverageReport,
    ) -> Tuple[bool, List[str]]:
        """
        Phase 9 gate: when unexplained (or repair-introduced) mismatches remain,
        demote ROOT_CAUSE_PROVEN / BEHAVIOR_VIOLATION_PROVEN / VERIFIED_BY_REPLAY
        to ROOT_CAUSE_CANDIDATE. Localization is preserved.
        """
        reasons: List[str] = []
        if coverage.unexplained_mismatches > 0:
            reasons.append(
                f"{coverage.unexplained_mismatches}/{coverage.total_mismatches} "
                f"compare-point mismatch(es) remain unexplained after verified attribution"
            )
        if coverage.new_mismatches > 0:
            reasons.append(
                f"repair/replay introduced {coverage.new_mismatches} new mismatch(es)"
            )
        if coverage.competing_explanations and len(coverage.competing_explanations) > 1:
            reasons.append(
                f"{len(coverage.competing_explanations)} competing minimal explanation sets remain"
            )

        block = bool(
            coverage.unexplained_mismatches > 0
            or coverage.new_mismatches > 0
            or (coverage.total_mismatches > 0 and coverage.explanation_coverage < 1.0)
        )

        if block:
            evidence_ir.verification_checklist.append(
                VerificationCheckItem(
                    step_id="V0_PHASE9_EXPLANATION_COVERAGE",
                    description="Phase 9 multi-fault explanation coverage gate",
                    passed=False,
                    detail=(
                        f"coverage={coverage.explanation_coverage}; "
                        f"explained={coverage.explained_mismatches}; "
                        f"unexplained={coverage.unexplained_mismatches}; "
                        f"new={coverage.new_mismatches}; "
                        f"blocked: {reasons[:3]}"
                    ),
                )
            )
            tag = (
                f"PHASE9_INCOMPLETE_EXPLANATION_COVERAGE:"
                f"{coverage.explained_mismatches}/{coverage.total_mismatches}"
            )
            if tag not in evidence_ir.unmodeled_boundaries:
                evidence_ir.unmodeled_boundaries.append(tag)
            if evidence_ir.evidence_status in (
                "ROOT_CAUSE_PROVEN",
                "BEHAVIOR_VIOLATION_PROVEN",
                "VERIFIED_BY_REPLAY",
            ):
                evidence_ir.evidence_status = "ROOT_CAUSE_CANDIDATE"
                evidence_ir.diagnosis_grade = "CELL_LOCALIZED"
                evidence_ir.mechanism_proof_status = "CANDIDATE_ONLY"
                evidence_ir.is_unique_minimal_explanation = False
        else:
            evidence_ir.verification_checklist.append(
                VerificationCheckItem(
                    step_id="V0_PHASE9_EXPLANATION_COVERAGE",
                    description="Phase 9 multi-fault explanation coverage gate",
                    passed=True,
                    detail=(
                        f"coverage={coverage.explanation_coverage}; "
                        f"all {coverage.total_mismatches} mismatch(es) verified-explained; "
                        f"new={coverage.new_mismatches}"
                    ),
                )
            )

        return block, reasons
