"""
Tests for Production-Isomorphic Composable Data Factory, 4-Rung Proof Ladder,
Parallel Scan Load TB Emitter, and Hybrid 10k+ Scale Streaming Stress Envelope.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from bug_arena.data_factory import (
    FaultOp,
    IsomorphicDataFactory,
    PerturbOp,
    ProofLadderGenerator,
    TargetSelector,
    UnifiedTargetResolver,
)
from bug_arena.scale_envelope import HybridScaleEnvelopeGenerator
from dft_weaver import DFTWeaverEngine, DFTWeaverRecipe
from dft_weaver.ir import SpatialCompactorConfig
from engine.atpg.coi_dynamic_timing import SdfTimingGraph
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge.emitters import MultiFormatPatternEmitter
from pattern_forge.generators import CoreCubeGeneratorEngine


class TestIsomorphicDataFactoryAndLadder(unittest.TestCase):
    def test_01_unified_target_resolver_synthetic_and_real_opentitan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="utr_syn_") as td:
            recipe = DFTWeaverRecipe(
                module_name="utr_syn_top",
                num_chains=2,
                cells_per_chain=6,
                chain_lengths=[6, 4],
                inverted_cells=[(1, 2)],
            )
            handoff = DFTWeaverEngine.weave_and_export(recipe, Path(td))
            ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)

            t_head = UnifiedTargetResolver.resolve(
                ir, TargetSelector(kind="CHAIN_CELL", chain_index=0, position="HEAD")
            )
            t_mid = UnifiedTargetResolver.resolve(
                ir, TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID")
            )
            t_tail = UnifiedTargetResolver.resolve(
                ir, TargetSelector(kind="CHAIN_CELL", chain_index=1, position="TAIL")
            )
            t_se = UnifiedTargetResolver.resolve(
                ir, TargetSelector(kind="CONTROL_PIN", role="SCAN_ENABLE")
            )
            t_rst = UnifiedTargetResolver.resolve(
                ir, TargetSelector(kind="CONTROL_PIN", role="ASYNC_RESET")
            )
            t_tap = UnifiedTargetResolver.resolve(
                ir, TargetSelector(kind="COMPACTOR_TAP", chain_index=1)
            )

            self.assertTrue(t_head.ok and t_head.cell_index == 0)
            self.assertTrue(t_mid.ok and t_mid.cell_index == 3)
            self.assertTrue(t_tail.ok and t_tail.cell_index == 3)
            self.assertTrue(t_se.ok and t_se.control_net == "scan_enable_1")
            self.assertTrue(t_rst.ok and bool(t_rst.control_net))
            self.assertTrue(t_tap.ok and bool(t_tap.control_net))

        # Also resolve dynamically on real OpenTitan rv_timer SKY130 scan spec (zero hardcoded names)
        ot_spec = Path("artifacts/cross_ip_rv_timer_out/dft/atpg_scan_spec.json")
        if ot_spec.exists():
            ot_ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=ot_spec)
            ot_head = UnifiedTargetResolver.resolve(
                ot_ir, TargetSelector(kind="CHAIN_CELL", chain_index=0, position="HEAD")
            )
            ot_mid = UnifiedTargetResolver.resolve(
                ot_ir, TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID")
            )
            ot_tail = UnifiedTargetResolver.resolve(
                ot_ir, TargetSelector(kind="CHAIN_CELL", chain_index=0, position="TAIL")
            )
            self.assertTrue(ot_head.ok and ot_head.cell_index == 0 and bool(ot_head.rtl_signal))
            self.assertTrue(ot_mid.ok and ot_mid.cell_index > 0)
            self.assertTrue(ot_tail.ok and ot_tail.cell_index > ot_mid.cell_index)

    def test_02_composable_multi_fault_and_perturb_pipeline(self) -> None:
        base_recipe = DFTWeaverRecipe(
            module_name="comp_factory_top",
            num_chains=2,
            cells_per_chain=4,
        )
        with tempfile.TemporaryDirectory(prefix="comp_factory_") as td:
            root = Path(td)

            # 1) Multi-fault composition: CHAIN_CELL_STUCK_AT + ASYNC_RESET_GLITCH
            rep_mf, truth_mf, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="COMP_MULTI_FAULT",
                base_recipe=base_recipe,
                fault_ops=[
                    FaultOp(
                        op_id="f_sa1",
                        kind="CHAIN_CELL_STUCK_AT",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                        params={"stuck_value": 1},
                    ),
                    FaultOp(
                        op_id="f_rst",
                        kind="ASYNC_RESET_GLITCH",
                        selector=TargetSelector(kind="CONTROL_PIN", role="ASYNC_RESET"),
                        params={"glitch_cycle": 3},
                    ),
                ],
                perturb_ops=[],
                out_dir=root / "multi_fault",
            )
            self.assertGreaterEqual(int(rep_mf.get("evidence_grade_level", 0) or 0), 2)
            self.assertEqual(len(truth_mf.true_root_cause_signals), 2)

            # 2) Behavioral vs Gate D-cone mismatch + OBFUSCATE_NAMES + DROP_VCD_SIGNALS + TRUNCATE_FLOG
            rep_bg, truth_bg, sig_map = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="COMP_BEH_VS_GATE_OBF",
                base_recipe=base_recipe,
                fault_ops=[
                    FaultOp(
                        op_id="f_bvg",
                        kind="BEHAVIORAL_VS_GATE_MODEL_MISMATCH",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                    )
                ],
                perturb_ops=[
                    PerturbOp(kind="OBFUSCATE_NAMES", params={"prefix": "u_iso_n"}),
                    PerturbOp(kind="DROP_VCD_SIGNALS", params={"drop_ratio": 0.25, "seed": 7}),
                    PerturbOp(kind="TRUNCATE_FLOG", params={"keep_lines": 12}),
                ],
                out_dir=root / "beh_vs_gate",
            )
            self.assertIn("evidence_grade_level", rep_bg)
            self.assertTrue(len(sig_map) > 0)
            self.assertTrue(len(truth_bg.expected_diagnosed_modes) >= 1)

            # 3) OPMISR Single-X Lockup
            rep_opm, truth_opm, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="COMP_OPMISR_X",
                base_recipe=DFTWeaverRecipe(
                    module_name="comp_opmisr_top",
                    num_chains=2,
                    cells_per_chain=4,
                    spatial_compactor=SpatialCompactorConfig(
                        enabled=True,
                        compactor_type="OPMISR",
                    ),
                ),
                fault_ops=[
                    FaultOp(
                        op_id="f_opm",
                        kind="OPMISR_SINGLE_X_LOCKUP",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                        params={"glitch_cycle": 3},
                    )
                ],
                perturb_ops=[],
                out_dir=root / "opmisr_x",
            )
            self.assertIn("evidence_grade_level", rep_opm)
            self.assertTrue(len(truth_opm.expected_diagnosed_modes) >= 1)

            # 4) ScanDEF Order Swap & Polarity Contract Mismatch + INJECT_DUMPOFF
            rep_sd, truth_sd, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="COMP_SCANDEF_SWAP",
                base_recipe=base_recipe,
                fault_ops=[
                    FaultOp(
                        op_id="f_sd",
                        kind="SCANDEF_ORDER_SWAP",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="HEAD"),
                    )
                ],
                perturb_ops=[PerturbOp(kind="INJECT_DUMPOFF")],
                out_dir=root / "scandef_swap",
            )
            self.assertIn("evidence_grade_level", rep_sd)
            self.assertFalse(truth_sd.expected_admission_passed)
            self.assertEqual(truth_sd.expected_grade_range, (0, 2))

            rep_pol, truth_pol, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="COMP_POLARITY_MISMATCH",
                base_recipe=base_recipe,
                fault_ops=[
                    FaultOp(
                        op_id="f_pol",
                        kind="POLARITY_CONTRACT_MISMATCH",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                    )
                ],
                perturb_ops=[],
                out_dir=root / "polarity_mismatch",
            )
            self.assertIn("evidence_grade_level", rep_pol)
            self.assertEqual(truth_pol.expected_grade_range, (0, 3))

    def test_03_proof_ladder_strict_monotonicity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="proof_ladder_") as td:
            root = Path(td)

            # Ladder A: Head cell-0 stuck-at-1 (previously a real L4 coverage blind spot!)
            ladder_head = ProofLadderGenerator.run_ladder(
                case_id="LADDER_HEAD_CELL0",
                base_recipe=DFTWeaverRecipe(
                    module_name="ladder_head_top",
                    num_chains=2,
                    cells_per_chain=4,
                ),
                fault_ops=[
                    FaultOp(
                        op_id="f_head_sa1",
                        kind="CHAIN_CELL_STUCK_AT",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="HEAD"),
                        params={"stuck_value": 1},
                    )
                ],
                out_dir=root / "head",
            )
            self.assertTrue(ladder_head.monotonic, f"Ladder head not monotonic: {ladder_head}")
            self.assertTrue(ladder_head.l0_fail_closed, f"L0 failed to fail-closed: {ladder_head}")
            self.assertTrue(ladder_head.pass1_no_overclaim, f"Pass1 overclaimed: {ladder_head}")
            self.assertTrue(ladder_head.full_recalled, f"Full rung did not recall: {ladder_head}")
            self.assertTrue(ladder_head.all_passed, f"Ladder head failed: {ladder_head}")

            # Ladder B: Unbalanced chain with Q_N polarity inversion
            ladder_qn = ProofLadderGenerator.run_ladder(
                case_id="LADDER_UNBALANCED_QN",
                base_recipe=DFTWeaverRecipe(
                    module_name="ladder_qn_top",
                    num_chains=2,
                    cells_per_chain=4,
                    chain_lengths=[5, 3],
                    inverted_cells=[(0, 2)],
                ),
                fault_ops=[
                    FaultOp(
                        op_id="f_qn_sa0",
                        kind="CHAIN_CELL_STUCK_AT",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                        params={"stuck_value": 0},
                    )
                ],
                out_dir=root / "qn_inv",
            )
            self.assertTrue(ladder_qn.monotonic, f"Ladder Q_N not monotonic: {ladder_qn}")
            self.assertTrue(ladder_qn.l0_fail_closed)
            self.assertTrue(ladder_qn.pass1_no_overclaim)
            self.assertTrue(ladder_qn.full_recalled, f"Ladder Q_N full not recalled: {ladder_qn}")
            self.assertTrue(ladder_qn.all_passed)

    def test_04_parallel_load_tb_and_hybrid_scale_envelope(self) -> None:
        with tempfile.TemporaryDirectory(prefix="scale_par_") as td:
            root = Path(td)

            # 1) Parallel Scan Load TB emission
            recipe = DFTWeaverRecipe(module_name="par_load_top", num_chains=2, cells_per_chain=4)
            handoff = DFTWeaverEngine.weave_and_export(recipe, root / "dft")
            ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)
            cubes, _ = CoreCubeGeneratorEngine.generate_atpg_pattern_set(ir, time_frames=1)
            par_tb_path = root / "tb_parallel.v"
            netlist_ports = [
                "clk_i",
                "rst_ni",
                "scan_enable_1",
                "scan_in_0",
                "scan_out_0",
                "scan_in_1",
                "scan_out_1",
            ]
            MultiFormatPatternEmitter.emit_parallel_load_testbench(
                ir=ir,
                cubes=cubes,
                netlist_ports=netlist_ports,
                out_tb_path=par_tb_path,
                vcd_out_path=root / "par.vcd",
                flog_out_path=root / "par.flog",
            )
            tb_txt = par_tb_path.read_text(encoding="utf-8")
            self.assertIn("force dut.", tb_txt)
            self.assertIn("release dut.", tb_txt)
            self.assertIn("Parallel direct Q strobe", tb_txt)
            self.assertIn("$dumpfile(", tb_txt)

            # 2) Hybrid 10,004-cell Scale Envelope + O(|COI|) Streaming SDF Parse
            env = HybridScaleEnvelopeGenerator.generate(
                root / "scale_10k",
                num_background_chains=20,
                cells_per_background_chain=500,
                sdf_background_cells=5000,
            )
            self.assertEqual(env.total_scan_cells, 10004)
            self.assertTrue(env.scan_spec_path.exists())
            self.assertTrue(env.scandef_path.exists())
            self.assertTrue(env.sdf_path.exists())

            coi_graph = SdfTimingGraph.parse_streaming_for_coi(
                env.sdf_path,
                coi_instances=set(env.coi_instances),
            )
            self.assertTrue(coi_graph.streaming_coi_filtered)
            self.assertEqual(coi_graph.skipped_non_coi_cells, 5000)
            self.assertGreaterEqual(len(coi_graph.timing_checks), 1)
            self.assertGreaterEqual(len(coi_graph.interconnects), 2)
            self.assertEqual(coi_graph.timing_checks[0].instance, env.coi_instances[1])


if __name__ == "__main__":
    unittest.main()
