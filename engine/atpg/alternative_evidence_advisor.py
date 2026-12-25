"""
Primitive P8: Alternative-explanation exclusion and supplemental evidence advice.

P8 never upgrades a diagnosis to a root-cause proof. It enumerates remaining
competing explanations after P3/P4/P5/P7 and names the extra observations that
would distinguish them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from engine.atpg.multi_pattern_joint_solver import MultiPatternJointResult


@dataclass
class SupplementalEvidenceSuggestion:
    kind: str
    signals: List[str] = field(default_factory=list)
    pattern_ids: List[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "signals": self.signals,
            "pattern_ids": self.pattern_ids,
            "reason": self.reason,
        }


@dataclass
class AlternativeEvidenceResult:
    remaining_alternatives: List[List[str]] = field(default_factory=list)
    excluded_explanations: List[Dict[str, object]] = field(default_factory=list)
    suggested_missing_signals: List[str] = field(default_factory=list)
    suggestions: List[SupplementalEvidenceSuggestion] = field(default_factory=list)
    distinguishable: bool = True
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "remaining_alternatives": self.remaining_alternatives,
            "excluded_explanations": self.excluded_explanations,
            "suggested_missing_signals": self.suggested_missing_signals,
            "suggestions": [s.to_dict() for s in self.suggestions],
            "distinguishable": self.distinguishable,
            "detail": self.detail,
        }


class AlternativeEvidenceAdvisor:
    """Deterministic Primitive P8 (`exclude-alternatives-and-suggest-evidence`)."""

    @classmethod
    def advise(
        cls,
        remaining_alternatives: Optional[Sequence[Sequence[str]]] = None,
        excluded_explanations: Optional[Sequence[Dict[str, object]]] = None,
        missing_signals: Optional[Sequence[str]] = None,
        joint_result: Optional[MultiPatternJointResult] = None,
        competing_nets: Optional[Sequence[str]] = None,
        edt_min_solutions: Optional[Sequence[Sequence[str]]] = None,
        capture_alternatives: Optional[Sequence[str]] = None,
        boundary_recapture_signals: Optional[Sequence[str]] = None,
    ) -> AlternativeEvidenceResult:
        remaining: List[List[str]] = [list(item) for item in (remaining_alternatives or [])]
        excluded = [dict(item) for item in (excluded_explanations or [])]
        missing = [str(s) for s in (missing_signals or []) if s]
        suggestions: List[SupplementalEvidenceSuggestion] = []

        if joint_result is not None:
            for pid, sols in joint_result.single_pattern_solutions.items():
                if len(sols) > 1 and joint_result.unique_after_joint:
                    for sol in sols:
                        if sol != joint_result.persistent_faults:
                            excluded.append(
                                {
                                    "pattern_id": pid,
                                    "explanation": sol,
                                    "reason": "Excluded by cross-pattern persistent constraints or a passing pattern.",
                                }
                            )
            if joint_result.cross_pattern_incompatible:
                remaining.extend(
                    [sol for sols in joint_result.single_pattern_solutions.values() for sol in sols]
                )
                suggestions.append(
                    SupplementalEvidenceSuggestion(
                        kind="PER_PATTERN_WAVEFORM_AND_INITIAL_STATE",
                        pattern_ids=list(joint_result.failing_patterns_used),
                        reason=(
                            "Failing patterns cannot share one persistent fault; dump each pattern's "
                            "initial scan state, local clocks, and control pins independently."
                        ),
                    )
                )
            elif joint_result.status == "JOINT_AMBIGUOUS":
                remaining.extend(
                    [sol for sols in joint_result.single_pattern_solutions.values() for sol in sols]
                )

        if edt_min_solutions and len(edt_min_solutions) > 1:
            remaining.extend([list(item) for item in edt_min_solutions])
            suggestions.append(
                SupplementalEvidenceSuggestion(
                    kind="INTERNAL_CHAIN_UNLOAD_OR_XMASK",
                    signals=["internal_chain_scan_out", "edt_mask"],
                    reason="Multiple minimum-cardinality EDT chain sets remain; observe internal chain SOs or mask controls.",
                )
            )

        if capture_alternatives:
            remaining.append(list(capture_alternatives))
            suggestions.append(
                SupplementalEvidenceSuggestion(
                    kind="CAPTURE_X_SOURCE_DUMP",
                    signals=list(capture_alternatives),
                    reason="Multiple unmasked Capture-X sources remain; dump the competing X leaves at the capture cycle.",
                )
            )

        if competing_nets:
            nets = [n for n in competing_nets if n]
            if len(nets) > 1:
                remaining.append(nets)
                missing.extend(nets)
                suggestions.append(
                    SupplementalEvidenceSuggestion(
                        kind="CONTROL_PIN_DUMP",
                        signals=nets,
                        reason="Competing control-pin explanations remain; dump each candidate net at the failing window.",
                    )
                )

        if missing:
            uniq_missing = sorted(set(missing))
            suggestions.append(
                SupplementalEvidenceSuggestion(
                    kind="DUMP_MISSING_SIGNALS",
                    signals=uniq_missing,
                    reason="These signals are absent from the waveform and currently block alternative exclusion.",
                )
            )
        else:
            uniq_missing = []

        if boundary_recapture_signals:
            b_sigs = sorted({str(s) for s in boundary_recapture_signals if s})
            if b_sigs:
                suggestions.append(
                    SupplementalEvidenceSuggestion(
                        kind="DFT_BOUNDARY_COI_RECAPTURE",
                        signals=b_sigs,
                        reason=(
                            "Pass-1 outer DFT shell de-aliasing complete; recapture these internal "
                            "boundary signals (OCC clock_out, SSH virtual ports, or candidate EDT "
                            "sub-chains) to cut inside the DFT shell in Pass 2."
                        ),
                    )
                )

        # Deduplicate remaining alternatives while preserving order.
        seen = set()
        uniq_remaining: List[List[str]] = []
        for item in remaining:
            key = tuple(item)
            if key in seen or not item:
                continue
            seen.add(key)
            uniq_remaining.append(item)

        distinguishable = len(uniq_remaining) <= 1 and not (
            joint_result is not None and joint_result.cross_pattern_incompatible
        )
        detail = (
            "Remaining alternatives cannot be distinguished with the current evidence."
            if not distinguishable
            else "No competing explanation remains after alternative exclusion."
        )
        return AlternativeEvidenceResult(
            remaining_alternatives=uniq_remaining,
            excluded_explanations=excluded,
            suggested_missing_signals=uniq_missing,
            suggestions=suggestions,
            distinguishable=distinguishable,
            detail=detail,
        )
