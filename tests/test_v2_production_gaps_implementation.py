"""
End-to-end verification tests for the 4 V2 Production-Gap Milestones
(docs/PRODUCTION_GAPS_V2_AND_AGENT_BOUNDARY.md):
  1. Gap 3: PRECOMPILED_UCLI recompile-free replay mode + fail-closed UCLI safety audit
  2. Gap 1 (Tier 6): F2 actionable counterexamples + CEGARAgentSelfCorrectionHarness
  3. Gap 2: Stateful OCC FSM (`use_stateful_fsm=True`) U0 + L5 Replay, and
            LFSR Phase-Shifter Decompressor (`decompressor_type="LFSR_PHASE_SHIFTER"`) U0
  4. Gap 5: X-Storm simulator timing-warning joint anchoring (`anchor_x_storm_origin`)
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from bug_arena.blind_agent_arena import BlindRawDumpBundle, CEGARAgentSelfCorrectionHarness
from dft_weaver.exporter import DFTWeaverEngine
from dft_weaver.ir import (
    DFTWeaverRecipe,
    ExternalCompactorChannelConfig,
    HardwareMutationSpec,
    OCCControllerConfig,
    SpatialCompactorConfig,
)
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.coi_dynamic_timing import (
    anchor_x_storm_origin,
    parse_simulator_timing_warnings,
)
from engine.atpg.design_replay_engine import DesignReplayEngine, ReplayRequest
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import CanonicalScanCell, CanonicalScanChain
from pattern_forge.verifier import PatternForgeEngine
from pattern_forge.ir import DynamicFaultStimulusSpec


class TestV2ProductionGapsImplementation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_root = Path(tempfile.mkdtemp(prefix="_tmp_v2_gaps_", dir=ROOT / "artifacts"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp_root, ignore_errors=True)

    # ------------------------------------------------------------------
    # Milestone 1 (Gap 3): PRECOMPILED_UCLI Replay + Fail-Closed Audit
    # ------------------------------------------------------------------
    def test_01_precompiled_ucli_replay_closed_loop_and_fail_closed_audit(self) -> None:
        work = self._tmp_root / "m1_ucli"
        work.mkdir(parents=True, exist_ok=True)

        fake_simv = work / "simv"
        fake_simv.write_text("#!/bin/sh\necho precompiled_simv\n", encoding="utf-8")

        orig_vcd = work / "orig.vcd"
        orig_vcd.write_text("$timescale 1ns $end\n$enddefinitions $end\n#0\n", encoding="utf-8")

        valid_ucli = work / "replay_fix.tcl"
        valid_ucli.write_text(
            "force tb.dut.occ_clk_out 1'b1\n"
            "run 100ns\n"
            "release tb.dut.occ_clk_out\n",
            encoding="utf-8",
        )

        runner_calls: list[str] = []

        def mock_precompiled_runner(variant: str, cmd: list[str], out_flog: Path) -> tuple[int, str]:
            runner_calls.append(variant)
            if variant in ("orig", "restore"):
                out_flog.write_text(
                    "pattern pat_0 chain C0 shift_cycle 1 expected H got L\n",
                    encoding="utf-8",
                )
            else:
                out_flog.write_text("", encoding="utf-8")
            return 0, f"mock_ucli_{variant}_ok"

        req = ReplayRequest(
            scenario_tag="v2_precompiled_ucli_ok",
            vcd_path=orig_vcd,
            output_dir=work / "replay_out_ok",
            diagnosed_mode="capture_mismatch",
            violated_net="occ_clk_out",
            precompiled_artifact_path=fake_simv,
            ucli_script_path=valid_ucli,
            precompiled_runner=mock_precompiled_runner,
        )
        res = DesignReplayEngine.run(req)
        self.assertFalse(res.skipped, res.detail)
        self.assertTrue(res.intervention_effective, res.detail)
        self.assertTrue(res.all_comparisons_passed, res.detail)
        self.assertEqual(runner_calls, ["orig", "fix", "restore"])
        self.assertTrue(Path(res.provenance_path).exists())
        prov = json.loads(Path(res.provenance_path).read_text(encoding="utf-8"))
        self.assertEqual(prov.get("replay_mode"), "PRECOMPILED_UCLI")
        self.assertTrue(prov.get("ucli_audit", {}).get("safe"))

        # Now verify Fail-Closed audit on a tampered UCLI script (shell exec + compare-pin force)
        bad_ucli = work / "tampered.tcl"
        bad_ucli.write_text(
            "exec rm -rf /tmp/fake\n"
            "force tb.dut.scan_out_0 1'b1\n"
            "run 100ns\n",
            encoding="utf-8",
        )
        tampered_calls: list[str] = []

        def forbidden_runner(variant: str, cmd: list[str], out_flog: Path) -> tuple[int, str]:
            tampered_calls.append(variant)
            return 0, "should_never_run"

        bad_req = ReplayRequest(
            scenario_tag="v2_precompiled_ucli_bad",
            vcd_path=orig_vcd,
            output_dir=work / "replay_out_bad",
            diagnosed_mode="capture_mismatch",
            violated_net="occ_clk_out",
            precompiled_artifact_path=fake_simv,
            ucli_script_path=bad_ucli,
            precompiled_runner=forbidden_runner,
        )
        bad_res = DesignReplayEngine.run(bad_req)
        self.assertTrue(bad_res.skipped)
        self.assertFalse(bad_res.intervention_effective)
        self.assertEqual(tampered_calls, [])
        self.assertIn("UCLI_SAFETY_AUDIT_FAILED", bad_res.skip_reason)

    # ------------------------------------------------------------------
    # Milestone 2 (Gap 1 / Tier 6): CEGAR Counterexamples + Self-Correction
    # ------------------------------------------------------------------
    def test_02_cegar_agent_self_correction_wild_dialect_and_hallucinated_occ(self) -> None:
        work = self._tmp_root / "m2_cegar"
        recipe = DFTWeaverRecipe(
            module_name="v2_cegar_occ_dut",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            occ_controllers=[
                OCCControllerConfig(
                    occ_id="occ_main",
                    clock_domain="clk_i",
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin="clk_i",
                    scan_enable_pin="scan_enable_1",
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=1,
                    condition_signals=["pll_lock_i"],
                )
            ],
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_occ_cegar",
                    kind="OCC_PULSE_TRUNCATION",
                    target_occ_id="occ_main",
                )
            ],
        )
        handoff = DFTWeaverEngine.weave_and_export(recipe, work / "handoff")
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=work / "sim",
            stimulus_fault=DynamicFaultStimulusSpec(
                scenario_id="cegar_occ_fault",
                kind="NONE",
            ),
        )
        self.assertGreater(forge.golden_u0_mismatches, 0)

        blind_dir = work / "blind_dump"
        blind_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(handoff.netlist_path, blind_dir / handoff.netlist_path.name)
        shutil.copy2(handoff.scandef_path, blind_dir / handoff.scandef_path.name)
        shutil.copy2(forge.stil_path, blind_dir / forge.stil_path.name)
        shutil.copy2(forge.vcd_path, blind_dir / forge.vcd_path.name)
        shutil.copy2(forge.flog_path, blind_dir / forge.flog_path.name)

        bundle = BlindRawDumpBundle(
            case_id="cegar_occ_fault",
            blind_dump_dir=blind_dir,
            truth=None,  # type: ignore[arg-type]
            recipe=recipe,
            stim=DynamicFaultStimulusSpec(scenario_id="cegar_occ_fault", kind="NONE"),
            wavetable=None,
            canonical_ir=None,
        )
        cegar_res = CEGARAgentSelfCorrectionHarness.run_cegar_loop(
            bundle=bundle,
            work_dir=work / "cegar_run",
        )
        self.assertTrue(cegar_res["round1_rejected"], cegar_res)
        self.assertIn("OCC_HALLUCINATED_NET", cegar_res["round1_counterexample_kinds"])
        self.assertIn("UNMATCHED_FLOG_DIALECT", cegar_res["round1_counterexample_kinds"])
        self.assertTrue(cegar_res["round2_validated"], cegar_res)
        self.assertGreater(cegar_res["round2_flog_records_parsed"], 0)
        self.assertTrue(cegar_res["cegar_converged"], cegar_res)

    # ------------------------------------------------------------------
    # Milestone 3a (Gap 2): Stateful OCC FSM U0 Clean + L5 Replay
    # ------------------------------------------------------------------
    def test_03_stateful_occ_fsm_u0_clean_and_l5_replay(self) -> None:
        work = self._tmp_root / "m3_stateful_occ"
        occ_spec = OCCControllerConfig(
            occ_id="occ_fsm",
            clock_domain="clk_i",
            fast_clock_pin="pll_fast_clk",
            slow_clock_pin="clk_i",
            scan_enable_pin="scan_enable_1",
            clock_out_net="occ_clk_out",
            expected_capture_pulses=1,
            condition_signals=["pll_lock_i"],
            use_stateful_fsm=True,
        )

        # 1. Healthy U0 must achieve 0 mismatches across multiple patterns
        u0_recipe = DFTWeaverRecipe(
            module_name="v2_stateful_occ_u0",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            occ_controllers=[occ_spec],
        )
        u0_handoff = DFTWeaverEngine.weave_and_export(u0_recipe, work / "u0_handoff")
        u0_forge = PatternForgeEngine.generate_and_compile(
            netlist_path=u0_handoff.netlist_path,
            scan_spec_path=u0_handoff.scan_spec_path,
            out_dir=work / "u0_sim",
        )
        self.assertEqual(
            u0_forge.golden_u0_mismatches,
            0,
            f"Stateful OCC U0 had {u0_forge.golden_u0_mismatches} mismatches",
        )

        # 2. Faulty stateful OCC (OCC_PULSE_TRUNCATION) must diagnose to L5 VERIFIED_BY_REPLAY
        fault_recipe = DFTWeaverRecipe(
            module_name="v2_stateful_occ_fault",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            occ_controllers=[occ_spec],
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_stateful_occ",
                    kind="OCC_PULSE_TRUNCATION",
                    target_occ_id="occ_fsm",
                )
            ],
        )
        f_handoff = DFTWeaverEngine.weave_and_export(fault_recipe, work / "fault_handoff")
        f_forge = PatternForgeEngine.generate_and_compile(
            netlist_path=f_handoff.netlist_path,
            scan_spec_path=f_handoff.scan_spec_path,
            out_dir=work / "fault_sim",
        )
        self.assertGreater(f_forge.golden_u0_mismatches, 0)

        diag = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=f_handoff.netlist_path,
            vcd_path=f_forge.vcd_path,
            output_dir=work / "diag_out",
            scan_spec_json=f_handoff.scan_spec_path,
            stil_path=f_forge.stil_path,
            failure_log_path=f_forge.flog_path,
            design_tb_path=f_forge.tb_path,
            verify_replay=True,
        )
        self.assertEqual(diag.get("evidence_grade_level"), 5, json.dumps(diag, indent=2, default=str)[:1500])
        self.assertEqual(diag.get("evidence_grade"), "VERIFIED_BY_REPLAY")
        self.assertEqual(diag.get("status"), "DIAGNOSED_ROOT_CAUSE")

    # ------------------------------------------------------------------
    # Milestone 3b (Gap 2): LFSR Phase-Shifter Decompressor U0 Clean
    # ------------------------------------------------------------------
    def test_04_lfsr_phase_shifter_decompressor_u0_clean(self) -> None:
        work = self._tmp_root / "m3_lfsr_decomp"
        recipe = DFTWeaverRecipe(
            module_name="v2_lfsr_decomp_u0",
            num_chains=2,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="XOR_SPACE_COMPACTOR",
                decompressor_type="LFSR_PHASE_SHIFTER",
                lfsr_width=4,
                lfsr_taps=[0, 3],
                head_pipeline_stages=1,
                tail_pipeline_stages=1,
                external_channels=[
                    ExternalCompactorChannelConfig(
                        ext_channel_id="EXT_CH0",
                        scan_in_signal="edt_si_0",
                        scan_out_signal="edt_so_0",
                        internal_chain_taps=["int_c0", "int_c1"],
                        mask_enable_signals={"int_c0": "xmask_c0", "int_c1": "xmask_c1"},
                    )
                ],
            ),
        )
        handoff = DFTWeaverEngine.weave_and_export(recipe, work / "handoff")
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=work / "sim",
        )
        self.assertEqual(
            forge.golden_u0_mismatches,
            0,
            f"LFSR Phase-Shifter U0 had {forge.golden_u0_mismatches} mismatches",
        )

    # ------------------------------------------------------------------
    # Milestone 4 (Gap 5): X-Storm Timing-Warning Joint Anchoring
    # ------------------------------------------------------------------
    def test_05_x_storm_timing_warning_joint_anchoring(self) -> None:
        sim_log = "\n".join(
            [
                'Warning! Timing violation $setuphold( posedge CK, D, 0.20, 0.15 )',
                '  Time: 105.5 ns  Scope: tb.dut.u_misc_non_scan_reg',
                'Warning! Timing violation $recrem( posedge RN, posedge CK, 0.30, 0.10 )',
                '  Time: 240.0 ns  Scope: tb.dut.u_core.c0_cell1_q_reg',
                'Warning! Timing violation $setuphold( posedge CK, SI, 0.20, 0.10 )',
                '  Time: 250.0 ns  Scope: tb.dut.u_core.c0_cell2_q_reg',
                'Warning! Timing violation $setuphold( posedge CK, SI, 0.20, 0.10 )',
                '  Time: 260.0 ns  Scope: tb.dut.u_core.c0_cell3_q_reg',
            ]
        )
        warnings = parse_simulator_timing_warnings(sim_log)
        self.assertEqual(len(warnings), 4)
        self.assertAlmostEqual(warnings[0].time_ns, 105.5)
        self.assertEqual(warnings[1].kind, "RECREM")

        ir = CanonicalScanIR(
            module="soc_top",
            shift_clock="clk_i",
            capture_clock="clk_i",
            scan_enable_signal="scan_enable_1",
            scan_chains={
                "C0": CanonicalScanChain(
                    chain_id="C0",
                    scan_in_port="si0",
                    scan_out_port="so0",
                    cells=[
                        CanonicalScanCell(chain_id="C0", cell_index=i, cell_path=f"u_core/c0_cell{i}_q_reg", rtl_signal=f"c0_cell{i}_q")
                        for i in range(4)
                    ],
                )
            },
        )
        x_events = {
            "u_core/c0_cell1_q_reg": [3, 4, 5],
            "u_core/c0_cell2_q_reg": [4, 5],
            "u_core/c0_cell3_q_reg": [5],
        }
        anchor = anchor_x_storm_origin(
            sim_log,
            x_events_by_cell=x_events,
            scan_ir=ir,
        )
        self.assertTrue(anchor.anchored)
        self.assertTrue(anchor.corroborated_by_scan_topology)
        self.assertEqual(anchor.root_chain_id, "C0")
        self.assertEqual(anchor.root_cell_index, 1)
        self.assertEqual(anchor.root_rtl_signal, "c0_cell1_q")
        self.assertEqual(anchor.warning_kind, "RECREM")
        self.assertAlmostEqual(anchor.earliest_warning_time_ns or 0.0, 240.0)
        self.assertEqual(anchor.earliest_x_cycle, 3)


if __name__ == "__main__":
    unittest.main()
