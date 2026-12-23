"""
Phase 4: Diagnosis State Manager — bounded iteration + convergence.

Tracks confirmed facts, active/excluded hypotheses, unexplained failures,
evidence conflicts, experiments, and remaining budget. Each round must make
progress or the loop stops (`docs/ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION.md` §7).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Sequence, Set


class ConvergenceKind(str, Enum):
    VERIFIED_ROOT_CAUSE = "VERIFIED_ROOT_CAUSE"  # independent proof + Replay
    LIMITED_DIAGNOSIS = "LIMITED_DIAGNOSIS"  # local cause, insufficient evidence
    EXPLICIT_REFUSAL = "EXPLICIT_REFUSAL"  # multi-candidate inseparable + recapture
    IN_PROGRESS = "IN_PROGRESS"
    STALLED = "STALLED"  # no progress under same inputs/hypotheses
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"


class ProgressKind(str, Enum):
    NEW_FACT = "NEW_FACT"
    EXCLUDED_CANDIDATE = "EXCLUDED_CANDIDATE"
    RESOLVED_CONFLICT = "RESOLVED_CONFLICT"
    COVERAGE_INCREASED = "COVERAGE_INCREASED"
    NEW_COUNTEREXAMPLE = "NEW_COUNTEREXAMPLE"
    RECAPTURE_REQUESTED = "RECAPTURE_REQUESTED"
    NONE = "NONE"


@dataclass
class DiagnosisRound:
    round_index: int
    actions: List[str] = field(default_factory=list)
    progress: List[str] = field(default_factory=list)
    evidence_grade_level: Optional[int] = None
    evidence_status: str = ""
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "round_index": self.round_index,
            "actions": list(self.actions),
            "progress": list(self.progress),
            "evidence_grade_level": self.evidence_grade_level,
            "evidence_status": self.evidence_status,
            "detail": self.detail,
        }


@dataclass
class DiagnosisState:
    """Serializable diagnosis loop state for Skill / LLM orchestration."""

    confirmed_facts: List[str] = field(default_factory=list)
    active_hypotheses: List[str] = field(default_factory=list)
    excluded_hypotheses: List[str] = field(default_factory=list)
    unexplained_failures: List[str] = field(default_factory=list)
    evidence_conflicts: List[str] = field(default_factory=list)
    experiments_done: List[str] = field(default_factory=list)
    suggested_recapture_signals: List[str] = field(default_factory=list)
    rounds: List[DiagnosisRound] = field(default_factory=list)
    budget_rounds_remaining: int = 5
    budget_replay_remaining: int = 1
    last_fingerprint: str = ""
    convergence: str = ConvergenceKind.IN_PROGRESS.value
    exit_reason: str = ""
    step_gate: Dict[str, str] = field(default_factory=dict)
    # Step0–4 gate status: PASS | FAIL_CLOSED | SKIPPED | PENDING

    def to_dict(self) -> dict:
        return {
            "confirmed_facts": list(self.confirmed_facts),
            "active_hypotheses": list(self.active_hypotheses),
            "excluded_hypotheses": list(self.excluded_hypotheses),
            "unexplained_failures": list(self.unexplained_failures),
            "evidence_conflicts": list(self.evidence_conflicts),
            "experiments_done": list(self.experiments_done),
            "suggested_recapture_signals": list(self.suggested_recapture_signals),
            "rounds": [r.to_dict() for r in self.rounds],
            "budget_rounds_remaining": self.budget_rounds_remaining,
            "budget_replay_remaining": self.budget_replay_remaining,
            "last_fingerprint": self.last_fingerprint,
            "convergence": self.convergence,
            "exit_reason": self.exit_reason,
            "step_gate": dict(self.step_gate),
        }


class DiagnosisStateManager:
    """
    Bounded Step3 iteration controller.

    Progress = at least one of: new fact, exclude candidate, resolve conflict,
    increase coverage, new counterexample, explicit recapture request.
    Same fingerprint twice with ProgressKind.NONE → STALLED.
    """

    STEP_IDS = ("step0_dialect", "step1_design", "step2_admission", "step3_diagnose", "step4_report")

    def __init__(
        self,
        *,
        max_rounds: int = 5,
        max_replays: int = 1,
        state: Optional[DiagnosisState] = None,
    ) -> None:
        self.state = state or DiagnosisState(
            budget_rounds_remaining=max(0, int(max_rounds)),
            budget_replay_remaining=max(0, int(max_replays)),
            step_gate={s: "PENDING" for s in self.STEP_IDS},
        )

    # ------------------------------------------------------------------
    # Step gates (Skill Step0–4 failure branches)
    # ------------------------------------------------------------------

    def set_step_gate(self, step_id: str, status: str, *, detail: str = "") -> None:
        if step_id not in self.state.step_gate and step_id not in self.STEP_IDS:
            return
        self.state.step_gate[step_id] = status
        if detail:
            self.state.confirmed_facts.append(f"gate:{step_id}={status}:{detail}")

    def fail_closed_step(self, step_id: str, reason: str) -> DiagnosisState:
        """Mark a step FAIL_CLOSED and stop promotion (Skill failure branch)."""
        self.set_step_gate(step_id, "FAIL_CLOSED", detail=reason)
        self.state.convergence = ConvergenceKind.EXPLICIT_REFUSAL.value
        self.state.exit_reason = f"{step_id}_FAIL_CLOSED:{reason}"
        return self.state

    def can_promote_diagnosis(self) -> bool:
        """Promotion blocked if Step0–2 failed closed."""
        for sid in ("step0_dialect", "step1_design", "step2_admission"):
            if self.state.step_gate.get(sid) == "FAIL_CLOSED":
                return False
        return True

    # ------------------------------------------------------------------
    # Round bookkeeping
    # ------------------------------------------------------------------

    @staticmethod
    def fingerprint(
        *,
        active_hypotheses: Sequence[str],
        unexplained_failures: Sequence[str],
        experiments: Sequence[str],
        evidence_status: str = "",
    ) -> str:
        return "|".join(
            [
                ",".join(sorted(active_hypotheses)),
                ",".join(sorted(unexplained_failures)),
                ",".join(sorted(experiments)),
                evidence_status,
            ]
        )

    def begin_round(self, *, actions: Optional[Sequence[str]] = None) -> DiagnosisRound:
        rnd = DiagnosisRound(
            round_index=len(self.state.rounds),
            actions=list(actions or []),
        )
        self.state.rounds.append(rnd)
        if self.state.budget_rounds_remaining > 0:
            self.state.budget_rounds_remaining -= 1
        return rnd

    def record_progress(self, kinds: Sequence[str], *, detail: str = "") -> None:
        if not self.state.rounds:
            self.begin_round()
        rnd = self.state.rounds[-1]
        for k in kinds:
            if k and k not in rnd.progress:
                rnd.progress.append(str(k))
        if detail:
            rnd.detail = (rnd.detail + " | " if rnd.detail else "") + detail

    def add_fact(self, fact: str) -> None:
        if fact and fact not in self.state.confirmed_facts:
            self.state.confirmed_facts.append(fact)
            self.record_progress([ProgressKind.NEW_FACT.value], detail=fact)

    def activate_hypothesis(self, hyp: str) -> None:
        if hyp and hyp not in self.state.active_hypotheses:
            if hyp in self.state.excluded_hypotheses:
                return
            self.state.active_hypotheses.append(hyp)

    def exclude_hypothesis(self, hyp: str, *, reason: str = "") -> None:
        if hyp in self.state.active_hypotheses:
            self.state.active_hypotheses = [h for h in self.state.active_hypotheses if h != hyp]
        if hyp and hyp not in self.state.excluded_hypotheses:
            self.state.excluded_hypotheses.append(hyp)
            self.record_progress(
                [ProgressKind.EXCLUDED_CANDIDATE.value],
                detail=f"{hyp}:{reason}" if reason else hyp,
            )

    def set_unexplained(self, failure_ids: Sequence[str]) -> None:
        prev = set(self.state.unexplained_failures)
        nxt = [str(x) for x in failure_ids if x]
        self.state.unexplained_failures = nxt
        if set(nxt) < prev:
            self.record_progress([ProgressKind.COVERAGE_INCREASED.value])

    def add_conflict(self, conflict: str) -> None:
        if conflict and conflict not in self.state.evidence_conflicts:
            self.state.evidence_conflicts.append(conflict)

    def resolve_conflict(self, conflict: str) -> None:
        if conflict in self.state.evidence_conflicts:
            self.state.evidence_conflicts = [c for c in self.state.evidence_conflicts if c != conflict]
            self.record_progress([ProgressKind.RESOLVED_CONFLICT.value], detail=conflict)

    def record_experiment(self, experiment_id: str, *, is_replay: bool = False) -> None:
        if experiment_id and experiment_id not in self.state.experiments_done:
            self.state.experiments_done.append(experiment_id)
        if is_replay and self.state.budget_replay_remaining > 0:
            self.state.budget_replay_remaining -= 1

    def request_recapture(self, signals: Sequence[str]) -> None:
        for s in signals:
            if s and s not in self.state.suggested_recapture_signals:
                self.state.suggested_recapture_signals.append(str(s))
        self.record_progress([ProgressKind.RECAPTURE_REQUESTED.value])

    def record_counterexample(self, detail: str = "") -> None:
        self.record_progress([ProgressKind.NEW_COUNTEREXAMPLE.value], detail=detail)

    # ------------------------------------------------------------------
    # Convergence / stall detection
    # ------------------------------------------------------------------

    def end_round(
        self,
        *,
        evidence_status: str = "",
        evidence_grade_level: Optional[int] = None,
    ) -> DiagnosisState:
        if not self.state.rounds:
            self.begin_round()
        rnd = self.state.rounds[-1]
        rnd.evidence_status = evidence_status
        rnd.evidence_grade_level = evidence_grade_level

        fp = self.fingerprint(
            active_hypotheses=self.state.active_hypotheses,
            unexplained_failures=self.state.unexplained_failures,
            experiments=self.state.experiments_done,
            evidence_status=evidence_status,
        )
        progress = [p for p in rnd.progress if p and p != ProgressKind.NONE.value]
        if not progress:
            rnd.progress.append(ProgressKind.NONE.value)

        if evidence_grade_level is not None and int(evidence_grade_level) >= 5:
            self.state.convergence = ConvergenceKind.VERIFIED_ROOT_CAUSE.value
            self.state.exit_reason = "L5_VERIFIED_BY_REPLAY"
        elif (
            evidence_grade_level is not None
            and int(evidence_grade_level) >= 3
            and not self.state.unexplained_failures
            and len(self.state.active_hypotheses) <= 1
        ):
            # Local cause with empty unexplained may still be LIMITED if no L5.
            if int(evidence_grade_level) < 5:
                self.state.convergence = ConvergenceKind.LIMITED_DIAGNOSIS.value
                self.state.exit_reason = f"grade_L{evidence_grade_level}_no_replay_or_incomplete"
        elif len(self.state.active_hypotheses) > 1 and self.state.suggested_recapture_signals:
            self.state.convergence = ConvergenceKind.EXPLICIT_REFUSAL.value
            self.state.exit_reason = "MULTI_CANDIDATE_RECAPTURE"
        elif fp == self.state.last_fingerprint and ProgressKind.NONE.value in rnd.progress:
            self.state.convergence = ConvergenceKind.STALLED.value
            self.state.exit_reason = "NO_PROGRESS_SAME_FINGERPRINT"
        elif self.state.budget_rounds_remaining <= 0 and self.state.convergence == ConvergenceKind.IN_PROGRESS.value:
            self.state.convergence = ConvergenceKind.BUDGET_EXHAUSTED.value
            self.state.exit_reason = "ROUND_BUDGET_EXHAUSTED"
            if self.state.active_hypotheses or self.state.unexplained_failures:
                # Prefer limited diagnosis over silent stall when budget ends.
                if evidence_grade_level is not None and int(evidence_grade_level) >= 1:
                    self.state.convergence = ConvergenceKind.LIMITED_DIAGNOSIS.value
                    self.state.exit_reason = "BUDGET_EXHAUSTED_LIMITED"

        self.state.last_fingerprint = fp
        return self.state

    def ingest_engine_report(self, report: dict) -> DiagnosisState:
        """
        One-shot ingest of an ATPGController report into the state manager
        (Skill Step3 completion / post-diagnose bookkeeping).
        """
        if not self.can_promote_diagnosis():
            return self.state

        self.begin_round(actions=["engine_diagnose"])
        self.set_step_gate("step3_diagnose", "PASS")

        cx = report.get("capture_x_mismatch_analysis") or {}
        for r in cx.get("root_x_sources") or []:
            sig = r.get("signal") if isinstance(r, dict) else str(r)
            if sig:
                self.activate_hypothesis(f"capture_x:{sig}")
                self.add_fact(f"root_candidate:{sig}")

        for alt in cx.get("alternative_x_sources") or []:
            self.activate_hypothesis(f"alt:{alt}")

        cov = report.get("explanation_coverage_report") or {}
        unexplained = cov.get("unexplained_failure_ids") or []
        if not unexplained and cov.get("unexplained_mismatches"):
            unexplained = [f"unexplained_{i}" for i in range(int(cov.get("unexplained_mismatches") or 0))]
        self.set_unexplained([str(x) for x in unexplained])

        if report.get("replay_verification"):
            rv = report["replay_verification"]
            self.record_experiment("design_replay", is_replay=True)
            if rv.get("replay_counterexample") or rv.get("replay_verification_status") in (
                "REPLAY_FAILED",
                "REPLAY_COUNTEREXAMPLE",
                "INTERVENTION_EFFECTIVE_COMPARE_INCOMPLETE",
            ):
                self.record_counterexample(str(rv.get("replay_verification_status") or ""))
                for h in list(self.state.active_hypotheses):
                    if h.startswith("capture_x:"):
                        self.exclude_hypothesis(h, reason="replay_counterexample")

        for s in report.get("suggested_recapture_signals") or []:
            self.request_recapture([str(s)])

        grade = report.get("evidence_grade_level")
        status = str(report.get("evidence_status") or report.get("evidence_grade") or "")
        if report.get("admission_status") in ("PROTOCOL_MISMATCH", "REFERENCE_MISMATCH", "INPUT_INCONSISTENT"):
            self.set_step_gate("step2_admission", "FAIL_CLOSED", detail=str(report.get("admission_status")))
            if not self.can_promote_diagnosis() and int(grade or 0) >= 4:
                # Keep localization facts; convergence is limited/refusal.
                pass
        else:
            if self.state.step_gate.get("step2_admission") == "PENDING":
                self.set_step_gate("step2_admission", "PASS")

        st = self.end_round(evidence_status=status, evidence_grade_level=grade)
        if st.convergence != ConvergenceKind.IN_PROGRESS.value:
            self.set_step_gate("step4_report", "PASS")
        return st
