`timescale 1ns/1ps
module tb_i2c_cap;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1, i2c_rx_en=0;
  logic sda_i=0;
  logic scan_out;
  i2c_scan_top dut(.*);
  initial begin
    $dumpfile("waveforms/case19_i2c_cap.vcd");
    $dumpvars(0, tb_i2c_cap);
    rst_n=0; #2; rst_n=1;
    repeat (4) begin @(posedge clk); #1; end
    scan_en=0; i2c_rx_en=1; sda_i=1'bx;
    @(posedge clk); #1;
    $finish;
  end
endmodule
