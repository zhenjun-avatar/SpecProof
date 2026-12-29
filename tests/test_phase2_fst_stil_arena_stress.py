"""
Phase-2 Verification Suite (`tests/test_phase2_fst_stil_arena_stress.py`).

Verifies:
  1. Native FST waveform support: pure-Python FST header validator, `DiagnosisBundle`
     `"fst"` loading, `PatternForge` FST TB emission (`$dumpfile("*.fst")`), and
     `OnDemandWaveSlicer` FST extract command/format metrics.
  2. Industrial IEEE 1450.1 STIL emission from `PatternForge` (`SignalGroups`,
     multi-WaveformTable `Timing`, `Procedures`, EDT `MacroDefs`, `Call "load_unload"`,
     RLE compression) and full round-trip parsing via `ATPGFormatAdapters`.
  3. Bug Arena Axis P dirty-data perturbations (`VCD_DUMPOFF_TRUNCATION`,
     `VCD_PARTIAL_SIGNAL_DROP`, `FLOG_TRUNCATED_NOISY`, `FST_WAVEFORM_DUMP`).
  4. Bug Arena Axis F concurrent multi-fault injectors (`CONCURRENT_SE_DROP_AND_CELL_STUCK`,
     `CONCURRENT_ICG_AND_CELL_STUCK`, `EDT_XMASK_MISCONFIG_WITH_CAPTURE_X`) and `stress` tier.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from bug_arena import (
    ArenaCaseMaterializer,
    STRESS_ARENA_SCENARIOS,
    get_scenario_by_id,
)
from bug_arena.perturbations import (
    FlogTruncatedNoisyPerturbation,
    VcdDumpoffTruncationPerturbation,
    VcdPartialSignalDropPerturbation,
)
from bug_arena.models import GroundTruthContract
from dft_weaver import (
    DFTWeaverEngine,
    DFTWeaverRecipe,
    SpatialCompactorConfig,
)
from engine.atpg.io.diagnosis_bundle import load_diagnosis_bundle
from engine.atpg.io.fst_wave_adapter import (
    build_fst_extract_command,
    build_minimal_fst_header_bytes,
    inspect_fst_header,
)
from frontend_passes.atpg_aux_adapters import ATPGAuxAdapters
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge import DynamicFaultStimulusSpec, PatternForgeEngine
from pattern_forge.emitters import MultiFormatPatternEmitter


class TestPhase2FstStilArenaStress(unittest.TestCase):
    def test_01_fst_header_inspector_and_bundle_loading(self) -> None:
        """Verifies pure-Python FST header inspection and DiagnosisBundle `.fst` intake."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fst_file = root / "sim_fail.fst"
            fst_file.write_bytes(
                build_minimal_fst_header_bytes(
                    start_time=0,
                    end_time=5000,
                    num_vars=42,
                    timescale_exp=-9,
                    writer="Icarus Verilog FST",
                )
            )
            info = inspect_fst_header(fst_file)
            self.assertTrue(info.valid, info.error)
            self.assertEqual(info.end_time, 5000)
            self.assertEqual(info.num_vars, 42)
            self.assertEqual(info.timescale_exp, -9)
            self.assertIn("Icarus", info.writer)

            bad_file = root / "bad.fst"
            bad_file.write_bytes(b"not an fst file")
            self.assertFalse(inspect_fst_header(bad_file).valid)

            cmd = build_fst_extract_command(fst_file)
            self.assertIn("fst2vcd", cmd)
            self.assertIn("sim_fail.fst", cmd)

            # DiagnosisBundle loads `"fst"` without requiring `"vcd"`
            rtl = root / "dut.v"
            rtl.write_text("module dut; endmodule\n", encoding="utf-8")
            bundle_p = root / "bundle.json"
            bundle_p.write_text(
                json.dumps({"rtl": "dut.v", "fst": "sim_fail.fst"}),
                encoding="utf-8",
            )
            bundle = load_diagnosis_bundle(bundle_p)
            self.assertEqual(bundle.vcd_path.name, "sim_fail.fst")

    def test_02_pattern_forge_industrial_stil_and_fst_tb_emission(self) -> None:
        """Verifies PatternForge industrial IEEE 1450.1 STIL round-trip and FST TB emission."""
        # RLE helper check
        rle = MultiFormatPatternEmitter._compress_stil_rle("00000000001111")
        self.assertIn(r"\r10 0", rle)
        self.assertEqual(ATPGFormatAdapters.expand_stil_rle(rle), "00000000001111")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe = DFTWeaverRecipe(
                module_name="edt_stil_test_top",
                num_chains=4,
                cells_per_chain=4,
                spatial_compactor=SpatialCompactorConfig(
                    enabled=True,
                    compactor_type="TESSENT_EDT_MASKED_XOR",
                    head_pipeline_stages=0,
                    tail_pipeline_stages=1,
                ),
            )
            handoff = DFTWeaverEngine.weave_and_export(recipe, root / "dft")
            art = PatternForgeEngine.generate_and_compile(
                netlist_path=handoff.netlist_path,
                scan_spec_path=handoff.scan_spec_path,
                out_dir=root / "pat",
                time_frames=2,
                stimulus_fault=DynamicFaultStimulusSpec(
                    scenario_id="fst_demo",
                    waveform_format="fst",
                ),
                run_simulation=False,
            )
            self.assertTrue(art.algebraic_roundtrip_passed)

            # Verify FST dumpfile in emitted TB
            tb_text = art.tb_path.read_text(encoding="utf-8")
            self.assertIn('$dumpfile("fst_demo.fst");', tb_text)

            # Verify industrial STIL sections and round-trip parsing by SpecProof frontend
            stil_text = art.stil_path.read_text(encoding="utf-8")
            for token in (
                "SignalGroups {",
                "Timing {",
                'WaveformTable "_shift_WFT_"',
                'WaveformTable "_capture_WFT_"',
                "Procedures {",
                '"load_unload"',
                '"multiclock_capture"',
                "MacroDefs {",
                '"edt_xmask_config"',
                'Call "load_unload"',
                'Call "multiclock_capture"',
            ):
                self.assertIn(token, stil_text, f"missing STIL construct: {token}")

            parsed_ir = ATPGFormatAdapters.load_canonical_ir(
                scan_spec_json=handoff.scan_spec_path,
                stil_path=art.stil_path,
            )
            self.assertIn("load_unload", parsed_ir.protocol_ir.macro_names)
            self.assertIn("multiclock_capture", parsed_ir.protocol_ir.macro_names)
            self.assertGreaterEqual(parsed_ir.protocol_ir.capture_pulse_count, 2)
            self.assertTrue(len(parsed_ir.patterns) > 0)

    def test_03_axis_p_dirty_data_perturbations(self) -> None:
        """Verifies $dumpoff injection, partial signal drop, and noisy truncated flog perturbations."""
        sample_vcd = "\n".join(
            [
                "$timescale 1ns $end",
                "$scope module dut $end",
                "$var wire 1 ! clk_i $end",
                "$var wire 1 \" c0_cell0_q $end",
                "$var wire 1 # c0_cell2_q $end",
                "$upscope $end",
                "$enddefinitions $end",
                "#0",
                "0!",
                '0"',
                "0#",
                "#10",
                "1!",
                '1"',
                "1#",
                "#20",
                "0!",
                "#30",
                "1!",
                "0#",
            ]
        )
        truth = GroundTruthContract(
            scenario_id="T_DIRTY",
            description="dirty test",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="VCD_DUMPOFF_TRUNCATION",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) $dumpoff truncation
            vcd1 = root / "p1.vcd"
            vcd1.write_text(sample_vcd + "\n", encoding="utf-8")
            VcdDumpoffTruncationPerturbation().perturb_post_sim(
                dump_dir=root,
                flog_path=root / "none.flog",
                vcd_path=vcd1,
                truth=truth,
                params={"dumpoff_after_timestamps": 2, "dumpon_after_timestamps": 4},
            )
            txt1 = vcd1.read_text(encoding="utf-8")
            self.assertIn("$dumpoff", txt1)
            self.assertIn("$dumpon", txt1)
            aux = ATPGAuxAdapters.discover_and_load(search_roots=[vcd1])
            self.assertTrue(aux.dumpoff_seen)

            # 2) Partial signal drop
            vcd2 = root / "p2.vcd"
            vcd2.write_text(sample_vcd + "\n", encoding="utf-8")
            VcdPartialSignalDropPerturbation().perturb_post_sim(
                dump_dir=root,
                flog_path=root / "none.flog",
                vcd_path=vcd2,
                truth=truth,
                params={"drop_regex": r"_cell2_q"},
            )
            txt2 = vcd2.read_text(encoding="utf-8")
            self.assertNotIn("c0_cell2_q", txt2)
            self.assertIn("c0_cell0_q", txt2)

            # 3) Truncated noisy flog still yields valid parsed records
            flog = root / "p3.flog"
            flog.write_text(
                "pattern pat_0 chain chain_0 shift_cycle 1 expected H got L\n"
                "pattern pat_0 chain chain_0 shift_cycle 2 expected L got H\n",
                encoding="utf-8",
            )
            FlogTruncatedNoisyPerturbation().perturb_post_sim(
                dump_dir=root,
                flog_path=flog,
                vcd_path=vcd2,
                truth=truth,
                params={"max_valid_lines": 1},
            )
            recs, _ = ATPGFormatAdapters.parse_failure_log_with_validation(flog)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].shift_cycle, 1)

    def test_04_stress_tier_catalog_and_concurrent_multi_fault_materialization(self) -> None:
        """Materializes all Phase-2 stress scenarios (dirty data + FST + concurrent multi-faults)."""
        self.assertGreaterEqual(len(STRESS_ARENA_SCENARIOS), 7)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for spec in STRESS_ARENA_SCENARIOS:
                fetched = get_scenario_by_id(spec.scenario_id)
                self.assertEqual(fetched.scenario_id, spec.scenario_id)
                mat = ArenaCaseMaterializer.materialize_case(spec, root, run_simulation=False)
                self.assertTrue(mat.bundle_json_path.exists())
                self.assertTrue(mat.ground_truth_path.exists())
                bundle_data = json.loads(mat.bundle_json_path.read_text(encoding="utf-8"))
                if spec.perturbation_id == "FST_WAVEFORM_DUMP":
                    self.assertIn("fst", bundle_data)
                    self.assertTrue(str(bundle_data["fst"]).endswith(".fst"))


if __name__ == "__main__":
    unittest.main()
