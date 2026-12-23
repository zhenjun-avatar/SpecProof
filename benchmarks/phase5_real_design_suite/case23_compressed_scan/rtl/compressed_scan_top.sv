`timescale 1ns / 1ps
// Case 23 compressed scan: 4 internal chains, 2 XOR channels, per-chain X-mask.
module compressed_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic edt_si_0,
    input  logic edt_si_1,
    input  logic xmask_c2,
    output logic edt_so_ch0,
    output logic edt_so_ch1
);
  logic c0a, c0b, c1a, c1b, c2a, c2b, c3a, c3b;
  logic c2b_obs;
  assign c2b_obs = xmask_c2 ? 1'b0 : c2b;
  assign edt_so_ch0 = c0b ^ c2b_obs;
  assign edt_so_ch1 = c1b ^ c2b_obs ^ c3b;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      c0a <= 1'b0;
      c0b <= 1'b0;
      c1a <= 1'b0;
      c1b <= 1'b0;
      c2a <= 1'b0;
      c2b <= 1'b0;
      c3a <= 1'b0;
      c3b <= 1'b0;
    end else begin
      c0a <= scan_en ? edt_si_0 : 1'b0;
      c0b <= scan_en ? c0a : 1'b0;
      c1a <= scan_en ? edt_si_1 : 1'b0;
      c1b <= scan_en ? c1a : 1'b0;
      c2a <= scan_en ? edt_si_0 : 1'b1;
      c2b <= scan_en ? c2a : 1'b1;
      c3a <= scan_en ? edt_si_1 : 1'b0;
      c3b <= scan_en ? c3a : 1'b0;
    end
  end
endmodule
