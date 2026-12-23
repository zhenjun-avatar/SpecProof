"""M1: portable golden fixtures — no Case16/Cross-IP artifacts required."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "atpg_m1_minimal"


def _load_validate_mod():
    script = (
        ROOT
        / ".cursor"
        / "skills"
        / "specproof-atpg-debug"
        / "scripts"
        / "validate_atpg_specs.py"
    )
    spec = importlib.util.spec_from_file_location("validate_atpg_specs_m1", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestM1PortableFixtures(unittest.TestCase):
    def test_broken_spec_input_inconsistent(self) -> None:
        """Phase-6 core admission: wrong protocol names fail closed (portable)."""
        mod = _load_validate_mod()
        res = mod.validate_spec(
            spec_path=FIXTURE / "broken_spec.json",
            rtl_or_filelist=FIXTURE / "rtl" / "tiny_scan.v",
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["admission_status"], "INPUT_INCONSISTENT")
        joined = "\n".join(res["errors"])
        self.assertIn("clk_x", joined)
        self.assertIn("scan_enable", joined)

    def test_good_spec_input_validated(self) -> None:
        mod = _load_validate_mod()
        res = mod.validate_spec(
            spec_path=FIXTURE / "good_spec.json",
            rtl_or_filelist=FIXTURE / "rtl" / "tiny_scan.v",
        )
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["admission_status"], "INPUT_VALIDATED")
        self.assertEqual(res["errors"], [])

    def test_merge_scale_budget_and_clock_names(self) -> None:
        from engine.atpg.localize.wave_intake import clock_names_for_ir, merge_scale_budget
        from engine.atpg.resource_budget import ResourceBudget

        ir = SimpleNamespace(shift_clock="clk_i", capture_clock="UNKNOWN")
        self.assertEqual(clock_names_for_ir(ir)[0], "clk_i")
        b = ResourceBudget()
        merge_scale_budget(b, 100_000, window_radius=8)
        self.assertEqual(b.scale_tier, "100k")
        self.assertGreaterEqual(b.window_radius, 8)

    def test_prepare_wave_intake_full_parse_path(self) -> None:
        from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
        from frontend_passes.gate_liberty_compiler import GateLibertyCompiler
        from engine.atpg.localize.wave_intake import prepare_wave_intake
        from engine.atpg.resource_budget import ResourceBudget, ResourceBudgetMonitor

        ir = ATPGFormatAdapters.load_canonical_ir(
            scan_spec_json=FIXTURE / "good_spec.json"
        )
        parsed, _ = GateLibertyCompiler.compile_gate_netlist(
            FIXTURE / "rtl" / "tiny_scan.v", liberty_path=None
        )
        budget = ResourceBudget()
        budget.enable_on_demand_slicing = False
        mon = ResourceBudgetMonitor(budget)
        wave = prepare_wave_intake(
            ir=ir,
            parsed=parsed,
            vcd_path=FIXTURE / "sim" / "empty.vcd",
            budget=budget,
            monitor=mon,
            enable_on_demand_slicing=False,
            center_cycle=None,
            window_radius=8,
            sample_edge="posedge",
        )
        self.assertEqual(wave.n_scan_cells, 2)
        self.assertIsNone(wave.slicing_metrics)
        self.assertGreaterEqual(wave.total_cycles, 1)

    def test_artifact_writer_stamps_provenance(self) -> None:
        from engine.atpg.report.artifact_writer import write_diagnosis_artifacts

        report = {
            "schema_version": "1.0.0",
            "status": "NO_FAILURE_DETECTED",
            "evidence_status": "NO_FAILURE_DETECTED",
            "diagnosed_mode": "shift_broken",
            "module": "tiny_scan",
            "vendor_tool": "synthetic",
            "failure_coordinates": {},
            "root_cause_summary": "portable fixture smoke",
            "evidence_verification": {},
            "remediation_actions": [],
        }
        with tempfile.TemporaryDirectory(prefix="m1_art_") as td:
            out = Path(td)
            write_diagnosis_artifacts(out, "m1_smoke", report)
            self.assertTrue((out / "atpg_diagnosis_m1_smoke.json").exists())
            self.assertTrue((out / "atpg_diagnosis_m1_smoke.md").exists())
            self.assertIn("specproof_provenance", report)
            self.assertTrue(report["schema_validation"]["ok"])


if __name__ == "__main__":
    unittest.main()
