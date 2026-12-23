`timescale 1ns / 1ps
// Case 20 AES: deep combinational cone plus scan chain.
module aes_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic test_mode,
    input  logic key_valid,
    input  logic [7:0] aes_byte,
    output logic scan_out
);
  logic q0, q1, q2, q3, q4, q5, q6, q7;
  logic aes_cell_rst_n;
  logic [7:0] sbox, mix;
  assign aes_cell_rst_n = rst_n & ~(key_valid & ~test_mode);
  assign sbox = {aes_byte[6:0], aes_byte[7]} ^ 8'h63;
  assign mix  = sbox ^ {sbox[6:0], sbox[7]} ^ {sbox[5:0], sbox[7:6]} ^ {sbox[4:0], sbox[7:5]};
  assign scan_out = q7;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q0 <= 1'b0;
      q1 <= 1'b0;
      q2 <= 1'b0;
      q3 <= 1'b0;
      q5 <= 1'b0;
      q6 <= 1'b0;
      q7 <= 1'b0;
    end else begin
      q0 <= scan_en ? scan_in : mix[0];
      q1 <= scan_en ? q0 : mix[1];
      q2 <= scan_en ? q1 : mix[2];
      q3 <= scan_en ? q2 : mix[3];
      q5 <= scan_en ? q4 : mix[5];
      q6 <= scan_en ? q5 : mix[6];
      q7 <= scan_en ? q6 : mix[7];
    end
  end
  always_ff @(posedge clk or negedge aes_cell_rst_n) begin
    if (!aes_cell_rst_n) begin
      q4 <= 1'b0;
    end else begin
      q4 <= scan_en ? q3 : mix[4];
    end
  end
endmodule
