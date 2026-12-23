`timescale 1ns / 1ps
// Case 21 SRAM controller: memory, blackbox macro, uninitialized read X.
module sram_macro (
    input  logic clk,
    input  logic re,
    output logic rdata
);
  // Intentionally empty blackbox body: simulation leaves rdata undriven/X unless TB drives it.
endmodule

module sram_ctrl_scan (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic sram_init_done,
    input  logic sram_re,
    input  logic sram_rdata_bb,
    output logic scan_out
);
  logic a, b, c, d;
  logic cap_d;
  assign cap_d = sram_rdata_bb;
  assign scan_out = d;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      a <= 1'b0;
      b <= 1'b0;
      c <= 1'b0;
      d <= 1'b0;
    end else begin
      a <= scan_en ? scan_in : a;
      b <= scan_en ? a : b;
      c <= scan_en ? b : cap_d;
      d <= scan_en ? c : c;
    end
  end
endmodule
