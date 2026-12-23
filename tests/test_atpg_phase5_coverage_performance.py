"""
Phase 5 Regression Suite: real-design coverage and large-scale performance.

Verifies `docs/ATPG_PRODUCTION_GENERALIZATION_PLAN.md` lines 259-288:
  Case 17-24 independent capability admission
  random / unknown / multi-fault, missing and wrong inputs, no-fault negatives
  on-demand large waveform reads, slice-vs-full comparison
  incremental SAT, model cache, resource limits
  budget overflow returns INCONCLUSIVE plus recapture suggestions
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SUITE_SCRIPTS = ROOT / "benchmarks" / "phase5_real_design_suite" / "scripts"
if str(SUITE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SUITE_SCRIPTS))

from engine.atpg.coverage_admission import CoverageAdmission
from engine.atpg.resource_budget import ResourceBudget, ResourceBudgetMonitor, apply_budget_downgrade
from engine.atpg.sat_model_cache import IncrementalSatSession, SatModelCache
import z3


class TestATPGPhase5CoveragePerformance(unittest.TestCase):
    def test_01_budget_overflow_never_keeps_proven(self) -> None:
        monitor = ResourceBudgetMonitor(ResourceBudget(wall_timeout_ms=0))
        report = {
            "status": "DIAGNOSED_ROOT_CAUSE",
            "evidence_status": "ROOT_CAUSE_PROVEN",
            "root_cause_summary": "unit",
        }
        out = apply_budget_downgrade(report, monitor, ["gpio_scan_en", "out_q"])
        self.assertEqual(out["evidence_status"], "INCONCLUSIVE")
        self.assertEqual(out["status"], "INCONCLUSIVE")
        self.assertTrue(out["budget_exceeded"])
        self.assertEqual(out["suggested_recapture_signals"], ["gpio_scan_en", "out_q"])
        self.assertIn("performance_metrics", out)
        self.assertGreaterEqual(float(out["performance_metrics"]["peak_memory_mb"]), 0.0)

    def test_02_independent_admission_does_not_cross_admit(self) -> None:
        ok = CoverageAdmission.admit_positive(
            "case17_gpio",
            {"status": "DIAGNOSED_ROOT_CAUSE", "evidence_status": "ROOT_CAUSE_PROVEN"},
            ["ROOT_CAUSE_PROVEN"],
        )
        bad = CoverageAdmission.admit_negative_or_downgrade(
            "no_fault_negative",
            {"status": "DIAGNOSED_ROOT_CAUSE", "evidence_status": "ROOT_CAUSE_PROVEN"},
            required_status=["NO_FAILURE_DETECTED"],
        )
        summary = CoverageAdmission.summarize([ok, bad])
        self.assertTrue(ok.admitted)
        self.assertFalse(bad.admitted)
        self.assertFalse(summary["all_admitted"])
        self.assertEqual(summary["admitted"], ["case17_gpio"])
        self.assertEqual(summary["rejected"], ["no_fault_negative"])

    def test_03_incremental_sat_and_model_cache(self) -> None:
        SatModelCache.reset()
        sess = IncrementalSatSession()
        flag = z3.Bool("phase5_flag")
        sess.add_base(flag)
        self.assertEqual(sess.check_with(flag), "SAT")
        self.assertEqual(sess.check_with(z3.Not(flag)), "UNSAT")
        sess.close()
        self.assertGreaterEqual(SatModelCache.stats.incremental_queries, 2)
        dummy = Path(__file__)
        key = SatModelCache.parse_key(dummy)
        self.assertIsNone(SatModelCache.get_parsed(key))
        SatModelCache.put_parsed(key, {"cached": True})
        self.assertEqual(SatModelCache.get_parsed(key), {"cached": True})
        self.assertGreaterEqual(SatModelCache.stats.hits, 1)

    def test_04_phase5_suite_independent_admission(self) -> None:
        import run_phase5

        code = run_phase5.main()
        summary_path = ROOT / "artifacts" / "phase5_real_design_suite_out" / "phase5_admission.json"
        self.assertTrue(summary_path.exists())
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertTrue(summary.get("independent"))
        rejected = summary.get("rejected") or []
        self.assertEqual(code, 0, msg=f"Phase 5 rejected capabilities: {rejected}")
        self.assertTrue(summary.get("all_admitted"))
        self.assertIn("p95_latency_ms", summary)
        self.assertIn("peak_memory_mb", summary)
        self.assertIn("timeout_rate", summary)


if __name__ == "__main__":
    unittest.main()
