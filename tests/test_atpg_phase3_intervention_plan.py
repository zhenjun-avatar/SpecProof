"""
Phase 3: per-compare proof, InterventionPlan, full unmasked Replay scope, revoke.
"""

from __future__ import annotations

import unittest

from engine.atpg.design_replay_engine import CompareCoord, DesignReplayEngine, ReplayRequest
from engine.atpg.evidence_grade import EvidenceGradeClassifier
from engine.atpg.intervention_plan import (
    ComparePointProof,
    build_intervention_plan_from_diagnosis,
    causal_signals_for_attribution,
    scan_unload_compare_scope,
)
from engine.atpg.multi_fault_diagnosis import CandidateExplanation, FailureAtom, MultiFaultDiagnosisSolver
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import (
    CanonicalScanCell,
    CanonicalScanChain,
    CausalHypothesis,
    CausalIR,
    EvidenceIR,
)


class TestPhase3InterventionPlan(unittest.TestCase):
    def _ir_n(self, n: int = 1087) -> CanonicalScanIR:
        ir = CanonicalScanIR(module="dut")
        cells = [
            CanonicalScanCell("c0", i, f"u/c{i}", f"q{i}") for i in range(n)
        ]
        ir.scan_chains["c0"] = CanonicalScanChain(
            chain_id="c0", scan_in_port="si", scan_out_port="so", cells=cells
        )
        return ir

    def test_full_unmasked_scope_is_chain_length_not_flog(self) -> None:
        ir = self._ir_n(1087)
        self.assertEqual(scan_unload_compare_scope(ir, pattern_count=1), 1087)
        self.assertEqual(scan_unload_compare_scope(ir, pattern_count=2), 2174)
        self.assertEqual(
            scan_unload_compare_scope(ir, pattern_count=1, tb_shift_length=1087), 1087
        )

    def test_build_plan_ready_with_exogenous_pi(self) -> None:
        ir = self._ir_n(8)
        cir = CausalIR(
            status="PROVEN_TO_ORIGIN",
            terminal_origins=["async_pi"],
            sequential_forwarders=["sync_a"],
            active_path=["async_pi", "sync_a", "sync_b"],
            hypotheses=[
                CausalHypothesis(
                    hypothesis_id="h1",
                    origin_class="PRIMARY_INPUT_X",
                    origin_object="async_pi",
                    status="ACTIVE",
                )
            ],
        )
        ir.causal_ir = cir
        plan = build_intervention_plan_from_diagnosis(
            diagnosed_mode="capture_x_mismatch",
            scan_ir=ir,
            root_x_signals=["async_pi"],
            causal_ir=cir,
            pattern_count=1,
        )
        self.assertEqual(plan.status, "READY")
        self.assertEqual(plan.full_unmasked_compare_scope, 8)
        self.assertEqual(plan.target_objects, ["async_pi"])
        self.assertTrue(plan.is_replay_ready)
        self.assertNotEqual(plan.full_unmasked_compare_scope, 1)  # not flog size

    def test_capture_x_does_not_auto_credit_unrelated_x_atoms(self) -> None:
        atoms = [
            FailureAtom(
                failure_id="f0",
                pattern_id="p0",
                chain_or_channel="so",
                shift_cycle=10,
                expected_symbol="L",
                simulated_symbol="X",
                mapped_rtl_signal="sync_b",
                mapped_cell_index=1,
                is_x_mismatch=True,
            ),
            FailureAtom(
                failure_id="f1",
                pattern_id="p0",
                chain_or_channel="so",
                shift_cycle=99,
                expected_symbol="H",
                simulated_symbol="X",
                mapped_rtl_signal="unrelated_q",
                mapped_cell_index=99,
                is_x_mismatch=True,
            ),
        ]
        cands = MultiFaultDiagnosisSolver.propose_candidates(
            atoms=atoms,
            diagnosed_mode="capture_x_mismatch",
            capture_x_analysis={
                "affected_scan_cells": ["sync_b"],
                "root_x_sources": [{"signal": "async_pi", "category": "PRIMARY_INPUT_X"}],
                "sequential_x_stages": ["sync_a"],
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
                "origin_proof_status": "PROVEN_TO_ORIGIN",
                "causal_ir": {
                    "active_path": ["async_pi", "sync_a", "sync_b"],
                    "terminal_origins": ["async_pi"],
                    "sequential_forwarders": ["sync_a"],
                },
            },
        )
        self.assertTrue(cands)
        verified = set(cands[0].verified_failure_ids)
        self.assertIn("f0", verified)
        self.assertNotIn("f1", verified)
        proofs = cands[0].proof_scope.get("compare_point_proofs") or []
        self.assertTrue(any(p["failure_id"] == "f0" and p["status"] == "PROVEN" for p in proofs))

    def test_replay_counterexample_revokes_coverage_credit(self) -> None:
        atoms = [
            FailureAtom(
                failure_id="f0",
                pattern_id="p0",
                chain_or_channel="so",
                shift_cycle=10,
                expected_symbol="L",
                simulated_symbol="X",
                mapped_rtl_signal="sync_b",
                is_x_mismatch=True,
            )
        ]
        cands = MultiFaultDiagnosisSolver.propose_candidates(
            atoms=atoms,
            diagnosed_mode="capture_x_mismatch",
            capture_x_analysis={
                "affected_scan_cells": ["sync_b"],
                "root_x_sources": [{"signal": "async_pi", "category": "PRIMARY_INPUT_X"}],
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
                "origin_proof_status": "PROVEN_TO_ORIGIN",
                "causal_ir": {
                    "active_path": ["async_pi", "sync_b"],
                    "terminal_origins": ["async_pi"],
                },
            },
            replay_info={
                "new_errors": True,
                "new_error_count": 2,
                "all_comparisons_passed": False,
                "intervention_effective": True,
            },
        )
        self.assertEqual(cands[0].verified_failure_ids, [])
        self.assertEqual(cands[0].attribution_method, "NONE")
        self.assertTrue(cands[0].repair_introduces_new_errors)

    def test_closed_loop_audit_rejects_flog_as_full_scope(self) -> None:
        plan = build_intervention_plan_from_diagnosis(
            diagnosed_mode="capture_x_mismatch",
            scan_ir=self._ir_n(1087),
            root_x_signals=["pi"],
            pattern_count=1,
        )
        req = ReplayRequest(
            diagnosed_mode="capture_x_mismatch",
            output_dir=__import__("pathlib").Path("."),
            scenario_tag="t",
            intervention_plan=plan,
            full_unmasked_compare_scope=1087,
        )
        diagnosis = [
            CompareCoord("p0", "so", 886, 0, "L", "X"),
        ]
        audit = DesignReplayEngine.evaluate_closed_loop_audit(
            req,
            orig_set=diagnosis,
            fix_set=[],
            rest_set=diagnosis,
            steps=[],
            capture_info={"pattern_count": 1, "shift_length": 1087},
            reference_version="v",
            diagnosis_set=diagnosis,
        )
        self.assertTrue(audit["flog_failure_count_is_not_full_scope"])
        self.assertEqual(audit["full_unmasked_compare_scope"], 1087)
        self.assertEqual(audit["tb_full_unmasked_scope"], 1087)
        self.assertTrue(audit["full_unmasked_scope_ok"])
        # Missing TB N must fail the full-scope gate.
        audit_bad = DesignReplayEngine.evaluate_closed_loop_audit(
            req,
            orig_set=diagnosis,
            fix_set=[],
            rest_set=diagnosis,
            steps=[],
            capture_info={"pattern_count": 1},
            reference_version="v",
            diagnosis_set=diagnosis,
        )
        self.assertFalse(audit_bad["full_unmasked_scope_ok"])
        self.assertFalse(audit_bad["passed"])

    def test_evidence_grade_revokes_l4_on_replay_counterexample(self) -> None:
        ev = EvidenceIR()
        ev.evidence_status = "VERIFIED_BY_REPLAY"
        ev.admission_status = "INPUT_VALIDATED"
        ev.divergence_status = "DIVERGENCE_LOCATED"
        ev.mechanism_proof_status = "MECHANISM_PROVEN"
        ev.counterfactual_verified = True
        ev.forward_reproduction_verified = True
        ev.is_unique_minimal_explanation = True
        ev.uniqueness_query_status = "UNSAT"
        ev.replay_verification_status = "REPLAY_COUNTEREXAMPLE"
        report = {
            "explanation_coverage_report": {
                "explanation_coverage": 1.0,
                "unexplained_mismatches": 0,
                "total_mismatches": 1,
                "incomplete_coverage": False,
            },
            "replay_verification": {
                "intervention_effective": True,
                "all_comparisons_passed": False,
                "healthy_value_proven_repair": True,
                "root_cause_unique": True,
                "replay_verification_status": "REPLAY_COUNTEREXAMPLE",
                "replay_counterexample": True,
            },
            "sampling_policy": {"calibration_status": "CALIBRATED", "is_proof_safe": True},
        }
        graded = EvidenceGradeClassifier.classify(ev, report=report)
        self.assertLess(graded.evidence_grade_level, 4)
        self.assertIn("PHASE3_REPLAY_REVOKE", graded.dimensions.admission_status)

    def test_causal_signals_for_attribution(self) -> None:
        sigs = causal_signals_for_attribution(
            {
                "root_x_sources": [{"signal": "pi"}],
                "affected_scan_cells": ["q1"],
                "sequential_x_stages": ["q0"],
            }
        )
        self.assertEqual(sigs, {"pi", "q1", "q0"})

    def test_golden_wave_without_time_hint_is_not_proven_repair(self) -> None:
        from engine.atpg.replay_healthy_value_resolver import ReplayHealthyValueResolver

        # No patterns/STIL → may fall through to golden wave / trial.
        # Without capture_time_hint, even a wave sample must not be proven_repair.
        res = ReplayHealthyValueResolver.resolve(
            "mystery_pi",
            golden_vcd_path=None,
            capture_time_hint=None,
            allow_trial_01=True,
        )
        self.assertFalse(res.proven_repair)

        # Explicit unit: mock path via public API contract on detail/source.
        # When only REQUEST_DEFAULT is available it is proven; trial is not.
        res2 = ReplayHealthyValueResolver.resolve(
            "mystery_pi",
            request_healthy_val=1,
            allow_trial_01=True,
        )
        self.assertTrue(res2.proven_repair)
        self.assertEqual(res2.source, "REQUEST_DEFAULT")


if __name__ == "__main__":
    unittest.main()
