`timescale 1ns/1ps
module tb_gpio_clean;
  logic gpio_clk=0; always #5 gpio_clk=~gpio_clk;
  logic gpio_rst_n=1, gpio_scan_en=1, gpio_scan_in=1, gpio_test_mode=1, irq_mask=0;
  logic gpio_scan_out, gpio_dir, gpio_out;
  gpio_ctrl_top dut(.*);
  initial begin
    $dumpfile("waveforms/case17_gpio_clean.vcd");
    $dumpvars(0, tb_gpio_clean);
    gpio_rst_n=0; #2; gpio_rst_n=1;
    repeat (4) begin @(posedge gpio_clk); #1; end
    $finish;
  end
endmodule
