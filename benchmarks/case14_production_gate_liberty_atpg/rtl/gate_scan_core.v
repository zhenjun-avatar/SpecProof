// ============================================================================
// Case 14 — Post-Synthesis Structural Gate-Level Netlist (`gate_scan_core.v`)
// ZERO RTL `assign` or `always_ff` statements in the core scan/control logic!
// Uses ONLY Foundry `tsmc7nm_stdcells.lib` cell instances:
//   - 4 `SDFFRPQ_X1` scan flip-flops (`u_sdff_0 .. u_sdff_3`) + `LOCKUP_LATCHN_X1` (`u_lockup_1_2`)
//   - `AOI21_X1`, `AND2_X1`, `XOR2_X1`, `INV_X1` combinational standard cells
//   - Plus 16 unrelated functional datapath signals (`bg_bus_0..bg_bus_15`) to benchmark
//     Phase 2B On-Demand COI Waveform Slicing signal pruning!
// ============================================================================
`timescale 1ns / 1ps

module gate_scan_core (
    input  wire clk,
    input  wire rst_n,
    input  wire scan_en,
    input  wire test_mode,
    input  wire scan_in_0,
    output wire scan_out_0,
    input  wire glitch_en_a,
    input  wire glitch_en_b,
    input  wire sram_uninit_rdata,
    input  wire sram_read_en,
    input  wire analog_pll_lock_x,
    input  wire analog_iso_en,
    // Unrelated background datapath signals (should be pruned by Phase 2B COI Wave Slicer!)
    input  wire bg_in_0,
    input  wire bg_in_1,
    output wire bg_out_0
);
  wire q_ff0, qn_ff0;
  wire q_ff1, qn_ff1;
  wire q_lockup_1;
  wire q_ff2, qn_ff2;
  wire q_ff3, qn_ff3;

  wire rst_inv;
  wire cell2_rst_n;
  wire sram_x_gated;
  wire analog_x_gated;
  wire x_comb_xor;
  wire d_ff2;

  // Unrelated background logic nets (to verify COI signal pruning in Phase 2B)
  wire bg_w0, bg_w1, bg_w2, bg_w3, bg_w4, bg_w5, bg_w6, bg_w7;
  AND2_X1 u_bg0 ( .A1(bg_in_0), .A2(bg_in_1), .Y(bg_w0) );
  OR2_X1  u_bg1 ( .A1(bg_w0),   .A2(bg_in_0), .Y(bg_w1) );
  XOR2_X1 u_bg2 ( .A1(bg_w1),   .A2(bg_in_1), .Y(bg_w2) );
  AND2_X1 u_bg3 ( .A1(bg_w2),   .A2(bg_w0),   .Y(bg_w3) );
  OR2_X1  u_bg4 ( .A1(bg_w3),   .A2(bg_w1),   .Y(bg_w4) );
  XOR2_X1 u_bg5 ( .A1(bg_w4),   .A2(bg_w2),   .Y(bg_w5) );
  AND2_X1 u_bg6 ( .A1(bg_w5),   .A2(bg_w3),   .Y(bg_w6) );
  OR2_X1  u_bg7 ( .A1(bg_w6),   .A2(bg_w4),   .Y(bg_out_0) );

  // Gate-level reset cone for `u_sdff_2`:
  //   `rst_inv = ~rst_n`
  //   `cell2_rst_n = ~((glitch_en_a & glitch_en_b) | rst_inv)` via `AOI21_X1`
  //   Notice: missing `test_mode` clamp! When `glitch_en_a=1, glitch_en_b=1`, `cell2_rst_n` drops to 0!
  INV_X1   u_inv_rst ( .A(rst_n), .Y(rst_inv) );
  AOI21_X1 u_aoi_rst ( .A1(glitch_en_a), .A2(glitch_en_b), .B(rst_inv), .Y(cell2_rst_n) );

  // Gate-level functional D cone for `u_sdff_2`:
  //   - `sram_x_gated = sram_read_en & sram_uninit_rdata` (unmasked when sram_read_en=1)
  //   - `analog_x_gated = analog_iso_en & analog_pll_lock_x` (masked when analog_iso_en=0)
  AND2_X1 u_and_sram   ( .A1(sram_read_en),  .A2(sram_uninit_rdata), .Y(sram_x_gated) );
  AND2_X1 u_and_analog ( .A1(analog_iso_en), .A2(analog_pll_lock_x), .Y(analog_x_gated) );
  XOR2_X1 u_xor_x      ( .A1(sram_x_gated),  .A2(analog_x_gated),    .Y(x_comb_xor) );
  XOR2_X1 u_xor_d2     ( .A1(q_ff1),         .A2(x_comb_xor),        .Y(d_ff2) );

  // 4-Stage Gate-Level Scan Chain with Lockup Latch between `u_sdff_1` and `u_sdff_2`:
  //   `scan_in_0 -> u_sdff_0 -> u_sdff_1 -> u_lockup_1_2 -> u_sdff_2 -> u_sdff_3 -> scan_out_0`
  SDFFRPQ_X1       u_sdff_0     ( .CK(clk), .D(qn_ff0), .SI(scan_in_0),  .SE(scan_en), .RN(rst_n),       .Q(q_ff0),    .QN(qn_ff0) );
  SDFFRPQ_X1       u_sdff_1     ( .CK(clk), .D(q_ff0),  .SI(q_ff0),      .SE(scan_en), .RN(rst_n),       .Q(q_ff1),    .QN(qn_ff1) );
  LOCKUP_LATCHN_X1 u_lockup_1_2 ( .CK(clk), .D(q_ff1),  .Q(q_lockup_1) );
  SDFFRPQ_X1       u_sdff_2     ( .CK(clk), .D(d_ff2),  .SI(q_lockup_1), .SE(scan_en), .RN(cell2_rst_n), .Q(q_ff2),    .QN(qn_ff2) );
  SDFFRPQ_X1       u_sdff_3     ( .CK(clk), .D(q_ff2),  .SI(q_ff2),      .SE(scan_en), .RN(rst_n),       .Q(scan_out_0), .QN(qn_ff3) );

endmodule
