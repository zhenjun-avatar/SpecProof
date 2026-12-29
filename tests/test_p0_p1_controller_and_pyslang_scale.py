"""
End-to-End Verification for P0 (Mainline Controller Wiring) & P1-1 (pyslang 10k+ Gate Frontend):
  1. P0-1: `anchor_x_storm_origin` wired into `ATPGController.run_atpg_diagnosis`
  2. P0-2: `PRECOMPILED_UCLI` wired into `ATPGController` with REAL compiled `.vvp` subprocess
           (compiles ONCE, runs `orig/fix/restore` via `vvp` without recompilation -> L5)
  3. P0-3a: `LFSR_PHASE_SHIFTER` fault diagnosis (`EDT_XOR_TAP_STUCK`) -> L5 `VERIFIED_BY_REPLAY`
  4. P0-3b: `IterativeFaultPeelingController` on 2 superimposed faults (`OCC_PULSE_TRUNCATION` +
            `EDT_XOR_TAP_STUCK`) -> peel Fault #1 -> peel Fault #2 -> Joint L5!
  5. P1-1: `GateLibertyCompiler` with native C++ `pyslang` frontend on 10,000+ gate multi-file
           `-f filelist` containing IEEE 1800 escaped identifiers, bus concatenations, and MBFF4!
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]

from dft_weaver.exporter import DFTWeaverEngine
from dft_weaver.ir import (
    DFTWeaverRecipe,
    ExternalCompactorChannelConfig,
    HardwareMutationSpec,
    OCCControllerConfig,
    SpatialCompactorConfig,
)
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.iterative_fault_peeling import IterativeFaultPeelingController
from frontend_passes.gate_liberty_compiler import GateLibertyCompiler
from pattern_forge.ir import DynamicFaultStimulusSpec
from pattern_forge.verifier import PatternForgeEngine


class TestP0P1ControllerAndPyslangScale(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_root = Path(
            tempfile.mkdtemp(prefix="_tmp_p0p1_", dir=ROOT / "artifacts")
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp_root, ignore_errors=True)

    # ------------------------------------------------------------------
    # P0-1: `anchor_x_storm_origin` wired into `ATPGController`
    # ------------------------------------------------------------------
    def test_01_p0_x_storm_anchor_wired_into_atpg_controller(self) -> None:
        work = self._tmp_root / "p0_xstorm"
        recipe = DFTWeaverRecipe(
            module_name="p0_xstorm_dut",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_sa0",
                    kind="CHAIN_CELL_STUCK_AT",
                    target_chain_id="chain_0",
                    target_cell_index=1,
                    stuck_value=0,
                )
            ],
        )
        handoff = DFTWeaverEngine.weave_and_export(recipe, work / "handoff")
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=work / "sim",
        )
        sim_log = work / "sim" / "vcs_timing.log"
        sim_log.write_text(
            "\n".join(
                [
                    "Warning! Timing violation $setuphold( posedge CK, D, 0.20, 0.10 )",
                    "  Time: 90.0 ns  Scope: tb.dut.u_non_scan_misc",
                    "Warning! Timing violation $recrem( posedge RN, posedge CK, 0.25, 0.10 )",
                    "  Time: 180.5 ns  Scope: tb.dut.u_core.c0_cell1_q_reg",
                    "Warning! Timing violation $setuphold( posedge CK, SI, 0.20, 0.10 )",
                    "  Time: 190.5 ns  Scope: tb.dut.u_core.c0_cell2_q_reg",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        diag = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=handoff.netlist_path,
            vcd_path=forge.vcd_path,
            output_dir=work / "diag",
            scan_spec_json=handoff.scan_spec_path,
            stil_path=forge.stil_path,
            failure_log_path=forge.flog_path,
            sim_log_path=sim_log,
            verify_replay=False,
        )
        anchor = diag.get("x_storm_origin_anchor")
        self.assertIsInstance(anchor, dict, f"x_storm_origin_anchor missing from report: {list(diag.keys())}")
        self.assertTrue(anchor["anchored"])
        self.assertTrue(anchor["corroborated_by_scan_topology"])
        self.assertEqual(anchor["root_chain_id"], "chain_0")
        self.assertEqual(anchor["root_cell_index"], 1)
        self.assertEqual(anchor["warning_kind"], "RECREM")
        self.assertIn("X-Storm Timing Anchor", str(diag.get("root_cause_summary") or ""))

    # ------------------------------------------------------------------
    # P0-2: `PRECOMPILED_UCLI` via `ATPGController` with REAL `vvp` Subprocess
    # ------------------------------------------------------------------
    def test_02_p0_precompiled_ucli_real_vvp_subprocess_via_atpg_controller(self) -> None:
        work = self._tmp_root / "p0_precomp_vvp"
        occ_spec = OCCControllerConfig(
            occ_id="occ_main",
            clock_domain="clk_i",
            fast_clock_pin="pll_fast_clk",
            slow_clock_pin="clk_i",
            scan_enable_pin="scan_enable_1",
            clock_out_net="occ_clk_out",
            expected_capture_pulses=1,
            condition_signals=["pll_lock_i"],
        )
        recipe = DFTWeaverRecipe(
            module_name="p0_precomp_occ_dut",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            occ_controllers=[occ_spec],
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_occ",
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
        )

        # Compile ONE precompiled `.vvp` binary supporting runtime `+fix=1` and `+flog=<path>`
        # (simulates a customer's precompiled `simv` binary executed via UCLI without recompilation!)
        precomp_dir = work / "precompiled"
        precomp_dir.mkdir(parents=True, exist_ok=True)
        orig_tb_txt = forge.tb_path.read_text(encoding="utf-8")
        # Rewrite $fopen to read runtime `+flog=` plusarg and add conditional force on `+fix`
        dyn_tb = orig_tb_txt.replace(
            "  integer flog_fd;",
            "  integer flog_fd;\n  reg [4095:0] flog_arg;\n  wire sp_ucli_occ = scan_enable_1 ? clk_i : (pll_lock_i ? pll_fast_clk : 1'b0);",
        ).replace(
            f'flog_fd = $fopen("{forge.flog_path.name}", "w");',
            'if (!$value$plusargs("flog=%s", flog_arg)) flog_arg = "default.flog";\n'
            '    flog_fd = $fopen(flog_arg, "w");\n'
            '    if ($test$plusargs("fix")) force dut.occ_clk_out = sp_ucli_occ;',
        )
        dyn_tb_path = precomp_dir / "tb_precompiled.sv"
        dyn_tb_path.write_text(dyn_tb, encoding="utf-8")
        precomp_vvp = precomp_dir / "precompiled_simv.vvp"
        comp_proc = subprocess.run(
            ["iverilog", "-g2012", "-o", str(precomp_vvp), str(handoff.netlist_path), str(dyn_tb_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(comp_proc.returncode, 0, comp_proc.stderr)

        valid_tcl = precomp_dir / "fix_occ.tcl"
        valid_tcl.write_text(
            "force tb.dut.occ_clk_out 1'b1\nrun\nrelease tb.dut.occ_clk_out\n",
            encoding="utf-8",
        )

        vvp_invocations: list[str] = []

        def real_vvp_precompiled_runner(variant: str, cmd: list[str], out_flog: Path) -> tuple[int, str]:
            vvp_invocations.append(variant)
            flog_posix = str(out_flog.resolve()).replace("\\", "/")
            vvp_cmd = ["vvp", str(precomp_vvp), f"+flog={flog_posix}"]
            if variant == "fix":
                vvp_cmd.append("+fix")
            p = subprocess.run(vvp_cmd, cwd=str(precomp_dir), capture_output=True, text=True, timeout=30)
            return p.returncode, (p.stdout or "") + (p.stderr or "")

        diag = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=handoff.netlist_path,
            vcd_path=forge.vcd_path,
            output_dir=work / "diag",
            scan_spec_json=handoff.scan_spec_path,
            stil_path=forge.stil_path,
            failure_log_path=forge.flog_path,
            verify_replay=True,
            precompiled_artifact_path=precomp_vvp,
            ucli_script_path=valid_tcl,
            precompiled_runner=real_vvp_precompiled_runner,
        )
        self.assertEqual(vvp_invocations, ["orig", "fix", "restore"])
        self.assertTrue((diag.get("replay_verification") or {}).get("replay_passed"), diag.get("replay_verification"))
        self.assertEqual(diag.get("evidence_grade_level"), 5)
        self.assertEqual(diag.get("evidence_grade"), "VERIFIED_BY_REPLAY")

    # ------------------------------------------------------------------
    # P0-3a: `LFSR_PHASE_SHIFTER` Fault Diagnosis -> L5 `VERIFIED_BY_REPLAY`
    # ------------------------------------------------------------------
    def test_03_p0_lfsr_phase_shifter_fault_to_l5(self) -> None:
        work = self._tmp_root / "p0_lfsr_l5"
        recipe = DFTWeaverRecipe(
            module_name="p0_lfsr_fault_dut",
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
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_lfsr_tap",
                    kind="EDT_XOR_TAP_STUCK",
                    target_chain_id="int_c1",
                    stuck_value=0,
                )
            ],
        )
        handoff = DFTWeaverEngine.weave_and_export(recipe, work / "handoff")
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=work / "sim",
        )
        self.assertGreater(forge.golden_u0_mismatches, 0)

        diag = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=handoff.netlist_path,
            vcd_path=forge.vcd_path,
            output_dir=work / "diag",
            scan_spec_json=handoff.scan_spec_path,
            stil_path=forge.stil_path,
            failure_log_path=forge.flog_path,
            design_tb_path=forge.tb_path,
            verify_replay=True,
        )
        self.assertEqual(diag.get("evidence_grade_level"), 5, json.dumps(diag.get("replay_verification"), indent=2))
        self.assertEqual(diag.get("evidence_grade"), "VERIFIED_BY_REPLAY")

    # ------------------------------------------------------------------
    # P0-3b: 2-Fault Superimposed Iterative Peeling -> Joint L5
    # ------------------------------------------------------------------
    def test_04_p0_two_fault_iterative_peeling_to_joint_l5(self) -> None:
        work = self._tmp_root / "p0_peel_2fault"
        recipe = DFTWeaverRecipe(
            module_name="p0_two_fault_soc",
            num_chains=2,
            cells_per_chain=4,
            clock_domains=["clk_i", "clk_b"],
            insert_icg_test_bypass=True,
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
                    mutation_id="mut_f1_occ",
                    kind="OCC_PULSE_TRUNCATION",
                    target_occ_id="occ_main",
                ),
                HardwareMutationSpec(
                    mutation_id="mut_f2_icg",
                    kind="ICG_MISSING_TEST_ENABLE",
                ),
            ],
        )
        handoff = DFTWeaverEngine.weave_and_export(recipe, work / "handoff")
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=work / "sim",
            stimulus_fault=DynamicFaultStimulusSpec(
                scenario_id="p0_two_fault",
                kind="OCC_CONDITION_DEASSERT",
                target_signal="icg_func_en",
            ),
        )
        self.assertGreater(forge.golden_u0_mismatches, 0)

        peel_res = IterativeFaultPeelingController.run_peeling(
            verilog_or_filelist=handoff.netlist_path,
            vcd_path=forge.vcd_path,
            failure_log_path=forge.flog_path,
            scan_spec_json=handoff.scan_spec_path,
            stil_path=forge.stil_path,
            design_tb_path=forge.tb_path,
            output_dir=work / "peel_out",
            max_peeling_rounds=3,
        )
        self.assertTrue(peel_res.joint_l5_verified, json.dumps(peel_res.to_dict(), indent=2))
        self.assertEqual(peel_res.total_faults_peeled, 2, peel_res.to_dict())
        self.assertEqual(peel_res.final_joint_mismatch_count, 0)
        self.assertTrue(peel_res.restore_matched_initial)
        self.assertEqual(peel_res.joint_evidence_grade_level, 5)
        self.assertIn("occ_clk_out", peel_res.peeled_violated_nets)
        self.assertIn("gclk_clk_b", peel_res.peeled_violated_nets)

    # ------------------------------------------------------------------
    # P1-1: `pyslang` Gate-Level Frontend on 10,000+ Gate Multi-File `-f filelist`
    #       with IEEE 1800 Escaped Identifiers, Bus Concatenations & MBFF4
    # ------------------------------------------------------------------
    def test_05_p1_pyslang_10k_gate_multifile_filelist_escaped_and_mbff(self) -> None:
        work = self._tmp_root / "p1_10k_gates"
        work.mkdir(parents=True, exist_ok=True)

        # Generate 4 submodule files (2,500 combinational/escaped gates each = 10,000 gates)
        sub_files: list[Path] = []
        for bank in range(4):
            lines = [
                f"module sub_bank_{bank}(input wire clk, input wire a, input wire b, output wire y);",
                "  wire w0;",
                f"  AND2X1 \\u_bank{bank}/g_0_ (.A(a), .B(b), .Y(w0));",
            ]
            for g in range(1, 2500):
                lines.append(f"  wire w{g};")
                lines.append(f"  BUF_X1 \\u_bank{bank}/buf_{g}_ (.A(w{g - 1}), .Y(w{g}));")
            lines.append("  assign y = w2499;")
            lines.append("endmodule")
            sf = work / f"sub_bank_{bank}.v"
            sf.write_text("\n".join(lines) + "\n", encoding="utf-8")
            sub_files.append(sf)

        # Top file with escaped SDFF, bus concatenation port, and two 4-bit MBFF instances
        top_lines = [
            "module top_10k_soc(input wire clk_i, input wire rst_ni, input wire se_i, input wire si_i, output wire so_o);",
            "  wire esc_q0, mb_q0, mb_q1, mb_q2, mb_q3, mbc_q0, mbc_q1, mbc_q2, mbc_q3;",
            "  SDFFX1 \\u_core/bank_0/reg_0_ (.CK(clk_i), .RN(rst_ni), .SE(se_i), .SI(si_i), .D(1'b0), .Q(esc_q0));",
            "  MBFF4_SDFF \\u_core/mbff_idx_0_ (.CK(clk_i), .RN(rst_ni), .SE(se_i), .SI(esc_q0), "
            ".D0(1'b0), .D1(1'b0), .D2(1'b0), .D3(1'b0), .Q0(mb_q0), .Q1(mb_q1), .Q2(mb_q2), .Q3(mb_q3));",
            "  MBFF4_SDFF \\u_core/mbff_bus_1_ (.CK(clk_i), .RN(rst_ni), .SE(se_i), .SI(mb_q3), "
            ".D({1'b0, 1'b0, 1'b0, 1'b0}), .Q({mbc_q3, mbc_q2, mbc_q1, mbc_q0}));",
            "  assign so_o = mbc_q3;",
            "endmodule",
        ]
        top_v = work / "top_10k_soc.v"
        top_v.write_text("\n".join(top_lines) + "\n", encoding="utf-8")

        filelist = work / "design.f"
        filelist.write_text(
            "# Multi-file 10k+ gate filelist\n"
            + "\n".join(sf.name for sf in sub_files)
            + "\ntop_10k_soc.v\n",
            encoding="utf-8",
        )

        t0 = time.perf_counter()
        parsed, meta = GateLibertyCompiler.compile_gate_netlist(filelist)
        dt_s = time.perf_counter() - t0

        backend = meta.get("__frontend_backend__") or {}
        self.assertEqual(backend.get("engine"), "pyslang", backend)
        self.assertEqual(backend.get("files_parsed"), 5)
        self.assertGreaterEqual(int(backend.get("instances_extracted", 0)), 10003)
        self.assertLess(dt_s, 15.0, f"10k-gate pyslang compile took too long: {dt_s:.2f}s")

        # Verify escaped SDFF extracted cleanly
        self.assertIn("u_core/bank_0/reg_0_", meta)
        self.assertEqual(meta["u_core/bank_0/reg_0_"]["q_net"], "esc_q0")

        # Verify both 4-bit MBFF instances expanded with full MBFF metadata
        for idx, qn in enumerate(("mb_q0", "mb_q1", "mb_q2", "mb_q3")):
            k = f"u_core/mbff_idx_0___b{idx}"
            self.assertIn(k, meta)
            self.assertEqual(meta[k].get("q_net"), qn)
            self.assertEqual(meta[k].get("mbff_group_id"), "u_core/mbff_idx_0_")
            self.assertEqual(meta[k].get("mbff_width"), "4")
            self.assertEqual(meta[k].get("mbff_bit_index"), str(idx))

        for idx, qn in enumerate(("mbc_q0", "mbc_q1", "mbc_q2", "mbc_q3")):
            k = f"u_core/mbff_bus_1___b{idx}"
            self.assertIn(k, meta)
            self.assertEqual(meta[k].get("q_net"), qn)
            self.assertEqual(meta[k].get("mbff_group_id"), "u_core/mbff_bus_1_")
            self.assertEqual(meta[k].get("mbff_width"), "4")
            self.assertEqual(meta[k].get("mbff_bit_index"), str(idx))


if __name__ == "__main__":
    unittest.main()
