"""
Cross-IP validation harness tests (`tests/test_cross_ip_validation_matrix.py`).

Ensures the matrix harness runs, Case16 M2 is real-IP evidence, and Phase5 toys
are never counted as plan§1 completion.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRIPT = ROOT / "benchmarks" / "cross_ip_validation" / "scripts" / "run_cross_ip_validation.py"
MATRIX = ROOT / "benchmarks" / "cross_ip_validation" / "matrix.json"


def _load_runner():
    spec = importlib.util.spec_from_file_location("xip_runner", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCrossIPValidationMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_runner()
        cls.matrix = json.loads(MATRIX.read_text(encoding="utf-8"))

    def test_01_matrix_rows_defined(self) -> None:
        ids = [r["id"] for r in self.matrix["rows"]]
        self.assertEqual(ids, ["M0", "M1", "M2", "M3", "M4", "M5", "M6", "M7"])
        uart = next(i for i in self.matrix["ip_catalog"] if i["id"] == "uart")
        self.assertEqual(uart["status"], "complete_gate_flow")

    def test_02_phase5_toys_not_plan_section_1(self) -> None:
        m0 = next(r for r in self.matrix["rows"] if r["id"] == "M0")
        self.assertFalse(m0["counts_as_plan_section_1"])
        m3 = next(r for r in self.matrix["rows"] if r["id"] == "M3")
        self.assertTrue(m3["counts_as_plan_section_1"])
        self.assertEqual(m3["evidence_class"], "synth_scan_atpg_sim")

    def test_03_m0_m1_m5_m6_m7_smoke(self) -> None:
        self.assertIn(self.mod.check_m0_micro()["status"], ("PASS", "BLOCKED"))
        self.assertIn(self.mod.check_m1_portability()["status"], ("PASS", "BLOCKED", "FAIL"))
        self.assertIn(self.mod.check_m5_commercial()["status"], ("PASS", "PARTIAL", "FAIL"))
        self.assertEqual(self.mod.check_m6_scale()["status"], "PARTIAL")
        self.assertIn(self.mod.check_m7_blind()["status"], ("SCAFFOLD", "PARTIAL", "BLOCKED"))

    def test_04_m3_m4_from_acceptance_contracts(self) -> None:
        m3, m4 = self.mod.check_m3_m4_real_ips(self.matrix)
        self.assertIn(m3["status"], ("SCAFFOLD", "PARTIAL", "PASS", "BLOCKED"))
        self.assertTrue((m3.get("metrics") or {}).get("notes_ignored_for_status"))
        if m3["status"] in ("SCAFFOLD", "PARTIAL"):
            self.assertTrue(m3.get("blockers") or (m3.get("metrics") or {}).get("targets"))
        self.assertIn(m4["status"], ("SCAFFOLD", "PARTIAL", "PASS", "BLOCKED"))
        contracts_dir = ROOT / "artifacts" / "cross_ip_validation_out" / "contracts"
        self.assertTrue(contracts_dir.exists())

    @unittest.skipUnless(
        (ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "dft" / "uart_scan_clean.v").exists(),
        "Case16 artifacts missing",
    )
    def test_05_m2_uart_gate_pass(self) -> None:
        res = self.mod.check_m2_uart_gate()
        # One ruler with M3: PASS = full_bar (S4 option A); PARTIAL = gate only.
        self.assertIn(res["status"], ("PASS", "PARTIAL"), msg=json.dumps(res, indent=2)[:2000])
        contract = (res.get("metrics") or {}).get("contract") or {}
        self.assertTrue((contract.get("bars") or {}).get("gate_bar"), msg=json.dumps(contract, indent=2)[:1500])
        cells = (res.get("metrics") or {}).get("scan_cells")
        if cells is not None:
            self.assertGreater(int(cells), 100)


if __name__ == "__main__":
    unittest.main()
