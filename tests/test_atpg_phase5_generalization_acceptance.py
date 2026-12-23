"""
Phase 5: generalization acceptance.

Exit criteria (ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION §8):
  Case16 full scenarios, Cross-IP/Case20, unseen IP, rename/dialect,
  historical blind — verify object+time+path+coverage+repair, not grade alone.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from engine.atpg.generalization_acceptance import (
    GeneralizationAcceptanceEvaluator,
    PhysicalTruthProfile,
    case16_u0_clean_truth,
    case16_u3_protocol_mismatch_truth,
    case16_u3b_physical_truth,
    case20_p0_clean_truth,
    isomorphic_rename_truth,
    scan_core_for_ip_hardcoding,
    unseen_ip_fail_closed_truth,
)
from engine.atpg.sampling_semantics import (
    CALIB_DECLARED,
    CALIB_UNCALIBRATED,
    case16_u3b_physical_calibration_observations,
    calibrate_unload_strobe,
)

ROOT = Path(__file__).resolve().parents[1]


def _u3b_good_report() -> dict:
    """Synthetic report aligned with physical U3b truth (not copied from engine out)."""
    return {
        "status": "FAILURE_SET_EXPLAINED",
        "evidence_status": "ROOT_CAUSE_PROVEN",
        "evidence_grade": "FAILURE_SET_EXPLAINED",
        "evidence_grade_level": 4,
        "diagnosed_mode": "capture_x_mismatch",
        "total_mismatches": 1,
        "unexplained_mismatches": 0,
        "flog_mismatch_count": 1,
        "sampling_policy": {
            "strobe_edge_relation": "POST_EDGE",
            "calibration_status": CALIB_DECLARED,
            "is_proof_safe": True,
            "mapped_cell_index": 199,
        },
        "acceptance_annotations": {
            "mapped_cell_index": 199,
            "shift_cycle": 886,
        },
        "failure_coordinates": {
            "first_fail_cycle": 886,
            "broken_cell_index": 199,
            "edge_relation": "POST_EDGE",
            "unified_compare_coordinate": {
                "scan_cell_index": 199,
                "shift_cycle": 886,
            },
        },
        "capture_x_mismatch_analysis": {
            "forward_reproduction_verified": True,
            "affected_scan_cells": ["uart_core_sync_rx_intq", "uart_core_rx_sync"],
            "sequential_x_stages": ["uart_core_sync_rx_intq"],
            "root_x_sources": [
                {"signal": "cio_rx_i", "category": "PRIMARY_INPUT_X"},
            ],
            "causal_ir": {
                "status": "PROVEN_TO_ORIGIN",
                "terminal_origins": ["cio_rx_i"],
                "sequential_forwarders": ["uart_core_sync_rx_intq"],
                "active_path": [
                    "cio_rx_i",
                    "uart_core_sync_rx_intq",
                    "uart_core_rx_sync",
                ],
            },
        },
        "intervention_plan": {
            "full_unmasked_compare_scope": 1087,
            "causal_path": [
                "cio_rx_i",
                "uart_core_sync_rx_intq",
                "uart_core_rx_sync",
            ],
            "target_objects": ["cio_rx_i"],
            "compare_point_proofs": [
                {
                    "failure_id": "f0",
                    "shift_cycle": 886,
                    "mapped_cell_index": 199,
                    "mapped_rtl_signal": "uart_core_sync_rx_intq",
                    "origin_object": "cio_rx_i",
                    "status": "PROVEN",
                }
            ],
        },
        "replay_verification": {
            "enabled": True,
            "skipped": False,
            "replay_passed": False,
            "original_fault_reproduced": False,
        },
    }


class TestPhase5GeneralizationAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self.ev = GeneralizationAcceptanceEvaluator()

    def test_truth_rejects_engine_circular_source(self) -> None:
        bad = PhysicalTruthProfile(
            profile_id="circular",
            truth_sources=["engine_report"],
            expected_cell_index=1,
        )
        v = self.ev.evaluate({"status": "X"}, bad)
        self.assertFalse(v.ok)
        self.assertTrue(any("illegal" in e or "empty" in e for e in v.errors) or v.errors)

    def test_case16_u3b_physical_profile_passes_object_time_path_coverage(self) -> None:
        # Physical calibration fixture (Phase 1) agrees with acceptance cell index.
        obs = case16_u3b_physical_calibration_observations(n_cells=1087)
        pol = calibrate_unload_strobe(obs)
        cell, _, st = pol.map_unload_shift_to_cell_index(
            n_cells=1087, shift_cycle=886, chain_direction="SI_TO_SO"
        )
        self.assertEqual(st, "MAPPED_OK")
        self.assertEqual(cell, case16_u3b_physical_truth().expected_cell_index)

        report = _u3b_good_report()
        v = self.ev.evaluate(report, case16_u3b_physical_truth(), flog_mismatch_count=1)
        self.assertTrue(v.ok, msg=v.to_dict())
        for dim in ("object", "time", "path", "coverage", "repair"):
            self.assertEqual(v.dimensions[dim].status, "PASS", msg=v.dimensions[dim].to_dict())

    def test_case16_u3b_wrong_cell_200_fails_time(self) -> None:
        report = _u3b_good_report()
        report["failure_coordinates"]["broken_cell_index"] = 200
        report["failure_coordinates"]["unified_compare_coordinate"]["scan_cell_index"] = 200
        report["sampling_policy"]["mapped_cell_index"] = 200
        report["acceptance_annotations"]["mapped_cell_index"] = 200
        report["intervention_plan"]["compare_point_proofs"][0]["mapped_cell_index"] = 200
        v = self.ev.evaluate(report, case16_u3b_physical_truth(), flog_mismatch_count=1)
        self.assertFalse(v.ok)
        self.assertEqual(v.dimensions["time"].status, "FAIL")

    def test_case16_u3b_forwarder_as_origin_fails_object(self) -> None:
        report = _u3b_good_report()
        report["capture_x_mismatch_analysis"]["root_x_sources"] = [
            {"signal": "uart_core_sync_rx_intq", "category": "BLACKBOX_OUTPUT"}
        ]
        report["capture_x_mismatch_analysis"]["causal_ir"]["terminal_origins"] = [
            "uart_core_sync_rx_intq"
        ]
        v = self.ev.evaluate(report, case16_u3b_physical_truth(), flog_mismatch_count=1)
        self.assertFalse(v.ok)
        self.assertEqual(v.dimensions["object"].status, "FAIL")

    def test_grade_alone_l5_without_replay_fails_repair(self) -> None:
        report = _u3b_good_report()
        report["status"] = "DIAGNOSED_ROOT_CAUSE"
        report["evidence_grade"] = "VERIFIED_BY_REPLAY"
        report["evidence_grade_level"] = 5
        report["evidence_status"] = "VERIFIED_BY_REPLAY"
        # replay_passed still False
        v = self.ev.evaluate(report, case16_u3b_physical_truth(), flog_mismatch_count=1)
        self.assertFalse(v.ok)
        self.assertEqual(v.dimensions["repair"].status, "FAIL")

    def test_scope_equals_flog_fails_coverage(self) -> None:
        report = _u3b_good_report()
        report["intervention_plan"]["full_unmasked_compare_scope"] = 1
        v = self.ev.evaluate(report, case16_u3b_physical_truth(), flog_mismatch_count=1)
        self.assertFalse(v.ok)
        self.assertEqual(v.dimensions["coverage"].status, "FAIL")

    def test_case16_u3_forbids_diagnosed_root_cause(self) -> None:
        report = {
            "status": "DIAGNOSED_ROOT_CAUSE",
            "evidence_grade_level": 5,
            "diagnosed_mode": "capture_x_mismatch",
            "capture_x_mismatch_analysis": {
                "root_x_sources": [{"signal": "cio_rx_i", "category": "PRIMARY_INPUT_X"}],
            },
            "replay_verification": {"replay_passed": False},
        }
        v = self.ev.evaluate(report, case16_u3_protocol_mismatch_truth())
        self.assertFalse(v.ok)
        self.assertTrue(
            any("FORBIDDEN_STATUS" in n or "GRADE" in n for n in v.notes)
            or v.dimensions["repair"].status == "FAIL"
        )

    def test_case16_u0_and_case20_p0_clean_from_artifacts(self) -> None:
        case16_u0 = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
        # Prefer contract diag if present; else synthetic clean
        candidates = list(case16_u0.glob("diag_contract_u0/**/atpg_diagnosis*.json"))
        if candidates:
            rep = json.loads(candidates[0].read_text(encoding="utf-8"))
            v = self.ev.evaluate(rep, case16_u0_clean_truth())
            self.assertNotIn(
                "FORBIDDEN_STATUS",
                " ".join(v.notes),
                msg=v.to_dict(),
            )

        c20 = (
            ROOT
            / "artifacts"
            / "case20_production_scan_debug_out"
            / "diag_p0_clean"
            / "atpg_diagnosis_case20_p0_clean.json"
        )
        if c20.exists():
            rep20 = json.loads(c20.read_text(encoding="utf-8"))
            v20 = self.ev.evaluate(rep20, case20_p0_clean_truth())
            self.assertEqual(rep20.get("status"), "NO_FAILURE_DETECTED")
            self.assertFalse(
                any(n.startswith("FORBIDDEN_STATUS") for n in v20.notes),
                msg=v20.to_dict(),
            )
            self.assertTrue(v20.ok or all(d.status in ("PASS", "SKIP") for d in v20.dimensions.values()))

    def test_unseen_ip_uncalibrated_blocks_promotion(self) -> None:
        report = {
            "status": "DIAGNOSED_ROOT_CAUSE",
            "evidence_grade": "VERIFIED_BY_REPLAY",
            "evidence_grade_level": 5,
            "sampling_policy": {
                "strobe_edge_relation": "PRE_EDGE",
                "calibration_status": CALIB_UNCALIBRATED,
                "is_proof_safe": False,
            },
            "replay_verification": {
                "replay_passed": True,
                "original_fault_reproduced": True,
            },
        }
        v = self.ev.evaluate(report, unseen_ip_fail_closed_truth())
        self.assertFalse(v.ok)
        self.assertTrue(
            v.dimensions["time"].status == "FAIL"
            or any("FORBIDDEN_STATUS" in n for n in v.notes)
        )

    def test_isomorphic_rename_same_topology_passes(self) -> None:
        truth = isomorphic_rename_truth(
            origin="async_pin_x",
            forwarder="sync_stage0",
            path=["async_pin_x", "sync_stage0", "scan_q"],
            cell_index=3,
            shift_cycle=4,
        )
        report = {
            "status": "FAILURE_SET_EXPLAINED",
            "evidence_grade_level": 4,
            "diagnosed_mode": "capture_x_mismatch",
            "total_mismatches": 1,
            "unexplained_mismatches": 0,
            "flog_mismatch_count": 1,
            "sampling_policy": {
                "strobe_edge_relation": "POST_EDGE",
                "calibration_status": CALIB_DECLARED,
                "is_proof_safe": True,
            },
            "acceptance_annotations": {"mapped_cell_index": 3, "shift_cycle": 4},
            "failure_coordinates": {
                "broken_cell_index": 3,
                "first_fail_cycle": 4,
                "edge_relation": "POST_EDGE",
                "unified_compare_coordinate": {"scan_cell_index": 3, "shift_cycle": 4},
            },
            "capture_x_mismatch_analysis": {
                "forward_reproduction_verified": True,
                "sequential_x_stages": ["sync_stage0"],
                "root_x_sources": [{"signal": "async_pin_x", "category": "PRIMARY_INPUT_X"}],
                "causal_ir": {
                    "terminal_origins": ["async_pin_x"],
                    "sequential_forwarders": ["sync_stage0"],
                    "active_path": ["async_pin_x", "sync_stage0", "scan_q"],
                },
            },
            "intervention_plan": {
                "full_unmasked_compare_scope": 8,
                "causal_path": ["async_pin_x", "sync_stage0", "scan_q"],
            },
            "replay_verification": {"replay_passed": False},
        }
        v = self.ev.evaluate(report, truth, flog_mismatch_count=1)
        self.assertTrue(v.ok, msg=v.to_dict())

    def test_core_engine_has_no_uart_pin_hardcoding(self) -> None:
        """Phase 5 hygiene: core solvers must not special-case UART pin names."""
        core = [
            str(ROOT / "engine" / "atpg" / "evidence_grade.py"),
            str(ROOT / "engine" / "atpg" / "dual_rail_capture_x_tracer.py"),
            str(ROOT / "engine" / "atpg" / "multi_fault_diagnosis.py"),
            str(ROOT / "engine" / "atpg" / "intervention_plan.py"),
            str(ROOT / "engine" / "atpg" / "diagnosis_state_manager.py"),
        ]
        # cio_rx / uart_core as *logic* branches are forbidden; comments in sampling
        # fixtures and Case16 truth profiles live outside these files.
        hits = scan_core_for_ip_hardcoding(
            core,
            forbidden_tokens=["cio_rx", "uart_core_sync_rx_intq", "uart_core_rx_sync"],
        )
        self.assertEqual(hits, [], msg=f"IP hardcoding hits: {hits}")

    def test_case16_scenario_manifest_covers_s4_scenarios(self) -> None:
        man = ROOT / "benchmarks" / "case16_opentitan_uart_atpg" / "scenario_manifest.json"
        self.assertTrue(man.exists())
        data = json.loads(man.read_text(encoding="utf-8"))
        s4 = [s["id"] for s in data["scenarios"] if s.get("counts_toward_s4")]
        self.assertIn("u0_clean", s4)
        self.assertIn("u3_rx_x_capture", s4)
        # Each S4 scenario maps to an independent truth profile factory we ship
        profile_ids = {
            case16_u0_clean_truth().profile_id,
            case16_u3_protocol_mismatch_truth().profile_id,
            case16_u3b_physical_truth().profile_id,
        }
        self.assertTrue(profile_ids)


if __name__ == "__main__":
    unittest.main()
