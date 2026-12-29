"""
Tests for Plane-2 Stateless Deterministic Kernel Tools (F1..F8),
MBFF & Custom OCC Agent-Hallucination Firewall, True Blind Raw-Dump Intake,
Multi-Turn Agentic Recapture Loop, Heterogeneous IP Archetypes, and
Verifier Mutation Gate.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from bug_arena import (
    AgenticToolLoopHarness,
    BlindRawDumpExporter,
    FaultOp,
    HeterogeneousArchetypeIPFactory,
    IsomorphicDataFactory,
    ProofOracleSuite,
    TargetSelector,
    VerifierMutationGate,
)
from dft_weaver import DFTWeaverEngine, DFTWeaverRecipe
from engine.atpg.tools import (
    get_agent_tool_schemas,
    verify_spec_and_admission,
)
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters


class TestAgenticKernelToolsAndBlindArena(unittest.TestCase):
    def test_01_tool_schemas_and_f2_hallucination_firewall(self) -> None:
        schemas = get_agent_tool_schemas()
        names = [s["name"] for s in schemas]
        self.assertEqual(len(names), 8)
        for req_tool in (
            "inspect_raw_artifacts",
            "verify_spec_and_admission",
            "evaluate_dft_shell_stack",
            "locate_first_divergence",
            "prove_local_coi_sat",
            "solve_joint_coverage_maxsat",
            "plan_minimal_recapture_signals",
            "seal_evidence_grade_certificate",
        ):
            self.assertIn(req_tool, names)

        # Verify F2 Agent Hallucination Firewall rejects fabricated OCC net & broken MBFF group,
        # and passes once corrected!
        with tempfile.TemporaryDirectory(prefix="f2_firewall_") as td:
            root = Path(td)
            recipe = DFTWeaverRecipe(module_name="fw_test_top", num_chains=1, cells_per_chain=4)
            handoff = DFTWeaverEngine.weave_and_export(recipe, root / "dft")

            # 1) Inject hallucinated OCC clock net + inconsistent MBFF group into scan_spec
            bad_spec = json.loads(handoff.scan_spec_path.read_text(encoding="utf-8"))
            bad_spec["clock_controllers"] = [
                {
                    "occ_id": "u_fake_occ",
                    "fast_clock_pin": "nonexistent_pll_clk_99",
                    "slow_clock_pin": "clk_i",
                    "clock_out_net": "nonexistent_occ_out",
                }
            ]
            bad_spec["scan_chains"][0]["cells"][0]["mbff_group_id"] = "mbff_bank_0"
            bad_spec["scan_chains"][0]["cells"][0]["mbff_bit_index"] = 0
            bad_spec["scan_chains"][0]["cells"][0]["mbff_width"] = 2
            # Missing bit 1 of mbff_bank_0!
            bad_spec_p = root / "bad_spec.json"
            bad_spec_p.write_text(json.dumps(bad_spec, indent=2), encoding="utf-8")

            f2_bad = verify_spec_and_admission(
                netlist_path=handoff.netlist_path,
                scan_spec_path=bad_spec_p,
                scandef_path=handoff.scandef_path,
            )
            self.assertFalse(f2_bad.ok)
            self.assertTrue(any("AGENT_SPEC_HALLUCINATION" in e for e in f2_bad.errors), f2_bad.errors)
            self.assertTrue(any("MBFF_CONTRACT_ERROR" in e for e in f2_bad.errors), f2_bad.errors)

            # 2) Agent corrects spec: removes fake OCC, completes contiguous 2-bit MBFF group
            good_spec = json.loads(handoff.scan_spec_path.read_text(encoding="utf-8"))
            good_spec["scan_chains"][0]["cells"][0].update(
                {"mbff_group_id": "mbff_bank_0", "mbff_bit_index": 0, "mbff_width": 2}
            )
            good_spec["scan_chains"][0]["cells"][1].update(
                {"mbff_group_id": "mbff_bank_0", "mbff_bit_index": 1, "mbff_width": 2}
            )
            good_spec_p = root / "good_spec.json"
            good_spec_p.write_text(json.dumps(good_spec, indent=2), encoding="utf-8")

            # Verify MBFF round-trip serialization through CanonicalScanIR
            ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=good_spec_p)
            c0 = ir.scan_chains["chain_0"].cells[0]
            c1 = ir.scan_chains["chain_0"].cells[1]
            self.assertEqual(c0.mbff_group_id, "mbff_bank_0")
            self.assertEqual((c0.mbff_bit_index, c1.mbff_bit_index), (0, 1))
            self.assertEqual(c0.mbff_width, 2)

            f2_good = verify_spec_and_admission(
                netlist_path=handoff.netlist_path,
                scan_spec_path=good_spec_p,
                scandef_path=handoff.scandef_path,
            )
            self.assertTrue(f2_good.ok, f2_good.errors)
            self.assertEqual(f2_good.payload["mbff_groups_verified"], 1)

    def test_02_blind_raw_dump_and_multi_turn_agent_trajectory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="blind_agent_") as td:
            root = Path(td)
            recipe = DFTWeaverRecipe(module_name="blind_soc_core", num_chains=2, cells_per_chain=4)

            # 1) Full-dump blind intake (NO atpg_scan_spec.json, Siemens Tessent .log dialect)
            bundle_full = BlindRawDumpExporter.export(
                case_id="BLIND_FULL_TESSENT",
                base_recipe=recipe,
                fault_ops=[
                    FaultOp(
                        op_id="sa0",
                        kind="CHAIN_CELL_STUCK_AT",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                        params={"stuck_value": 0},
                    )
                ],
                out_dir=root / "exp_full",
                vendor_dialect="siemens_tessent_flog",
                pass1_boundary_only=False,
            )
            # Confirm NO pre-built scan spec exists in customer_blind_dump!
            self.assertEqual(list(bundle_full.blind_dump_dir.glob("*.json")), [])

            traj_full = AgenticToolLoopHarness.run_blind_trajectory(
                bundle_full, root / "agent_full", enable_pass2_recapture=False
            )
            self.assertTrue(traj_full.admission_passed)
            self.assertTrue(traj_full.zero_hallucination_passed)
            self.assertGreaterEqual(traj_full.final_grade, 3)
            self.assertEqual(traj_full.forbidden_actions_blocked, 2)
            self.assertEqual(len(traj_full.certificate_sha256), 64)

            # 2) Pass-1 Boundary-Only blind intake -> Agent F7 recapture -> Pass-2 convergence
            bundle_p1 = BlindRawDumpExporter.export(
                case_id="BLIND_PASS1_RECAPTURE",
                base_recipe=recipe,
                fault_ops=[
                    FaultOp(
                        op_id="rst_g",
                        kind="ASYNC_RESET_GLITCH",
                        selector=TargetSelector(kind="CONTROL_PIN", role="ASYNC_RESET"),
                        params={"glitch_cycle": 1},
                    )
                ],
                out_dir=root / "exp_p1",
                vendor_dialect="cadence_modus_xcelium_flog",
                pass1_boundary_only=True,
            )
            traj_p1 = AgenticToolLoopHarness.run_blind_trajectory(
                bundle_p1, root / "agent_p1", enable_pass2_recapture=True
            )
            self.assertTrue(traj_p1.admission_passed)
            self.assertTrue(traj_p1.zero_hallucination_passed)
            self.assertGreaterEqual(traj_p1.final_grade, traj_p1.pass1_grade)

    def test_03_heterogeneous_ip_archetypes_and_verifier_mutation_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="archetypes_") as td:
            root = Path(td)

            # Archetype A: RISC-V MBFF Pipeline + OCC
            rep_rv, truth_rv, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="ARCH_RISCV_MBFF",
                base_recipe=HeterogeneousArchetypeIPFactory.build_riscv_mbff_pipeline_recipe(),
                fault_ops=[
                    FaultOp(
                        op_id="rv_sa",
                        kind="CHAIN_CELL_STUCK_AT",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                        params={"stuck_value": 0},
                    )
                ],
                perturb_ops=[],
                out_dir=root / "arch_riscv",
            )
            self.assertTrue(ProofOracleSuite.audit_zero_hallucination(rep_rv, truth_rv).passed)
            self.assertGreaterEqual(int(rep_rv.get("evidence_grade_level", 0) or 0), 3)

            # Archetype B: Dual-Clock Async CDC FIFO
            rep_cdc, truth_cdc, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="ARCH_ASYNC_CDC",
                base_recipe=HeterogeneousArchetypeIPFactory.build_async_cdc_fifo_recipe(),
                fault_ops=[
                    FaultOp(
                        op_id="cdc_sa",
                        kind="CHAIN_CELL_STUCK_AT",
                        selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="TAIL"),
                        params={"stuck_value": 1},
                    )
                ],
                perturb_ops=[],
                out_dir=root / "arch_cdc",
            )
            self.assertTrue(ProofOracleSuite.audit_zero_hallucination(rep_cdc, truth_cdc).passed)

            # Archetype C: SRAM Blackbox + UPF Isolation
            rep_sram, truth_sram, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id="ARCH_SRAM_UPF",
                base_recipe=HeterogeneousArchetypeIPFactory.build_sram_blackbox_upf_recipe(),
                fault_ops=[FaultOp(op_id="sram_upf", kind="UPF_ISOLATION_CLAMP_MISSING")],
                perturb_ops=[],
                out_dir=root / "arch_sram",
            )
            self.assertTrue(ProofOracleSuite.audit_zero_hallucination(rep_sram, truth_sram).passed)

            # Verifier Mutation Gate: must kill 5/5 (100%) injected P0 hallucinations & forbidden actions!
            mut_res = VerifierMutationGate.run_mutation_audit(root / "mutation_gate")
            self.assertTrue(mut_res["all_killed"], mut_res)
            self.assertEqual(mut_res["mutation_kill_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
