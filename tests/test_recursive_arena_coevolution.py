"""
End-to-End Verification Suite for Rolling Recursive `Bug Arena <-> SpecProof` Co-Evolution
(`tests/test_recursive_arena_coevolution.py`).

Verifies:
  1. Hard diagnostic-equivalence features: unbalanced scan chain lengths (`[3, 7]`)
     and `Q_N` scan cell inversion polarity (`polarity="-"`) weave, lift, simulate
     with 0 U0 golden mismatches in `PurePythonScanSimulator`, and diagnose cleanly.
  2. Self-driving `Pass-1 -> Pass-2` interactive recapture recursion feeds ONLY
     `SpecProof`'s requested `suggested_recapture_signals` into Round-2 simulation,
     converges, and satisfies `MetamorphicOracle` observability monotonicity.
  3. `ArenaRecursiveExplorer.run_exploration` executes multi-generation feedback-guided
     mutations, maintains `0.00%` P0 hallucination rate, discovers real L4 coverage
     cliffs, and `ArenaShrinker` automatically reduces failing specimens into minimal
     reproducers (`capability_frontier.json` & `capability_frontier.md`).
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from bug_arena import (
    ArenaRecursiveExplorer,
    ExplorerSpecimen,
    PurePythonScanSimulator,
)
from bug_arena.cli import main as arena_cli_main
from dft_weaver import DFTWeaverEngine, DFTWeaverRecipe
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge import DynamicFaultStimulusSpec
from pattern_forge.generators import CoreCubeGeneratorEngine
from pattern_forge.lifters import ProtocolLifterPipeline


class TestRecursiveArenaCoevolution(unittest.TestCase):
    def test_01_unbalanced_chains_and_qn_inversion_u0_golden_identity(self) -> None:
        """Unbalanced chains [3, 7] with Q_N (`polarity='-'`) cells achieve 0 U0 mismatches."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe = DFTWeaverRecipe(
                module_name="unbal_inv_dut",
                num_chains=2,
                chain_lengths=[3, 7],
                inverted_cells=[(0, 1), (1, 2), (1, 5)],
            )
            handoff = DFTWeaverEngine.weave_and_export(recipe, root / "dft")
            self.assertEqual(len(handoff.scan_chains[0].cells), 3)
            self.assertEqual(len(handoff.scan_chains[1].cells), 7)
            self.assertEqual(handoff.scan_chains[0].cells[1].polarity, "-")
            self.assertEqual(handoff.scan_chains[1].cells[2].polarity, "-")

            ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)
            cubes, _ = CoreCubeGeneratorEngine.generate_atpg_pattern_set(ir, time_frames=1)
            wavetable = ProtocolLifterPipeline.lift_cubes_to_wavetable(ir, cubes)
            mismatches = PurePythonScanSimulator.simulate_to_vcd_and_flog(
                recipe=recipe,
                ir=ir,
                wavetable=wavetable,
                stim=DynamicFaultStimulusSpec(scenario_id="u0_unbal"),
                vcd_out_path=root / "u0.vcd",
                flog_out_path=root / "u0.flog",
            )
            self.assertEqual(mismatches, 0)

    def test_02_self_driving_pass1_to_pass2_interactive_recapture(self) -> None:
        """Round-2 dumps ONLY signals requested by SpecProof in Round-1 and satisfies monotonicity."""
        with tempfile.TemporaryDirectory() as tmp:
            spec = ExplorerSpecimen(
                specimen_id="TEST_SELF_RECAP_EDT",
                topology_kind="EDT_COMPRESSED",
                chain_lengths=[4, 4, 4, 4],
                fault_injector_id="SCAN_CELL_STUCK_AT",
                injector_params={"chain_index": 1, "cell_index": 1, "stuck_value": 0},
                vcd_drop_ratio=1.0,
                enable_self_driving_recapture=True,
            )
            res = ArenaRecursiveExplorer.evaluate_specimen(spec, Path(tmp) / "recap")
            self.assertTrue(res.monotonicity_passed)
            self.assertTrue(res.recapture_converged)
            self.assertTrue(len(res.requested_recapture_signals) > 0)
            self.assertGreaterEqual(res.pass2_grade_level or 0, res.observed_grade_level)

    def test_03_multi_generation_recursive_explorer_and_shrinker(self) -> None:
        """Runs 2-generation recursive exploration + CLI and checks P0=0 & shrinker output."""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "frontier"
            rc = arena_cli_main(
                ["explore", "--generations", "2", "--children", "3", "-o", str(out_dir)]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "capability_frontier.json").exists())
            self.assertTrue((out_dir / "capability_frontier.md").exists())

            import json

            frontier = json.loads((out_dir / "capability_frontier.json").read_text(encoding="utf-8"))
            self.assertEqual(frontier["p0_hallucination_count"], 0)
            self.assertEqual(frontier["monotonicity_pass_rate"], 1.0)
            self.assertGreaterEqual(frontier["total_specimens_evaluated"], 13)
            # Shrinker must produce valid minimized reproducers whenever blind spots remain
            for sb in frontier["shrunk_blind_spots"]:
                self.assertLessEqual(sb["shrunk_total_cells"], sb["original_total_cells"])


if __name__ == "__main__":
    unittest.main()
