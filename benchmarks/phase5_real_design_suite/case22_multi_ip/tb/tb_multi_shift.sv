`timescale 1ns/1ps
module tb_multi_shift;
  logic clk_a=0, clk_b=0;
  always #5 clk_a=~clk_a;
  always #7 clk_b=~clk_b;
  logic rst_n=1, scan_en=1, scan_in_0=1, scan_in_1=1, irq_mask=0, test_mode=0;
  logic scan_out_0, scan_out_1;
  multi_ip_top dut(.*);
  initial begin
    $dumpfile("waveforms/case22_multi_shift.vcd");
    $dumpvars(0, tb_multi_shift);
    rst_n=0; #2; rst_n=1;
    @(posedge clk_a); #1;
    irq_mask=1;
    @(posedge clk_a); #1;
    irq_mask=0;
    @(posedge clk_a); #1;
    $finish;
  end
endmodule
