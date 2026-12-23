#!/usr/bin/env python3
"""Generate an Icarus scan testbench for Case 16 UART scenarios."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def pattern_bit(i: int) -> int:
    return (i * 3 + 1) & 1


def packed_port_conns(name: str, width: int) -> str:
    return "\n    ".join(f".{name}_b_{i}({name}[{i}])," for i in range(width))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chain-json", type=Path, required=True)
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--vcd", type=Path, required=True)
    ap.add_argument("--flog", type=Path, required=True)
    ap.add_argument("--tb", type=Path, required=True)
    args = ap.parse_args()

    chain = json.loads(args.chain_json.read_text(encoding="utf-8"))
    n = int(chain["length"])
    bits = [pattern_bit(i) for i in range(n)]
    bit_lits = ", ".join(f"1'b{b}" for b in bits)
    dump_cells = "    $dumpvars(1, dut);"
    scenario = args.scenario
    vcd = str(args.vcd).replace("\\", "/")
    flog = str(args.flog).replace("\\", "/")

    fault_block = {
        "u0_clean": "",
        "u1_reset_during_shift": """
    // Drop async reset during unload so the broken shift is observable at scan_out.
    if (shift_i == (N+20)) rst_ni = 1'b0;
    if (shift_i == (N+24)) rst_ni = 1'b1;
""",
        "u2_scan_en_drop": """
    // Drop scan enable during unload.
    if (shift_i == (N+20)) scan_enable_1 = 1'b0;
    if (shift_i == (N+22)) scan_enable_1 = 1'b1;
""",
        "u3_rx_x_capture": "",
        "u4_stuck_at": """
    // Stuck-at-0 on the first scan cell Q during unload.
    if (shift_i == N) force dut._5062_.Q = 1'b0;
""",
        "u5_incomplete": "",
    }.get(scenario, "")

    capture_block = ""
    shift_loop = f"""
    // Advance scan_in on the same posedge timestep so the VCD snapshot keeps
    // scan_in one bit ahead of Q0. TraceProof checks Q0(t) == scan_in(t-1).
    for (shift_i = 0; shift_i < (2*N); shift_i = shift_i + 1) begin
      {fault_block}
      @(posedge clk_i);
      cycle = cycle + 1;
      scan_in_1 = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
      #1;
      if (shift_i >= (N-1) && shift_i < (2*N-1)) begin
        if (scan_out_1 !== pat[shift_i-(N-1)]) begin
          mism = mism + 1;
          $fdisplay(flog_fd, "pattern {scenario}, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                    shift_i-(N-1), pat[shift_i-(N-1)], scan_out_1);
        end
      end
    end
"""
    if scenario == "u3_rx_x_capture":
        # Load, hold SE low long enough for RX X to enter the first sync flop,
        # then unload. Dual-rail capture analysis needs the first-stage scan cell
        # to still hold X on the capture sample.
        shift_loop = """
    for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
      @(posedge clk_i);
      cycle = cycle + 1;
      scan_in_1 = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
    end
    @(negedge clk_i);
    scan_enable_1 = 1'b0;
    cio_rx_i = 1'bx;
    repeat (3) @(posedge clk_i);
    @(negedge clk_i);
    scan_enable_1 = 1'b1;
    scan_in_1 = 1'b0;
    for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
      @(posedge clk_i);
      cycle = cycle + 1;
      scan_in_1 = 1'b0;
      #1;
      if (scan_out_1 === 1'bx) begin
        mism = mism + 1;
        $fdisplay(flog_fd, "pattern u3_rx_x_capture, chain chain_0, shift_cycle %0d, expected 0, got X",
                  shift_i);
      end
    end
"""

    dump_vars = (
        "$dumpvars(0, clk_i, rst_ni, scan_enable_1, scan_in_1, scan_out_1, cio_rx_i);\n"
        + dump_cells
    )
    if scenario == "u5_incomplete":
        dump_vars = "$dumpvars(0, clk_i); // incomplete: scan_out / scan_enable omitted"

    tb = f"""`timescale 1ns / 1ps
module tb_uart_scan;
  localparam integer N = {n};
  reg clk_i = 1'b0;
  always #5 clk_i = ~clk_i;

  reg rst_ni = 1'b0;
  reg scan_enable_1 = 1'b0;
  reg scan_in_1 = 1'b0;
  wire scan_out_1;
  reg cio_rx_i = 1'b1;
  reg [108:0] tl_i = 109'b0;
  reg [3:0] alert_rx_i = 4'b0;
  reg [3:0] racl_policies_i = 4'b0;
  wire cio_tx_o, cio_tx_en_o, lsio_trigger_o;
  wire [65:0] tl_o;
  wire [1:0] alert_tx_o;
  wire [36:0] racl_error_o;
  wire intr_tx_watermark_o, intr_tx_empty_o, intr_rx_watermark_o, intr_tx_done_o;
  wire intr_rx_overflow_o, intr_rx_frame_err_o, intr_rx_break_err_o, intr_rx_timeout_o, intr_rx_parity_err_o;

  uart dut (
    .clk_i(clk_i),
    .rst_ni(rst_ni),
    {packed_port_conns("tl_i", 109)}
    {packed_port_conns("tl_o", 66)}
    {packed_port_conns("alert_rx_i", 4)}
    {packed_port_conns("alert_tx_o", 2)}
    {packed_port_conns("racl_policies_i", 4)}
    {packed_port_conns("racl_error_o", 37)}
    .lsio_trigger_o(lsio_trigger_o),
    .cio_rx_i(cio_rx_i),
    .cio_tx_o(cio_tx_o),
    .cio_tx_en_o(cio_tx_en_o),
    .intr_tx_watermark_o(intr_tx_watermark_o),
    .intr_tx_empty_o(intr_tx_empty_o),
    .intr_rx_watermark_o(intr_rx_watermark_o),
    .intr_tx_done_o(intr_tx_done_o),
    .intr_rx_overflow_o(intr_rx_overflow_o),
    .intr_rx_frame_err_o(intr_rx_frame_err_o),
    .intr_rx_break_err_o(intr_rx_break_err_o),
    .intr_rx_timeout_o(intr_rx_timeout_o),
    .intr_rx_parity_err_o(intr_rx_parity_err_o),
    .scan_enable_1(scan_enable_1),
    .scan_in_1(scan_in_1),
    .scan_out_1(scan_out_1)
  );

  reg [0:N-1] pat;
  integer shift_i;
  integer mism;
  integer flog_fd;
  integer cycle;

  initial begin
    pat = {{{bit_lits}}};
    mism = 0;
    cycle = 0;
    flog_fd = $fopen("{flog}", "w");
    $dumpfile("{vcd}");
    {dump_vars}
    $dumpoff;

    rst_ni = 1'b0;
    scan_enable_1 = 1'b0;
    scan_in_1 = pat[0];
    repeat (4) @(posedge clk_i);
    @(negedge clk_i);
    rst_ni = 1'b1;
    scan_enable_1 = 1'b1;
    $dumpon;

    {shift_loop}
    {capture_block}
    $fclose(flog_fd);
    $display("SCENARIO {scenario} mismatches=%0d", mism);
    $finish;
  end
endmodule
"""
    args.tb.write_text(tb, encoding="utf-8")
    print(f"wrote {args.tb} scenario={scenario} N={n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
