"""Acceptance tests for ATPG production redesign (plan lines 164-593)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.local_circuit_mbd import LocalCircuitMBDSolver, load_layer2_profiles
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator
from engine.atpg.shift_pin_cone_sat import ShiftPinConeSATSolver
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from frontend_passes.canonical_atpg_ir import TimelineIR


class TestATPGRedesign164To593(unittest.TestCase):
    def test_expected_timeline_ignores_measured_se(self) -> None:
        tl = TimelineIR()
        snaps = [
            {"scan_en": 1, "q": 0},
            {"scan_en": 1, "q": 1},
            {"scan_en": 0, "q": 1},  # measured SE drop must not redefine expected unload
            {"scan_en": 1, "q": 1},
        ]
        tl.build_expected_vs_observed_timeline(
            val_snaps=snaps,
            se_signal="scan_en",
            se_active_val=1,
            chain_lengths=[2],
            diagnosis_mode="auto",
            total_cycles=4,
        )
        # Short dump: expected shift window, independent of the SE=0 sample.
        self.assertEqual(tl.expected_phase_by_cycle[2], "SHIFT_LOAD_UNLOAD")
        self.assertEqual(tl.observed_phase_by_cycle[2], "CAPTURE_STROBE")
        self.assertTrue(any(v["cycle"] == 2 for v in tl.protocol_violations))

        flipped = [dict(s, scan_en=1 - s["scan_en"]) for s in snaps]
        tl2 = TimelineIR()
        tl2.build_expected_vs_observed_timeline(
            val_snaps=flipped,
            se_signal="scan_en",
            se_active_val=1,
            chain_lengths=[2],
            diagnosis_mode="auto",
            total_cycles=4,
        )
        self.assertEqual(tl.expected_phase_by_cycle, tl2.expected_phase_by_cycle)

    def test_full_scan_alignment_marks_unload_shift_without_se(self) -> None:
        n = 4
        horizon = 2 * n + 1
        tl = TimelineIR()
        snaps = [{"scan_en": 1} for _ in range(horizon)]
        snaps[n]["scan_en"] = 0
        snaps[n + 2]["scan_en"] = 0  # anomalous mid-unload drop
        tl.build_expected_timeline(
            n_snaps=horizon,
            chain_lengths=[n],
            se_active_val=1,
            total_cycles=horizon,
        )
        self.assertEqual(tl.expected_phase_by_cycle[n], "CAPTURE_STROBE")
        self.assertEqual(tl.expected_phase_by_cycle[n + 2], "SHIFT_LOAD_UNLOAD")
        self.assertEqual(tl.timeline_source, "FULL_SCAN_CHAIN_LENGTH_DUMP_ALIGNMENT")
        self.assertTrue(tl.expected_clock_event_by_cycle[n + 2])
        self.assertTrue(tl.expected_reset_inactive_by_cycle[n + 2])
        self.assertEqual(tl.expected_se_by_cycle[n], 0)
        self.assertEqual(tl.expected_se_by_cycle[n + 2], 1)

    def test_layer2_profiles_exist(self) -> None:
        profiles = load_layer2_profiles()
        for name in (
            "fault_models.json",
            "cell_semantics.json",
            "timing_models.json",
            "evidence_policy.json",
        ):
            self.assertIn(name, profiles)

    @staticmethod
    def _write_reliability_netlist() -> Path:
        gate_v = ROOT / "artifacts" / "_tmp_rel_redesign.v"
        gate_v.parent.mkdir(parents=True, exist_ok=True)
        gate_v.write_text(
            """module reliability_exp_abc (
  input wire clk, rst_n, scan_en, scan_in_0, glitch_in,
  output wire scan_out_0
);
  wire q_ff0, q_ff1, cell1_rst_n;
  INV_X1 u_inv ( .A(glitch_in), .Y(cell1_rst_n) );
  SDFFRPQ_X1 u_ff0 ( .CK(clk), .RN(rst_n), .SE(scan_en), .SI(scan_in_0), .D(1'b0), .Q(q_ff0) );
  SDFFRPQ_X1 u_ff1 ( .CK(clk), .RN(cell1_rst_n), .SE(scan_en), .SI(q_ff0), .D(1'b0), .Q(q_ff1) );
  BUF_X1 u_so ( .A(q_ff1), .Y(scan_out_0) );
endmodule
""",
            encoding="utf-8",
        )
        return gate_v

    def test_experiment_b_reset_cannot_explain_q_high(self) -> None:
        gate_v = self._write_reliability_netlist()
        ir, parsed = ScanTopologyExtractor.extract_from_netlist(gate_v)
        ch = next(iter(ir.scan_chains.values()))
        snaps_b = [
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 0, "glitch_in": 0, "cell1_rst_n": 1, "q_ff0": 0, "q_ff1": 1},
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 0, "glitch_in": 1, "cell1_rst_n": 0, "q_ff0": 0, "q_ff1": 1},
        ]
        res_b = ShiftPinConeSATSolver.solve_broken_shift_cone(
            parsed=parsed, ir=ir, broken_cell=ch.cells[1], prev_cell=ch.cells[0], fail_cycle=1, val_snaps=snaps_b
        )
        self.assertNotEqual(res_b.violated_pin_type, "ASYNC_RESET")
        self.assertEqual(res_b.violated_pin_type, "CELL_STATE_CONFLICT")

        mbd = LocalCircuitMBDSolver.diagnose(
            parsed=parsed,
            ir=ir,
            broken_cell=ch.cells[1],
            prev_cell=ch.cells[0],
            fail_cycle=1,
            val_snaps=snaps_b,
            expected_shift_val=0,
            observed_q_val=1,
            prev_q_val=1,
            si_src_sig="q_ff0",
        )
        self.assertTrue(mbd.all_healthy_unsat)
        self.assertEqual(mbd.classified_pin_type, "CELL_STATE_CONFLICT")
        self.assertTrue(mbd.forward_reproduction_verified)
        self.assertTrue(mbd.counterfactual_verified)
        self.assertGreaterEqual(len(mbd.frames), 2)

    def test_experiment_a_reset_proofs(self) -> None:
        gate_v = self._write_reliability_netlist()
        ir, parsed = ScanTopologyExtractor.extract_from_netlist(gate_v)
        ch = next(iter(ir.scan_chains.values()))
        snaps_a = [
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "glitch_in": 0, "cell1_rst_n": 1, "q_ff0": 1, "q_ff1": 0},
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "glitch_in": 1, "cell1_rst_n": 0, "q_ff0": 1, "q_ff1": 0},
        ]
        ir.timeline_ir.build_expected_vs_observed_timeline(snaps_a, "scan_en", 1, [2], total_cycles=2)
        mbd = LocalCircuitMBDSolver.diagnose(
            parsed=parsed,
            ir=ir,
            broken_cell=ch.cells[1],
            prev_cell=ch.cells[0],
            fail_cycle=1,
            val_snaps=snaps_a,
            expected_shift_val=1,
            observed_q_val=0,
            prev_q_val=0,
            si_src_sig="q_ff0",
        )
        self.assertTrue(mbd.all_healthy_unsat)
        self.assertEqual(mbd.classified_pin_type, "ASYNC_RESET")
        self.assertTrue(mbd.forward_reproduction_verified)
        self.assertTrue(mbd.counterfactual_verified)
        self.assertEqual(mbd.abnormal_components[0].kind, "ENV_RST")

    def test_case16_u4_localizes_cell_and_reports_mechanism_ambiguity(self) -> None:
        from engine.atpg.atpg_controller import ATPGController

        case16 = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
        vcd = case16 / "sim" / "u4_stuck_at.vcd"
        if not vcd.exists():
            self.skipTest("Case 16 U4 VCD is not present")
        report = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=case16 / "dft" / "uart_scan_clean.v",
            vcd_path=vcd,
            output_dir=case16 / "diag_accept_u4",
            scan_spec_json=case16 / "dft" / "atpg_scan_spec.json",
            stil_path=case16 / "dft" / "uart_scan.spf",
            scandef_path=case16 / "dft" / "uart_scan.scandef",
            liberty_path=case16 / "sky130_fd_sc_hd__tt_025C_1v80.lib",
            scenario_tag="accept_u4",
        )
        analysis = report["shift_broken_analysis"]
        self.assertEqual(report["evidence_status"], "BEHAVIOR_VIOLATION_PROVEN")
        self.assertEqual(analysis["violated_pin_type"], "CELL_STATE_CONFLICT")
        self.assertEqual(analysis["mechanism_status"], "AMBIGUOUS")
        self.assertIn("SIGNAL_FORCED_OR_STUCK_IN_SIM", analysis["fault_classification_candidates"])
        self.assertTrue(analysis["forward_reproduction_verified"])
        self.assertTrue(analysis["counterfactual_verified"])

    def test_case16_u2_expected_unload_cycle_without_flog(self) -> None:
        case16 = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
        vcd = case16 / "sim" / "u2_scan_en_drop.vcd"
        if not vcd.exists():
            self.skipTest("Case 16 U2 VCD is not present")
        ir = ATPGFormatAdapters.load_canonical_ir(
            scan_spec_json=case16 / "dft" / "atpg_scan_spec.json",
            stil_path=case16 / "dft" / "uart_scan.spf",
            scandef_path=case16 / "dft" / "uart_scan.scandef",
        )
        val_snaps, xmask = ATPGFormatAdapters.parse_vcd_three_valued_snapshots(
            vcd, clock_names=("clk_i", "clk")
        )
        div = ShiftDivergenceLocator.locate_divergence(ir, val_snaps, xmask, diagnosis_mode="auto")
        self.assertTrue(div.detected_failure)
        self.assertEqual(div.phase, "SHIFT_LOAD_UNLOAD")
        self.assertEqual(div.first_fail_cycle, 1108)
        self.assertEqual(ir.timeline_ir.expected_phase_at(1108), "SHIFT_LOAD_UNLOAD")
        self.assertEqual(ir.timeline_ir.expected_phase_at(1087), "CAPTURE_STROBE")
        self.assertNotEqual(ir.timeline_ir.timeline_source, "UNBUILT")
        self.assertNotIn("SE", ir.timeline_ir.timeline_source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
