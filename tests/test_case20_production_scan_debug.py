"""Case 20 — production-like OpenTitan sram_ctrl multi-class scan debug (Skill-aligned)."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_RUNNER = ROOT / "benchmarks" / "case20_production_scan_debug" / "scripts" / "run_case20.py"
_spec = importlib.util.spec_from_file_location("case20_run", _RUNNER)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
CASE = _mod.CASE
DEFAULT_DUT = _mod.DEFAULT_DUT
OUT_DEFAULT = _mod.OUT_DEFAULT
run_case20 = _mod.run_case20

DUT_OK = (DEFAULT_DUT / "dft" / "atpg_scan_spec.json").exists() and (
    DEFAULT_DUT / "sim" / "declared_u0_clean.vcd"
).exists() and (DEFAULT_DUT / "sim" / "declared_u4_stuck_at.vcd").exists()


@unittest.skipUnless(DUT_OK, "Case20 DUT artifacts missing (cross_ip_sram_ctrl_out declared U0/U4)")
class TestCase20ProductionScanDebug(unittest.TestCase):
    def test_manifest_present(self) -> None:
        man = CASE / "scenario_manifest.json"
        self.assertTrue(man.exists())
        text = man.read_text(encoding="utf-8")
        self.assertIn("p0_clean", text)
        self.assertIn("p4_tail_stuck", text)
        self.assertIn("p2_scan_en_drop", text)
        self.assertIn("p3_capture_x", text)
        self.assertIn("p5_secondary_clock_hold", text)
        self.assertIn("p6_edt_compressed_multi_chain", text)

    def test_s4_pair_matches_declared_expectations(self) -> None:
        summary = run_case20(
            dut_root=DEFAULT_DUT,
            out_dir=OUT_DEFAULT / "pytest_s4",
            scenario_ids=["p0_clean", "p4_tail_stuck"],
            skip_validate=False,
        )
        self.assertTrue(summary["s4_option_a_pass"], summary)
        by_id = {r["id"]: r for r in summary["scenarios"]}
        self.assertEqual(by_id["p0_clean"]["status"], "NO_FAILURE_DETECTED")
        self.assertIn(
            by_id["p4_tail_stuck"]["status"],
            ("LOCAL_CAUSE_PROVEN", "COMPONENT_VIOLATION_PROVEN", "BEHAVIOR_VIOLATION_PROVEN"),
        )

    def test_production_fault_pack_all_match(self) -> None:
        """Full pack: S4 + SE-drop + reset + multi + secondary clock."""
        needed = [
            "declared_b2_scan_en_drop.vcd",
            "declared_b1_reset_during_shift.vcd",
            "declared_b4_stuck_multi.vcd",
            "declared_b5_secondary_clock_hold.vcd",
        ]
        sim = DEFAULT_DUT / "sim"
        if not all((sim / n).exists() for n in needed):
            self.skipTest("full Case20 VCD pack not present")
        summary = run_case20(
            dut_root=DEFAULT_DUT,
            out_dir=OUT_DEFAULT / "pytest_full",
            skip_validate=True,  # validate already covered in S4 test
        )
        self.assertTrue(summary["all_expected_match"], summary)
        self.assertTrue(summary["s4_option_a_pass"], summary)
        self.assertFalse(summary.get("synthetic", True))
        by_id = {r["id"]: r for r in summary["scenarios"]}
        for l4_id in (
            "p1_reset_during_shift",
            "p2_scan_en_drop",
            "p3_capture_x",
            "p5_secondary_clock_hold",
            "p6_edt_compressed_multi_chain",
        ):
            if l4_id in by_id:
                self.assertEqual(by_id[l4_id]["status"], "FAILURE_SET_EXPLAINED", by_id[l4_id])
                self.assertEqual(by_id[l4_id]["evidence_grade_level"], 4, by_id[l4_id])


if __name__ == "__main__":
    unittest.main()
