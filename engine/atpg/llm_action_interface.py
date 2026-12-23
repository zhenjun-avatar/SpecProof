"""
Phase 4: LLM action interface for ATPG sim-debug.

LLM may propose dialect / hypotheses / next actions; only the deterministic
engine verifies. Forbidden: inventing root cause, rewriting grades, IP-specific
core patches (`docs/ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION.md` §4.1 / §6).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set

from engine.atpg.diagnosis_state_manager import DiagnosisStateManager


# Actions the LLM (Skill agent) may request. Execution is gated by State Manager.
ALLOWED_ACTIONS: Set[str] = {
    "SAMPLE_DIALECT",  # Step0
    "INSPECT_TOPOLOGY",  # Step1
    "VALIDATE_ADMISSION",  # Step2
    "RUN_DIAGNOSE",  # Step3 engine
    "PROPOSE_HYPOTHESIS",
    "EXCLUDE_HYPOTHESIS",
    "REQUEST_RECAPTURE",
    "REQUEST_REPLAY",  # only if admission allows + budget
    "EXPAND_WINDOW",
    "EMIT_REPORT",  # Step4
    "STOP",
}

FORBIDDEN_ACTIONS: Set[str] = {
    "SET_EVIDENCE_GRADE",
    "FORCE_ROOT_CAUSE",
    "EDIT_EXPECTED_VECTORS",
    "WIDEN_MASK",
    "DELETE_INJECTION",
    "PATCH_CORE_FOR_IP",
    "REWRITE_PROTOCOL_TO_PASS",
}


@dataclass
class LLMActionRequest:
    action: str
    args: Dict[str, object] = field(default_factory=dict)
    rationale: str = ""

    def to_dict(self) -> dict:
        return {"action": self.action, "args": dict(self.args), "rationale": self.rationale}


@dataclass
class LLMActionResult:
    accepted: bool
    action: str
    detail: str = ""
    state_snapshot: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "accepted": self.accepted,
            "action": self.action,
            "detail": self.detail,
            "state_snapshot": self.state_snapshot,
        }


class LLMActionGateway:
    """Validate and apply Skill/LLM actions against DiagnosisStateManager."""

    def __init__(self, manager: DiagnosisStateManager) -> None:
        self.manager = manager

    def validate(self, req: LLMActionRequest) -> LLMActionResult:
        action = str(req.action or "").upper()
        if action in FORBIDDEN_ACTIONS:
            return LLMActionResult(
                accepted=False,
                action=action,
                detail=f"Forbidden action '{action}' — engine/verifier only.",
            )
        if action not in ALLOWED_ACTIONS:
            return LLMActionResult(
                accepted=False,
                action=action,
                detail=f"Unknown action '{action}'. Allowed={sorted(ALLOWED_ACTIONS)}",
            )
        if action == "REQUEST_REPLAY":
            if not self.manager.can_promote_diagnosis():
                return LLMActionResult(
                    accepted=False,
                    action=action,
                    detail="Replay blocked: Step0–2 FAIL_CLOSED / admission gate.",
                )
            if self.manager.state.budget_replay_remaining <= 0:
                return LLMActionResult(
                    accepted=False,
                    action=action,
                    detail="Replay budget exhausted.",
                )
        if action == "RUN_DIAGNOSE" and not self.manager.can_promote_diagnosis():
            # Allow diagnose for localization, but gateway flags limited mode.
            return LLMActionResult(
                accepted=True,
                action=action,
                detail="Diagnose allowed for localization only; promotion fail-closed.",
                state_snapshot=self.manager.state.to_dict(),
            )
        return LLMActionResult(accepted=True, action=action, detail="ok")

    def apply(self, req: LLMActionRequest) -> LLMActionResult:
        check = self.validate(req)
        if not check.accepted:
            return check
        action = check.action
        args = req.args or {}

        if action == "SAMPLE_DIALECT":
            self.manager.set_step_gate("step0_dialect", "PASS")
        elif action == "INSPECT_TOPOLOGY":
            self.manager.set_step_gate("step1_design", "PASS")
        elif action == "VALIDATE_ADMISSION":
            status = str(args.get("status") or "PASS").upper()
            if status in ("FAIL_CLOSED", "PROTOCOL_MISMATCH", "INPUT_INCONSISTENT"):
                self.manager.fail_closed_step("step2_admission", status)
            else:
                self.manager.set_step_gate("step2_admission", "PASS")
        elif action == "PROPOSE_HYPOTHESIS":
            hyp = str(args.get("hypothesis") or args.get("id") or "")
            self.manager.activate_hypothesis(hyp)
            self.manager.record_progress(["NEW_FACT"], detail=f"propose:{hyp}")
        elif action == "EXCLUDE_HYPOTHESIS":
            hyp = str(args.get("hypothesis") or args.get("id") or "")
            self.manager.exclude_hypothesis(hyp, reason=str(args.get("reason") or "llm"))
        elif action == "REQUEST_RECAPTURE":
            sigs = args.get("signals") or []
            if isinstance(sigs, str):
                sigs = [sigs]
            self.manager.request_recapture([str(s) for s in sigs])
        elif action == "REQUEST_REPLAY":
            self.manager.record_experiment(
                str(args.get("experiment_id") or "llm_replay"), is_replay=True
            )
        elif action == "EXPAND_WINDOW":
            self.manager.record_progress(["NEW_FACT"], detail="expand_window")
        elif action == "RUN_DIAGNOSE":
            self.manager.begin_round(actions=["RUN_DIAGNOSE"])
            self.manager.set_step_gate("step3_diagnose", "PASS")
        elif action == "EMIT_REPORT":
            self.manager.set_step_gate("step4_report", "PASS")
            if self.manager.state.convergence == "IN_PROGRESS":
                # Force an end_round snapshot for report emission.
                self.manager.end_round(
                    evidence_status=str(args.get("evidence_status") or ""),
                    evidence_grade_level=args.get("evidence_grade_level"),  # type: ignore[arg-type]
                )
        elif action == "STOP":
            reason = str(args.get("reason") or "LLM_STOP")
            if self.manager.state.active_hypotheses and len(self.manager.state.active_hypotheses) > 1:
                self.manager.state.convergence = "EXPLICIT_REFUSAL"
            elif self.manager.state.convergence == "IN_PROGRESS":
                self.manager.state.convergence = "LIMITED_DIAGNOSIS"
            self.manager.state.exit_reason = reason
            self.manager.set_step_gate("step4_report", "PASS")

        return LLMActionResult(
            accepted=True,
            action=action,
            detail=check.detail,
            state_snapshot=self.manager.state.to_dict(),
        )

    def apply_many(self, reqs: Sequence[LLMActionRequest]) -> List[LLMActionResult]:
        return [self.apply(r) for r in reqs]


def skill_step_failure_table() -> List[Dict[str, str]]:
    """Human/Skill-facing Step0–4 failure branches (Phase 4 exit)."""
    return [
        {
            "step": "0",
            "fail": "dialect unverified",
            "effect": "FAIL_CLOSED — forbid grade promotion",
        },
        {
            "step": "1",
            "fail": "unknown cell / missing liberty semantics",
            "effect": "FAIL_CLOSED on DesignIR — localization only",
        },
        {
            "step": "2",
            "fail": "protocol/reference/admission mismatch",
            "effect": "FAIL_CLOSED — keep localization, block L4/L5",
        },
        {
            "step": "3",
            "fail": "replay counterexample / no progress / budget",
            "effect": "revoke L4/L5; State Manager STALLED|LIMITED|REFUSAL",
        },
        {
            "step": "4",
            "fail": "grade unsupported claim",
            "effect": "report only conclusions allowed by evidence_grade",
        },
    ]
