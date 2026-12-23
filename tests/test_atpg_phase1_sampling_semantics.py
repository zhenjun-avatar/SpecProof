"""
Phase 1: unified TimelineIR / SamplingPolicy contract.

Exit criteria (ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION §8):
  - walking-one / gate-level unload mapping matches physical event truth
  - uncertain sampling must not promote to L4/L5
"""

from __future__ import annotations

import unittest

from engine.atpg.compare_coordinate_mapper import CompareCoordinateMapper
from engine.atpg.evidence_grade import EvidenceGradeClassifier
from engine.atpg.sampling_semantics import (
    CALIB_AMBIGUOUS,
    CALIB_CALIBRATED,
    CALIB_DECLARED,
    CALIB_UNCALIBRATED,
    CAPTURE_Q_NEXT_EDGE_SETTLED,
    SamplingPolicy,
    calibrate_unload_strobe,
    case16_u3b_physical_calibration_observations,
)
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import (
    CanonicalScanCell,
    CanonicalScanChain,
    EvidenceIR,
)


class TestPhase1SamplingSemantics(unittest.TestCase):
    def test_case16_u3b_physical_calibrates_post_edge(self) -> None:
        obs = case16_u3b_physical_calibration_observations(n_cells=1087)
        pol = calibrate_unload_strobe(obs)
        self.assertEqual(pol.calibration_status, CALIB_CALIBRATED)
        self.assertEqual(pol.strobe_edge_relation, "POST_EDGE")
        self.assertTrue(pol.post_edge_advances_cell)
        self.assertEqual(pol.capture_q_sample, CAPTURE_Q_NEXT_EDGE_SETTLED)
        self.assertTrue(pol.is_proof_safe)

        cell, eff, st = pol.map_unload_shift_to_cell_index(
            n_cells=1087, shift_cycle=886, chain_direction="SI_TO_SO"
        )
        self.assertEqual(st, "MAPPED_OK")
        self.assertEqual(cell, 199)
        self.assertEqual(eff, 887)  # 886 + POST_EDGE advance

        # PRE_EDGE would wrongly map 886 -> cell 200
        pre = SamplingPolicy(strobe_edge_relation="PRE_EDGE", post_edge_advances_cell=False)
        wrong, _, st2 = pre.map_unload_shift_to_cell_index(
            n_cells=1087, shift_cycle=886, chain_direction="SI_TO_SO"
        )
        self.assertEqual(st2, "MAPPED_OK")
        self.assertEqual(wrong, 200)

    def test_mapper_uses_declared_policy_for_case16_coords(self) -> None:
        cells = [
            CanonicalScanCell(
                chain_id="c0",
                cell_index=i,
                cell_path=f"c{i}",
                rtl_signal=f"q{i}",
                reg_bit=0,
                polarity="+",
                clock_domain="clk",
                se_signal="se",
            )
            for i in range(8)
        ]
        ir = CanonicalScanIR(module="t")
        ir.shift_clock = "clk"
        ir.scan_chains["c0"] = CanonicalScanChain(
            chain_id="c0",
            scan_in_port="si",
            scan_out_port="so",
            cells=cells,
        )
        ir.test_procedure = {
            "strobe_edge_relation": "POST_EDGE",
            "post_edge_advances_cell": True,
            "capture_q_sample": CAPTURE_Q_NEXT_EDGE_SETTLED,
            "sampling_declared": True,
            "sampling_calibration_status": CALIB_DECLARED,
        }
        ir.sync_sub_models()
        mapped = CompareCoordinateMapper.map_compare_point_to_cell(
            ir=ir,
            pattern_id="p0",
            chain_or_channel="so",
            shift_cycle=0,
            expected="H",
            observed="L",
        )[0]
        self.assertEqual(mapped.scan_cell_index, 6)
        self.assertEqual(mapped.edge_relation, "POST_EDGE")

    def test_capture_q_snapshot_index_is_policy_driven(self) -> None:
        same = SamplingPolicy(
            strobe_edge_relation="PRE_EDGE",
            capture_q_sample="SAME_EDGE",
            calibration_status=CALIB_DECLARED,
        )
        nxt = SamplingPolicy(
            strobe_edge_relation="POST_EDGE",
            post_edge_advances_cell=True,
            capture_q_sample=CAPTURE_Q_NEXT_EDGE_SETTLED,
            calibration_status=CALIB_DECLARED,
        )
        self.assertEqual(same.capture_state_snapshot_index(10, 20), 10)
        self.assertEqual(nxt.capture_state_snapshot_index(10, 20), 11)
        self.assertEqual(nxt.capture_state_snapshot_index(19, 20), 19)

    def test_uncalibrated_sampling_blocks_l4_l5(self) -> None:
        ev = EvidenceIR()
        ev.evidence_status = "VERIFIED_BY_REPLAY"
        ev.admission_status = "INPUT_VALIDATED"
        ev.divergence_status = "DIVERGENCE_LOCATED"
        ev.mechanism_proof_status = "MECHANISM_PROVEN"
        ev.counterfactual_verified = True
        ev.forward_reproduction_verified = True
        ev.is_unique_minimal_explanation = True
        ev.uniqueness_query_status = "UNSAT"
        ev.replay_verification_status = "VERIFIED_BY_REPLAY"

        report = {
            "explanation_coverage_report": {
                "explanation_coverage": 1.0,
                "unexplained_mismatches": 0,
                "total_mismatches": 1,
                "incomplete_coverage": False,
            },
            "replay_verification": {
                "intervention_effective": True,
                "all_comparisons_passed": True,
                "healthy_value_proven_repair": True,
                "root_cause_unique": True,
                "replay_verification_status": "VERIFIED_BY_REPLAY",
            },
            "sampling_policy": {
                "calibration_status": CALIB_UNCALIBRATED,
                "is_proof_safe": False,
            },
        }
        graded = EvidenceGradeClassifier.classify(ev, report=report)
        self.assertLess(graded.evidence_grade_level, 4)
        self.assertIn("FAIL_CLOSED", graded.dimensions.admission_status)

        report["sampling_policy"] = {
            "calibration_status": CALIB_CALIBRATED,
            "is_proof_safe": True,
        }
        graded_ok = EvidenceGradeClassifier.classify(ev, report=report)
        self.assertGreaterEqual(graded_ok.evidence_grade_level, 4)

    def test_ambiguous_calibration_is_not_proof_safe(self) -> None:
        pol = SamplingPolicy(
            strobe_edge_relation="PRE_EDGE",
            calibration_status=CALIB_AMBIGUOUS,
        )
        self.assertFalse(pol.is_proof_safe)

    def test_timeline_ir_attaches_sampling_on_build(self) -> None:
        from frontend_passes.canonical_atpg_ir import TimelineIR

        tl = TimelineIR()
        tl.build_expected_timeline(
            n_snaps=16,
            chain_lengths=[8],
            se_active_val=1,
            test_procedure={
                "strobe_edge_relation": "POST_EDGE",
                "sampling_declared": True,
            },
        )
        self.assertIsNotNone(tl.sampling_policy)
        assert tl.sampling_policy is not None
        self.assertEqual(tl.sampling_policy.strobe_edge_relation, "POST_EDGE")
        self.assertTrue(tl.sampling_policy.is_proof_safe)
        d = tl.to_dict()
        self.assertEqual(d["sampling_policy"]["strobe_edge_relation"], "POST_EDGE")

    def test_auto_calibrate_sampling_from_vcd_and_flog(self) -> None:
        from engine.atpg.sampling_semantics import auto_calibrate_sampling_from_vcd_and_flog
        from frontend_passes.canonical_atpg_ir import FailureLogRecord

        cells = [
            CanonicalScanCell(
                chain_id="c0",
                cell_index=i,
                cell_path=f"c{i}",
                rtl_signal=f"q{i}",
                reg_bit=0,
                polarity="+",
                clock_domain="clk",
                se_signal="se",
            )
            for i in range(4)
        ]
        ir = CanonicalScanIR(module="t")
        ir.shift_clock = "clk"
        ir.scan_enable_signal = "se"
        ir.scan_enable_active_val = 1
        ir.scan_chains["c0"] = CanonicalScanChain(
            chain_id="c0",
            scan_in_port="si",
            scan_out_port="so",
            cells=cells,
        )
        # Capture-X at cell 2 (q2) on capture cycle t=1 (se=0), unloaded at sc=0 under POST_EDGE (3 - (0+1) = 2)
        ir.failure_log_records = [
            FailureLogRecord("p0", "c0", 0, "0", "X"),
        ]
        val_snaps = [
            {"se": 1, "q0": 0, "q1": 0, "q2": 0, "q3": 0},
            {"se": 0, "q0": 0, "q1": 0, "q2": 0, "q3": 0},
            {"se": 1, "q0": 0, "q1": 0, "q2": 0, "q3": 0},
        ]
        xmask_snaps = [
            {"q0": 0, "q1": 0, "q2": 0, "q3": 0},
            {"q0": 0, "q1": 0, "q2": 1, "q3": 0},
            {"q0": 0, "q1": 0, "q2": 0, "q3": 1},
        ]
        pol = auto_calibrate_sampling_from_vcd_and_flog(ir, val_snaps, xmask_snaps)
        self.assertIsNotNone(pol)
        assert pol is not None
        self.assertEqual(pol.calibration_status, CALIB_CALIBRATED)
        self.assertEqual(pol.strobe_edge_relation, "POST_EDGE")
        self.assertTrue(pol.is_proof_safe)


if __name__ == "__main__":
    unittest.main()
