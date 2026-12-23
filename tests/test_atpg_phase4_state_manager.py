"""Phase 4: Diagnosis State Manager + LLM action gateway."""

from __future__ import annotations

import unittest

from engine.atpg.diagnosis_state_manager import (
    ConvergenceKind,
    DiagnosisStateManager,
    ProgressKind,
)
from engine.atpg.llm_action_interface import (
    FORBIDDEN_ACTIONS,
    LLMActionGateway,
    LLMActionRequest,
    skill_step_failure_table,
)


class TestPhase4StateManager(unittest.TestCase):
    def test_step2_fail_closed_blocks_promotion(self) -> None:
        dsm = DiagnosisStateManager()
        dsm.fail_closed_step("step2_admission", "PROTOCOL_MISMATCH")
        self.assertFalse(dsm.can_promote_diagnosis())
        self.assertEqual(dsm.state.convergence, ConvergenceKind.EXPLICIT_REFUSAL.value)

    def test_no_progress_same_fingerprint_stalls(self) -> None:
        dsm = DiagnosisStateManager(max_rounds=3)
        dsm.activate_hypothesis("h1")
        dsm.begin_round(actions=["diagnose"])
        # No progress recorded → NONE
        st = dsm.end_round(evidence_status="DIVERGENCE_LOCATED", evidence_grade_level=1)
        self.assertEqual(st.last_fingerprint, dsm.fingerprint(
            active_hypotheses=["h1"],
            unexplained_failures=[],
            experiments=[],
            evidence_status="DIVERGENCE_LOCATED",
        ))
        dsm.begin_round(actions=["diagnose"])
        st2 = dsm.end_round(evidence_status="DIVERGENCE_LOCATED", evidence_grade_level=1)
        self.assertEqual(st2.convergence, ConvergenceKind.STALLED.value)

    def test_progress_excludes_stall(self) -> None:
        dsm = DiagnosisStateManager(max_rounds=3)
        dsm.activate_hypothesis("h1")
        dsm.activate_hypothesis("h2")
        dsm.begin_round()
        dsm.exclude_hypothesis("h2", reason="cf")
        st = dsm.end_round(evidence_status="ROOT_CAUSE_CANDIDATE", evidence_grade_level=3)
        self.assertNotEqual(st.convergence, ConvergenceKind.STALLED.value)
        self.assertIn(ProgressKind.EXCLUDED_CANDIDATE.value, dsm.state.rounds[-1].progress)

    def test_ingest_replay_counterexample_excludes_hypothesis(self) -> None:
        dsm = DiagnosisStateManager()
        dsm.set_step_gate("step0_dialect", "PASS")
        dsm.set_step_gate("step1_design", "PASS")
        dsm.set_step_gate("step2_admission", "PASS")
        report = {
            "capture_x_mismatch_analysis": {
                "root_x_sources": [{"signal": "pi_x"}],
                "alternative_x_sources": ["alt_q"],
            },
            "explanation_coverage_report": {
                "unexplained_failure_ids": ["f0"],
                "unexplained_mismatches": 1,
            },
            "replay_verification": {
                "replay_counterexample": True,
                "replay_verification_status": "REPLAY_COUNTEREXAMPLE",
            },
            "evidence_grade_level": 3,
            "evidence_status": "ROOT_CAUSE_CANDIDATE",
            "admission_status": "INPUT_VALIDATED",
        }
        st = dsm.ingest_engine_report(report)
        self.assertIn("capture_x:pi_x", st.excluded_hypotheses)
        self.assertTrue(any("NEW_COUNTEREXAMPLE" in r.progress for r in st.rounds))

    def test_llm_forbidden_actions_rejected(self) -> None:
        gw = LLMActionGateway(DiagnosisStateManager())
        for bad in sorted(FORBIDDEN_ACTIONS):
            res = gw.apply(LLMActionRequest(action=bad))
            self.assertFalse(res.accepted, msg=bad)

    def test_llm_replay_blocked_when_admission_fail_closed(self) -> None:
        dsm = DiagnosisStateManager()
        dsm.fail_closed_step("step2_admission", "PROTOCOL_MISMATCH")
        gw = LLMActionGateway(dsm)
        res = gw.apply(LLMActionRequest(action="REQUEST_REPLAY"))
        self.assertFalse(res.accepted)

    def test_llm_propose_and_stop_refusal(self) -> None:
        dsm = DiagnosisStateManager()
        gw = LLMActionGateway(dsm)
        gw.apply(LLMActionRequest(action="PROPOSE_HYPOTHESIS", args={"hypothesis": "h_a"}))
        gw.apply(LLMActionRequest(action="PROPOSE_HYPOTHESIS", args={"hypothesis": "h_b"}))
        gw.apply(LLMActionRequest(action="REQUEST_RECAPTURE", args={"signals": ["clk_i"]}))
        res = gw.apply(LLMActionRequest(action="STOP", args={"reason": "inseparable"}))
        self.assertTrue(res.accepted)
        self.assertEqual(dsm.state.convergence, ConvergenceKind.EXPLICIT_REFUSAL.value)
        self.assertIn("clk_i", dsm.state.suggested_recapture_signals)

    def test_skill_failure_table_complete(self) -> None:
        table = skill_step_failure_table()
        self.assertEqual(len(table), 5)
        self.assertEqual({r["step"] for r in table}, {"0", "1", "2", "3", "4"})


if __name__ == "__main__":
    unittest.main()
