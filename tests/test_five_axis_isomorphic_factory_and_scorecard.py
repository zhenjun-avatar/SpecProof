"""
Comprehensive Tests for the 5-Axis Orthogonal Isomorphic Data Factory,
Extensible Plugin Registries, Multi-Pattern Discriminating / AC LOC / LOS Protocols,
Dirty-Observation & Multi-Dialect Projectors, Frozen Shrunk Corpus, and Proof Scorecard.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from bug_arena import (
    FAULT_OP_REGISTRY,
    PERTURB_OP_REGISTRY,
    FaultOp,
    FaultOpPlugin,
    IsomorphicDataFactory,
    PerturbOp,
    ProofOracleSuite,
    SpecProofScorecardGenerator,
    TargetSelector,
    register_fault_op,
)
from dft_weaver import DFTWeaverRecipe


class TestFiveAxisIsomorphicFactoryAndScorecard(unittest.TestCase):
    def test_01_plugin_registries_and_custom_extension(self) -> None:
        # All 15 production FaultOps & 10 PerturbOps must be registered
        for expected_fop in (
            "CHAIN_CELL_STUCK_AT",
            "INVERTED_CELL_PIN_STUCK",
            "ASYNC_RESET_GLITCH",
            "SCAN_ENABLE_DROP",
            "SINGLE_PATTERN_TRANSIENT_GLITCH",
            "CONDITIONAL_ICG_ENABLE_DROP",
            "OCC_BURST_PULSE_SHORTFALL",
            "BEHAVIORAL_VS_GATE_MODEL_MISMATCH",
            "OPMISR_SINGLE_X_LOCKUP",
            "UPF_ISOLATION_CLAMP_MISSING",
            "MISSING_NEG_EDGE_LOCKUP",
            "LOS_SCAN_ENABLE_HOLD_VIOLATION",
            "SCANDEF_ORDER_SWAP",
            "POLARITY_CONTRACT_MISMATCH",
            "GOLDEN_VS_FAULT_PULSE_DRIFT",
        ):
            self.assertIn(expected_fop, FAULT_OP_REGISTRY)

        for expected_pop in (
            "DROP_VCD_SIGNALS",
            "INJECT_DUMPOFF",
            "TRUNCATE_FLOG",
            "CORRUPT_L0_CYCLE",
            "PASS1_BOUNDARY",
            "OBFUSCATE_NAMES",
            "HIERARCHY_ESCAPED_NAME_PROJECT",
            "MID_STREAM_WINDOW_SLICE",
            "VENDOR_DIALECT_PROJECT",
            "SCALE_ENVELOPE_WRAP",
        ):
            self.assertIn(expected_pop, PERTURB_OP_REGISTRY)

        # Verify dynamic third-party registration works cleanly
        @register_fault_op
        class _CustomTestFaultPlugin(FaultOpPlugin):
            kind = "_UNIT_TEST_CUSTOM_OP"

        try:
            self.assertIn("_UNIT_TEST_CUSTOM_OP", FAULT_OP_REGISTRY)
        finally:
            FAULT_OP_REGISTRY.pop("_UNIT_TEST_CUSTOM_OP", None)

    def test_02_new_production_fault_families_and_protocols(self) -> None:
        base_recipe = DFTWeaverRecipe(
            module_name="five_axis_top",
            num_chains=2,
            cells_per_chain=4,
        )
        with tempfile.TemporaryDirectory(prefix="five_axis_") as td:
            root = Path(td)

            # 1) Self-inverted Q_N cell stuck-at-0 (previously P1 blind spot!)
            rep_qn, truth_qn, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="FA_SELF_INVERTED_QN",
                base_recipe=DFTWeaverRecipe(module_name="fa_qn_top", num_chains=2, cells_per_chain=3, chain_lengths=[3, 3]),
                fault_ops=[
                    FaultOp(
                        op_id="qn_self",
                        kind="INVERTED_CELL_PIN_STUCK",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=1, position="TAIL"),
                        params={"stuck_value": 0},
                    )
                ],
                perturb_ops=[],
                out_dir=root / "qn_self",
            )
            zh = ProofOracleSuite.audit_zero_hallucination(rep_qn, truth_qn)
            self.assertTrue(zh.passed, zh.detail)
            self.assertGreaterEqual(int(rep_qn.get("evidence_grade_level", 0) or 0), 3)
            cov_rep = rep_qn.get("explanation_coverage_report") or {}
            self.assertGreaterEqual(float(cov_rep.get("explanation_coverage", 0.0) or 0.0), 0.99)

            # 2) Multi-Pattern Discriminating Set (Pass pattern 0 + Fail pattern 1)
            rep_mp, truth_mp, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="FA_MULTI_PAT_TRANSIENT",
                base_recipe=base_recipe,
                fault_ops=[
                    FaultOp(
                        op_id="tr_rst",
                        kind="SINGLE_PATTERN_TRANSIENT_GLITCH",
                        selector=TargetSelector(kind="CONTROL_PIN", role="ASYNC_RESET"),
                        params={"pattern_index": 1, "glitch_cycle": 1},
                    )
                ],
                perturb_ops=[],
                out_dir=root / "multi_pat",
                protocol_mode="MULTI_PATTERN_DISCRIMINATING",
            )
            self.assertTrue(ProofOracleSuite.audit_zero_hallucination(rep_mp, truth_mp).passed)

            # 3) AC LOC 2-Pulse + OCC Burst Pulse Shortfall
            rep_occ, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="FA_AC_LOC_OCC",
                base_recipe=base_recipe,
                fault_ops=[FaultOp(op_id="occ_short", kind="OCC_BURST_PULSE_SHORTFALL")],
                perturb_ops=[],
                out_dir=root / "ac_loc_occ",
                protocol_mode="AC_LOC_2PULSE",
            )
            self.assertIn("evidence_grade_level", rep_occ)

            # 4) AC LOS Pipeline SE + LOS SE Hold Timing Violation (SDF + timing log)
            rep_los, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="FA_AC_LOS_TIMING",
                base_recipe=base_recipe,
                fault_ops=[FaultOp(op_id="los_hold", kind="LOS_SCAN_ENABLE_HOLD_VIOLATION")],
                perturb_ops=[],
                out_dir=root / "ac_los_timing",
                protocol_mode="AC_LOS_PIPELINE_SE",
            )
            self.assertIn("clock_timing_analysis", rep_los)

            # 5) UPF Isolation Clamp Missing (with .upf artifact)
            rep_upf, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="FA_UPF_ISO_LEAK",
                base_recipe=base_recipe,
                fault_ops=[FaultOp(op_id="upf_x", kind="UPF_ISOLATION_CLAMP_MISSING")],
                perturb_ops=[],
                out_dir=root / "upf_iso",
            )
            self.assertTrue((root / "upf_iso" / "dump" / "power_intent.upf").exists())
            self.assertIn("evidence_grade_level", rep_upf)

            # 6) Golden vs Fault Capture Pulse Drift (with golden_1pulse.vcd)
            rep_gold, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="FA_GOLDEN_PULSE_DRIFT",
                base_recipe=base_recipe,
                fault_ops=[FaultOp(op_id="gold_drift", kind="GOLDEN_VS_FAULT_PULSE_DRIFT")],
                perturb_ops=[],
                out_dir=root / "golden_drift",
            )
            self.assertTrue((root / "golden_drift" / "dump" / "golden_1pulse.vcd").exists())
            self.assertIn("protocol_consistency_audit", rep_gold)

    def test_03_dirty_observation_projectors_and_metamorphic_invariance(self) -> None:
        base_recipe = DFTWeaverRecipe(module_name="dirty_proj_top", num_chains=2, cells_per_chain=4)
        fops = [
            FaultOp(
                op_id="sa0",
                kind="CHAIN_CELL_STUCK_AT",
                selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                params={"stuck_value": 0},
            )
        ]
        with tempfile.TemporaryDirectory(prefix="dirty_proj_") as td:
            root = Path(td)

            # 1) Multi-level hierarchy wrap + Mid-stream window slice + Scale envelope wrap
            rep_dirty, truth_dirty, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="DIRTY_HIER_MID_SCALE",
                base_recipe=base_recipe,
                fault_ops=fops,
                perturb_ops=[
                    PerturbOp(kind="HIERARCHY_ESCAPED_NAME_PROJECT", params={"hierarchy": ["tb_soc", "u_soc", "u_tile0"]}),
                    PerturbOp(kind="MID_STREAM_WINDOW_SLICE", params={"cut_ratio": 0.15}),
                    PerturbOp(kind="SCALE_ENVELOPE_WRAP", params={"num_background_chains": 5, "cells_per_background_chain": 40}),
                ],
                out_dir=root / "dirty_combo",
            )
            self.assertTrue(ProofOracleSuite.audit_zero_hallucination(rep_dirty, truth_dirty).passed)
            vcd_txt = (root / "dirty_combo" / "dump" / "factory_sim.vcd").read_text(encoding="utf-8")
            self.assertIn("$scope module tb_soc $end", vcd_txt)
            self.assertIn("$dumpvars", vcd_txt)

            # 2) Vendor Dialect Metamorphic Invariance (Synopsys == Siemens == Cadence)
            dial_chk = ProofOracleSuite.audit_metamorphic_dialect_invariance(
                base_recipe=base_recipe,
                fault_ops=fops,
                out_dir=root / "meta_dialect",
            )
            self.assertTrue(dial_chk.passed, dial_chk.detail)

            # 3) Obfuscation Metamorphic Invariance
            obf_chk = ProofOracleSuite.audit_metamorphic_obfuscation_invariance(
                base_recipe=base_recipe,
                fault_ops=fops,
                out_dir=root / "meta_obf",
            )
            self.assertTrue(obf_chk.passed, obf_chk.detail)

    def test_04_frozen_shrunk_corpus_and_full_proof_scorecard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="scorecard_") as td:
            out_dir = Path(td)
            summary = SpecProofScorecardGenerator.generate(out_dir)
            self.assertEqual(summary["p0_hallucination_count"], 0, summary)
            self.assertEqual(summary["monotonicity_pass_rate"], 1.0, summary)
            self.assertEqual(summary["pass_rate"], 1.0, summary)
            self.assertTrue((out_dir / "specproof_scorecard.json").exists())
            self.assertTrue((out_dir / "specproof_scorecard.md").exists())


if __name__ == "__main__":
    unittest.main()
