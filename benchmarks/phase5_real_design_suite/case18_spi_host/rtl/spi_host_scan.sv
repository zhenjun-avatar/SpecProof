`timescale 1ns / 1ps
// Case 18 SPI_HOST: sys/spi clocks and integrated clock gate.
module spi_host_scan (
    input  logic clk_sys,
    input  logic clk_spi,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic spi_clk_en,
    output logic scan_out
);
  logic gclk;
  logic c0, c1, c2, c3;
  assign gclk = clk_spi & spi_clk_en;
  assign scan_out = c3;
  always_ff @(posedge gclk or negedge rst_n) begin
    if (!rst_n) begin
      c0 <= 1'b0;
      c1 <= 1'b0;
      c2 <= 1'b0;
      c3 <= 1'b0;
    end else begin
      c0 <= scan_en ? scan_in : c0;
      c1 <= scan_en ? c0 : c1;
      c2 <= scan_en ? c1 : c2;
      c3 <= scan_en ? c2 : c3;
    end
  end
endmodule
