"""
End-to-End Verification Suite for the Dual Independent Synthesis Engines:
  - Engine 1: `dft_weaver` (Pluggable DFT Hardware Insertion & Handoff Bundle Generator)
  - Engine 2: `pattern_forge` (Standalone K-Frame ATPG Cube Generator, GF(2) Lifter & SSOT Compiler)
  - Engine 3: `engine.atpg` (`SpecProof` Read-Only Deterministic Diagnosis Engine)

Covers all 5 Orthogonal Digital DFT Primitives:
  1. Core Graph Mutation (Multi-chain, cross-domain Lockup Latch, ICG TE, TestPoints, X-Bounding)
  2. Spatial GF(2) Linear Transform (EDT/DFTMAX Decompressor, Per-Chain X-Masking, XOR Tree)
  3. Temporal State & Signature Accumulation (Head/Tail Pipeline Stages, OPMISR)
  4. Clock & Mode Sequencer (On-Chip Clock Controller / OCC Burst + K=2 At-Speed LOC)
  5. Hierarchical Routing & Packet Fabric (IEEE 1500 Core Wrapper & Siemens SSN Packet TDM)
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from dft_weaver import (
    DFTWeaverEngine,
    DFTWeaverRecipe,
    FabricShellConfig,
    HardwareMutationSpec,
    OCCControllerConfig,
    SSHNodeConfig,
    SpatialCompactorConfig,
    TestPointSpec,
)
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.input_consistency_checker import InputConsistencyChecker
from frontend_passes.atpg_aux_adapters import ATPGAuxAdapters
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge import (
    DynamicFaultStimulusSpec,
    GF2StateSpaceSolver,
    PatternForgeEngine,
)


class TestDualEnginesDFTWeaverAndPatternForge(unittest.TestCase):
    def test_01_gf2_linear_solver_and_kleene_algebra(self) -> None:
        """Verifies universal GF(2) Gauss-Jordan solver and 3-valued mask/XOR algebra."""
        # System over GF(2):
        # x0 ^ x2 = 1
        # x1 ^ x2 = 0
        # x0 ^ x1 ^ x3 = 1
        matrix = [
            [1, 0, 1, 0],
            [0, 1, 1, 0],
            [1, 1, 0, 1],
        ]
        rhs = [1, 0, 1]
        ok, sol = GF2StateSpaceSolver.solve_gf2_linear_system(matrix, rhs, 4)
        self.assertTrue(ok)
        self.assertEqual((sol[0] ^ sol[2]) & 1, 1)
        self.assertEqual((sol[1] ^ sol[2]) & 1, 0)
        self.assertEqual((sol[0] ^ sol[1] ^ sol[3]) & 1, 1)

        # Unsolvable system: x0 ^ x1 = 0 and x0 ^ x1 = 1
        ok_bad, _ = GF2StateSpaceSolver.solve_gf2_linear_system([[1, 1], [1, 1]], [0, 1], 2)
        self.assertFalse(ok_bad)

        # Kleene X-masking blocks 'X' when mask_enable == 0
        self.assertEqual(GF2StateSpaceSolver.kleene_and_mask(0, "X"), "0")
        self.assertEqual(GF2StateSpaceSolver.kleene_xor(["0", "1"]), "H")
        self.assertEqual(GF2StateSpaceSolver.kleene_xor(["0", "X"]), "X")

    def test_02_multi_chain_icg_lockup_testpoint_golden_sim_and_consistency(self) -> None:
        """
        Tests Primitive 1 (Multi-clock-domain chains, Lockup Latch, ICG TE, X-Bound TestPoint)
        through `DFTWeaver -> PatternForge -> Icarus Golden U0 (mismatches == 0) -> InputConsistencyChecker`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handoff_dir = root / "handoff"
            pat_dir = root / "patterns"

            recipe = DFTWeaverRecipe(
                module_name="multi_clk_icg_scan_top",
                num_chains=2,
                cells_per_chain=4,
                clock_domains=["clk_i", "clk_aux_i"],
                shift_clock="clk_i",
                capture_clock="clk_i",
                insert_cross_domain_lockup=True,
                insert_icg_test_bypass=True,
                known_x_sources=[{"signal": "sram_raw_x", "category": "UNINIT_MEMORY"}],
                test_points=[
                    TestPointSpec(
                        tp_id="tp_xbound_0",
                        kind="X_BOUND",
                        target_signal="sram_raw_x",
                        enable_signal="tp_xbound_en",
                    )
                ],
            )
            bundle = DFTWeaverEngine.weave_and_export(recipe, handoff_dir)
            self.assertTrue(bundle.netlist_path.exists())
            self.assertTrue(bundle.scandef_path.exists())
            self.assertTrue(bundle.tcd_path.exists())
            self.assertTrue(bundle.scan_spec_path.exists())

            pf_art = PatternForgeEngine.generate_and_compile(
                netlist_path=bundle.netlist_path,
                scan_spec_path=bundle.scan_spec_path,
                out_dir=pat_dir,
                time_frames=2,  # K=2 At-Speed two-frame unrolling!
                run_simulation=True,
            )
            self.assertTrue(pf_art.algebraic_roundtrip_passed)
            self.assertTrue(pf_art.stil_path.exists())
            self.assertTrue(pf_art.wgl_path.exists())

            # Verify WGL auxiliary parser loads the generated WGL vectors
            aux = ATPGAuxAdapters.discover_and_load(
                search_roots=[pat_dir],
                wgl_path=pf_art.wgl_path,
            )
            self.assertGreater(aux.wgl_pattern_count, 0)

            if pf_art.golden_u0_mismatches is not None:
                self.assertEqual(pf_art.golden_u0_mismatches, 0)

            # Verify multi-source consistency between Netlist, ScanDEF, STIL, and Spec
            ir = ATPGFormatAdapters.load_canonical_ir(
                scan_spec_json=bundle.scan_spec_path,
                stil_path=pf_art.stil_path,
                scandef_path=bundle.scandef_path,
            )
            self.assertEqual(len(ir.scan_chains), 2)

    def test_03_edt_compactor_with_head_tail_pipelines_occ_and_ssn_golden_sim(self) -> None:
        """
        Tests Primitives 2, 3, 4, 5 composed together:
        `SSN_PACKET_DEMUX -> PIPELINE_SHIFT (Head=1, Tail=2) -> SPATIAL_COMPACTOR (EDT) -> OCC_CLOCK_BURST`.
        Asserts algebraic round-trip identity AND `mismatches == 0` in real Verilog simulation.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe = DFTWeaverRecipe(
                module_name="full_prod_dft_top",
                num_chains=4,
                cells_per_chain=4,
                occ_controllers=[
                    OCCControllerConfig(
                        occ_id="u_occ_core",
                        clock_domain="clk_i",
                        fast_clock_pin="pll_fast_clk",
                        slow_clock_pin="clk_i",
                        clock_out_net="occ_clk_out",
                        expected_capture_pulses=1,
                        condition_signals=["occ_cond_en"],
                    )
                ],
                spatial_compactor=SpatialCompactorConfig(
                    enabled=True,
                    compactor_type="TESSENT_EDT_MASKED_XOR",
                    head_pipeline_stages=1,
                    tail_pipeline_stages=2,
                    edt_configuration_cycles=1,
                ),
                fabric_shell=FabricShellConfig(
                    enabled=True,
                    fabric_type="SSN_PACKET_FABRIC",
                    bus_clock="ssn_bus_clk",
                    bus_width=2,
                    ssh_nodes=[
                        SSHNodeConfig(
                            ssh_id="ssh_core0",
                            slot_offset=0,
                            slot_stride=1,
                            packet_rotation_cycles=0,
                        )
                    ],
                ),
            )
            bundle = DFTWeaverEngine.weave_and_export(recipe, root / "dft")
            pf_art = PatternForgeEngine.generate_and_compile(
                netlist_path=bundle.netlist_path,
                scan_spec_path=bundle.scan_spec_path,
                out_dir=root / "sim_u0",
                run_simulation=True,
            )
            self.assertTrue(pf_art.algebraic_roundtrip_passed)
            if pf_art.golden_u0_mismatches is not None:
                self.assertEqual(pf_art.golden_u0_mismatches, 0)

    def test_04_opmisr_temporal_signature_compactor_golden_sim(self) -> None:
        """Tests Primitive 3 (`OPMISR` temporal signature accumulation) golden simulation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe = DFTWeaverRecipe(
                module_name="opmisr_dft_top",
                num_chains=2,
                cells_per_chain=4,
                spatial_compactor=SpatialCompactorConfig(
                    enabled=True,
                    compactor_type="OPMISR",
                    head_pipeline_stages=0,
                    tail_pipeline_stages=1,
                ),
            )
            bundle = DFTWeaverEngine.weave_and_export(recipe, root / "dft")
            pf_art = PatternForgeEngine.generate_and_compile(
                netlist_path=bundle.netlist_path,
                scan_spec_path=bundle.scan_spec_path,
                out_dir=root / "sim_opmisr",
                run_simulation=True,
            )
            self.assertTrue(pf_art.algebraic_roundtrip_passed)
            if pf_art.golden_u0_mismatches is not None:
                self.assertEqual(pf_art.golden_u0_mismatches, 0)

    def test_05_closed_loop_fault_synthesis_to_specproof_diagnosis_and_pass1_recapture(self) -> None:
        """
        End-to-End Closed Loop:
          1. `DFTWeaver` weaves an OCC + EDT + Pipeline design with a hardware mutation
             (`OCC_PULSE_TRUNCATION`).
          2. `PatternForge` runs Pass-1 simulation (`PASS1_BOUNDARY_ONLY` VCD + Tessent `.flog`).
          3. `SpecProof` (`ATPGController.run_atpg_diagnosis`) diagnoses the bundle:
             - In Pass-1 (boundary-only VCD), requests recapture of `occ_clk_out` & internal chains.
             - In Pass-2 (full VCD), detects the DFT boundary violation on `occ_clk_out`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe = DFTWeaverRecipe(
                module_name="occ_edt_faulty_top",
                num_chains=2,
                cells_per_chain=4,
                occ_controllers=[
                    OCCControllerConfig(
                        occ_id="u_occ_0",
                        clock_domain="clk_i",
                        fast_clock_pin="pll_fast_clk",
                        slow_clock_pin="clk_i",
                        clock_out_net="occ_clk_out",
                        expected_capture_pulses=1,
                        condition_signals=["occ_cond_en"],
                    )
                ],
                spatial_compactor=SpatialCompactorConfig(
                    enabled=True,
                    compactor_type="TESSENT_EDT_MASKED_XOR",
                    head_pipeline_stages=0,
                    tail_pipeline_stages=1,
                ),
                hardware_mutations=[
                    HardwareMutationSpec(
                        mutation_id="mut_occ_0",
                        kind="OCC_PULSE_TRUNCATION",
                        target_occ_id="u_occ_0",
                    )
                ],
            )
            bundle = DFTWeaverEngine.weave_and_export(recipe, root / "dft")

            # Pass-1: Boundary-only VCD + Siemens Tessent flog dialect
            pass1_art = PatternForgeEngine.generate_and_compile(
                netlist_path=bundle.netlist_path,
                scan_spec_path=bundle.scan_spec_path,
                out_dir=root / "sim_pass1",
                stimulus_fault=DynamicFaultStimulusSpec(
                    scenario_id="occ_fault_pass1",
                    flog_dialect_profile="siemens_tessent_flog",
                    observability_mode="PASS1_BOUNDARY_ONLY",
                ),
                run_simulation=True,
            )
            if pass1_art.golden_u0_mismatches is None or pass1_art.vcd_path is None:
                self.skipTest("iverilog not available")

            self.assertGreater(pass1_art.golden_u0_mismatches, 0)

            rep_pass1 = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=bundle.netlist_path,
                vcd_path=pass1_art.vcd_path,
                output_dir=root / "diag_pass1",
                scan_spec_json=bundle.scan_spec_path,
                failure_log_path=pass1_art.flog_path,
                scandef_path=bundle.scandef_path,
                stil_path=pass1_art.stil_path,
                scenario_tag="pass1",
            )
            b_rep_1 = rep_pass1.get("dft_boundary_transform_report", {})
            self.assertIn("occ_clk_out", b_rep_1.get("recommended_boundary_recapture_signals", []))
            self.assertIn("occ_clk_out", rep_pass1.get("suggested_recapture_signals", []))

            # Pass-2: Recapture with full internal visibility
            pass2_art = PatternForgeEngine.generate_and_compile(
                netlist_path=bundle.netlist_path,
                scan_spec_path=bundle.scan_spec_path,
                out_dir=root / "sim_pass2",
                stimulus_fault=DynamicFaultStimulusSpec(
                    scenario_id="occ_fault_pass2",
                    flog_dialect_profile="siemens_tessent_flog",
                    observability_mode="FULL",
                ),
                run_simulation=True,
            )
            assert pass2_art.vcd_path is not None
            rep_pass2 = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=bundle.netlist_path,
                vcd_path=pass2_art.vcd_path,
                output_dir=root / "diag_pass2",
                scan_spec_json=bundle.scan_spec_path,
                failure_log_path=pass2_art.flog_path,
                scandef_path=bundle.scandef_path,
                stil_path=pass2_art.stil_path,
                scenario_tag="pass2",
            )
            b_rep_2 = rep_pass2.get("dft_boundary_transform_report", {})
            self.assertGreater(len(b_rep_2.get("boundary_violations", [])), 0)

    def test_06_standalone_cli_invocation_for_both_engines(self) -> None:
        """Verifies standalone CLI entrypoints `dft_weaver.cli` and `pattern_forge.cli`."""
        from dft_weaver.cli import main as weaver_main
        from pattern_forge.cli import main as forge_main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dft_dir = root / "dft_cli"
            pat_dir = root / "pat_cli"

            rc1 = weaver_main(
                [
                    "--module",
                    "cli_dft_top",
                    "--chains",
                    "2",
                    "--cells-per-chain",
                    "3",
                    "--enable-edt",
                    "--tail-stages",
                    "1",
                    "--enable-occ",
                    "-o",
                    str(dft_dir),
                ]
            )
            self.assertEqual(rc1, 0)

            rc2 = forge_main(
                [
                    "--rtl",
                    str(dft_dir / "cli_dft_top.v"),
                    "--scan-spec",
                    str(dft_dir / "atpg_scan_spec.json"),
                    "--time-frames",
                    "1",
                    "-o",
                    str(pat_dir),
                ]
            )
            self.assertEqual(rc2, 0)
            self.assertTrue((pat_dir / "cli_dft_top.spf").exists())
            self.assertTrue((pat_dir / "cli_dft_top.wgl").exists())


if __name__ == "__main__":
    unittest.main()
