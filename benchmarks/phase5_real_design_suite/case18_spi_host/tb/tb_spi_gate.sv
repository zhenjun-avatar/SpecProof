`timescale 1ns/1ps
module tb_spi_gate;
  logic clk_sys=0, clk_spi=0;
  always #5 clk_sys=~clk_sys;
  always #5 clk_spi=~clk_spi;
  logic rst_n=1, scan_en=1, scan_in=1, spi_clk_en=1;
  logic scan_out;
  spi_host_scan dut(.*);
  initial begin
    $dumpfile("waveforms/case18_spi_gate.vcd");
    $dumpvars(0, tb_spi_gate);
    rst_n=0; #2; rst_n=1;
    @(posedge clk_spi); #1;
    @(posedge clk_spi); #1;
    spi_clk_en=0; scan_in=0;
    @(posedge clk_spi); #1;
    spi_clk_en=1;
    @(posedge clk_spi); #1;
    $finish;
  end
endmodule
