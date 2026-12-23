"""
Step 3: Acceptance contracts — four success types, no note-driven status.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "benchmarks" / "cross_ip_validation" / "acceptance_policy.json"
SCRIPT = ROOT / "benchmarks" / "cross_ip_validation" / "scripts" / "run_cross_ip_validation.py"

from engine.atpg.acceptance_contract import AcceptanceContractEvaluator


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _load_runner():
    spec = importlib.util.spec_from_file_location("xip_runner_s3", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestATPGStep3AcceptanceContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tp_step3_"))
        self.policy = json.loads(POLICY.read_text(encoding="utf-8"))
        self.ev = AcceptanceContractEvaluator(self.policy, root=self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ip_tree(self, ip: str) -> Path:
        return self.tmp / "artifacts" / f"cross_ip_{ip}_out"

    def _seed_data(self, ip: str) -> Path:
        art = self._ip_tree(ip)
        _write(art / "dft" / f"{ip}_scan_clean.v", "module x; endmodule\n")
        _write(art / "dft" / "atpg_scan_spec.json", "{}")
        _write(art / "dft" / f"{ip}_scan.scandef", "DESIGN x ;\n")
        _write(art / "dft" / "scan_chain.json", '{"length":1}')
        return art

    def test_s1_fail_without_scenario_line(self) -> None:
        """Outer complete / empty log must not satisfy S1."""
        art = self._seed_data("demo")
        _write(art / "sim" / "u0_clean.log", "compile ok\n")
        rep = self.ev.evaluate_target("demo")
        self.assertEqual(rep.success_types["S1_TOOL_EXEC"].status, "FAIL")
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "FAIL")
        self.assertIn("SCENARIO_INCOMPLETE", rep.warnings)
        self.assertFalse(rep.bars["gate_bar"])

    def test_s3_fail_on_nonzero_mismatches(self) -> None:
        art = self._seed_data("demo")
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean mismatches=3728\n")
        _write(
            art / "dft" / "preflight_report.json",
            json.dumps({"preflight_status": "PREFLIGHT_PASS", "exit_code": 0}),
        )
        rep = self.ev.evaluate_target("demo")
        self.assertEqual(rep.success_types["S1_TOOL_EXEC"].status, "PASS")
        self.assertEqual(rep.success_types["S2_DATA_GEN"].status, "PASS")
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "FAIL")
        self.assertFalse(rep.bars["gate_bar"])

    def test_preflight_fail_voids_s3_even_if_mismatches_zero(self) -> None:
        art = self._seed_data("demo")
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean mismatches=0\n")
        _write(
            art / "dft" / "preflight_report.json",
            json.dumps({"preflight_status": "PREFLIGHT_FAIL", "exit_code": 2}),
        )
        rep = self.ev.evaluate_target("demo")
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "FAIL")
        self.assertIn("PREFLIGHT_FAIL", rep.warnings)
        self.assertFalse(rep.bars["gate_bar"])

    def test_gate_bar_pass_without_s4(self) -> None:
        art = self._seed_data("demo")
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean mismatches=0\n")
        _write(
            art / "dft" / "preflight_report.json",
            json.dumps({"preflight_status": "PREFLIGHT_PASS", "exit_code": 0}),
        )
        rep = self.ev.evaluate_target("demo")
        self.assertTrue(rep.bars["gate_bar"])
        self.assertFalse(rep.bars["full_bar"])
        self.assertEqual(rep.success_types["S4_ROOT_CAUSE"].status, "SKIPPED")

    def test_s3_fail_nonzero_still_needs_preflight_or_allowlist(self) -> None:
        """Nonzero mismatches still FAIL even with Preflight PASS."""
        art = self._seed_data("demo")
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean mismatches=1\n")
        _write(
            art / "dft" / "preflight_report.json",
            json.dumps({"preflight_status": "PREFLIGHT_PASS", "exit_code": 0}),
        )
        rep = self.ev.evaluate_target("demo")
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "FAIL")

    def test_pattern_source_divergent_warning(self) -> None:
        art = self._seed_data("demo")
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean mismatches=0\n")
        _write(
            art / "dft" / "preflight_report.json",
            json.dumps({"preflight_status": "PREFLIGHT_PASS", "exit_code": 0}),
        )
        _write(art / "atpg" / "patterns.json", '{"patterns":[1,0,1]}')
        _write(
            art / "sim" / "tb_u0_clean.sv",
            "function pattern_bit; pattern_bit = (i * 3 + 1) & 1; endfunction\n",
        )
        rep = self.ev.evaluate_target("demo")
        self.assertIn("PATTERN_SOURCE_DIVERGENT", rep.warnings)
        # Still may PASS S3 (gate compare of what ran) but warning is recorded.
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "PASS")
        self.assertTrue(
            rep.success_types["S3_GATE_COMPARE"].evidence.get("pattern_source_divergent")
        )

    def test_notes_ignored_matrix_row_not_pass_from_catalog(self) -> None:
        """Handwritten note claiming PASS must not flip row status."""
        for ip in ("spi_host", "i2c", "aes", "sram_ctrl"):
            # Only seed incomplete trees.
            art = self._ip_tree(ip)
            art.mkdir(parents=True, exist_ok=True)
        catalog = {
            "aes": {
                "id": "aes",
                "note": "U0 PASS claimed in handwritten note",
                "artifacts": "artifacts/cross_ip_aes_out",
            }
        }
        rolled = self.ev.evaluate_matrix_row(
            "M3",
            targets=["spi_host", "i2c", "aes", "sram_ctrl"],
            catalog_by_id=catalog,
        )
        self.assertNotEqual(rolled["status"], "PASS")
        self.assertIn(rolled["status"], ("BLOCKED", "SCAFFOLD", "PARTIAL", "FAIL"))

    def test_aes_real_artifacts_gate_bar(self) -> None:
        aes = ROOT / "artifacts" / "cross_ip_aes_out"
        if not (aes / "sim" / "u0_clean.log").exists():
            self.skipTest("AES U0 log missing")
        ev = AcceptanceContractEvaluator.from_paths(POLICY, root=ROOT)
        rep = ev.evaluate_target(
            "aes",
            catalog_entry={"id": "aes", "artifacts": "artifacts/cross_ip_aes_out"},
        )
        self.assertEqual(rep.success_types["S1_TOOL_EXEC"].status, "PASS", rep.to_dict())
        self.assertEqual(rep.success_types["S2_DATA_GEN"].status, "PASS", rep.to_dict())
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "PASS", rep.to_dict())
        self.assertTrue(rep.bars["gate_bar"])
        # Declared S4 path (scenario_manifest + 08→09→10) elevates full_bar when present.
        has_manifest = (aes / "scenarios" / "scenario_manifest.json").exists()
        if has_manifest:
            self.assertEqual(rep.success_types["S4_ROOT_CAUSE"].status, "PASS", rep.to_dict())
            self.assertTrue(rep.bars["full_bar"], rep.to_dict())
        else:
            self.assertEqual(rep.success_types["S4_ROOT_CAUSE"].status, "SKIPPED")
            self.assertFalse(rep.bars["full_bar"])

    def test_preflight_missing_fails_non_allowlisted(self) -> None:
        art = self._seed_data("demo_ip")
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean mismatches=0\n")
        # No preflight_report.json
        rep = self.ev.evaluate_target("demo_ip")
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "FAIL")
        self.assertFalse(rep.bars["gate_bar"])

    def test_case16_scenario_line_with_patterns_count(self) -> None:
        art = self._seed_data("uart")
        # Case16 format
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean patterns=32 mismatches=0\n")
        _write(
            art / "dft" / "preflight_report.json",
            json.dumps({"preflight_status": "PREFLIGHT_PASS", "exit_code": 0}),
        )
        # uart allowlisted for missing preflight, but we provided one anyway
        rep = self.ev.evaluate_target("uart", artifact_root=art)
        self.assertEqual(rep.success_types["S1_TOOL_EXEC"].status, "PASS", rep.to_dict())
        self.assertEqual(rep.success_types["S3_GATE_COMPARE"].status, "PASS", rep.to_dict())

    def test_s4_option_a_scenario_expectation_match(self) -> None:
        art = self._seed_data("demo")
        _write(art / "sim" / "u0_clean.log", "SCENARIO u0_clean mismatches=0\n")
        _write(
            art / "dft" / "preflight_report.json",
            json.dumps({"preflight_status": "PREFLIGHT_PASS", "exit_code": 0}),
        )
        man = {
            "schema_version": "1.0.0",
            "scenarios": [
                {
                    "id": "u0_clean",
                    "fault_class": "NONE",
                    "counts_toward_s4": True,
                    "diagnosis_glob": "diag_contract_u0/**/atpg_diagnosis*.json",
                    "expected": {"status_in": ["NO_FAILURE_DETECTED"]},
                },
                {
                    "id": "u3_rx_x_capture",
                    "fault_class": "ASYNC_PRIMARY_X_AT_CAPTURE",
                    "counts_toward_s4": True,
                    "diagnosis_glob": "diag_contract_u3/**/atpg_diagnosis*.json",
                    "expected": {
                        "status_in": ["LOCAL_CAUSE_PROVEN"],
                        "evidence_grade_level": 3,
                        "forbid_status": ["DIAGNOSED_ROOT_CAUSE"],
                    },
                },
            ],
        }
        _write(art / "scenarios" / "scenario_manifest.json", json.dumps(man))
        _write(
            art / "diag_contract_u0" / "atpg_diagnosis_x.json",
            json.dumps({"status": "NO_FAILURE_DETECTED"}),
        )
        _write(
            art / "diag_contract_u3" / "atpg_diagnosis_x.json",
            json.dumps(
                {
                    "status": "LOCAL_CAUSE_PROVEN",
                    "evidence_grade": "LOCAL_CAUSE_PROVEN",
                    "evidence_grade_level": 3,
                }
            ),
        )
        rep = self.ev.evaluate_target("demo", artifact_root=art)
        self.assertEqual(rep.success_types["S4_ROOT_CAUSE"].status, "PASS", rep.to_dict())
        self.assertTrue(rep.bars["full_bar"], rep.to_dict())

    def test_uart_real_full_bar_option_a(self) -> None:
        uart = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
        if not (uart / "diag_contract_u3").exists():
            self.skipTest("UART diag_contract_* missing — run M2 / flow 09 first")
        ev = AcceptanceContractEvaluator.from_paths(POLICY, root=ROOT)
        rep = ev.evaluate_target(
            "uart",
            catalog_entry={"id": "uart", "artifacts": "artifacts/case16_opentitan_uart_atpg_out"},
        )
        self.assertTrue(rep.bars["gate_bar"], rep.to_dict())
        self.assertEqual(rep.success_types["S4_ROOT_CAUSE"].status, "PASS", rep.to_dict())
        self.assertTrue(rep.bars["full_bar"], rep.to_dict())

    def test_runner_writes_contract_files_and_ignores_notes(self) -> None:
        mod = _load_runner()
        matrix = json.loads(
            (ROOT / "benchmarks" / "cross_ip_validation" / "matrix.json").read_text(
                encoding="utf-8"
            )
        )
        m3, m4 = mod.check_m3_m4_real_ips(matrix)
        self.assertIn(m3["status"], ("PASS", "PARTIAL", "SCAFFOLD", "BLOCKED"))
        self.assertTrue((m3.get("metrics") or {}).get("notes_ignored_for_status"))
        contracts = (m3.get("metrics") or {}).get("contract_reports") or []
        self.assertGreaterEqual(len(contracts), 1)
        # AES contract file should exist after evaluation.
        aes_c = ROOT / "artifacts" / "cross_ip_validation_out" / "contracts" / "aes_success_types.json"
        self.assertTrue(aes_c.exists(), "expected per-IP success types on disk")
        data = json.loads(aes_c.read_text(encoding="utf-8"))
        self.assertIn("S1_TOOL_EXEC", data["success_types"])
        self.assertIn("S4_ROOT_CAUSE", data["success_types"])
        # Row PASS only with full_bar on all targets — not merely gate_bar.
        if m3["status"] == "PASS":
            for t in (m3.get("metrics") or {}).get("targets") or []:
                self.assertTrue(t.get("bars", {}).get("full_bar"))


if __name__ == "__main__":
    unittest.main()
