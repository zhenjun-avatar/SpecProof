`timescale 1ns / 1ps
// Case 19 I2C: FSM state flops, async SDA, capture X propagation.
module i2c_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic sda_i,
    input  logic i2c_rx_en,
    output logic scan_out
);
  logic st0, st1, rx_q, so_q;
  logic rx_d;
  assign rx_d = i2c_rx_en ? sda_i : 1'b0;
  assign scan_out = so_q;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      st0 <= 1'b0;
      st1 <= 1'b0;
      rx_q <= 1'b0;
      so_q <= 1'b0;
    end else begin
      st0  <= scan_en ? scan_in : (st0 ^ st1);
      st1  <= scan_en ? st0 : st0;
      rx_q <= scan_en ? st1 : rx_d;
      so_q <= scan_en ? rx_q : rx_q;
    end
  end
endmodule
