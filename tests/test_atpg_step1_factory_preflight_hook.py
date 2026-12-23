"""
Step 1a-4: Factory fail-fast hooks + matrix preflight honesty.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "benchmarks" / "cross_ip_validation" / "scripts"


def _load_xip_module():
    path = SCRIPTS / "run_cross_ip_validation.py"
    spec = importlib.util.spec_from_file_location("run_cross_ip_validation_mod", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestATPGStep1FactoryPreflightHook(unittest.TestCase):
    def test_scripts_invoke_preflight_before_iverilog(self) -> None:
        sim = (SCRIPTS / "05_sim_u0_chain.sh").read_text(encoding="utf-8")
        gate = (SCRIPTS / "run_ip_gate_through_u0.sh").read_text(encoding="utf-8")
        helper = (SCRIPTS / "run_ip_preflight.sh").read_text(encoding="utf-8")

        self.assertIn("run_ip_preflight.sh", sim)
        self.assertIn("STAGE=all", sim)
        # Fail-fast ordering: preflight invocation appears before the iverilog command.
        pre_idx = sim.index('STAGE=all bash "${SCRIPT_DIR}/run_ip_preflight.sh"')
        iverilog_idx = sim.index("\niverilog ")
        self.assertLess(pre_idx, iverilog_idx)

        self.assertIn("run_ip_preflight.sh", gate)
        self.assertIn("STAGE=spec", gate)
        self.assertLess(
            gate.index('STAGE=spec bash "${SCRIPT_DIR}/run_ip_preflight.sh"'),
            gate.index("05_sim_u0_chain.sh"),
        )

        self.assertIn("engine.atpg.preflight_gate", helper)
        self.assertIn("preflight_report.json", helper)
        self.assertIn("--drive-plan", helper)
        self.assertIn("control_inventory.json", (SCRIPTS / "05_sim_u0_chain.sh").read_text(encoding="utf-8"))
        self.assertIn("drive_plan.json", (SCRIPTS / "05_sim_u0_chain.sh").read_text(encoding="utf-8"))

    def test_matrix_preflight_fail_blocks_m3_pass(self) -> None:
        mod = _load_xip_module()
        tmp = Path(tempfile.mkdtemp(prefix="tp_1a4_"))
        try:
            # Point ROOT temporarily via monkeypatch on module.
            art = tmp / "artifacts" / "cross_ip_aes_out" / "dft"
            art.mkdir(parents=True)
            report = {
                "schema_version": "1.0.0",
                "preflight_status": "PREFLIGHT_FAIL",
                "admission_statuses": ["INPUT_INCONSISTENT", "PROTOCOL_MISMATCH"],
                "exit_code": 2,
                "checks": [
                    {
                        "check_id": "PF2_SPEC_VS_NETLIST_CONTROLS",
                        "status": "FAIL",
                        "groups": [
                            {
                                "kind": "field_mismatch",
                                "field": "async_reset_signal",
                                "spec": "rst_a",
                                "netlist": "rst_shadow",
                                "cells": 31,
                            }
                        ],
                    },
                    {
                        "check_id": "PF3_TB_CONTROL_DRIVE",
                        "status": "FAIL",
                        "groups": [
                            {
                                "kind": "drive_violations",
                                "items": [
                                    {
                                        "net": "rst_shadow",
                                        "reason": "async_control_active_during_shift",
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
            (art / "preflight_report.json").write_text(json.dumps(report), encoding="utf-8")

            old_root = mod.ROOT
            mod.ROOT = tmp
            try:
                pf = mod._load_preflight_summary("aes")
                self.assertIsNotNone(pf)
                self.assertEqual(pf["preflight_status"], "PREFLIGHT_FAIL")
                blockers = mod._preflight_blockers({"aes": pf})
                self.assertTrue(any("PREFLIGHT_FAIL aes" in b for b in blockers))
                self.assertTrue(any("async_reset_signal" in b for b in blockers))
            finally:
                mod.ROOT = old_root
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_aes_artifacts_preflight_pass_after_step2(self) -> None:
        """Step-2 regenerated AES Spec/TB/drive_plan → Preflight PASS (unchained EDN = WARN only)."""
        from engine.atpg.preflight_gate import PreflightGate, PreflightInputs

        netlist = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "aes_scan_clean.v"
        spec = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "atpg_scan_spec.json"
        scandef = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "aes_scan.scandef"
        tb = ROOT / "artifacts" / "cross_ip_aes_out" / "sim" / "tb_u0_clean.sv"
        plan = ROOT / "artifacts" / "cross_ip_aes_out" / "sim" / "drive_plan.json"
        if not netlist.exists() or not spec.exists() or not tb.exists() or not plan.exists():
            self.skipTest("AES Step-2 artifacts missing")

        out = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "preflight_report.json"
        report = PreflightGate.run(
            PreflightInputs(
                netlist_path=netlist,
                top_module="aes",
                scan_spec_json=spec,
                scandef_path=scandef if scandef.exists() else None,
                tb_path=tb,
                drive_plan_json=plan,
                stage="all",
                semantics_profile="sky130_hd_v1",
            )
        )
        out.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
        self.assertEqual(report.preflight_status, "PREFLIGHT_PASS")
        self.assertEqual(report.exit_code, 0)
        self.assertLess(report.elapsed_seconds, 5.0)

        mod = _load_xip_module()
        pf = mod._load_preflight_summary("aes")
        self.assertIsNotNone(pf)
        self.assertEqual(pf["preflight_status"], "PREFLIGHT_PASS")


if __name__ == "__main__":
    unittest.main()
