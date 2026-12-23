"""
Case 16 U3 four-way control experiments
(`tests/test_case16_u3_control_experiments.py`).

Acceptance for `docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:461-494`:

| Scenario | Condition | Expectation |
|---|---|---|
| U3-A | healthy RX, 1 capture | no false positive |
| U3-B | RX=X, 1 capture | locate/verify X only; not protocol mismatch |
| U3-C | healthy RX, 3 captures | protocol change ≠ X fault |
| U3-D | RX=X, 3 captures | joint explanation or unexplained remainder; no complete fix claim |

Plus negative-input cases (wrong clock/SE, chain direction, sample edge, truncated golden,
missing controls, empty flog, SAT timeout, equivalent roots, partial fix).
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
CASE16 = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
SIM = CASE16 / "sim"
DFT = CASE16 / "dft"
CTRL = CASE16 / "sim_u3_control"
DIAG = CASE16 / "diag_u3_control"
SCRIPT = ROOT / "benchmarks" / "case16_opentitan_uart_atpg" / "scripts" / "12_run_u3_control_experiments.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("case16_u3_ctrl", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["case16_u3_ctrl"] = mod
    spec.loader.exec_module(mod)
    return mod


@unittest.skipUnless(SCRIPT.exists(), "U3 control runner script missing")
class TestCase16U3ControlExperimentPolicy(unittest.TestCase):
    """Fast unit checks on evaluate_report policy (no simulation)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_runner()

    def test_u3a_healthy_rejects_false_positive(self) -> None:
        rep = {
            "status": "NO_FAILURE_DETECTED",
            "evidence_status": "NO_FAILURE_DETECTED",
            "admission_status": "INPUT_VALIDATED",
            "admission_statuses": ["INPUT_VALIDATED"],
            "capture_x_mismatch_analysis": {"root_x_sources": []},
        }
        ev = self.mod.evaluate_report("u3a_healthy_1cap", rep, self.mod.SCENARIOS["u3a_healthy_1cap"]["expect"])
        self.assertTrue(ev["passed"], ev["checks"])

        bad = dict(rep)
        bad["status"] = "DIAGNOSED_ROOT_CAUSE"
        bad["evidence_status"] = "ROOT_CAUSE_PROVEN"
        bad["capture_x_mismatch_analysis"] = {
            "root_x_sources": [{"signal": "cio_rx_i", "kind": "CDC_METASTABLE"}]
        }
        ev_bad = self.mod.evaluate_report(
            "u3a_healthy_1cap", bad, self.mod.SCENARIOS["u3a_healthy_1cap"]["expect"]
        )
        self.assertFalse(ev_bad["passed"])

    def test_u3b_x_only_requires_locate_and_forbids_protocol(self) -> None:
        rep = {
            "status": "ROOT_CAUSE_CANDIDATE",
            "evidence_status": "ROOT_CAUSE_CANDIDATE",
            "admission_status": "INPUT_VALIDATED",
            "admission_statuses": ["INPUT_VALIDATED"],
            "diagnosed_mode": "capture_x_mismatch",
            "capture_x_mismatch_analysis": {
                "root_x_sources": [{"signal": "cio_rx_i", "kind": "CDC_METASTABLE"}],
                "affected_scan_cells": ["uart_core_sync_rx_intq"],
            },
            "protocol_consistency_audit": {},
        }
        ev = self.mod.evaluate_report("u3b_rx_x_1cap", rep, self.mod.SCENARIOS["u3b_rx_x_1cap"]["expect"])
        self.assertTrue(ev["passed"], ev["checks"])

        proto = dict(rep)
        proto["admission_status"] = "PROTOCOL_MISMATCH"
        proto["protocol_consistency_audit"] = {"protocol_mismatch_detected": True}
        ev_bad = self.mod.evaluate_report(
            "u3b_rx_x_1cap", proto, self.mod.SCENARIOS["u3b_rx_x_1cap"]["expect"]
        )
        self.assertFalse(ev_bad["passed"])

    def test_u3c_protocol_only_forbids_x_root_and_complete_proof(self) -> None:
        rep = {
            "status": "ROOT_CAUSE_CANDIDATE",
            "evidence_status": "ROOT_CAUSE_CANDIDATE",
            "admission_status": "PROTOCOL_MISMATCH",
            "admission_statuses": ["PROTOCOL_MISMATCH", "REFERENCE_MISMATCH"],
            "diagnosed_mode": "protocol_mismatch",
            "capture_x_mismatch_analysis": {"root_x_sources": []},
            "protocol_consistency_audit": {
                "protocol_mismatch_detected": True,
                "capture_pulse_mismatch_detected": True,
            },
        }
        ev = self.mod.evaluate_report("u3c_proto_3cap", rep, self.mod.SCENARIOS["u3c_proto_3cap"]["expect"])
        self.assertTrue(ev["passed"], ev["checks"])

        as_x = dict(rep)
        as_x["status"] = "DIAGNOSED_ROOT_CAUSE"
        as_x["evidence_status"] = "ROOT_CAUSE_PROVEN"
        as_x["capture_x_mismatch_analysis"] = {
            "root_x_sources": [{"signal": "cio_rx_i"}]
        }
        ev_bad = self.mod.evaluate_report(
            "u3c_proto_3cap", as_x, self.mod.SCENARIOS["u3c_proto_3cap"]["expect"]
        )
        self.assertFalse(ev_bad["passed"])

    def test_u3d_dual_anomaly_blocks_complete_fix_claim(self) -> None:
        rep = {
            "status": "ROOT_CAUSE_CANDIDATE",
            "evidence_status": "ROOT_CAUSE_CANDIDATE",
            "admission_status": "PROTOCOL_MISMATCH",
            "admission_statuses": ["PROTOCOL_MISMATCH", "REFERENCE_MISMATCH"],
            "diagnosed_mode": "capture_x_mismatch",
            "capture_x_mismatch_analysis": {
                "root_x_sources": [{"signal": "cio_rx_i", "kind": "CDC_METASTABLE"}],
                "affected_scan_cells": ["uart_core_sync_rx_intq", "uart_core_rx_sync"],
            },
            "protocol_consistency_audit": {
                "protocol_mismatch_detected": True,
                "capture_pulse_mismatch_detected": True,
            },
            "root_cause_summary": "cio_rx_i CDC_METASTABLE + capture pulse mismatch",
        }
        ev = self.mod.evaluate_report("u3d_rx_x_3cap", rep, self.mod.SCENARIOS["u3d_rx_x_3cap"]["expect"])
        self.assertTrue(ev["passed"], ev["checks"])

        complete = dict(rep)
        complete["status"] = "DIAGNOSED_ROOT_CAUSE"
        complete["evidence_status"] = "ROOT_CAUSE_PROVEN"
        complete["admission_status"] = "INPUT_VALIDATED"
        complete["admission_statuses"] = ["INPUT_VALIDATED"]
        complete["protocol_consistency_audit"] = {}
        ev_bad = self.mod.evaluate_report(
            "u3d_rx_x_3cap", complete, self.mod.SCENARIOS["u3d_rx_x_3cap"]["expect"]
        )
        self.assertFalse(ev_bad["passed"])

    def test_scenario_matrix_covers_plan_axes(self) -> None:
        m = self.mod.SCENARIOS
        self.assertEqual(m["u3a_healthy_1cap"]["rx_x"], False)
        self.assertEqual(m["u3a_healthy_1cap"]["capture_pulses"], 1)
        self.assertEqual(m["u3b_rx_x_1cap"]["rx_x"], True)
        self.assertEqual(m["u3b_rx_x_1cap"]["capture_pulses"], 1)
        self.assertEqual(m["u3c_proto_3cap"]["rx_x"], False)
        self.assertEqual(m["u3c_proto_3cap"]["capture_pulses"], 3)
        self.assertEqual(m["u3d_rx_x_3cap"]["rx_x"], True)
        self.assertEqual(m["u3d_rx_x_3cap"]["capture_pulses"], 3)


@unittest.skipUnless(
    (SIM / "u0_clean.vcd").exists() and (DFT / "uart_scan_clean.v").exists(),
    "Case 16 artifacts missing",
)
class TestCase16U3ControlExperimentIntegration(unittest.TestCase):
    """Live diagnosis against existing / newly generated U3 control dumps."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_runner()
        cls.tmp = Path(tempfile.mkdtemp(prefix="u3_ctrl_test_"))
        cls.scan_spec = DFT / "atpg_scan_spec.json"
        clean = ROOT / "artifacts" / "case16_current_debug_test" / "phase6_clean_scan_spec.json"
        if clean.exists():
            cls.scan_spec = clean

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _diagnose(self, tag: str, vcd: Path, flog: Path | None = None, **kw: Any) -> dict:
        return self.mod.diagnose_scenario(
            tag,
            vcd,
            flog,
            tag,
            self.tmp / tag,
            self.scan_spec,
            golden_vcd=SIM / "u0_clean.vcd",
            **kw,
        )

    def test_u3a_healthy_baseline_no_false_positive(self) -> None:
        vcd = SIM / "u0_clean.vcd"
        flog = SIM / "u0_clean.flog"
        rep = self._diagnose("u3a", vcd, flog if flog.exists() else None)
        ev = self.mod.evaluate_report("u3a_healthy_1cap", rep, self.mod.SCENARIOS["u3a_healthy_1cap"]["expect"])
        self.assertTrue(ev["passed"], msg=json.dumps(ev, indent=2))

    def test_u3d_dual_anomaly_from_existing_u3(self) -> None:
        vcd = SIM / "u3_rx_x_capture.vcd"
        self.assertTrue(vcd.exists())
        flog = SIM / "u3_rx_x_capture.flog"
        rep = self._diagnose("u3d", vcd, flog if flog.exists() else None)
        ev = self.mod.evaluate_report("u3d_rx_x_3cap", rep, self.mod.SCENARIOS["u3d_rx_x_3cap"]["expect"])
        self.assertTrue(ev["passed"], msg=json.dumps(ev, indent=2))
        # Partial restore policy: must not claim overall debug complete
        self.assertNotEqual(rep.get("status"), "DIAGNOSED_ROOT_CAUSE")
        admissions = set(rep.get("admission_statuses") or [])
        admissions.add(rep.get("admission_status"))
        self.assertTrue(
            "PROTOCOL_MISMATCH" in admissions or "REFERENCE_MISMATCH" in admissions,
            msg=f"expected protocol/reference gate, got {admissions}",
        )

    @unittest.skipUnless((CTRL / "u3b_rx_x_1cap.vcd").exists(), "U3-B dump not generated yet")
    def test_u3b_x_injection_only(self) -> None:
        vcd = CTRL / "u3b_rx_x_1cap.vcd"
        flog = CTRL / "u3b_rx_x_1cap.flog"
        rep = self._diagnose("u3b", vcd, flog if flog.exists() else None)
        ev = self.mod.evaluate_report("u3b_rx_x_1cap", rep, self.mod.SCENARIOS["u3b_rx_x_1cap"]["expect"])
        self.assertTrue(ev["passed"], msg=json.dumps(ev, indent=2))

    @unittest.skipUnless((CTRL / "u3c_proto_3cap.vcd").exists(), "U3-C dump not generated yet")
    def test_u3c_protocol_change_not_x_fault(self) -> None:
        vcd = CTRL / "u3c_proto_3cap.vcd"
        flog = CTRL / "u3c_proto_3cap.flog"
        rep = self._diagnose("u3c", vcd, flog if flog.exists() else None)
        ev = self.mod.evaluate_report("u3c_proto_3cap", rep, self.mod.SCENARIOS["u3c_proto_3cap"]["expect"])
        self.assertTrue(ev["passed"], msg=json.dumps(ev, indent=2))

    def test_negatives_wrong_clock_se_and_empty_flog(self) -> None:
        results = self.mod.run_negative_cases(self.scan_spec, SIM / "u0_clean.vcd")
        by_name = {r["case"]: r for r in results}
        self.assertIn("wrong_clock_se_names", by_name)
        self.assertTrue(by_name["wrong_clock_se_names"]["passed"], by_name["wrong_clock_se_names"])
        self.assertTrue(by_name["empty_replay_or_flog"]["passed"], by_name["empty_replay_or_flog"])
        self.assertTrue(by_name["partial_fix_must_not_claim_complete"]["passed"])
        # Soft-required negatives that should still report passed=True
        for key in (
            "wrong_sample_edge",
            "truncated_golden_vcd",
            "multiple_equivalent_root_causes",
        ):
            self.assertTrue(by_name[key]["passed"], by_name[key])


if __name__ == "__main__":
    unittest.main()
