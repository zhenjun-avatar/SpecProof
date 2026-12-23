#!/usr/bin/env python3
"""
Build and simulate P1 DFT hardware scenarios for Case 20:
  1. p5_secondary_clock_hold: Dual-clock (clk_i + clk_otp_i) scan chain with
     Integrated Clock Gating (ICG: gclk_otp = clk_otp_i & icg_otp_en) and a
     cross-domain negative-level lockup latch (lockup_clk_i_to_otp_q).
     Holding the secondary/gated clock during shift freezes the OTP-domain scan
     cells, producing real unload mismatches in .flog and reaching L4.
  2. p6_edt_compressed_multi_chain: 4 internal scan sub-chains (int_c0..int_c3)
     feeding 2 external XOR-compacted channels (edt_so_ch0, edt_so_ch1) with
     per-chain X-masking gates (xmask_c1, xmask_c2). A fault on internal chain
     int_c2 corrupts both external channels simultaneously, exercising
     EDTCompactorMaxSATSolver + VCD mechanism corroboration to reach L4.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Dict, List


ROOT = Path(__file__).resolve().parents[3]
DUT_ROOT = ROOT / "artifacts" / "cross_ip_sram_ctrl_out"


def _cell(
    idx: int,
    sig: str,
    clk: str = "clk_i",
    se: str = "scan_enable_1",
    rst: str = "rst_ni",
    lockup: bool = False,
) -> Dict[str, object]:
    return {
        "cell_index": idx,
        "cell_path": f"u_sram_ctrl/{sig}_reg",
        "rtl_signal": sig,
        "reg_bit": 0,
        "polarity": "+",
        "clock_domain": clk,
        "se_signal": se,
        "async_reset_signal": rst,
        "async_reset_active_val": 0,
        "has_preceding_lockup_latch": lockup,
    }


def build_p5_dualclk_icg_lockup(dut_root: Path) -> None:
    dft = dut_root / "dft"
    sim = dut_root / "sim"
    dft.mkdir(parents=True, exist_ok=True)
    sim.mkdir(parents=True, exist_ok=True)

    rtl = """`timescale 1ns / 1ps
// sram_ctrl dual-clock + ICG + cross-domain lockup latch scan netlist
module sram_ctrl_dualclk_icg_scan (
    input  wire clk_i,
    input  wire clk_otp_i,
    input  wire rst_ni,
    input  wire rst_otp_ni,
    input  wire scan_enable_1,
    input  wire scan_in_1,
    input  wire icg_otp_en,
    output wire scan_out_1
);
  wire gclk_otp;
  reg  c0_q, c1_q, c2_q, c3_q;
  wire lockup_clk_i_to_otp_q;
  reg  otp_req_sync_intq, otp_dst_req, otp_dst_fsm_cs, otp_ack_sync_d_i;

  // Integrated Clock Gate (ICG) for secondary OTP domain
  assign gclk_otp = clk_otp_i & icg_otp_en;
  // Cross-clock-domain negative-level Lockup Latch (clk_i -> gclk_otp)
  LOCKUP_LATCHN_X1 u_lockup_clk_i_to_otp ( .CK(clk_i), .D(c3_q), .Q(lockup_clk_i_to_otp_q) );
  assign scan_out_1 = otp_ack_sync_d_i;

  // Primary shift clock domain (clk_i): cells 0..3
  always @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      c0_q <= 1'b0;
      c1_q <= 1'b0;
      c2_q <= 1'b0;
      c3_q <= 1'b0;
    end else begin
      c0_q <= scan_enable_1 ? scan_in_1 : c0_q;
      c1_q <= scan_enable_1 ? c0_q      : c1_q;
      c2_q <= scan_enable_1 ? c1_q      : c2_q;
      c3_q <= scan_enable_1 ? c2_q      : c3_q;
    end
  end

  // Secondary / ICG clock domain (gclk_otp): cells 4..7
  always @(posedge gclk_otp or negedge rst_otp_ni) begin
    if (!rst_otp_ni) begin
      otp_req_sync_intq <= 1'b0;
      otp_dst_req       <= 1'b0;
      otp_dst_fsm_cs    <= 1'b0;
      otp_ack_sync_d_i  <= 1'b0;
    end else begin
      otp_req_sync_intq <= scan_enable_1 ? lockup_clk_i_to_otp_q : otp_req_sync_intq;
      otp_dst_req       <= scan_enable_1 ? otp_req_sync_intq     : otp_dst_req;
      otp_dst_fsm_cs    <= scan_enable_1 ? otp_dst_req           : otp_dst_fsm_cs;
      otp_ack_sync_d_i  <= scan_enable_1 ? otp_dst_fsm_cs        : otp_ack_sync_d_i;
    end
  end
endmodule
"""
    netlist_path = dft / "sram_ctrl_dualclk_icg_lockup_scan.v"
    netlist_path.write_text(rtl, encoding="utf-8")

    spec = {
        "schema_version": "1.0.0",
        "module": "sram_ctrl_dualclk_icg_scan",
        "vendor_tool": "Generic_IEEE1450",
        "test_protocol": {
            "shift_clock": "clk_i",
            "capture_clock": "clk_i",
            "scan_enable_signal": "scan_enable_1",
            "scan_enable_active_val": 1,
            "test_mode_constraints": {"rst_ni": 1, "rst_otp_ni": 1, "icg_otp_en": 1},
            "edt_configuration_cycles": 0,
        },
        "clock_gating": {
            "gated_clock": "gclk_otp",
            "ungated_clock": "clk_otp_i",
            "enable": "icg_otp_en",
        },
        "scan_chains": [
            {
                "chain_id": "chain_0",
                "scan_in_port": "scan_in_1",
                "scan_out_port": "scan_out_1",
                "is_internal_compressed_chain": False,
                "cells": [
                    _cell(0, "c0_q", "clk_i", "scan_enable_1", "rst_ni", False),
                    _cell(1, "c1_q", "clk_i", "scan_enable_1", "rst_ni", False),
                    _cell(2, "c2_q", "clk_i", "scan_enable_1", "rst_ni", False),
                    _cell(3, "c3_q", "clk_i", "scan_enable_1", "rst_ni", False),
                    _cell(4, "otp_req_sync_intq", "gclk_otp", "scan_enable_1", "rst_otp_ni", True),
                    _cell(5, "otp_dst_req", "gclk_otp", "scan_enable_1", "rst_otp_ni", False),
                    _cell(6, "otp_dst_fsm_cs", "gclk_otp", "scan_enable_1", "rst_otp_ni", False),
                    _cell(7, "otp_ack_sync_d_i", "gclk_otp", "scan_enable_1", "rst_otp_ni", False),
                ],
            }
        ],
        "compression_network": {"enabled": False},
        "known_x_sources": [],
    }
    spec_path = dft / "sram_ctrl_dualclk_icg_lockup_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    vcd_rel = "artifacts/cross_ip_sram_ctrl_out/sim/declared_b5_secondary_clock_hold.vcd"
    flog_rel = "artifacts/cross_ip_sram_ctrl_out/sim/declared_b5_secondary_clock_hold.flog"
    tb = f"""`timescale 1ns / 1ps
module LOCKUP_LATCHN_X1 (
  input  wire CK,
  input  wire D,
  output reg  Q
);
  always @(*) begin
    if (!CK) Q = D;
  end
endmodule

module tb_sram_ctrl_dualclk_icg_scan;
  localparam integer N = 8;
  reg clk_i = 1'b0;
  always #5 clk_i = ~clk_i;

  reg clk_otp_en_tb = 1'b1;
  wire clk_otp_i = clk_i & clk_otp_en_tb;

  reg rst_ni = 1'b0;
  reg rst_otp_ni = 1'b0;
  reg scan_enable_1 = 1'b0;
  reg scan_in_1 = 1'b0;
  reg icg_otp_en = 1'b1;
  wire scan_out_1;

  sram_ctrl_dualclk_icg_scan dut (
    .clk_i(clk_i),
    .clk_otp_i(clk_otp_i),
    .rst_ni(rst_ni),
    .rst_otp_ni(rst_otp_ni),
    .scan_enable_1(scan_enable_1),
    .scan_in_1(scan_in_1),
    .icg_otp_en(icg_otp_en),
    .scan_out_1(scan_out_1)
  );

  reg [0:N-1] pat;
  integer shift_i;
  integer mism;
  integer flog_fd;

  initial begin
    pat = 8'b10110101;
    mism = 0;
    flog_fd = $fopen("{flog_rel}", "w");
    $dumpfile("{vcd_rel}");
    $dumpvars(0, tb_sram_ctrl_dualclk_icg_scan);
    $dumpoff;

    rst_ni = 1'b0;
    rst_otp_ni = 1'b0;
    scan_enable_1 = 1'b0;
    icg_otp_en = 1'b1;
    clk_otp_en_tb = 1'b1;
    scan_in_1 = pat[0];
    repeat (2) @(posedge clk_i);
    @(negedge clk_i);
    rst_ni = 1'b1;
    rst_otp_ni = 1'b1;
    scan_enable_1 = 1'b1;
    $dumpon;

    for (shift_i = 0; shift_i < (2*N); shift_i = shift_i + 1) begin
      // Secondary clock / ICG hold fault during shift at shift_i == 8..9
      if (shift_i == 8) begin
        clk_otp_en_tb = 1'b0;
        icg_otp_en = 1'b0;
      end
      if (shift_i == 10) begin
        clk_otp_en_tb = 1'b1;
        icg_otp_en = 1'b1;
      end
      @(posedge clk_i);
      #0;
      scan_in_1 = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
      #1;
      if (shift_i >= (N-1) && shift_i < (2*N-1)) begin
        if (scan_out_1 !== pat[shift_i-(N-1)]) begin
          mism = mism + 1;
          $fdisplay(flog_fd, "pattern p5_secondary_clock_hold, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                    shift_i-(N-1), pat[shift_i-(N-1)], scan_out_1);
        end
      end
    end
    $fclose(flog_fd);
    $display("SCENARIO p5_secondary_clock_hold mismatches=%0d", mism);
    $finish;
  end
endmodule
"""
    tb_path = sim / "tb_declared_b5_secondary_clock_hold.sv"
    tb_path.write_text(tb, encoding="utf-8")


def build_p6_edt_compressed(dut_root: Path) -> None:
    dft = dut_root / "dft"
    sim = dut_root / "sim"
    dft.mkdir(parents=True, exist_ok=True)
    sim.mkdir(parents=True, exist_ok=True)

    rtl = """`timescale 1ns / 1ps
// sram_ctrl multi-chain + EDT XOR space compactor + X-masking scan netlist
module sram_ctrl_edt_compressed_scan (
    input  wire clk_i,
    input  wire rst_ni,
    input  wire rst_c2_ni,
    input  wire scan_enable_1,
    input  wire edt_si_0,
    input  wire edt_si_1,
    input  wire xmask_c1,
    input  wire xmask_c2,
    output wire edt_so_ch0,
    output wire edt_so_ch1
);
  reg c0_0, c0_1, c0_2, c0_3;
  reg c1_0, c1_1, c1_2, c1_3;
  reg c2_0, c2_1, c2_2, c2_3;
  reg c3_0, c3_1, c3_2, c3_3;

  wire c1_3_obs = xmask_c1 ? c1_3 : 1'b0;
  wire c2_3_obs = xmask_c2 ? c2_3 : 1'b0;

  // 2-channel XOR space compactor over 4 internal scan sub-chains
  assign edt_so_ch0 = c0_3 ^ c2_3_obs;
  assign edt_so_ch1 = c1_3_obs ^ c2_3_obs ^ c3_3;

  // Internal sub-chains int_c0, int_c1, int_c3 on global reset rst_ni
  always @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      c0_0 <= 1'b0;
      c0_1 <= 1'b0;
      c0_2 <= 1'b0;
      c0_3 <= 1'b0;
      c1_0 <= 1'b0;
      c1_1 <= 1'b0;
      c1_2 <= 1'b0;
      c1_3 <= 1'b0;
      c3_0 <= 1'b0;
      c3_1 <= 1'b0;
      c3_2 <= 1'b0;
      c3_3 <= 1'b0;
    end else begin
      c0_0 <= scan_enable_1 ? edt_si_0 : c0_0;
      c0_1 <= scan_enable_1 ? c0_0     : c0_1;
      c0_2 <= scan_enable_1 ? c0_1     : c0_2;
      c0_3 <= scan_enable_1 ? c0_2     : c0_3;
      c1_0 <= scan_enable_1 ? edt_si_1 : c1_0;
      c1_1 <= scan_enable_1 ? c1_0     : c1_1;
      c1_2 <= scan_enable_1 ? c1_1     : c1_2;
      c1_3 <= scan_enable_1 ? c1_2     : c1_3;
      c3_0 <= scan_enable_1 ? edt_si_1 : c3_0;
      c3_1 <= scan_enable_1 ? c3_0     : c3_1;
      c3_2 <= scan_enable_1 ? c3_1     : c3_2;
      c3_3 <= scan_enable_1 ? c3_2     : c3_3;
    end
  end

  // Internal sub-chain int_c2 on branch reset rst_c2_ni
  always @(posedge clk_i or negedge rst_c2_ni) begin
    if (!rst_c2_ni) begin
      c2_0 <= 1'b0;
      c2_1 <= 1'b0;
      c2_2 <= 1'b0;
      c2_3 <= 1'b0;
    end else begin
      c2_0 <= scan_enable_1 ? edt_si_0 : c2_0;
      c2_1 <= scan_enable_1 ? c2_0     : c2_1;
      c2_2 <= scan_enable_1 ? c2_1     : c2_2;
      c2_3 <= scan_enable_1 ? c2_2     : c2_3;
    end
  end
endmodule
"""
    netlist_path = dft / "sram_ctrl_edt_compressed_scan.v"
    netlist_path.write_text(rtl, encoding="utf-8")

    def _ichain(cid: str, si: str, prefix: str, rst: str) -> Dict[str, object]:
        return {
            "chain_id": cid,
            "scan_in_port": si,
            "scan_out_port": f"{prefix}_3",
            "is_internal_compressed_chain": True,
            "cells": [
                _cell(i, f"{prefix}_{i}", "clk_i", "scan_enable_1", rst, False)
                for i in range(4)
            ],
        }

    spec = {
        "schema_version": "1.0.0",
        "module": "sram_ctrl_edt_compressed_scan",
        "vendor_tool": "Siemens_Tessent_EDT",
        "test_protocol": {
            "shift_clock": "clk_i",
            "capture_clock": "clk_i",
            "scan_enable_signal": "scan_enable_1",
            "scan_enable_active_val": 1,
            "test_mode_constraints": {"rst_ni": 1, "rst_c2_ni": 1, "xmask_c1": 1, "xmask_c2": 1},
            "edt_configuration_cycles": 0,
        },
        "scan_chains": [
            _ichain("int_c0", "edt_si_0", "c0", "rst_ni"),
            _ichain("int_c1", "edt_si_1", "c1", "rst_ni"),
            _ichain("int_c2", "edt_si_0", "c2", "rst_c2_ni"),
            _ichain("int_c3", "edt_si_1", "c3", "rst_ni"),
        ],
        "compression_network": {
            "enabled": True,
            "compactor_type": "XOR_SPACE_COMPACTOR",
            "external_channels": [
                {
                    "ext_channel_id": "edt_so_ch0",
                    "scan_out_signal": "edt_so_ch0",
                    "internal_chain_taps": ["int_c0", "int_c2"],
                    "mask_enable_signals": {"int_c2": "xmask_c2"},
                },
                {
                    "ext_channel_id": "edt_so_ch1",
                    "scan_out_signal": "edt_so_ch1",
                    "internal_chain_taps": ["int_c1", "int_c2", "int_c3"],
                    "mask_enable_signals": {"int_c1": "xmask_c1", "int_c2": "xmask_c2"},
                },
            ],
        },
        "known_x_sources": [],
    }
    spec_path = dft / "sram_ctrl_edt_compressed_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    vcd_rel = "artifacts/cross_ip_sram_ctrl_out/sim/declared_p6_edt_compressed.vcd"
    flog_rel = "artifacts/cross_ip_sram_ctrl_out/sim/declared_p6_edt_compressed.flog"
    tb = f"""`timescale 1ns / 1ps
module tb_sram_ctrl_edt_compressed_scan;
  reg clk_i = 1'b0;
  always #5 clk_i = ~clk_i;

  reg rst_ni = 1'b0;
  reg rst_c2_ni = 1'b0;
  reg scan_enable_1 = 1'b0;
  reg edt_si_0 = 1'b0;
  reg edt_si_1 = 1'b0;
  reg xmask_c1 = 1'b1;
  reg xmask_c2 = 1'b1;
  wire edt_so_ch0;
  wire edt_so_ch1;

  sram_ctrl_edt_compressed_scan dut (
    .clk_i(clk_i),
    .rst_ni(rst_ni),
    .rst_c2_ni(rst_c2_ni),
    .scan_enable_1(scan_enable_1),
    .edt_si_0(edt_si_0),
    .edt_si_1(edt_si_1),
    .xmask_c1(xmask_c1),
    .xmask_c2(xmask_c2),
    .edt_so_ch0(edt_so_ch0),
    .edt_so_ch1(edt_so_ch1)
  );

  integer flog_fd;

  initial begin
    flog_fd = $fopen("{flog_rel}", "w");
    $dumpfile("{vcd_rel}");
    $dumpvars(0, tb_sram_ctrl_edt_compressed_scan);
    $dumpoff;

    rst_ni = 1'b0;
    rst_c2_ni = 1'b0;
    scan_enable_1 = 1'b0;
    edt_si_0 = 1'b1;
    edt_si_1 = 1'b0;
    repeat (2) @(posedge clk_i);
    @(negedge clk_i);
    rst_ni = 1'b1;
    rst_c2_ni = 1'b1;
    scan_enable_1 = 1'b1;
    $dumpon;

    // Load 4 cycles into all 4 internal chains (int_c0=1111, int_c2=1111, int_c1=0000, int_c3=0000)
    repeat (4) begin
      @(posedge clk_i);
      #1;
    end

    // Unload cycle 0: healthy (c0_3=1 ^ c2_3=1 -> ch0=0; c1_3=0 ^ c2_3=1 ^ c3_3=0 -> ch1=1)
    @(posedge clk_i);
    #1;

    // Unload cycle 1: glitch on rst_c2_ni clears int_c2 (c2_3 becomes 0 while c0_3 remains 1!)
    // Expected ch0=0, got 1; Expected ch1=1, got 0!
    @(negedge clk_i);
    rst_c2_ni = 1'b0;
    @(posedge clk_i);
    #1;
    if (edt_so_ch0 !== 1'b0) begin
      $fdisplay(flog_fd, "pattern pat_edt_0, channel edt_so_ch0, shift_cycle 1, expected 0, got %0b", edt_so_ch0);
    end
    if (edt_so_ch1 !== 1'b1) begin
      $fdisplay(flog_fd, "pattern pat_edt_0, channel edt_so_ch1, shift_cycle 1, expected 1, got %0b", edt_so_ch1);
    end
    @(negedge clk_i);
    rst_c2_ni = 1'b1;
    @(posedge clk_i);
    #1;

    $fclose(flog_fd);
    $display("SCENARIO p6_edt_compressed_multi_chain done");
    $finish;
  end
endmodule
"""
    tb_path = sim / "tb_declared_p6_edt_compressed.sv"
    tb_path.write_text(tb, encoding="utf-8")


def _to_wsl(path: Path) -> str:
    posix = path.resolve().as_posix()
    if len(posix) >= 2 and posix[1] == ":":
        return f"/mnt/{posix[0].lower()}{posix[2:]}"
    return posix


def run_sims_in_wsl() -> None:
    cmds = [
        f"cd '{_to_wsl(ROOT)}'",
        "iverilog -g2012 -o artifacts/cross_ip_sram_ctrl_out/sim/declared_b5_secondary_clock_hold.vvp "
        "artifacts/cross_ip_sram_ctrl_out/dft/sram_ctrl_dualclk_icg_lockup_scan.v "
        "artifacts/cross_ip_sram_ctrl_out/sim/tb_declared_b5_secondary_clock_hold.sv",
        "vvp artifacts/cross_ip_sram_ctrl_out/sim/declared_b5_secondary_clock_hold.vvp",
        "iverilog -g2012 -o artifacts/cross_ip_sram_ctrl_out/sim/declared_p6_edt_compressed.vvp "
        "artifacts/cross_ip_sram_ctrl_out/dft/sram_ctrl_edt_compressed_scan.v "
        "artifacts/cross_ip_sram_ctrl_out/sim/tb_declared_p6_edt_compressed.sv",
        "vvp artifacts/cross_ip_sram_ctrl_out/sim/declared_p6_edt_compressed.vvp",
    ]
    subprocess.run(["wsl", "bash", "-lc", " && ".join(cmds)], check=True)


def main() -> int:
    build_p5_dualclk_icg_lockup(DUT_ROOT)
    build_p6_edt_compressed(DUT_ROOT)
    run_sims_in_wsl()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
