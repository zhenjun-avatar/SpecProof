`timescale 1ns / 1ps
// Case 17 GPIO: independent project, renamed ports, GPIO dir/out/irq control.
module gpio_ctrl_top (
    input  logic gpio_clk,
    input  logic gpio_rst_n,
    input  logic gpio_scan_en,
    input  logic gpio_scan_in,
    input  logic gpio_test_mode,
    input  logic irq_mask,
    output logic gpio_scan_out,
    output logic gpio_dir,
    output logic gpio_out
);
  logic dir_q, out_q, ie_q, irq_q;
  logic gpio_cell_rst_n;
  assign gpio_cell_rst_n = gpio_rst_n & ~(irq_mask & ~gpio_test_mode);
  assign gpio_scan_out = irq_q;
  assign gpio_dir = dir_q;
  assign gpio_out = out_q;
  always_ff @(posedge gpio_clk or negedge gpio_rst_n) begin
    if (!gpio_rst_n) begin
      dir_q <= 1'b0;
      ie_q <= 1'b0;
      irq_q <= 1'b0;
    end else begin
      dir_q <= gpio_scan_en ? gpio_scan_in : dir_q;
      ie_q  <= gpio_scan_en ? out_q : ie_q;
      irq_q <= gpio_scan_en ? ie_q : irq_q;
    end
  end
  always_ff @(posedge gpio_clk or negedge gpio_cell_rst_n) begin
    if (!gpio_cell_rst_n) begin
      out_q <= 1'b0;
    end else begin
      out_q <= gpio_scan_en ? dir_q : out_q;
    end
  end
endmodule
