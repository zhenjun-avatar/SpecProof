`timescale 1ns / 1ps
// Case 22 Multi-IP: hierarchical GPIO + SPI, two chains, two clocks.
module gpio_slice (
    input logic clk, input logic rst_n, input logic scan_en, input logic scan_in,
    input logic irq_mask, input logic test_mode, output logic scan_out
);
  logic d0, d1;
  logic cell_rst_n;
  assign cell_rst_n = rst_n & ~(irq_mask & ~test_mode);
  assign scan_out = d1;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      d0 <= 1'b0;
    end else begin
      d0 <= scan_en ? scan_in : d0;
    end
  end
  always_ff @(posedge clk or negedge cell_rst_n) begin
    if (!cell_rst_n) begin
      d1 <= 1'b0;
    end else begin
      d1 <= scan_en ? d0 : d1;
    end
  end
endmodule

module spi_slice (
    input logic clk, input logic rst_n, input logic scan_en, input logic scan_in, output logic scan_out
);
  logic s0, s1;
  assign scan_out = s1;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      s0 <= 1'b0;
      s1 <= 1'b0;
    end else begin
      s0 <= scan_en ? scan_in : s0;
      s1 <= scan_en ? s0 : s1;
    end
  end
endmodule

module multi_ip_top (
    input  logic clk_a,
    input  logic clk_b,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in_0,
    input  logic scan_in_1,
    input  logic irq_mask,
    input  logic test_mode,
    output logic scan_out_0,
    output logic scan_out_1
);
  gpio_slice u_gpio (.clk(clk_a), .rst_n(rst_n), .scan_en(scan_en), .scan_in(scan_in_0),
                     .irq_mask(irq_mask), .test_mode(test_mode), .scan_out(scan_out_0));
  spi_slice  u_spi  (.clk(clk_b), .rst_n(rst_n), .scan_en(scan_en), .scan_in(scan_in_1),
                     .scan_out(scan_out_1));
endmodule
