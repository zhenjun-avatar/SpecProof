"""
Phase 11 Acceptance Tests (`tests/test_atpg_phase11_evidence_grades.py`).

Verifies `docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:426-456`:
  - Six evidence grades L0–L5 with independent dimensions
  - Only L5 maps to DIAGNOSED_ROOT_CAUSE
  - U3-style narrative: local RX X proven + protocol mismatch + incomplete failure set;
    no physical metastability claim; no repair complete
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.evidence_grade import (
    EVIDENCE_GRADES,
    GRADE_LEVEL,
    EvidenceGradeClassifier,
)
from engine.atpg.evidence_verifier import EvidenceVerifier
from frontend_passes.canonical_atpg_ir import EvidenceIR, VerificationCheckItem


class TestATPGPhase11EvidenceGrades(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="traceproof_p11_"))
        self.case16 = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_grade_catalog_and_levels(self) -> None:
        self.assertEqual(len(EVIDENCE_GRADES), 6)
        self.assertEqual(GRADE_LEVEL["INPUT_INVALID"], 0)
        self.assertEqual(GRADE_LEVEL["VERIFIED_BY_REPLAY"], 5)

    def test_02_l0_input_invalid(self) -> None:
        ev = EvidenceIR(
            evidence_status="ROOT_CAUSE_CANDIDATE",
            admission_status="INPUT_INCONSISTENT",
            admission_statuses=["INPUT_INCONSISTENT"],
            divergence_status="DIVERGENCE_LOCATED",
        )
        g = EvidenceGradeClassifier.classify(ev)
        self.assertEqual(g.evidence_grade, "INPUT_INVALID")
        self.assertEqual(g.evidence_grade_level, 0)
        self.assertEqual(g.report_status, "INPUT_INVALID")
        self.assertIn("not trusted", g.production_summary)

    def test_03_l2_component_violation(self) -> None:
        ev = EvidenceIR(
            evidence_status="BEHAVIOR_VIOLATION_PROVEN",
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status="LOCALIZED_UNIQUE",
            mechanism_proof_status="MECHANISM_AMBIGUOUS",
            counterfactual_verified=True,
            admission_status="INPUT_VALIDATED",
        )
        g = EvidenceGradeClassifier.classify(ev)
        self.assertEqual(g.evidence_grade, "COMPONENT_VIOLATION_PROVEN")
        self.assertEqual(g.evidence_grade_level, 2)
        self.assertEqual(g.report_status, "COMPONENT_VIOLATION_PROVEN")
        self.assertNotEqual(g.report_status, "DIAGNOSED_ROOT_CAUSE")

    def test_04_l3_local_cause_not_diagnosed_root_cause(self) -> None:
        ev = EvidenceIR(
            evidence_status="ROOT_CAUSE_PROVEN",
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status="LOCALIZED_UNIQUE",
            mechanism_proof_status="MECHANISM_PROVEN",
            counterfactual_verified=True,
            forward_reproduction_verified=True,
            is_unique_minimal_explanation=True,
            uniqueness_query_status="UNSAT",
            admission_status="INPUT_VALIDATED",
        )
        g = EvidenceGradeClassifier.classify(
            ev,
            coverage={
                "total_mismatches": 3,
                "unexplained_mismatches": 2,
                "explanation_coverage": 0.333,
                "incomplete_coverage": True,
            },
        )
        self.assertEqual(g.evidence_grade, "LOCAL_CAUSE_PROVEN")
        self.assertEqual(g.report_status, "LOCAL_CAUSE_PROVEN")
        self.assertFalse(g.dimensions.failure_set_explained)
        self.assertNotEqual(g.report_status, "DIAGNOSED_ROOT_CAUSE")

    def test_05_l4_failure_set_explained(self) -> None:
        ev = EvidenceIR(
            evidence_status="ROOT_CAUSE_PROVEN",
            divergence_status="DIVERGENCE_LOCATED",
            mechanism_proof_status="MECHANISM_PROVEN",
            counterfactual_verified=True,
            forward_reproduction_verified=True,
            is_unique_minimal_explanation=True,
            uniqueness_query_status="UNSAT",
            admission_status="INPUT_VALIDATED",
        )
        g = EvidenceGradeClassifier.classify(
            ev,
            coverage={
                "total_mismatches": 1,
                "unexplained_mismatches": 0,
                "explanation_coverage": 1.0,
                "incomplete_coverage": False,
            },
        )
        self.assertEqual(g.evidence_grade, "FAILURE_SET_EXPLAINED")
        self.assertEqual(g.evidence_grade_level, 4)
        self.assertEqual(g.report_status, "FAILURE_SET_EXPLAINED")
        self.assertTrue(g.dimensions.failure_set_explained)
        self.assertNotEqual(g.report_status, "DIAGNOSED_ROOT_CAUSE")

    def test_06_l5_verified_by_replay_is_only_diagnosed_root_cause(self) -> None:
        ev = EvidenceIR(
            evidence_status="VERIFIED_BY_REPLAY",
            divergence_status="DIVERGENCE_LOCATED",
            mechanism_proof_status="MECHANISM_PROVEN",
            counterfactual_verified=True,
            forward_reproduction_verified=True,
            is_unique_minimal_explanation=True,
            uniqueness_query_status="UNSAT",
            replay_verification_status="VERIFIED_BY_REPLAY",
            admission_status="INPUT_VALIDATED",
        )
        g = EvidenceGradeClassifier.classify(
            ev,
            coverage={
                "total_mismatches": 1,
                "unexplained_mismatches": 0,
                "explanation_coverage": 1.0,
                "incomplete_coverage": False,
            },
            replay={
                "intervention_effective": True,
                "all_comparisons_passed": True,
                "root_cause_unique": True,
                "healthy_value_proven_repair": True,
                "replay_verification_status": "VERIFIED_BY_REPLAY",
            },
        )
        self.assertEqual(g.evidence_grade, "VERIFIED_BY_REPLAY")
        self.assertEqual(g.evidence_grade_level, 5)
        self.assertEqual(g.report_status, "DIAGNOSED_ROOT_CAUSE")
        self.assertTrue(g.repair_verified)

    def test_07_u3_style_narrative_independent_dimensions(self) -> None:
        """Plan example: local cio_rx_i→RX sync X, protocol mismatch, incomplete set."""
        ev = EvidenceIR(
            evidence_status="ROOT_CAUSE_CANDIDATE",
            admission_status="PROTOCOL_MISMATCH",
            admission_statuses=["PROTOCOL_MISMATCH", "REFERENCE_MISMATCH"],
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status="LOCALIZED_UNIQUE",
            mechanism_proof_status="CANDIDATE_ONLY",
            counterfactual_verified=True,
            forward_reproduction_verified=True,
            uniqueness_query_status="UNSAT",
            is_unique_minimal_explanation=True,
            unmodeled_boundaries=["PHASE6_PROTOCOL_OR_REFERENCE_MISMATCH:capture pulses"],
            verification_checklist=[
                VerificationCheckItem(
                    "V0_PHASE6_ADMISSION_GATE",
                    "phase6",
                    False,
                    "PROTOCOL_MISMATCH",
                ),
                VerificationCheckItem(
                    "V0_PHASE9_EXPLANATION_COVERAGE",
                    "phase9",
                    False,
                    "unexplained remain",
                ),
            ],
        )
        report = {
            "diagnosed_mode": "capture_x_mismatch",
            "capture_x_mismatch_analysis": {
                "affected_scan_cells": ["uart_core_sync_rx_intq", "uart_core_rx_sync"],
                "root_x_sources": [{"signal": "cio_rx_i", "category": "CDC_METASTABLE"}],
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
            },
            "explanation_coverage_report": {
                "total_mismatches": 31,
                "unexplained_mismatches": 29,
                "explanation_coverage": 0.0645,
                "incomplete_coverage": True,
            },
            "admission_status": "PROTOCOL_MISMATCH",
            "admission_statuses": ["PROTOCOL_MISMATCH", "REFERENCE_MISMATCH"],
        }
        g = EvidenceGradeClassifier.classify(ev, report=report)
        self.assertEqual(g.evidence_grade, "LOCAL_CAUSE_PROVEN")
        self.assertLess(g.evidence_grade_level, 4)
        self.assertNotEqual(g.report_status, "DIAGNOSED_ROOT_CAUSE")
        self.assertTrue(g.dimensions.protocol_or_reference_mismatch)
        self.assertFalse(g.dimensions.failure_set_explained)
        self.assertFalse(g.metastability_confirmed)
        self.assertFalse(g.repair_verified)
        summary = g.production_summary
        self.assertIn("cio_rx_i", summary)
        self.assertIn("RX synchronizer", summary)
        self.assertIn("protocol mismatch", summary)
        self.assertIn("not fully explained", summary)
        self.assertIn("metastability", summary)
        self.assertIn("Repair not confirmed", summary)

    def test_08_protocol_mismatch_blocks_l4_even_if_x_subset_covered(self) -> None:
        ev = EvidenceIR(
            evidence_status="ROOT_CAUSE_CANDIDATE",
            admission_status="PROTOCOL_MISMATCH",
            admission_statuses=["PROTOCOL_MISMATCH"],
            divergence_status="DIVERGENCE_LOCATED",
            mechanism_proof_status="CANDIDATE_ONLY",
            forward_reproduction_verified=True,
            counterfactual_verified=True,
            unmodeled_boundaries=["PHASE6_PROTOCOL_OR_REFERENCE_MISMATCH:x"],
        )
        g = EvidenceGradeClassifier.classify(
            ev,
            report={
                "capture_x_mismatch_analysis": {
                    "affected_scan_cells": ["uart_core_rx_sync"],
                    "root_x_sources": [{"signal": "cio_rx_i", "category": "CDC_METASTABLE"}],
                    "forward_reproduction_verified": True,
                    "counterfactual_verified": True,
                }
            },
            coverage={
                "total_mismatches": 1,
                "unexplained_mismatches": 0,
                "explanation_coverage": 1.0,
                "incomplete_coverage": False,
            },
        )
        self.assertEqual(g.evidence_grade, "LOCAL_CAUSE_PROVEN")
        self.assertNotIn("FAILURE_SET_EXPLAINED", g.achieved_grades)

    @unittest.skipUnless(
        (ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "sim" / "u3_rx_x_capture.vcd").exists(),
        "Case 16 U3 artifacts missing",
    )
    def test_09_case16_u3d_live_grade_not_diagnosed_root_cause(self) -> None:
        report = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=self.case16 / "dft" / "uart_scan_clean.v",
            vcd_path=self.case16 / "sim" / "u3_rx_x_capture.vcd",
            output_dir=self.tmp / "p11_u3d",
            stil_path=self.case16 / "dft" / "uart_scan.spf",
            scandef_path=self.case16 / "dft" / "uart_scan.scandef",
            liberty_path=self.case16 / "sky130_fd_sc_hd__tt_025C_1v80.lib",
            failure_log_path=self.case16 / "sim" / "u3_rx_x_capture.flog",
            golden_vcd_path=self.case16 / "sim" / "u0_clean.vcd",
            verify_replay=False,
            scenario_tag="p11_u3d",
        )
        self.assertIn("evidence_grade", report)
        self.assertIn("production_summary", report)
        self.assertNotEqual(report["status"], "DIAGNOSED_ROOT_CAUSE")
        self.assertLessEqual(int(report["evidence_grade_level"]), 3)
        self.assertIn(report["evidence_grade"], ("LOCAL_CAUSE_PROVEN", "COMPONENT_VIOLATION_PROVEN", "DIVERGENCE_LOCATED"))
        dims = report.get("evidence_dimensions") or {}
        self.assertTrue(dims.get("protocol_or_reference_mismatch"))
        self.assertFalse(report.get("metastability_confirmed"))
        self.assertFalse(report.get("repair_verified"))
        summary = report.get("production_summary") or ""
        self.assertTrue(
            "protocol" in summary or "not fully explained" in summary or "cio_rx_i" in summary,
            msg=summary,
        )

    def test_10_verifier_compute_evidence_grade_helper(self) -> None:
        ev = EvidenceIR(evidence_status="DIVERGENCE_LOCATED", divergence_status="DIVERGENCE_LOCATED")
        d = EvidenceVerifier.compute_evidence_grade(ev, report={})
        self.assertEqual(d["evidence_grade"], "DIVERGENCE_LOCATED")
        self.assertIn("dimensions", d)


if __name__ == "__main__":
    unittest.main()
