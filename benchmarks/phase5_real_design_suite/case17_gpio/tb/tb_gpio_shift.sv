`timescale 1ns/1ps
module tb_gpio_shift;
  logic gpio_clk=0; always #5 gpio_clk=~gpio_clk;
  logic gpio_rst_n=1, gpio_scan_en=1, gpio_scan_in=1, gpio_test_mode=0, irq_mask=0;
  logic gpio_scan_out, gpio_dir, gpio_out;
  logic [255:0] bulk_payload;
  gpio_ctrl_top dut(.*);
  always @(posedge gpio_clk) bulk_payload <= {bulk_payload[254:0], gpio_scan_in};
  initial begin
    $dumpfile("waveforms/case17_gpio_shift.vcd");
    $dumpvars(0, tb_gpio_shift);
    gpio_rst_n=0; #2; gpio_rst_n=1;
    @(posedge gpio_clk); #1;
    @(posedge gpio_clk); #1;
    irq_mask=1;
    @(posedge gpio_clk); #1;
    irq_mask=0;
    @(posedge gpio_clk); #1;
    $finish;
  end
endmodule
