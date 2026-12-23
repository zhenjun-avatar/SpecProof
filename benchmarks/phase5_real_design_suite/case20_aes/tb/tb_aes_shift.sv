`timescale 1ns/1ps
module tb_aes_shift;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1, test_mode=0, key_valid=0;
  logic [7:0] aes_byte=8'h3c;
  logic scan_out;
  aes_scan_top dut(.*);
  initial begin
    $dumpfile("waveforms/case20_aes_shift.vcd");
    $dumpvars(0, tb_aes_shift);
    rst_n=0; #2; rst_n=1;
    repeat (4) begin @(posedge clk); #1; end
    key_valid=1;
    @(posedge clk); #1;
    key_valid=0;
    @(posedge clk); #1;
    $finish;
  end
endmodule
