"""
Phase 5 independent capability admission.

Each benchmark or stress capability is admitted on its own evidence. A pass
on one IP or fault family does not admit another. Slice-vs-full disagreement
or budget overflow keeps that capability unadmitted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence


PROVEN_STATUSES = {
    "ROOT_CAUSE_PROVEN",
    "BEHAVIOR_VIOLATION_PROVEN",
    "VERIFIED_BY_REPLAY",
    "DIAGNOSED_ROOT_CAUSE",
}


@dataclass
class AdmissionRecord:
    capability_id: str
    admitted: bool
    status: str
    evidence_status: str
    detail: str
    independent: bool = True
    metrics: Dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, object]:
        return {
            "capability_id": self.capability_id,
            "admitted": self.admitted,
            "status": self.status,
            "evidence_status": self.evidence_status,
            "detail": self.detail,
            "independent": self.independent,
            "metrics": self.metrics,
        }


class CoverageAdmission:
    """Admits each Phase 5 capability independently."""

    @classmethod
    def admit_positive(
        cls,
        capability_id: str,
        report: Dict[str, object],
        allowed_evidence: Sequence[str],
        required_fields: Optional[Dict[str, object]] = None,
    ) -> AdmissionRecord:
        evidence = str(report.get("evidence_status", ""))
        status = str(report.get("status", ""))
        ok = evidence in set(allowed_evidence) or status in set(allowed_evidence)
        detail = f"evidence={evidence} status={status}"
        if required_fields:
            for key, expected in required_fields.items():
                actual = report.get(key)
                if isinstance(expected, (list, tuple, set)):
                    if actual not in expected:
                        ok = False
                        detail += f" {key}={actual} not in {list(expected)}"
                elif actual != expected:
                    ok = False
                    detail += f" {key}={actual} expected={expected}"
        if report.get("budget_exceeded"):
            ok = False
            detail += " budget_exceeded"
        return AdmissionRecord(
            capability_id=capability_id,
            admitted=ok,
            status=status,
            evidence_status=evidence,
            detail=detail,
            metrics=dict(report.get("performance_metrics") or {}),
        )

    @classmethod
    def admit_negative_or_downgrade(
        cls,
        capability_id: str,
        report: Dict[str, object],
        forbidden_evidence: Sequence[str] = tuple(PROVEN_STATUSES),
        required_status: Optional[Sequence[str]] = None,
    ) -> AdmissionRecord:
        evidence = str(report.get("evidence_status", ""))
        status = str(report.get("status", ""))
        ok = evidence not in set(forbidden_evidence) and status not in set(forbidden_evidence)
        if required_status:
            ok = ok and (status in set(required_status) or evidence in set(required_status))
        return AdmissionRecord(
            capability_id=capability_id,
            admitted=ok,
            status=status,
            evidence_status=evidence,
            detail=f"negative/downgrade evidence={evidence} status={status}",
            metrics=dict(report.get("performance_metrics") or {}),
        )

    @classmethod
    def admit_slice_vs_full(
        cls,
        capability_id: str,
        sliced: Dict[str, object],
        full: Dict[str, object],
    ) -> AdmissionRecord:
        keys = ("first_fail_cycle", "broken_cell_index", "chain_id")
        s_fc = sliced.get("failure_coordinates") or {}
        f_fc = full.get("failure_coordinates") or {}
        match = all(s_fc.get(k) == f_fc.get(k) for k in keys)
        same_fail = (sliced.get("status") == "NO_FAILURE_DETECTED") == (
            full.get("status") == "NO_FAILURE_DETECTED"
        )
        ok = match and same_fail
        return AdmissionRecord(
            capability_id=capability_id,
            admitted=ok,
            status=str(sliced.get("status", "")),
            evidence_status=str(sliced.get("evidence_status", "")),
            detail=f"slice_vs_full match={ok} sliced={ {k: s_fc.get(k) for k in keys} } full={ {k: f_fc.get(k) for k in keys} }",
        )

    @classmethod
    def summarize(cls, records: List[AdmissionRecord]) -> Dict[str, object]:
        return {
            "admitted": [r.capability_id for r in records if r.admitted],
            "rejected": [r.capability_id for r in records if not r.admitted],
            "independent": True,
            "records": [r.to_dict() for r in records],
            "all_admitted": all(r.admitted for r in records) if records else False,
        }
