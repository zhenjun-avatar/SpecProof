`timescale 1ns/1ps
module tb_timing_shift;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1;
  logic scan_out;
  timing_scan_top dut(.*);
  initial begin
    $dumpfile("waveforms/case24_timing_shift.vcd");
    $dumpvars(0, tb_timing_shift);
    rst_n=0; #2; rst_n=1;
    @(posedge clk); #1;
    force dut.t1 = 1'b0;
    @(posedge clk); #1;
    @(posedge clk); #1;
    $finish;
  end
endmodule
