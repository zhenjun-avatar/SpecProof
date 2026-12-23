// ============================================================================
// Case 13 — Unified ATPG Scan Simulation Failure Benchmark (`atpg_scan_diag_top.sv`)
// Supports all 3 industrial ATPG failure modes:
//   1. Shift Chain Broken: `cell2_rst_n` lacks `test_mode` bypass clamp, so when
//      `func_ctrl_a && func_ctrl_b` glitches high during Shift, `sc0_ff2` resets to 0!
//   2. Capture Dual-Rail X-Pollution: Two X-sources exist during Capture (`scan_en=0`):
//      - `sram_uninit_rdata` (propagates through unmasked `sram_read_en=1` into `sc0_ff2`)
//      - `analog_pll_lock_x` (provably MASKED by `analog_iso_en=0` AND-gate!)
//   3. EDT / DFTMAX 4-to-2 XOR Space Compactor:
//      - 4 internal chains (`int_c0..int_c3`) compressed into 2 external channels:
//        `edt_so_ch0 = int_c0 ^ int_c1 ^ int_c2`
//        `edt_so_ch1 = int_c1 ^ int_c2 ^ int_c3`
// ============================================================================
`timescale 1ns / 1ps

module atpg_scan_diag_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic test_mode,
    input  logic scan_in_0,
    output logic scan_out_0,
    // Functional control inputs (can trigger shift reset glitch if unclamped)
    input  logic func_ctrl_a,
    input  logic func_ctrl_b,
    // Capture X-source inputs & isolation controls
    input  logic sram_uninit_rdata,
    input  logic sram_read_en,
    input  logic analog_pll_lock_x,
    input  logic analog_iso_en,
    // EDT / DFTMAX 4-to-2 Compressed Scan Channels
    input  logic edt_si_0,
    input  logic edt_si_1,
    output logic edt_so_ch0,
    output logic edt_so_ch1
);
  // Primary 4-cell scan chain `sc_main`: scan_in_0 -> sc0_ff0 -> sc0_ff1 -> sc0_ff2 -> sc0_ff3
  logic sc0_ff0;
  logic sc0_ff1;
  logic sc0_ff2;
  logic sc0_ff3;

  // DFT BUG #1 (Shift Broken): `cell2_rst_n` forgot `test_mode` OR-clamp!
  // When `func_ctrl_a && func_ctrl_b == 1` during shift (`test_mode=0` or missing bypass),
  // `cell2_rst_n` drops to 0 and wipes `sc0_ff2` during scan shift!
  logic glitch_pulse;
  logic cell2_rst_n;
  assign glitch_pulse = func_ctrl_a & func_ctrl_b & ~test_mode;
  assign cell2_rst_n  = rst_n & ~glitch_pulse;

  // DFT BUG #2 (Capture X-Propagation):
  // - `analog_pll_lock_x` is properly isolated when `analog_iso_en == 0` (`0 & X == 0`)
  // - `sram_uninit_rdata` is NOT isolated when `sram_read_en == 1` (`1 & X == X`), tainting `sc0_ff2`!
  logic analog_masked_path;
  logic sram_unmasked_path;
  logic ff2_func_d;
  assign analog_masked_path = analog_iso_en & analog_pll_lock_x;
  assign sram_unmasked_path = sram_read_en & sram_uninit_rdata;
  assign ff2_func_d         = sc0_ff1 ^ analog_masked_path ^ sram_unmasked_path;

  // 4 Internal Compressed Sub-Chains (`int_c0..int_c3`, 2 cells each) feeding 4-to-2 XOR Compactor
  logic int_c0_ff0, int_c0_ff1;
  logic int_c1_ff0, int_c1_ff1;
  logic int_c2_ff0, int_c2_ff1;
  logic int_c3_ff0, int_c3_ff1;

  assign scan_out_0 = sc0_ff3;

  // 4-to-2 XOR Compactor (Synopsys DFTMAX / Siemens Tessent EDT Space Compactor)
  // Notice:
  //   - `int_c0_ff1` taps ONLY `edt_so_ch0`
  //   - `int_c1_ff1` and `int_c2_ff1` tap BOTH `edt_so_ch0` and `edt_so_ch1`
  //   - `int_c3_ff1` taps ONLY `edt_so_ch1`
  assign edt_so_ch0 = int_c0_ff1 ^ int_c2_ff1;
  assign edt_so_ch1 = int_c1_ff1 ^ int_c2_ff1 ^ int_c3_ff1;

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      sc0_ff0    <= 1'b0;
      sc0_ff1    <= 1'b0;
      sc0_ff2    <= 1'b0;
      sc0_ff3    <= 1'b0;
      int_c0_ff0 <= 1'b0;
      int_c0_ff1 <= 1'b0;
      int_c1_ff0 <= 1'b0;
      int_c1_ff1 <= 1'b0;
      int_c2_ff0 <= 1'b0;
      int_c2_ff1 <= 1'b0;
      int_c3_ff0 <= 1'b0;
      int_c3_ff1 <= 1'b0;
    end else begin
      sc0_ff0 <= scan_en ? scan_in_0 : (sc0_ff0 ^ 1'b1);
      sc0_ff1 <= scan_en ? sc0_ff0   : sc0_ff0;
      // `sc0_ff2` cleared synchronous/async-like if `!cell2_rst_n`
      sc0_ff2 <= (!cell2_rst_n) ? 1'b0 : (scan_en ? sc0_ff1 : ff2_func_d);
      sc0_ff3 <= scan_en ? sc0_ff2   : sc0_ff2;

      int_c0_ff0 <= scan_en ? edt_si_0   : 1'b0;
      int_c0_ff1 <= scan_en ? int_c0_ff0 : 1'b0;
      int_c1_ff0 <= scan_en ? edt_si_1   : 1'b0;
      int_c1_ff1 <= scan_en ? int_c1_ff0 : 1'b0;
      int_c2_ff0 <= scan_en ? edt_si_0   : 1'b1;
      int_c2_ff1 <= scan_en ? int_c2_ff0 : 1'b1;
      int_c3_ff0 <= scan_en ? edt_si_1   : 1'b0;
      int_c3_ff1 <= scan_en ? int_c3_ff0 : 1'b0;
    end
  end
endmodule
