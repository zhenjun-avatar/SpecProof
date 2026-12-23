`timescale 1ns/1ps
module tb_edt_shift;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, edt_si_0=1, edt_si_1=1, xmask_c2=0;
  logic edt_so_ch0, edt_so_ch1;
  compressed_scan_top dut(.*);
  initial begin
    $dumpfile("waveforms/case23_edt_shift.vcd");
    $dumpvars(0, tb_edt_shift);
    rst_n=0; #2; rst_n=1;
    scan_en=0;
    @(posedge clk); #1;
    scan_en=1;
    @(posedge clk); #1;
    @(posedge clk); #1;
    $finish;
  end
endmodule
