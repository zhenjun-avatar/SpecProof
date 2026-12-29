"""
End-to-End Test for Case 22 — Mainstream DFT Hardware Full-Stack Suite
(`tests/test_case22_mainstream_dft_hardware_suite.py`).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = (
    ROOT
    / "benchmarks"
    / "case22_mainstream_dft_hardware_suite"
    / "scripts"
    / "run_case22.py"
)


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_case22", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCase22MainstreamDFTHardwareSuite(unittest.TestCase):
    def test_case22_end_to_end_all_scenarios_pass(self) -> None:
        mod = _load_runner()
        tmp_base = ROOT / "artifacts"
        tmp_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp_base, prefix="case22_test_") as tmp:
            summary = mod.run_case22(Path(tmp))
            self.assertEqual(summary["total_scenarios"], 10)
            for row in summary["scenarios"]:
                self.assertTrue(row["passed"], f"Scenario {row['id']} failed: {row}")
            self.assertTrue(summary["all_passed"])
            self.assertEqual(summary["failed_scenarios"], 0)


if __name__ == "__main__":
    unittest.main()
