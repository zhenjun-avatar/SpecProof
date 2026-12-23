"""
Phase 9 Acceptance Tests (`tests/test_atpg_phase9_multi_fault_explanation_coverage.py`).

Verifies `docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:309-363`:
  - Unified failure-atom set + MaxSAT minimal explanation hitting-set.
  - Explained mismatches require FORWARD_SAT or REPLAY (not cone adjacency).
  - Incomplete coverage demotes ROOT_CAUSE_PROVEN → ROOT_CAUSE_CANDIDATE.
  - Case 16 U3-D (X + protocol) must not claim DIAGNOSED_ROOT_CAUSE / complete debug.
  - Case 16 U3-B (single X, 1-cap) may keep full coverage when the sole mismatch is X.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.evidence_verifier import EvidenceVerifier
from engine.atpg.failure_explanation_coverage import (
    CandidateCoverageView,
    FailureExplanationCoverage,
)
from engine.atpg.multi_fault_diagnosis import (
    CandidateExplanation,
    FailureAtom,
    MultiFaultDiagnosisSolver,
)
from frontend_passes.canonical_atpg_ir import EvidenceIR, FailureLogRecord


class TestATPGPhase9MultiFaultExplanationCoverage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="traceproof_p9_"))
        self.case16 = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_cone_adjacency_alone_does_not_count_as_explained(self) -> None:
        atoms = [
            FailureAtom("f0", simulated_symbol="0", mapped_rtl_signal="a"),
            FailureAtom("f1", simulated_symbol="1", mapped_rtl_signal="b"),
        ]
        cone_only = CandidateExplanation(
            candidate_id="x:cio_rx_i",
            kind="CAPTURE_X",
            claimed_failure_ids=["f0", "f1"],
            verified_failure_ids=[],  # claimed via cone, not verified
            attribution_method="UNVERIFIED_CONE",
        )
        res = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, [cone_only])
        self.assertIsNotNone(res.coverage)
        self.assertEqual(res.coverage.total_mismatches, 2)
        self.assertEqual(res.coverage.explained_mismatches, 0)
        self.assertEqual(res.coverage.unexplained_mismatches, 2)
        self.assertTrue(res.coverage.incomplete_coverage)

    def test_02_forward_sat_credits_only_verified_ids(self) -> None:
        atoms = [
            FailureAtom("fx", simulated_symbol="x", is_x_mismatch=True),
            FailureAtom("fh", simulated_symbol="0", is_x_mismatch=False),
        ]
        x_cand = CandidateExplanation(
            candidate_id="x:cio_rx_i",
            kind="CAPTURE_X",
            claimed_failure_ids=["fx", "fh"],
            verified_failure_ids=["fx"],
            attribution_method="FORWARD_SAT",
            forward_reproduction_verified=True,
        )
        proto = CandidateExplanation(
            candidate_id="protocol_or_reference_mismatch",
            kind="PROTOCOL",
            claimed_failure_ids=["fx", "fh"],
            verified_failure_ids=[],
            attribution_method="PROTOCOL",
        )
        res = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, [x_cand, proto])
        self.assertEqual(res.coverage.explained_mismatches, 1)
        self.assertEqual(res.coverage.unexplained_mismatches, 1)
        self.assertIn("fh", res.coverage.unexplained_failure_ids)
        self.assertTrue(res.coverage.incomplete_coverage)

        ev = EvidenceIR(evidence_status="ROOT_CAUSE_PROVEN", diagnosis_grade="CAUSAL_PROOF")
        blocked, reasons = FailureExplanationCoverage.apply_incomplete_coverage_gate(ev, res.coverage)
        self.assertTrue(blocked)
        self.assertEqual(ev.evidence_status, "ROOT_CAUSE_CANDIDATE")
        self.assertTrue(any("unexplained" in r for r in reasons))
        self.assertTrue(
            any(c.step_id == "V0_PHASE9_EXPLANATION_COVERAGE" and not c.passed for c in ev.verification_checklist)
        )

    def test_03_full_verified_coverage_keeps_proof(self) -> None:
        atoms = [FailureAtom("fx", simulated_symbol="x", is_x_mismatch=True)]
        x_cand = CandidateExplanation(
            candidate_id="x:sync",
            kind="CAPTURE_X",
            claimed_failure_ids=["fx"],
            verified_failure_ids=["fx"],
            attribution_method="FORWARD_SAT",
            forward_reproduction_verified=True,
        )
        res = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, [x_cand])
        self.assertEqual(res.coverage.explanation_coverage, 1.0)
        self.assertFalse(res.coverage.incomplete_coverage)

        ev = EvidenceIR(evidence_status="ROOT_CAUSE_PROVEN")
        blocked, _ = EvidenceVerifier.apply_phase9_explanation_coverage_gate(ev, res.coverage)
        self.assertFalse(blocked)
        self.assertEqual(ev.evidence_status, "ROOT_CAUSE_PROVEN")

    def test_04_maxsat_enumerates_competing_minimal_sets(self) -> None:
        atoms = [FailureAtom("f0"), FailureAtom("f1")]
        c_a = CandidateExplanation(
            candidate_id="A",
            kind="OTHER",
            verified_failure_ids=["f0"],
            attribution_method="FORWARD_SAT",
        )
        c_b = CandidateExplanation(
            candidate_id="B",
            kind="OTHER",
            verified_failure_ids=["f1"],
            attribution_method="FORWARD_SAT",
        )
        c_ab = CandidateExplanation(
            candidate_id="AB",
            kind="OTHER",
            verified_failure_ids=["f0", "f1"],
            attribution_method="FORWARD_SAT",
        )
        # A+B (card 2) vs AB (card 1) → min should be {AB}
        res = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, [c_a, c_b, c_ab])
        self.assertTrue(res.solved)
        self.assertEqual(res.minimum_cardinality, 1)
        self.assertIn(["AB"], res.minimal_explanation_sets)

        # Two disjoint min covers of card 2 when AB removed
        res2 = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, [c_a, c_b])
        self.assertEqual(res2.minimum_cardinality, 2)
        self.assertEqual(res2.uniqueness_query_status, "UNSAT")  # only one set of size 2: {A,B}
        # Add alternate pair C covering same
        c_c = CandidateExplanation(
            candidate_id="C",
            kind="OTHER",
            verified_failure_ids=["f0"],
            attribution_method="FORWARD_SAT",
        )
        c_d = CandidateExplanation(
            candidate_id="D",
            kind="OTHER",
            verified_failure_ids=["f1"],
            attribution_method="FORWARD_SAT",
        )
        res3 = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, [c_a, c_b, c_c, c_d])
        self.assertEqual(res3.minimum_cardinality, 2)
        self.assertGreaterEqual(len(res3.competing_explanations), 2)
        self.assertEqual(res3.uniqueness_query_status, "SAT")

    def test_05_propose_capture_x_does_not_verify_hl_mismatches(self) -> None:
        recs = [
            FailureLogRecord("p0", "chain_0", 10, "1", "x"),
            FailureLogRecord("p0", "chain_0", 11, "1", "0"),
            FailureLogRecord("p0", "chain_0", 12, "0", "1"),
        ]
        atoms = MultiFaultDiagnosisSolver.collect_failure_atoms(failure_log_records=recs)
        self.assertEqual(len(atoms), 3)
        cands = MultiFaultDiagnosisSolver.propose_candidates(
            atoms,
            diagnosed_mode="capture_x_mismatch",
            capture_x_analysis={
                "affected_scan_cells": ["uart_core_rx_sync"],
                "root_x_sources": [{"signal": "cio_rx_i", "category": "CDC_METASTABLE"}],
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
                "alternative_x_sources": [],
            },
            protocol_audit={"protocol_mismatch_detected": True, "capture_pulse_mismatch_detected": True},
            admission_statuses=["PROTOCOL_MISMATCH"],
        )
        kinds = {c.kind for c in cands}
        self.assertIn("CAPTURE_X", kinds)
        self.assertIn("PROTOCOL", kinds)
        x_cand = next(c for c in cands if c.kind == "CAPTURE_X")
        self.assertEqual(x_cand.attribution_method, "FORWARD_SAT")
        self.assertEqual(len(x_cand.verified_failure_ids), 1)
        res = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, cands)
        self.assertEqual(res.coverage.explained_mismatches, 1)
        self.assertEqual(res.coverage.unexplained_mismatches, 2)

    def test_06_new_mismatches_after_repair_block_complete_claim(self) -> None:
        view = CandidateCoverageView(
            candidate_id="x",
            kind="CAPTURE_X",
            explained_failure_ids=["f0"],
            unexplained_failure_ids=[],
            attribution_method="REPLAY",
            repair_introduces_new_errors=True,
            new_mismatch_ids=["new0"],
        )
        cov = FailureExplanationCoverage.build_report(
            failure_ids=["f0"],
            per_candidate=[view],
            new_mismatch_ids=["new0"],
        )
        self.assertEqual(cov.new_mismatches, 1)
        self.assertTrue(cov.incomplete_coverage)
        ev = EvidenceIR(evidence_status="VERIFIED_BY_REPLAY")
        blocked, reasons = FailureExplanationCoverage.apply_incomplete_coverage_gate(ev, cov)
        self.assertTrue(blocked)
        self.assertEqual(ev.evidence_status, "ROOT_CAUSE_CANDIDATE")
        self.assertTrue(any("new mismatch" in r for r in reasons))

    @unittest.skipUnless(
        (ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "sim" / "u3_rx_x_capture.vcd").exists(),
        "Case 16 U3 artifacts missing",
    )
    def test_07_case16_u3d_incomplete_coverage_blocks_diagnosed_root_cause(self) -> None:
        netlist = self.case16 / "dft" / "uart_scan_clean.v"
        stil = self.case16 / "dft" / "uart_scan.spf"
        scandef = self.case16 / "dft" / "uart_scan.scandef"
        liberty = self.case16 / "sky130_fd_sc_hd__tt_025C_1v80.lib"
        vcd = self.case16 / "sim" / "u3_rx_x_capture.vcd"
        flog = self.case16 / "sim" / "u3_rx_x_capture.flog"
        report = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist,
            vcd_path=vcd,
            output_dir=self.tmp_dir / "u3d_p9",
            stil_path=stil,
            scandef_path=scandef,
            liberty_path=liberty,
            failure_log_path=flog,
            golden_vcd_path=self.case16 / "sim" / "u0_clean.vcd",
            verify_replay=False,
            scenario_tag="p9_u3d",
        )
        self.assertIn("explanation_coverage_report", report)
        self.assertGreater(report["total_mismatches"], 1)
        self.assertGreater(report["unexplained_mismatches"], 0)
        self.assertLess(report["explanation_coverage"], 1.0)
        self.assertNotEqual(report["status"], "DIAGNOSED_ROOT_CAUSE")
        self.assertNotIn(report["evidence_status"], ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY"))
        checklist = (report.get("evidence_verification") or {}).get("verification_checklist") or []
        self.assertTrue(
            any(c.get("step_id") == "V0_PHASE9_EXPLANATION_COVERAGE" for c in checklist),
            msg="Phase 9 checklist item missing",
        )

    @unittest.skipUnless(
        (
            ROOT
            / "artifacts"
            / "case16_opentitan_uart_atpg_out"
            / "sim_u3_control"
            / "u3b_rx_x_1cap.vcd"
        ).exists(),
        "Case 16 U3-B control dump missing",
    )
    def test_08_case16_u3b_single_x_can_reach_full_coverage(self) -> None:
        netlist = self.case16 / "dft" / "uart_scan_clean.v"
        stil = self.case16 / "dft" / "uart_scan.spf"
        scandef = self.case16 / "dft" / "uart_scan.scandef"
        liberty = self.case16 / "sky130_fd_sc_hd__tt_025C_1v80.lib"
        vcd = self.case16 / "sim_u3_control" / "u3b_rx_x_1cap.vcd"
        flog = self.case16 / "sim_u3_control" / "u3b_rx_x_1cap.flog"
        report = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist,
            vcd_path=vcd,
            output_dir=self.tmp_dir / "u3b_p9",
            stil_path=stil,
            scandef_path=scandef,
            liberty_path=liberty,
            failure_log_path=flog if flog.exists() else None,
            golden_vcd_path=self.case16 / "sim" / "u0_clean.vcd",
            verify_replay=False,
            scenario_tag="p9_u3b",
        )
        self.assertIn("explanation_coverage", report)
        # Single X unload mismatch should be fully explained when forward SAT succeeds.
        if report.get("diagnosed_mode") == "capture_x_mismatch" and report.get("total_mismatches", 0) >= 1:
            cx = report.get("capture_x_mismatch_analysis") or {}
            if cx.get("forward_reproduction_verified"):
                self.assertEqual(report["unexplained_mismatches"], 0)
                self.assertEqual(report["explanation_coverage"], 1.0)


if __name__ == "__main__":
    unittest.main()
