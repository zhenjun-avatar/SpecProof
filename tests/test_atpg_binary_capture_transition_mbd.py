"""Unit checks for Primitive P4B binary capture / K-frame transition MBD."""

from __future__ import annotations

from engine.atpg.binary_capture_transition_mbd import BinaryCaptureTransitionMBDSolver
from engine.atpg.multi_fault_diagnosis import MultiFaultDiagnosisSolver
from frontend_passes.canonical_atpg_ir import FailureLogRecord


def test_binary_capture_candidate_credits_verified_flog_ids() -> None:
    atoms = MultiFaultDiagnosisSolver.collect_failure_atoms(
        failure_log_records=[
            FailureLogRecord(
                pattern_id="pat_flush_0",
                chain_or_channel="chain_0",
                shift_cycle=1,
                expected_symbol="H",
                simulated_symbol="L",
            ),
            FailureLogRecord(
                pattern_id="pat_atpg_1",
                chain_or_channel="chain_0",
                shift_cycle=2,
                expected_symbol="H",
                simulated_symbol="L",
            ),
        ]
    )
    cands = MultiFaultDiagnosisSolver.propose_candidates(
        atoms=atoms,
        diagnosed_mode="capture_x_mismatch",
        binary_capture_analysis={
            "proven_capture_violation": True,
            "primary_site": {"rtl_signal": "c0_cell1_q"},
            "affected_scan_cells": ["c0_cell1_q", "c0_cell2_q"],
            "explained_failure_ids": [a.failure_id for a in atoms],
            "forward_reproduction_verified": True,
            "counterfactual_verified": True,
            "classified_mechanism": "TRANSITION_SLOW_TO_RISE_STR",
        },
    )
    hit = [c for c in cands if c.candidate_id.startswith("binary_capture:")]
    assert hit
    assert hit[0].attribution_method == "FORWARD_SAT"
    assert set(hit[0].verified_failure_ids) == {a.failure_id for a in atoms}


def test_z3_counterfactual_repair_is_unsat_when_healthy_q_equals_d() -> None:
    from engine.atpg.binary_capture_transition_mbd import CaptureAbnormalSite

    site = CaptureAbnormalSite(
        comp_id="CELL:c0_cell1_q",
        rtl_signal="c0_cell1_q",
        cell_path="c0_cell1_q",
        chain_id="chain_0",
        cell_index=1,
        frame_cycle=4,
        expected_bit=1,
        observed_bit=0,
        d_input_bit=1,
        prev_q_bit=0,
        classified_mechanism="TRANSITION_SLOW_TO_RISE_STR",
    )
    assert BinaryCaptureTransitionMBDSolver._z3_verify_counterfactual_capture(site) is True


def test_healthy_d_uses_scan_spec_override_not_mutated_assign(tmp_path) -> None:
    """D-cone stuck-at must residual against scan_spec, not the mutated DUT assign."""
    from frontend_passes.atpg_format_adapters import CanonicalScanCell
    from frontend_passes.verilog_parser import VerilogASTCompiler

    rtl = tmp_path / "dcone_stuck.v"
    rtl.write_text(
        """
module dcone_stuck (
  input wire clk, rst_n, scan_en, scan_in, func_pi_1,
  output wire scan_out
);
  wire c0_cell0_d, c0_cell1_d;
  reg c0_cell0_q, c0_cell1_q;
  assign c0_cell0_d = scan_in;
  assign c0_cell1_d = 1'b0;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) c0_cell0_q <= 1'b0;
    else if (scan_en) c0_cell0_q <= scan_in;
    else c0_cell0_q <= c0_cell0_d;
  end
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) c0_cell1_q <= 1'b0;
    else if (scan_en) c0_cell1_q <= c0_cell0_q;
    else c0_cell1_q <= c0_cell1_d;
  end
  assign scan_out = c0_cell1_q;
endmodule
""",
        encoding="utf-8",
    )
    parsed = VerilogASTCompiler.parse_file(rtl)
    cell = CanonicalScanCell(
        chain_id="chain_0",
        cell_index=1,
        cell_path="u_core/c0_cell1_q_reg",
        rtl_signal="c0_cell1_q",
        se_signal="scan_en",
        d_expr_override="(c0_cell0_q ^ func_pi_1)",
    )
    snap = {
        "c0_cell0_q": 1,
        "func_pi_1": 0,
        "c0_cell1_d": 0,
        "c0_cell1_q": 0,
        "scan_en": 0,
    }
    healthy = BinaryCaptureTransitionMBDSolver._healthy_d_model(cell, parsed, snap)
    assert healthy == 1
    assert (
        BinaryCaptureTransitionMBDSolver._eval_d_for_cell(
            cell, parsed, snap, prefer_model=True
        )
        == 1
    )
    sites = BinaryCaptureTransitionMBDSolver._cone_assign_residuals(
        parsed, "c0_cell1_d", snap, cell, 3
    )
    assert sites
    assert sites[0].rtl_signal == "c0_cell1_d"
    assert sites[0].classified_mechanism == "CAPTURE_D_CONE_VIOLATION"
    assert sites[0].expected_bit == 1
    assert sites[0].observed_bit == 0

    missing_pi = dict(snap)
    del missing_pi["func_pi_1"]
    assert (
        BinaryCaptureTransitionMBDSolver._healthy_d_model(cell, parsed, missing_pi)
        is None
    )
