"""
Phase 4 Regression Suite: Generic ATPG diagnosis solvers P1-P8.

Verifies `docs/ATPG_PRODUCTION_GENERALIZATION_PLAN.md` lines 229-257:
  P1 hierarchical multi-chain topology
  P2 multi-clock first-divergence
  P3 local-clock multi-timeframe windows
  P4 multi-cycle Capture-X propagation
  P5 compression granularity / X-mask / unique min-chain is not a proof
  P6 real clock edges, timescale, and SDF correlation
  P7 cross-pattern joint solving, including single-pattern multi-solution that
     becomes unique after joint constraints, and cross-pattern incompatibility
  P8 alternative exclusion and supplemental evidence suggestions
  Layer-6 grades STRUCTURAL_RISK / CHAIN_LOCALIZED / CAUSAL_PROOF separately
"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.alternative_evidence_advisor import AlternativeEvidenceAdvisor
from engine.atpg.clock_timing_diag import ClockTimingDiagnoser
from engine.atpg.dual_rail_capture_x_tracer import DualRailCaptureXTracer
from engine.atpg.edt_compactor_maxsat import EDTCompactorMaxSATSolver
from engine.atpg.evidence_verifier import EvidenceVerifier
from engine.atpg.local_circuit_mbd import LocalCircuitMBDSolver
from engine.atpg.multi_pattern_joint_solver import MultiPatternJointSolver, PatternObservationSlice
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator
from frontend_passes.atpg_aux_adapters import ATPGAuxAdapters
from frontend_passes.atpg_format_adapters import (
    ATPGFormatAdapters,
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
)
from frontend_passes.verilog_parser import VerilogASTCompiler


class TestATPGPhase4GenericSolvers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="atpg_phase4_"))

    def test_p1_preserves_multilevel_hierarchy_and_multichain(self) -> None:
        netlist = self.tmp / "hier_two_chain.v"
        netlist.write_text(
            """module hier_two_chain (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire scan_in_1,
  output wire scan_out_0,
  output wire scan_out_1
);
  reg u_core_ff0, u_core_ff1, u_io_ff0, u_io_ff1;
  assign scan_out_0 = u_core_ff1;
  assign scan_out_1 = u_io_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      u_core_ff0 <= 1'b0;
      u_core_ff1 <= 1'b0;
      u_io_ff0 <= 1'b0;
      u_io_ff1 <= 1'b0;
    end else begin
      u_core_ff0 <= scan_en ? scan_in_0 : u_core_ff0;
      u_core_ff1 <= scan_en ? u_core_ff0 : u_core_ff1;
      u_io_ff0 <= scan_en ? scan_in_1 : u_io_ff0;
      u_io_ff1 <= scan_en ? u_io_ff0 : u_io_ff1;
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        stil = self.tmp / "hier.spf"
        stil.write_text(
            """STIL 1.0;
ScanStructures {
  ScanChain "sc_core" {
    ScanIn "scan_in_0";
    ScanOut "scan_out_0";
    ScanCells "u_chip/u_core/u_ff0" + ;
    "u_chip/u_core/u_ff1" + ;
  }
  ScanChain "sc_io" {
    ScanIn "scan_in_1";
    ScanOut "scan_out_1";
    ScanCells "u_chip/u_io/u_ff0" + ;
    "u_chip/u_io/u_ff1" + ;
  }
}
""",
            encoding="utf-8",
        )
        ir, _parsed = ScanTopologyExtractor.extract_from_netlist(netlist, stil_path=stil)
        self.assertGreaterEqual(len(ir.scan_chains), 2)
        core = ir.scan_chains.get("sc_core") or next(iter(ir.scan_chains.values()))
        self.assertTrue(any(c.cell_path.startswith("u_chip/u_core/") for c in core.cells))
        summary = ScanTopologyExtractor.summarize_topology(ir)
        self.assertTrue(summary["multi_chain"])
        self.assertGreaterEqual(int(summary["max_hierarchy_depth"]), 3)

    def test_p2_multiclock_first_divergence_is_per_domain(self) -> None:
        ir = CanonicalScanIR(module="mclk")
        ir.shift_clock = "clk_a"
        ir.scan_enable_signal = "scan_en"
        ir.scan_chains["sc_a"] = CanonicalScanChain(
            chain_id="sc_a",
            scan_in_port="si_a",
            scan_out_port="qa1",
            cells=[
                CanonicalScanCell("sc_a", 0, "u_chip/u_a/ff0", "qa0", clock_domain="clk_a"),
                CanonicalScanCell("sc_a", 1, "u_chip/u_a/ff1", "qa1", clock_domain="clk_a"),
            ],
        )
        ir.scan_chains["sc_b"] = CanonicalScanChain(
            chain_id="sc_b",
            scan_in_port="si_b",
            scan_out_port="qb1",
            cells=[
                CanonicalScanCell("sc_b", 0, "u_chip/u_b/ff0", "qb0", clock_domain="clk_b"),
                CanonicalScanCell("sc_b", 1, "u_chip/u_b/ff1", "qb1", clock_domain="clk_b"),
            ],
        )
        # t=0 align, t=1 load, t=2 clk_a fires and sc_a cell1 breaks; clk_b stays 0 so sc_b is not checked yet.
        # t=3 clk_b fires and sc_b cell1 breaks later.
        snaps = [
            {"scan_en": 1, "clk_a": 1, "clk_b": 0, "si_a": 1, "si_b": 1, "qa0": 0, "qa1": 0, "qb0": 0, "qb1": 0},
            {"scan_en": 1, "clk_a": 1, "clk_b": 0, "si_a": 1, "si_b": 1, "qa0": 1, "qa1": 0, "qb0": 0, "qb1": 0},
            {"scan_en": 1, "clk_a": 1, "clk_b": 0, "si_a": 1, "si_b": 1, "qa0": 1, "qa1": 0, "qb0": 1, "qb1": 0},
            {"scan_en": 1, "clk_a": 1, "clk_b": 1, "si_a": 1, "si_b": 1, "qa0": 1, "qa1": 0, "qb0": 1, "qb1": 0},
        ]
        xmask = [{k: 0 for k in snap} for snap in snaps]
        div = ShiftDivergenceLocator.locate_divergence(ir, snaps, xmask, diagnosis_mode="shift_broken")
        self.assertTrue(div.detected_failure)
        self.assertEqual(div.clock_domain, "clk_a")
        self.assertEqual(div.first_fail_cycle, 2)
        self.assertEqual(div.broken_cell_rtl_signal, "qa1")
        self.assertIn("clk_a", div.per_clock_domain_first_divergence)
        self.assertIn("clk_b", div.per_clock_domain_first_divergence)
        self.assertEqual(div.per_clock_domain_first_divergence["clk_b"]["first_fail_cycle"], 3)

    def test_p3_frames_follow_local_clock_events(self) -> None:
        snaps = [
            {"clk_b": 0},
            {"clk_b": 0},
            {"clk_b": 1},
            {"clk_b": 0},
            {"clk_b": 1},
        ]
        frames = LocalCircuitMBDSolver._frames(
            fail_cycle=2,
            n_snaps=5,
            radius=2,
            val_snaps=snaps,
            clock_net="clk_b",
            clock_edge="posedge",
        )
        self.assertIn(2, frames)
        self.assertIn(4, frames)
        self.assertNotIn(3, frames)

    def test_p4_multicycle_sequential_x_attributes_earlier_source(self) -> None:
        src = self.tmp / "seq_x.v"
        src.write_text(
            """module seq_x (
  input wire clk,
  input wire rst_n,
  input wire sram_x,
  input wire scan_en,
  output wire q_scan
);
  reg sync_ff, q_scan_r;
  assign q_scan = q_scan_r;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      sync_ff <= 1'b0;
      q_scan_r <= 1'b0;
    end else begin
      sync_ff <= sram_x;
      q_scan_r <= scan_en ? sync_ff : q_scan_r;
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        parsed = VerilogASTCompiler().parse_file(src)
        ir = CanonicalScanIR(module="seq_x")
        cell = CanonicalScanCell("sc0", 0, "u_chip/q_scan_r", "q_scan_r")
        # capture at t=2; sequential stage sync_ff carries X from sram_x at t=1
        val_snaps = [
            {"rst_n": 1, "sram_x": 0, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 1},
            {"rst_n": 1, "sram_x": 1, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 1},
            {"rst_n": 1, "sram_x": 0, "scan_en": 1, "sync_ff": 1, "q_scan_r": 1, "clk": 1},
        ]
        xmask = [
            {"rst_n": 0, "sram_x": 0, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 0},
            {"rst_n": 0, "sram_x": 1, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 0},
            {"rst_n": 0, "sram_x": 0, "scan_en": 0, "sync_ff": 1, "q_scan_r": 1, "clk": 0},
        ]
        res = DualRailCaptureXTracer.trace_capture_x_sources(
            parsed=parsed,
            ir=ir,
            failing_cells=[cell],
            capture_cycle=2,
            val_snaps=val_snaps,
            xmask_snaps=xmask,
        )
        self.assertGreaterEqual(res.propagation_horizon_cycles, 1)
        root_names = [r.signal for r in res.root_x_sources]
        self.assertTrue(res.proven_x_propagation or res.sequential_x_stages or root_names)
        self.assertTrue(
            "sram_x" in root_names or "sync_ff" in res.sequential_x_stages,
            msg=f"roots={root_names} stages={res.sequential_x_stages} status={res.solver_status}",
        )

    def test_p5_unique_min_chain_is_chain_localized_not_proven(self) -> None:
        ir = CanonicalScanIR(module="edt")
        ir.compression_network = {
            "enabled": True,
            "compactor_type": "XOR_SPACE_COMPACTOR",
            "stages": [{"output": "mid0", "inputs": ["int_c0", "int_c2"]}],
            "external_channels": [
                {
                    "ext_channel_id": "ch0",
                    "scan_out_signal": "ch0",
                    "internal_chain_taps": ["mid0"],
                    "mask_enable_signals": {"int_c2": "mask_c2"},
                },
                {
                    "ext_channel_id": "ch1",
                    "scan_out_signal": "ch1",
                    "internal_chain_taps": ["int_c1", "int_c2"],
                },
            ],
        }
        ir.scan_chains["int_c2"] = CanonicalScanChain(
            chain_id="int_c2",
            scan_in_port="si2",
            scan_out_port="int_c2",
            cells=[CanonicalScanCell("int_c2", 0, "u_chip/u_edt/c2_ff0", "c2_ff0")],
            is_internal_compressed_chain=True,
        )
        syndromes = [
            {"pattern_id": "p0", "ext_channel_id": "ch0", "shift_cycle": 0, "expected_symbol": "L", "simulated_symbol": "H"},
            {"pattern_id": "p0", "ext_channel_id": "ch1", "shift_cycle": 0, "expected_symbol": "L", "simulated_symbol": "H"},
        ]
        snaps = [{"mask_c2": 1, "ch0": 1, "ch1": 1}]
        edt_res = EDTCompactorMaxSATSolver.solve_edt_decompression(ir, syndromes, val_snaps=snaps)
        self.assertTrue(edt_res.solved)
        self.assertEqual(edt_res.candidates[0].internal_chains, ["int_c2"])
        self.assertIn(edt_res.diagnosis_granularity, ("INTERNAL_CHAIN", "CELL"))
        self.assertFalse(edt_res.mechanism_proven)
        self.assertGreaterEqual(edt_res.compression_levels, 1)
        from engine.atpg.shift_divergence_locator import ShiftDivergenceResult

        div = ShiftDivergenceResult(detected_failure=True, phase="EDT_COMPRESSED_UNLOAD", first_fail_cycle=0)
        ev = EvidenceVerifier.verify_edt_evidence(ir, div, edt_res)
        self.assertNotEqual(ev.evidence_status, "ROOT_CAUSE_PROVEN")
        self.assertEqual(ev.diagnosis_grade, "CHAIN_LOCALIZED")

    def test_p6_uses_timescale_local_clock_and_sdf_correlation(self) -> None:
        vcd = self.tmp / "clk.vcd"
        vcd.write_text(
            """$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk_a $end
$var wire 1 # clk_b $end
$upscope $end
$enddefinitions $end
#0
0!
0#
#5
1!
#10
0!
#15
1!
1#
#20
0!
0#
""",
            encoding="utf-8",
        )
        sdf = self.tmp / "top.sdf"
        sdf.write_text(
            """(DELAYFILE
  (CELL
    (CELLTYPE "SDFF")
    (INSTANCE u_chip/u_core/u_ff1)
    (TIMINGCHECK
      (SETUP (posedge D) (posedge clk_b) (0.12:0.12:0.12))
    )
  )
)
""",
            encoding="utf-8",
        )
        aux = ATPGAuxAdapters.discover_and_load(search_roots=[self.tmp], sdf_path=sdf)
        self.assertTrue(aux.sdf_checks)
        self.assertEqual(aux.sdf_checks[0]["check_type"], "SETUP")
        self.assertIn("u_ff1", str(aux.sdf_checks[0]["instance"]))
        ir = CanonicalScanIR(module="p6")
        ir.shift_clock = "clk_a"
        snaps = [{"clk_a": 1, "clk_b": 0}, {"clk_a": 1, "clk_b": 1}]
        ir.timeline_ir.expected_clock_event_by_cycle = {0: True, 1: True}
        res = ClockTimingDiagnoser.diagnose(
            ir=ir,
            val_snaps=snaps,
            fail_cycle=1,
            clock_net="clk_b",
            sdf_present=True,
            timing_violations=[{"kind": "SETUP_HOLD", "time": 15, "instance": "u_chip/u_core/u_ff1"}],
            vcd_path=vcd,
            sdf_checks=aux.sdf_checks,
            broken_cell_path="u_chip/u_core/u_ff1",
            clock_domains=["clk_a", "clk_b"],
        )
        self.assertEqual(res.timescale, "1ns")
        self.assertEqual(res.local_clock, "clk_b")
        self.assertTrue(res.sampling_window)
        self.assertTrue(res.sdf_correlation.get("matched_checks"))

    def test_p7_single_pattern_multisolution_becomes_unique_after_joint(self) -> None:
        # Pattern P0: rst_a_n=0 and rst_b_n=0, so either persistent reset explains the fail.
        # Pattern P1: rst_a_n=0 and rst_b_n=1, so only rst_a_n remains.
        # Pattern P2 passes with both resets healthy and excludes nothing extra beyond health.
        p0 = PatternObservationSlice(
            pattern_id="pat_fail_0",
            failed=True,
            initial_state={"q0": 0, "q1": 0},
            observations={"rst_a_n": 0, "rst_b_n": 0, "q1": 0},
            candidate_persistent_faults=["rst_a_n", "rst_b_n"],
            transient_events=[
                {"fault_id": "rst_a_n", "cycle": 2, "pattern_id": "pat_fail_0"},
                {"fault_id": "rst_b_n", "cycle": 2, "pattern_id": "pat_fail_0"},
            ],
        )
        single = MultiPatternJointSolver.solve_joint([p0], fault_k=1)
        self.assertEqual(len(single.single_pattern_solutions["pat_fail_0"]), 2)
        self.assertFalse(single.unique_after_joint)

        p1 = PatternObservationSlice(
            pattern_id="pat_fail_1",
            failed=True,
            initial_state={"q0": 1, "q1": 1},
            observations={"rst_a_n": 0, "rst_b_n": 1, "q0": 0},
            candidate_persistent_faults=["rst_a_n"],
            transient_events=[{"fault_id": "rst_a_n", "cycle": 2, "pattern_id": "pat_fail_1"}],
            excluded_persistent_faults=["rst_b_n"],
        )
        p2 = PatternObservationSlice(
            pattern_id="pat_pass_2",
            failed=False,
            initial_state={"q0": 0, "q1": 0},
            observations={"rst_a_n": 1, "rst_b_n": 1, "q0": 1, "q1": 1},
            excluded_persistent_faults=["rst_a_n", "rst_b_n"],
        )
        # Passing pattern observed both resets healthy, which would exclude persistent stuck-at.
        # Keep P2 as a passing observer of healthy unload, but do not exclude the glitch nets
        # solely from a later healthy sample: persistent stuck-at is excluded only when the
        # passing pattern would have failed. Use a passing pattern that observed rst_b_n healthy
        # while rst_a_n also healthy — for uniqueness we rely on P1's exclusion of rst_b_n.
        p2.excluded_persistent_faults = []
        joint = MultiPatternJointSolver.solve_joint([p0, p1, p2], fault_k=1)
        self.assertTrue(joint.solved)
        self.assertTrue(joint.joint_diagnosis)
        self.assertEqual(joint.persistent_faults, ["rst_a_n"])
        self.assertEqual(joint.uniqueness_query_status, "UNSAT")
        self.assertTrue(joint.unique_after_joint)
        self.assertIn("pat_pass_2", joint.passing_patterns_used)
        self.assertEqual(joint.slices[0].initial_state["q0"], 0)
        self.assertEqual(joint.slices[1].initial_state["q0"], 1)

    def test_p7_cross_pattern_incompatible_persistent_explanations(self) -> None:
        p0 = PatternObservationSlice(
            pattern_id="pat_a",
            failed=True,
            initial_state={"q0": 0},
            observations={"rst_a_n": 0, "rst_b_n": 1},
            candidate_persistent_faults=["rst_a_n"],
            excluded_persistent_faults=["rst_b_n"],
        )
        p1 = PatternObservationSlice(
            pattern_id="pat_b",
            failed=True,
            initial_state={"q1": 1},
            observations={"rst_a_n": 1, "rst_b_n": 0},
            candidate_persistent_faults=["rst_b_n"],
            excluded_persistent_faults=["rst_a_n"],
        )
        joint = MultiPatternJointSolver.solve_joint([p0, p1], fault_k=1)
        self.assertTrue(joint.cross_pattern_incompatible)
        self.assertEqual(joint.status, "CROSS_PATTERN_INCOMPATIBLE")
        self.assertFalse(joint.unique_after_joint)
        self.assertNotEqual(joint.persistent_faults, ["rst_a_n"])
        p8 = AlternativeEvidenceAdvisor.advise(joint_result=joint)
        self.assertFalse(p8.distinguishable)
        self.assertTrue(any(s.kind == "PER_PATTERN_WAVEFORM_AND_INITIAL_STATE" for s in p8.suggestions))

    def test_p8_suggests_missing_distinguishing_signals(self) -> None:
        p8 = AlternativeEvidenceAdvisor.advise(
            remaining_alternatives=[["rst_a_n"], ["rst_b_n"]],
            missing_signals=["rst_a_n", "rst_b_n"],
            competing_nets=["rst_a_n", "rst_b_n"],
        )
        self.assertFalse(p8.distinguishable)
        self.assertIn("rst_a_n", p8.suggested_missing_signals)
        self.assertTrue(p8.suggestions)

    def test_layer6_missing_lockup_is_structural_risk(self) -> None:
        from engine.atpg.shift_divergence_locator import ShiftDivergenceResult
        from engine.atpg.shift_pin_cone_sat import ShiftConeSATResult

        src = self.tmp / "lockup.v"
        src.write_text("module lockup(input clk, output q1); reg q1; always @(posedge clk) q1 <= 1'b0; endmodule\n", encoding="utf-8")
        parsed = VerilogASTCompiler.parse_file(src)
        ir = CanonicalScanIR(module="lockup")
        cell = CanonicalScanCell("sc0", 1, "u_chip/u_b/ff1", "q1", clock_domain="clk_b")
        ir.scan_chains["sc0"] = CanonicalScanChain("sc0", "si", "q1", [cell])
        div = ShiftDivergenceResult(
            detected_failure=True,
            phase="SHIFT_LOAD_UNLOAD",
            chain_id="sc0",
            first_fail_cycle=2,
            broken_cell_index=0,
            broken_cell_rtl_signal="q1",
        )
        sat = ShiftConeSATResult(
            proven_violation=True,
            violated_pin_type="MISSING_LOCKUP_LATCH",
            violated_net="clk_a->clk_b",
            observation_provenance="OBSERVED",
            clock_skew_observed=True,
            uniqueness_query_status="UNSAT",
        )
        ev = EvidenceVerifier.verify_shift_broken_evidence(
            parsed=parsed,
            ir=ir,
            div=div,
            broken_cell=cell,
            sat_res=sat,
            val_snaps=[{"q1": 0}, {"q1": 0}, {"q1": 1}],
        )
        self.assertEqual(ev.diagnosis_grade, "STRUCTURAL_RISK")
        self.assertNotEqual(ev.evidence_status, "ROOT_CAUSE_PROVEN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
