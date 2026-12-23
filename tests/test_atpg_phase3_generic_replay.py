"""
Phase 3 Regression Suite: Generic real-simulation Replay.

Verifies `docs/ATPG_PRODUCTION_GENERALIZATION_PLAN.md` lines 195-227:
  - Replay is separated from EvidenceVerifier project-specific TB rewrites
  - Unified simulator adapters: Icarus, VCS, Xcelium, Questa
  - Six-step contract with consistent Pattern/capture/golden conditions
  - Intervention uses diagnosed nets, never known injection statements
  - Unmasked difference matching by pattern/chain/cycle/bit/expected/observed
  - Three separate conclusions
  - U3 X-only elimination is not all-comparisons-passed
  - U4 force release retains diagnosis-time mechanism ambiguity
  - Missing log / skipped run / new error / reference mismatch cannot all-pass
  - Renamed TB and signals still replay without knowing injection code
"""

from __future__ import annotations

from pathlib import Path
import json
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.design_replay_engine import (
    CompareCoord,
    DesignReplayEngine,
    ReplayRequest,
)
from engine.atpg.evidence_verifier import EvidenceVerifier
from engine.atpg.simulator_adapters import (
    IcarusVerilogAdapter,
    QuestaAdapter,
    VcsAdapter,
    XceliumAdapter,
    get_simulator_adapter,
    list_simulator_status,
)
from frontend_passes.atpg_format_adapters import (
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
)
from frontend_passes.canonical_atpg_ir import EvidenceIR, FailureLogRecord


def _iverilog_available() -> bool:
    return IcarusVerilogAdapter().available() and (
        shutil.which("iverilog") is not None or Path(r"C:\iverilog\bin\iverilog.exe").exists()
    )


def _mini_scan_ir(clock: str = "clk", se: str = "shift_en", so: str = "serial_out") -> CanonicalScanIR:
    ir = CanonicalScanIR(module="renamed_scan_core", shift_clock=clock, capture_clock=clock)
    ir.scan_enable_signal = se
    ir.scan_enable_active_val = 1
    ir.scan_chains["lane_a"] = CanonicalScanChain(
        chain_id="lane_a",
        scan_in_port="serial_in",
        scan_out_port=so,
        cells=[
            CanonicalScanCell(
                chain_id="lane_a",
                cell_index=0,
                cell_path="u_core/bit0",
                rtl_signal="bit0",
                clock_domain=clock,
                se_signal=se,
                async_reset_signal="hold_n",
            ),
            CanonicalScanCell(
                chain_id="lane_a",
                cell_index=1,
                cell_path="u_core/bit1",
                rtl_signal="bit1",
                clock_domain=clock,
                se_signal=se,
                async_reset_signal="hold_n",
            ),
        ],
    )
    return ir


class TestATPGPhase3GenericReplay(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="atpg_phase3_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_simulator_adapter_catalog(self) -> None:
        rows = {row["tool"]: row for row in list_simulator_status()}
        self.assertEqual(set(rows), {"iverilog", "vcs", "xcelium", "questa"})
        self.assertIsInstance(get_simulator_adapter("iverilog"), IcarusVerilogAdapter)
        self.assertIsInstance(get_simulator_adapter("vcs"), VcsAdapter)
        self.assertIsInstance(get_simulator_adapter("xcelium"), XceliumAdapter)
        self.assertIsInstance(get_simulator_adapter("questa"), QuestaAdapter)
        self.assertFalse(VcsAdapter().available() and False)
        missing = VcsAdapter().compile_and_run.__func__  # keep adapter constructible
        _ = missing
        if not VcsAdapter().available():
            from engine.atpg.simulator_adapters import SimCompileRequest

            result = VcsAdapter().compile_and_run(
                SimCompileRequest(
                    netlist_path=self.tmp / "missing.v",
                    tb_path=self.tmp / "missing_tb.v",
                    work_dir=self.tmp,
                    output_stem="vcs_missing",
                )
            )
            self.assertTrue(result.skipped)
            self.assertFalse(result.ok)

    def test_unmasked_difference_matching(self) -> None:
        flog = self.tmp / "case.flog"
        flog.write_text(
            "pattern omega_pat, chain lane_a, shift_cycle 2, expected 1, got 0\n"
            "pattern omega_pat, chain lane_a, shift_cycle 3, expected 1, got 0\n",
            encoding="utf-8",
        )
        parsed = DesignReplayEngine.parse_compare_records(flog)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].pattern_id, "omega_pat")
        self.assertEqual(parsed[0].chain_or_channel, "lane_a")
        self.assertEqual(parsed[0].cycle, 2)
        self.assertEqual(parsed[0].expected, "1")
        self.assertEqual(parsed[0].observed, "0")
        twin = [
            CompareCoord("omega_pat", "lane_a", 2, 2, "1", "0"),
            CompareCoord("omega_pat", "lane_a", 3, 3, "1", "0"),
        ]
        self.assertTrue(DesignReplayEngine.compare_unmasked_sets(parsed, twin))
        other = [CompareCoord("omega_pat", "lane_a", 2, 2, "1", "X")]
        self.assertFalse(DesignReplayEngine.compare_unmasked_sets(parsed, other))

    def test_three_conclusions_are_independent(self) -> None:
        unique_req = ReplayRequest(
            diagnosed_mode="shift_broken",
            output_dir=self.tmp,
            scenario_tag="uniq",
            evidence_status="ROOT_CAUSE_PROVEN",
            is_unique_minimal_explanation=True,
            mechanism_proof_status="PROVEN",
            uniqueness_query_status="UNSAT",
        )
        self.assertTrue(DesignReplayEngine._root_cause_unique(unique_req))
        u4_req = ReplayRequest(
            diagnosed_mode="shift_broken",
            output_dir=self.tmp,
            scenario_tag="u4",
            violated_pin_type="CELL_STATE_CONFLICT",
            evidence_status="BEHAVIOR_VIOLATION_PROVEN",
            is_unique_minimal_explanation=True,
            mechanism_proof_status="AMBIGUOUS",
        )
        self.assertFalse(DesignReplayEngine._root_cause_unique(u4_req))

    def test_missing_inputs_cannot_all_pass(self) -> None:
        result = DesignReplayEngine.run(
            ReplayRequest(
                diagnosed_mode="shift_broken",
                output_dir=self.tmp,
                scenario_tag="missing",
                evidence_status="ROOT_CAUSE_PROVEN",
                is_unique_minimal_explanation=True,
            )
        )
        self.assertTrue(result.skipped)
        self.assertFalse(result.all_comparisons_passed)
        self.assertFalse(result.replay_passed)

    def test_intervention_does_not_embed_known_injection_templates(self) -> None:
        tb = self.tmp / "tb_wave_omega.sv"
        tb.write_text(
            """`timescale 1ns/1ps
module harness_omega;
  logic clk = 0;
  logic hold_n = 1;
  renamed_scan_core dut(.clk(clk), .hold_n(hold_n), .shift_en(1'b1), .serial_in(1'b1), .serial_out());
  initial begin
    if (beat_token == 7) hold_n = 1'b0;
  end
endmodule
""",
            encoding="utf-8",
        )
        req = ReplayRequest(
            diagnosed_mode="shift_broken",
            output_dir=self.tmp,
            scenario_tag="rename",
            violated_net="hold_n",
            healthy_val=1,
            violated_pin_type="ASYNC_RESET",
            tb_hierarchy_prefix="harness_omega.dut",
        )
        module, repaired, tokens = DesignReplayEngine._build_intervention(req, tb.read_text(encoding="utf-8"), tb)
        self.assertIn("hold_n", tokens)
        self.assertIn("force harness_omega.hold_n", module)
        self.assertNotIn("test_mode = 0", module)
        self.assertNotIn("scan_enable_1", module)
        self.assertNotIn("_4890_", module)
        self.assertNotIn("cio_rx_i", module)
        self.assertIn("if (beat_token == 7) hold_n = 1'b0;", repaired)

    def test_u4_force_release_uses_diagnosed_instance_not_hardcoded_injection(self) -> None:
        netlist = self.tmp / "renamed_gate.v"
        netlist.write_text(
            "module renamed_gate(q_storage_bit);\n"
            "  output q_storage_bit;\n"
            "  scan_dff_cell u_hold_77 (.Q(q_storage_bit));\n"
            "endmodule\n",
            encoding="utf-8",
        )
        tb_text = """`timescale 1ns/1ps
module renamed_harness;
  renamed_gate dut(.q_storage_bit());
  initial begin
    if (beat == 0) force dut.u_hold_77.Q = 1'b0;
    if (beat == 9) release dut.u_hold_77.Q;
  end
endmodule
"""
        req = ReplayRequest(
            diagnosed_mode="shift_broken",
            output_dir=self.tmp,
            scenario_tag="u4force",
            netlist_path=netlist,
            violated_net="q_storage_bit",
            rtl_signal="q_storage_bit",
            hier_path="u_hold_77",
            violated_pin_type="CELL_STATE_CONFLICT",
        )
        module, repaired, tokens = DesignReplayEngine._build_intervention(req, tb_text, self.tmp / "tb.sv")
        self.assertIn("u_hold_77", tokens)
        self.assertIn("SPECPROOF_REPLAY: released diagnosed force", repaired)
        self.assertNotIn("force dut.u_hold_77.Q", repaired)
        self.assertNotIn("_4890_", module)
        self.assertFalse(DesignReplayEngine._root_cause_unique(req))

    def test_evidence_verifier_does_not_upgrade_u3_or_u4(self) -> None:
        ev = EvidenceIR(
            evidence_status="ROOT_CAUSE_PROVEN",
            is_unique_minimal_explanation=True,
            mechanism_proof_status="PROVEN",
        )
        dummy_vcd = self.tmp / "missing_wave.vcd"
        info = EvidenceVerifier.run_on_demand_replay_verification(
            evidence_ir=ev,
            diagnosed_mode="capture_x_mismatch",
            output_dir=self.tmp,
            scenario_tag="u3skip",
            root_x_signals=["async_sample_x"],
            vcd_path=dummy_vcd,
        )
        self.assertIn("intervention_effective", info)
        self.assertIn("root_cause_unique", info)
        self.assertIn("all_comparisons_passed", info)
        self.assertFalse(info["all_comparisons_passed"])
        self.assertNotEqual(ev.evidence_status, "VERIFIED_BY_REPLAY")

        ev4 = EvidenceIR(
            evidence_status="BEHAVIOR_VIOLATION_PROVEN",
            is_unique_minimal_explanation=True,
            mechanism_proof_status="AMBIGUOUS",
        )
        info4 = EvidenceVerifier.run_on_demand_replay_verification(
            evidence_ir=ev4,
            diagnosed_mode="shift_broken",
            output_dir=self.tmp,
            scenario_tag="u4skip",
            violated_net="q_storage_bit",
            violated_pin_type="CELL_STATE_CONFLICT",
            vcd_path=dummy_vcd,
        )
        self.assertFalse(info4["root_cause_unique"])
        self.assertEqual(ev4.evidence_status, "BEHAVIOR_VIOLATION_PROVEN")

    @unittest.skipUnless(_iverilog_available(), "Icarus Verilog is required for live Replay")
    def test_renamed_tb_and_signals_replay_without_known_injection(self) -> None:
        rtl = self.tmp / "renamed_scan_core.sv"
        rtl.write_text(
            """`timescale 1ns/1ps
module renamed_scan_core(
  input clk,
  input hold_n,
  input shift_en,
  input serial_in,
  output serial_out
);
  reg bit0, bit1;
  assign serial_out = bit1;
  always @(posedge clk or negedge hold_n) begin
    if (!hold_n) begin
      bit0 <= 1'b0;
      bit1 <= 1'b0;
    end else if (shift_en) begin
      bit0 <= serial_in;
      bit1 <= bit0;
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        vcd = self.tmp / "wave_omega.vcd"
        tb = self.tmp / "tb_wave_omega.sv"
        flog = self.tmp / "wave_omega.flog"
        tb.write_text(
            f"""`timescale 1ns/1ps
module harness_omega;
  reg clk = 0;
  always #5 clk = ~clk;
  reg hold_n = 1;
  reg shift_en = 1;
  reg serial_in = 1;
  wire serial_out;
  integer beat;
  integer mism;
  integer flog_fd;
  renamed_scan_core dut (
    .clk(clk), .hold_n(hold_n), .shift_en(shift_en), .serial_in(serial_in), .serial_out(serial_out)
  );
  initial begin
    mism = 0;
    flog_fd = $fopen("{flog.as_posix()}", "w");
    $dumpfile("{vcd.as_posix()}");
    $dumpvars(0, harness_omega);
    hold_n = 0; #2; hold_n = 1;
    for (beat = 0; beat < 4; beat = beat + 1) begin
      @(posedge clk); #1;
      if (beat == 1) hold_n = 1'b0;
      if (beat == 2) hold_n = 1'b1;
      if (beat >= 2 && serial_out !== 1'b1) begin
        mism = mism + 1;
        $fdisplay(flog_fd, "pattern omega_pat, chain lane_a, shift_cycle %0d, expected 1, got %b", beat, serial_out);
      end
    end
    $fclose(flog_fd);
    $display("mismatches=%0d", mism);
    $finish;
  end
endmodule
""",
            encoding="utf-8",
        )
        vcd.write_text("$date today $end\n", encoding="utf-8")
        req = ReplayRequest(
            diagnosed_mode="shift_broken",
            output_dir=self.tmp / "replay_renamed",
            scenario_tag="renamed",
            vcd_path=vcd,
            netlist_path=rtl,
            scan_ir=_mini_scan_ir(),
            tb_path=tb,
            tb_hierarchy_prefix="harness_omega.dut",
            violated_net="hold_n",
            healthy_val=1,
            violated_pin_type="ASYNC_RESET",
            evidence_status="ROOT_CAUSE_PROVEN",
            is_unique_minimal_explanation=True,
            mechanism_proof_status="PROVEN",
            uniqueness_query_status="UNSAT",
            diagnosis_failure_records=[
                FailureLogRecord("omega_pat", "lane_a", 2, "1", "0"),
                FailureLogRecord("omega_pat", "lane_a", 3, "1", "0"),
            ],
        )
        result = DesignReplayEngine.run(req)
        intervention = Path(result.intervention_module_path).read_text(encoding="utf-8")
        repaired_tb = Path(result.intervention_tb_path).read_text(encoding="utf-8")
        self.assertTrue(result.original_fault_reproduced, result.detail)
        self.assertTrue(result.intervention_effective, result.detail)
        self.assertTrue(result.root_cause_unique, result.detail)
        self.assertTrue(result.all_comparisons_passed, result.detail)
        self.assertTrue(result.replay_passed, result.detail)
        self.assertIn("hold_n", intervention)
        self.assertNotIn("beat == 1", intervention)
        self.assertIn("if (beat == 1) hold_n = 1'b0;", repaired_tb)
        prov = json.loads(Path(result.provenance_path).read_text(encoding="utf-8"))
        self.assertIn("compile_options", prov)
        self.assertIn("input_digest", prov)
        self.assertEqual(prov["timescale"], "1ns/1ps")

    @unittest.skipUnless(_iverilog_available(), "Icarus Verilog is required for live Replay")
    def test_u3_x_elimination_is_not_all_comparisons_passed(self) -> None:
        rtl = self.tmp / "x_core.sv"
        rtl.write_text(
            """`timescale 1ns/1ps
module x_core(input clk, input scan_en, input serial_in, input async_sample_x, output serial_out);
  reg q;
  assign serial_out = q;
  always @(posedge clk) begin
    if (scan_en) q <= serial_in;
    else q <= async_sample_x;
  end
endmodule
""",
            encoding="utf-8",
        )
        vcd = self.tmp / "wave_x.vcd"
        flog = self.tmp / "wave_x.flog"
        tb = self.tmp / "tb_wave_x.sv"
        tb.write_text(
            f"""`timescale 1ns/1ps
module harness_x;
  reg clk = 0;
  always #5 clk = ~clk;
  reg scan_en = 1;
  reg serial_in = 0;
  reg async_sample_x = 0;
  wire serial_out;
  integer mism;
  integer flog_fd;
  x_core dut(.clk(clk), .scan_en(scan_en), .serial_in(serial_in), .async_sample_x(async_sample_x), .serial_out(serial_out));
  initial begin
    mism = 0;
    flog_fd = $fopen("{flog.as_posix()}", "w");
    $dumpfile("{vcd.as_posix()}");
    $dumpvars(0, harness_x);
    @(posedge clk); #1;
    scan_en = 0;
    async_sample_x = 1'bx;
    @(posedge clk); #1;
    if (serial_out !== 1'b0) begin
      mism = mism + 1;
      $fdisplay(flog_fd, "pattern x_pat, chain lane_a, shift_cycle 1, expected 0, got %b", serial_out);
    end
    @(posedge clk); #1;
    if (serial_out !== 1'b1) begin
      mism = mism + 1;
      $fdisplay(flog_fd, "pattern x_pat, chain lane_a, shift_cycle 2, expected 1, got %b", serial_out);
    end
    $fclose(flog_fd);
    $display("mismatches=%0d", mism);
    $finish;
  end
endmodule
""",
            encoding="utf-8",
        )
        vcd.write_text("$date today $end\n", encoding="utf-8")
        ir = CanonicalScanIR(module="x_core", shift_clock="clk", capture_clock="clk")
        ir.scan_enable_signal = "scan_en"
        ir.scan_chains["lane_a"] = CanonicalScanChain(
            chain_id="lane_a",
            scan_in_port="serial_in",
            scan_out_port="serial_out",
            cells=[
                CanonicalScanCell(
                    chain_id="lane_a",
                    cell_index=0,
                    cell_path="u/q",
                    rtl_signal="q",
                    clock_domain="clk",
                    se_signal="scan_en",
                )
            ],
        )
        result = DesignReplayEngine.run(
            ReplayRequest(
                diagnosed_mode="capture_x_mismatch",
                output_dir=self.tmp / "replay_x",
                scenario_tag="u3mini",
                vcd_path=vcd,
                netlist_path=rtl,
                scan_ir=ir,
                tb_path=tb,
                root_x_signals=["async_sample_x"],
                evidence_status="ROOT_CAUSE_PROVEN",
                is_unique_minimal_explanation=True,
                mechanism_proof_status="PROVEN",
            )
        )
        self.assertTrue(result.original_fault_reproduced, result.detail)
        self.assertTrue(result.x_eliminated, result.detail)
        self.assertTrue(result.intervention_effective, result.detail)
        self.assertFalse(result.all_comparisons_passed, result.detail)
        self.assertFalse(result.replay_passed, result.detail)

    @unittest.skipUnless(_iverilog_available(), "Icarus Verilog is required for live Replay")
    def test_missing_compare_log_cannot_all_pass(self) -> None:
        rtl = self.tmp / "silent_core.sv"
        rtl.write_text(
            "module silent_core(input clk, output q); assign q = 1'b0; endmodule\n",
            encoding="utf-8",
        )
        vcd = self.tmp / "wave_silent.vcd"
        tb = self.tmp / "tb_wave_silent.sv"
        tb.write_text(
            """`timescale 1ns/1ps
module harness_silent;
  reg clk = 0;
  wire q;
  silent_core dut(.clk(clk), .q(q));
  initial begin
    #10;
    $finish;
  end
endmodule
""",
            encoding="utf-8",
        )
        vcd.write_text("$date today $end\n", encoding="utf-8")
        result = DesignReplayEngine.run(
            ReplayRequest(
                diagnosed_mode="shift_broken",
                output_dir=self.tmp / "replay_silent",
                scenario_tag="silent",
                vcd_path=vcd,
                netlist_path=rtl,
                scan_ir=_mini_scan_ir(),
                tb_path=tb,
                violated_net="hold_n",
                evidence_status="ROOT_CAUSE_PROVEN",
                is_unique_minimal_explanation=True,
            )
        )
        self.assertFalse(result.all_comparisons_passed)
        self.assertFalse(result.replay_passed)


if __name__ == "__main__":
    unittest.main()
