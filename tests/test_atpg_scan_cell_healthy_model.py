"""Scan-cell MBD must use protocol health, not mutated DUT seq_updates."""

from __future__ import annotations

from pathlib import Path

from engine.atpg.local_circuit_mbd import LocalCircuitMBDSolver
from engine.atpg.shift_pin_cone_sat import ShiftPinConeSATSolver
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import CanonicalScanCell, CanonicalScanChain
from frontend_passes.verilog_parser import VerilogASTCompiler


_STUCK_RTL = """
module stuck_scan (
  input wire clk, rst_n, scan_en, scan_in,
  output wire scan_out
);
  wire c0_cell0_d, c0_cell1_d;
  reg c0_cell0_q, c0_cell1_q;
  assign c0_cell0_d = scan_in;
  assign c0_cell1_d = c0_cell0_q;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) c0_cell0_q <= 1'b0;
    else if (scan_en) c0_cell0_q <= scan_in;
    else c0_cell0_q <= c0_cell0_d;
  end
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) c0_cell1_q <= 1'b0;
    else if (scan_en) c0_cell1_q <= 1'b0;
    else c0_cell1_q <= c0_cell1_d;
  end
  assign scan_out = c0_cell1_q;
endmodule
"""


def _ir() -> CanonicalScanIR:
    c0 = CanonicalScanCell(
        chain_id="chain_0",
        cell_index=0,
        cell_path="u_core/c0_cell0_q_reg",
        rtl_signal="c0_cell0_q",
        clock_domain="clk",
        se_signal="scan_en",
        async_reset_signal="rst_n",
        async_reset_active_val=0,
    )
    c1 = CanonicalScanCell(
        chain_id="chain_0",
        cell_index=1,
        cell_path="u_core/c0_cell1_q_reg",
        rtl_signal="c0_cell1_q",
        clock_domain="clk",
        se_signal="scan_en",
        async_reset_signal="rst_n",
        async_reset_active_val=0,
    )
    ir = CanonicalScanIR(
        module="stuck_scan",
        shift_clock="clk",
        capture_clock="clk",
        scan_enable_signal="scan_en",
        scan_enable_active_val=1,
        scan_chains={
            "chain_0": CanonicalScanChain(
                chain_id="chain_0",
                scan_in_port="scan_in",
                scan_out_port="scan_out",
                cells=[c0, c1],
            )
        },
    )
    ir.sync_sub_models()
    return ir


def test_mutated_seq_updates_do_not_hide_stuck_at_shift_conflict(tmp_path: Path) -> None:
    rtl = tmp_path / "stuck_scan.v"
    rtl.write_text(_STUCK_RTL, encoding="utf-8")
    parsed = VerilogASTCompiler.parse_file(rtl)
    assert "c0_cell1_q" in parsed.seq_updates
    assert "c0_cell0_q" not in parsed.seq_updates["c0_cell1_q"].fanin

    ir = _ir()
    snaps = [
        {
            "clk": 1,
            "rst_n": 1,
            "scan_en": 1,
            "scan_in": 1,
            "c0_cell0_q": 0,
            "c0_cell1_q": 0,
            "c0_cell0_d": 1,
            "c0_cell1_d": 0,
        },
        {
            "clk": 1,
            "rst_n": 1,
            "scan_en": 1,
            "scan_in": 1,
            "c0_cell0_q": 1,
            "c0_cell1_q": 0,
            "c0_cell0_d": 1,
            "c0_cell1_d": 1,
        },
        {
            "clk": 1,
            "rst_n": 1,
            "scan_en": 1,
            "scan_in": 0,
            "c0_cell0_q": 1,
            "c0_cell1_q": 0,
            "c0_cell0_d": 0,
            "c0_cell1_d": 1,
        },
    ]
    chain = ir.scan_chains["chain_0"]
    mbd = LocalCircuitMBDSolver.diagnose(
        parsed=parsed,
        ir=ir,
        broken_cell=chain.cells[1],
        prev_cell=chain.cells[0],
        fail_cycle=2,
        val_snaps=snaps,
        expected_shift_val=1,
        observed_q_val=0,
        prev_q_val=0,
        si_src_sig="c0_cell0_q",
    )
    assert mbd.all_healthy_unsat
    assert mbd.classified_pin_type == "CELL_STATE_CONFLICT"
    assert mbd.forward_reproduction_verified
    assert mbd.counterfactual_verified

    sat = ShiftPinConeSATSolver.solve_broken_shift_cone(
        parsed=parsed,
        ir=ir,
        broken_cell=chain.cells[1],
        prev_cell=chain.cells[0],
        fail_cycle=2,
        val_snaps=snaps,
    )
    assert sat.proven_violation
    assert sat.violated_pin_type == "CELL_STATE_CONFLICT"
    assert sat.violated_net == "c0_cell1_q"
    assert sat.counterfactual_verified
