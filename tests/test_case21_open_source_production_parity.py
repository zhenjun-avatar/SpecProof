"""
End-to-End Test for Case 21 — Open-Source Production Parity Pack
(`tests/test_case21_open_source_production_parity.py`).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "benchmarks" / "case21_open_source_production_parity" / "scripts" / "run_case21.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_case21", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCase21OpenSourceProductionParity(unittest.TestCase):
    def test_case21_end_to_end_all_scenarios_pass(self) -> None:
        mod = _load_runner()
        with tempfile.TemporaryDirectory() as tmp:
            summary = mod.run_case21(Path(tmp))
            self.assertEqual(summary["total_scenarios"], 7)
            for row in summary["scenarios"]:
                self.assertTrue(row["passed"], f"Scenario {row['id']} failed: {row}")
            self.assertTrue(summary["all_passed"])
            self.assertEqual(summary["failed_scenarios"], 0)


if __name__ == "__main__":
    unittest.main()
