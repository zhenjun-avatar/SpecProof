"""
Phase-1 Verification Suite (`tests/test_phase1_real_gate_weaver_arena_replay.py`).

Verifies:
  1. 7th Oracle Dimension (`7_L5_REPLAY_CLOSED_LOOP`) catches missing/failed L5 Replay.
  2. `DFTWeaverEngine.weave_around_netlist` wraps real OpenTitan + OpenROAD SKY130
     gate-level netlists (`rv_timer`: 1,561 cells, 238 scan flops) with Bare, OCC, and
     EDT+Pipeline shells and passes `PatternForge` algebraic round-trip checks.
  3. Bug Arena `real_gate` tier executes L5 closed-loop Replay (`verify_replay=True`)
     on synthetic netlists (`ARENA_R01`, `ARENA_R02`) and achieves `L5 VERIFIED_BY_REPLAY`.
  4. Bug Arena `real_gate` tier executes real OpenTitan `rv_timer` SKY130 gate-level
     scenarios (`ARENA_RG01`..`ARENA_RG04`) including U0 clean, EDT wrapper clean, and
     real-gate L5 closed-loop Replay (`VERIFIED_BY_REPLAY`).
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from bug_arena import (
    ArenaCaseMaterializer,
    ArenaSuiteRunner,
    GroundTruthContract,
    OracleComparator,
    REAL_GATE_REPLAY_SCENARIOS,
    get_scenario_by_id,
)
from dft_weaver import (
    DFTWeaverEngine,
    DFTWeaverRecipe,
    OCCControllerConfig,
    RealCoreWrapConfig,
    SpatialCompactorConfig,
)
from engine.atpg.simulator_adapters import IcarusVerilogAdapter
from pattern_forge import PatternForgeEngine


ROOT = Path(__file__).resolve().parents[1]
RV_TIMER_DFT = ROOT / "artifacts" / "cross_ip_rv_timer_out" / "dft"
RV_TIMER_NETLIST = RV_TIMER_DFT / "rv_timer_scan_clean.v"
RV_TIMER_SPEC = RV_TIMER_DFT / "atpg_scan_spec.json"


def _has_rv_timer_artifacts() -> bool:
    return RV_TIMER_NETLIST.exists() and RV_TIMER_SPEC.exists()


def _has_sky130_sim() -> bool:
    return _has_rv_timer_artifacts() and shutil.which("wsl") is not None


class TestPhase1RealGateWeaverArenaReplay(unittest.TestCase):
    def test_01_oracle_dimension_7_catches_missing_l5_replay(self) -> None:
        """Dimension 7 must fail with `L5_REPLAY_NOT_VERIFIED` if Replay did not prove L5."""
        truth = GroundTruthContract(
            scenario_id="TEST_L5_REQUIRED",
            description="L5 Replay required",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="ASYNC_RESET_GLITCH",
            perturbation_id="CLEAN_FULL",
            expected_grade_range=(5, 5),
            expected_diagnosed_modes=["shift_broken"],
            true_root_cause_signals=["rst_ni"],
            expect_replay_verified=True,
        )

        # Report stuck at L4 without replay verification
        l4_report = {
            "status": "FAILURE_SET_EXPLAINED",
            "evidence_grade": "FAILURE_SET_EXPLAINED",
            "evidence_grade_level": 4,
            "diagnosed_mode": "shift_broken",
            "shift_broken_analysis": {"violated_net": "rst_ni"},
            "replay_verification": {
                "intervention_effective": False,
                "all_comparisons_passed": False,
            },
        }
        verdict_fail = OracleComparator.evaluate(l4_report, truth)
        self.assertFalse(verdict_fail.passed)
        self.assertIn("L5_REPLAY_NOT_VERIFIED", verdict_fail.failure_tags)

        # Report with full L5 closed-loop Replay verification
        l5_report = {
            "status": "DIAGNOSED_ROOT_CAUSE",
            "evidence_grade": "VERIFIED_BY_REPLAY",
            "evidence_grade_level": 5,
            "diagnosed_mode": "shift_broken",
            "shift_broken_analysis": {"violated_net": "rst_ni"},
            "replay_verification": {
                "intervention_effective": True,
                "all_comparisons_passed": True,
            },
        }
        verdict_ok = OracleComparator.evaluate(l5_report, truth)
        self.assertTrue(verdict_ok.passed, verdict_ok.failure_tags)

    def test_02_dft_weaver_wraps_real_opentitan_rv_timer_shells(self) -> None:
        """Wraps real OpenTitan rv_timer gate netlist with Bare, OCC, and EDT+Pipeline shells."""
        if not _has_rv_timer_artifacts():
            self.skipTest("cross_ip_rv_timer_out artifacts not present")

        wrap_cfg = RealCoreWrapConfig(
            core_netlist_path=RV_TIMER_NETLIST,
            core_scan_spec_path=RV_TIMER_SPEC,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Bare wrapper
            bare_recipe = DFTWeaverRecipe(
                module_name="rv_timer_bare_wrap",
                capture_pulse_count=0,
                real_core_wrap=wrap_cfg,
            )
            bare_bundle = DFTWeaverEngine.weave_and_export(bare_recipe, root / "bare")
            self.assertTrue(bare_bundle.is_real_gate_core)
            self.assertEqual(bare_bundle.core_module_name, "rv_timer")
            self.assertEqual(len(bare_bundle.scan_chains), 1)
            self.assertEqual(len(bare_bundle.scan_chains[0].cells), 238)
            self.assertTrue(bare_bundle.scan_chains[0].cells[0].cell_path.startswith("u_core/"))
            self.assertEqual(
                bare_bundle.scan_spec_dict["test_protocol"]["test_mode_constraints"].get("rst_ni"),
                1,
            )
            self.assertIn("sky130_fd_sc_hd", bare_bundle.netlist_path.read_text(encoding="utf-8", errors="ignore"))

            # 2) OCC + EDT + Tail Pipeline wrapper + PatternForge algebraic round-trip (no sim)
            edt_recipe = DFTWeaverRecipe(
                module_name="rv_timer_occ_edt_wrap",
                capture_pulse_count=0,
                occ_controllers=[
                    OCCControllerConfig(
                        occ_id="u_occ_0",
                        clock_domain="clk_i",
                        fast_clock_pin="pll_fast_clk",
                        slow_clock_pin="clk_i",
                        clock_out_net="occ_clk_out",
                        expected_capture_pulses=0,
                        condition_signals=["occ_cond_en"],
                    )
                ],
                spatial_compactor=SpatialCompactorConfig(
                    enabled=True,
                    compactor_type="TESSENT_EDT_MASKED_XOR",
                    head_pipeline_stages=0,
                    tail_pipeline_stages=1,
                ),
                real_core_wrap=wrap_cfg,
            )
            edt_bundle = DFTWeaverEngine.weave_and_export(edt_recipe, root / "edt")
            self.assertTrue(edt_bundle.is_real_gate_core)
            self.assertEqual(edt_bundle.scan_chains[0].chain_id, "int_c0")

            pf_art = PatternForgeEngine.generate_and_compile(
                netlist_path=edt_bundle.netlist_path,
                scan_spec_path=edt_bundle.scan_spec_path,
                out_dir=root / "edt_pat",
                time_frames=1,
                run_simulation=False,
            )
            self.assertTrue(pf_art.algebraic_roundtrip_passed)
            self.assertTrue(pf_art.stil_path.exists())
            self.assertTrue(pf_art.tb_path.exists())

    def test_03_synthetic_arena_l5_replay_closed_loop(self) -> None:
        """Runs synthetic L5 Replay Bug Arena scenarios end-to-end and asserts L5 VERIFIED_BY_REPLAY."""
        if not IcarusVerilogAdapter().available():
            self.skipTest("iverilog not available")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sid in (
                "ARENA_R01_REPLAY_ASYNC_RESET_GLITCH",
                "ARENA_R02_REPLAY_SCAN_ENABLE_DROP",
            ):
                spec = get_scenario_by_id(sid)
                self.assertTrue(spec.verify_replay)
                mat = ArenaCaseMaterializer.materialize_case(spec, root / "cases", run_simulation=True)
                bundle_data = json.loads(mat.bundle_json_path.read_text(encoding="utf-8"))
                self.assertTrue(bundle_data.get("verify_replay"))
                self.assertTrue(mat.ground_truth.expect_replay_verified)

                verdict = ArenaSuiteRunner.run_single_case(mat, root / "diag")
                self.assertTrue(
                    verdict.passed,
                    f"{sid} failed: tags={verdict.failure_tags} checks={[c.to_dict() for c in verdict.checks]}",
                )
                self.assertEqual(verdict.observed_grade_level, 5)
                self.assertEqual(verdict.observed_grade, "VERIFIED_BY_REPLAY")

    def test_04_real_opentitan_rv_timer_arena_u0_and_edt_clean(self) -> None:
        """Runs real OpenTitan rv_timer SKY130 U0 clean & EDT-wrapped U0 clean through Bug Arena."""
        if not _has_sky130_sim():
            self.skipTest("real rv_timer SKY130 simulation environment unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sid in (
                "ARENA_RG01_RV_TIMER_U0_CLEAN",
                "ARENA_RG04_RV_TIMER_EDT_U0_CLEAN",
            ):
                spec = get_scenario_by_id(sid)
                mat = ArenaCaseMaterializer.materialize_case(spec, root / "cases", run_simulation=True)
                verdict = ArenaSuiteRunner.run_single_case(mat, root / "diag")
                self.assertTrue(
                    verdict.passed,
                    f"{sid} failed: tags={verdict.failure_tags} checks={[c.to_dict() for c in verdict.checks]}",
                )

    def test_05_real_opentitan_rv_timer_arena_l5_replay_closed_loop(self) -> None:
        """Runs real OpenTitan rv_timer SKY130 gate DUT faults with L5 Replay enabled in Bug Arena."""
        if not _has_sky130_sim():
            self.skipTest("real rv_timer SKY130 simulation environment unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sid in (
                "ARENA_RG02_RV_TIMER_ASYNC_RESET_REPLAY",
                "ARENA_RG03_RV_TIMER_SCAN_EN_DROP_REPLAY",
            ):
                spec = get_scenario_by_id(sid)
                mat = ArenaCaseMaterializer.materialize_case(spec, root / "cases", run_simulation=True)
                verdict = ArenaSuiteRunner.run_single_case(mat, root / "diag")
                self.assertTrue(
                    verdict.passed,
                    f"{sid} failed: tags={verdict.failure_tags} checks={[c.to_dict() for c in verdict.checks]}",
                )
                self.assertEqual(verdict.observed_grade_level, 5)
                self.assertEqual(verdict.observed_grade, "VERIFIED_BY_REPLAY")


if __name__ == "__main__":
    unittest.main()
