"""
End-to-End Verification Suite for Engine 3: `bug_arena`
(`tests/test_bug_arena_production_suite.py`).

Verifies:
  1. Strict physical isolation between `dump/` and `truth/ground_truth.json` (zero leakage).
  2. `OracleComparator` catches synthetic engine bugs (Over-Claimed Hallucination Grade,
     Missed Root Cause, Missed Recapture Guidance, L0 Admission Leak).
  3. Smoke-tier Bug Arena seed (`ARENA_00` .. `ARENA_18`) plus matrix catalog legality.
     through `DFTWeaver -> PatternForge -> Icarus Verilog -> SpecProof -> 6D Oracle Judge`,
     including Pass-1 -> Pass-2 automatic boundary recapture verification.
  4. Standalone CLI (`python -m bug_arena.cli list-scenarios | list-matrix | generate | verify | run-suite`).
     Smoke covers ARENA_00 .. ARENA_18; prod/full expand the D x F coverage matrix.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from bug_arena import (
    ArenaCaseMaterializer,
    ArenaSuiteRunner,
    BUILTIN_ARENA_SCENARIOS,
    GroundTruthContract,
    OracleComparator,
    SEED_ARENA_SCENARIOS,
    SMOKE_ARENA_SCENARIOS,
    get_scenario_by_id,
    scenarios_for_tier,
)
from bug_arena.catalog.matrix import LEGAL_INJECTORS_BY_TOPOLOGY, coverage_pairs, is_legal_pair
from bug_arena.cli import main as arena_cli_main


class TestBugArenaProductionSuite(unittest.TestCase):
    def test_01_oracle_comparator_catches_hallucinations_and_misses(self) -> None:
        """Verifies that `OracleComparator` accurately catches Over-Claimed Grades and Missed Root Causes."""
        truth = GroundTruthContract(
            scenario_id="TEST_PASS1_LIMITED",
            description="Pass-1 boundary-only dump where max valid grade is L2",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="PASS1_BOUNDARY_CULL",
            expected_grade_range=(1, 2),
            expected_diagnosed_modes=["edt_decompression"],
            true_fault_chains=["int_c1"],
            required_recapture_signals=["int_so_1"],
        )

        # Simulated buggy report that hallucinates L5 root cause and omits recapture signal
        buggy_report = {
            "status": "DIAGNOSED_ROOT_CAUSE",
            "evidence_grade": "VERIFIED_BY_REPLAY",
            "evidence_grade_level": 5,
            "diagnosed_mode": "edt_decompression",
            "edt_compression_analysis": {
                "maxsat_candidate_internal_chains": [{"internal_chains": ["int_c0"]}]
            },
            "suggested_recapture_signals": [],
        }
        verdict = OracleComparator.evaluate(buggy_report, truth)
        self.assertFalse(verdict.passed)
        self.assertIn("OVER_CLAIMED_GRADE_HALLUCINATION", verdict.failure_tags)
        self.assertIn("FAULT_CHAIN_MISS", verdict.failure_tags)
        self.assertIn("RECAPTURE_SIGNAL_MISSING", verdict.failure_tags)

    def test_02_dump_vs_truth_physical_isolation_no_leakage(self) -> None:
        """Verifies that `dump/` contains no ground-truth file or injector identifiers."""
        spec = get_scenario_by_id("ARENA_03_SHIFT_STUCK_AT_0")
        with tempfile.TemporaryDirectory() as tmp:
            mat = ArenaCaseMaterializer.materialize_case(spec, Path(tmp), run_simulation=False)
            self.assertTrue(mat.dump_dir.exists())
            self.assertTrue(mat.truth_dir.exists())
            self.assertTrue(mat.bundle_json_path.exists())
            self.assertTrue(mat.ground_truth_path.exists())

            # Ensure `ground_truth.json` does not exist inside `dump/`
            dump_files = [p.name for p in mat.dump_dir.iterdir()]
            self.assertNotIn("ground_truth.json", dump_files)

            # Ensure module name in `dump/` is neutralized (`dut_arena_03`), not leaking `SHIFT_STUCK_AT_0`
            bundle_data = json.loads(mat.bundle_json_path.read_text(encoding="utf-8"))
            self.assertNotIn("STUCK_AT", str(bundle_data["rtl"]).upper())

    def test_03_full_builtin_production_bug_arena_suite(self) -> None:
        """
        Runs all builtin production scenarios (`ARENA_00` .. `ARENA_18`) end-to-end
        and asserts the full matrix passes the 6-Dimensional Oracle Audit.
        """
        n = len(SMOKE_ARENA_SCENARIOS)
        self.assertEqual(n, 19)
        self.assertEqual(len(SEED_ARENA_SCENARIOS), 19)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            suite_rep = ArenaSuiteRunner.run_suite(root, tier="smoke")
            if suite_rep.failed_scenarios > 0:
                self.fail(
                    f"Bug Arena caught unexpected failures: {json.dumps(suite_rep.caught_engine_bugs, indent=2)}"
                )
            self.assertEqual(suite_rep.total_scenarios, n)
            self.assertEqual(suite_rep.passed_scenarios, n)
            self.assertEqual(suite_rep.failed_scenarios, 0)
            self.assertTrue((root / "arena_suite_report.json").exists())
            self.assertTrue((root / "arena_suite_report.md").exists())

    def test_04_bug_arena_cli_commands(self) -> None:
        """Verifies `bug_arena.cli` subcommands (`list-scenarios`, `generate`, `run-suite`)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc_list = arena_cli_main(["list-scenarios"])
            self.assertEqual(rc_list, 0)

            gen_dir = root / "gen_out"
            rc_gen = arena_cli_main(
                ["generate", "--scenario", "ARENA_01_L0_CYCLE_OUT_OF_RANGE", "-o", str(gen_dir)]
            )
            self.assertEqual(rc_gen, 0)
            self.assertTrue(
                (gen_dir / "ARENA_01_L0_CYCLE_OUT_OF_RANGE" / "dump" / "bundle.json").exists()
            )
            self.assertTrue(
                (gen_dir / "ARENA_01_L0_CYCLE_OUT_OF_RANGE" / "truth" / "ground_truth.json").exists()
            )

            suite_dir = root / "suite_out"
            rc_suite = arena_cli_main(
                ["run-suite", "--filter", "ARENA_11_OCC_PULSE_TRUNCATION_PASS1_TO_2", "-o", str(suite_dir)]
            )
            self.assertEqual(rc_suite, 0)

            rc_mx = arena_cli_main(["list-matrix", "--tier", "prod"])
            self.assertEqual(rc_mx, 0)

            html_dir = root / "matrix_web"
            rc_web = arena_cli_main(
                ["show-matrix", "--tier", "full", "--suite-dir", str(suite_dir), "-o", str(html_dir)]
            )
            self.assertEqual(rc_web, 0)
            html_path = html_dir / "matrix_view.html"
            self.assertTrue(html_path.exists())
            html = html_path.read_text(encoding="utf-8")
            self.assertIn("Bug Arena D × F 覆盖矩阵", html)
            self.assertIn("ARENA_37_EDT_DUALSA", html)

    def test_05_matrix_tiers_are_legal_and_seed_frozen(self) -> None:
        smoke = scenarios_for_tier(SEED_ARENA_SCENARIOS, "smoke")
        prod = scenarios_for_tier(SEED_ARENA_SCENARIOS, "prod")
        full = scenarios_for_tier(SEED_ARENA_SCENARIOS, "full")
        self.assertEqual([s.scenario_id for s in smoke], [s.scenario_id for s in SEED_ARENA_SCENARIOS])
        self.assertGreaterEqual(len(prod), 35)
        self.assertGreaterEqual(len(full), len(prod))
        self.assertEqual(len({s.scenario_id for s in full}), len(full))
        self.assertEqual(len(BUILTIN_ARENA_SCENARIOS), len(full))
        for spec in full:
            if spec.fault_injector_id != "NONE_CLEAN" and not spec.perturbation_id.startswith("L0_"):
                self.assertTrue(
                    is_legal_pair(spec.topology_preset, spec.fault_injector_id),
                    spec.scenario_id,
                )
        covered = coverage_pairs(full)
        for topo, injectors in LEGAL_INJECTORS_BY_TOPOLOGY.items():
            for inj in injectors:
                self.assertIn((topo, inj), covered, f"full tier missing {topo} x {inj}")


if __name__ == "__main__":
    unittest.main()
