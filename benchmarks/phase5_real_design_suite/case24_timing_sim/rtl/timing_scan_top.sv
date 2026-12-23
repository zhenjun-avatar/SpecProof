`timescale 1ns / 1ps
// Case 24 timing simulation scan target.
module timing_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    output logic scan_out
);
  logic t0, t1, t2;
  assign scan_out = t2;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      t0 <= 1'b0;
      t1 <= 1'b0;
      t2 <= 1'b0;
    end else begin
      t0 <= scan_en ? scan_in : t0;
      t1 <= scan_en ? t0 : t1;
      t2 <= scan_en ? t1 : t2;
    end
  end
endmodule
