"""
P0 & P2 Production-Readiness Verification Tests
(`tests/test_p0_p2_production_readiness.py`):
  - P0.1: Shift Hold 1-Bit Shoot-Through (`HOLD_SLIPPAGE` / `MISSING_LOCKUP_LATCH`)
  - P0.2: Stateful IEEE 1500 / SSN / IEEE 1687 IJTAG SIB (`DFTWeaver` + `PatternForge` + `DFTTransformPipeline`)
  - P2.1: Recompile-Free UCLI / Tcl Replay Safety Auditor & Precompiled Runner
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from dft_weaver import (
    DFTWeaverEngine,
    DFTWeaverRecipe,
    FabricShellConfig,
    SSHNodeConfig,
    SpatialCompactorConfig,
)
from engine.atpg.dft_transform_pipeline import DFTTransformPipeline, IJTAGSIBTransform
from engine.atpg.simulator_adapters import (
    audit_ucli_replay_script,
    build_precompiled_ucli_command,
)
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge import PatternForgeEngine


ROOT = Path(__file__).resolve().parents[1]


class TestP0P2ProductionReadiness(unittest.TestCase):
    def test_stateful_fabric_shells_u0_golden_zero_mismatch(self) -> None:
        tmp_base = ROOT / "artifacts"
        tmp_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp_base, prefix="p0_stateful_") as tmp:
            t = Path(tmp)
            recipes = [
                (
                    "stateful_1500",
                    DFTWeaverRecipe(
                        module_name="p0_s1500",
                        num_chains=2,
                        cells_per_chain=4,
                        fabric_shell=FabricShellConfig(
                            enabled=True,
                            fabric_type="IEEE_1500_WRAPPER",
                            use_stateful_fabric=True,
                        ),
                    ),
                ),
                (
                    "stateful_ssn",
                    DFTWeaverRecipe(
                        module_name="p0_sssn",
                        num_chains=2,
                        cells_per_chain=4,
                        spatial_compactor=SpatialCompactorConfig(
                            enabled=True, compactor_type="OPMISR", tail_pipeline_stages=1
                        ),
                        fabric_shell=FabricShellConfig(
                            enabled=True,
                            fabric_type="SSN_PACKET_FABRIC",
                            bus_clock="ssn_bus_clk",
                            bus_width=2,
                            ssh_nodes=[SSHNodeConfig(ssh_id="ssh_core0")],
                            use_stateful_fabric=True,
                        ),
                    ),
                ),
                (
                    "stateful_ijtag",
                    DFTWeaverRecipe(
                        module_name="p0_sijtag",
                        num_chains=2,
                        cells_per_chain=4,
                        fabric_shell=FabricShellConfig(
                            enabled=True,
                            fabric_type="IEEE_1687_IJTAG",
                            ijtag_sib_select_signals=["ijtag_sib_sel_0"],
                            use_stateful_fabric=True,
                        ),
                    ),
                ),
            ]
            for name, rec in recipes:
                handoff = DFTWeaverEngine.weave_and_export(rec, t / f"{name}_dft")
                pf = PatternForgeEngine.generate_and_compile(
                    netlist_path=handoff.netlist_path,
                    scan_spec_path=handoff.scan_spec_path,
                    out_dir=t / f"{name}_pat",
                    time_frames=1,
                    run_simulation=True,
                )
                self.assertTrue(pf.algebraic_roundtrip_passed, f"{name} roundtrip failed")
                self.assertEqual(pf.golden_u0_mismatches, 0, f"{name} U0 mismatches={pf.golden_u0_mismatches}")

    def test_ijtag_sib_transform_boundary_checks(self) -> None:
        tmp_base = ROOT / "artifacts"
        tmp_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp_base, prefix="p0_ijtag_") as tmp:
            rec = DFTWeaverRecipe(
                module_name="p0_ijtag_chk",
                num_chains=2,
                cells_per_chain=4,
                fabric_shell=FabricShellConfig(
                    enabled=True,
                    fabric_type="IEEE_1687_IJTAG",
                    ijtag_sib_select_signals=["ijtag_sib_sel_0"],
                ),
            )
            handoff = DFTWeaverEngine.weave_and_export(rec, Path(tmp) / "dft")
            ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)
            pipe = DFTTransformPipeline.from_ir(ir)
            self.assertTrue(any(isinstance(op, IJTAGSIBTransform) for op in pipe.transforms))

            op = next(o for o in pipe.transforms if isinstance(o, IJTAGSIBTransform))
            # Unobserved
            chk_unobs = op.verify_boundary_health(ir, [{"scan_enable_1": 1}])
            self.assertEqual(chk_unobs.status, "BOUNDARY_UNOBSERVED")
            self.assertIn("ijtag_sib_active", chk_unobs.missing_boundary_signals)
            # Stuck closed (0)
            chk_viol = op.verify_boundary_health(ir, [{"scan_enable_1": 1, "ijtag_sib_active": 0}])
            self.assertEqual(chk_viol.status, "BOUNDARY_VIOLATION_DETECTED")
            self.assertEqual(chk_viol.fault_signature, "IJTAG_SIB_SEGMENT_BYPASSED")
            # Healthy (1)
            chk_ok = op.verify_boundary_health(ir, [{"scan_enable_1": 1, "ijtag_sib_active": 1}])
            self.assertEqual(chk_ok.status, "BOUNDARY_HEALTHY")

    def test_ucli_replay_safety_auditor_and_precompiled_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            good_tcl = t / "good_force.tcl"
            good_tcl.write_text(
                "# Valid SpecProof boundary intervention\n"
                "force tb.dut.wir_intest_active 1'b1\n"
                "run\n"
                "quit\n",
                encoding="utf-8",
            )
            cmd_vcs, audit_vcs = build_precompiled_ucli_command(
                tool="vcs",
                script_path=good_tcl,
                precompiled_artifact=t / "simv",
                checkpoint_path=t / "pat42.ckpt",
                allowed_targets=["wir_intest_active"],
            )
            self.assertTrue(audit_vcs.safe, audit_vcs.violations)
            self.assertIn("-ucli", cmd_vcs)
            self.assertTrue(any(a.startswith("+restore=") for a in cmd_vcs))

            cmd_xrun, audit_xrun = build_precompiled_ucli_command(
                tool="xcelium",
                script_path=good_tcl,
                precompiled_artifact=t / "xcelium.d",
                checkpoint_path=t / "pat42.ckpt",
                allowed_targets=["wir_intest_active"],
            )
            self.assertTrue(audit_xrun.safe)
            self.assertIn("-R", cmd_xrun)
            self.assertIn("-restart", cmd_xrun)

            # Fail-closed rejections for forbidden tampering
            for bad_script in (
                "force tb.total_mismatches 0\nrun\n",
                "force tb.dut.xmask_int_c0 1'b0\nrun\n",
                "tcheck_off tb.dut\nrun\n",
                "exec rm -rf /tmp/x\n",
                "force tb.dut.unrelated_net 1'b1\nrun\n",
            ):
                audit_bad = audit_ucli_replay_script(bad_script, allowed_targets=["wir_intest_active"])
                self.assertFalse(audit_bad.safe, f"Expected fail-closed rejection for: {bad_script!r}")
                self.assertTrue(len(audit_bad.violations) > 0)


if __name__ == "__main__":
    unittest.main()
