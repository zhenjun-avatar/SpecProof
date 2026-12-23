`timescale 1ns/1ps
module tb_sram_cap;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1, sram_init_done=0, sram_re=1;
  logic sram_rdata_bb;
  logic scan_out;
  sram_macro u_mem(.clk(clk), .re(sram_re), .rdata(sram_rdata_bb));
  sram_ctrl_scan dut(.*);
  initial begin
    $dumpfile("waveforms/case21_sram_cap.vcd");
    $dumpvars(0, tb_sram_cap);
    rst_n=0; #2; rst_n=1;
    repeat (4) begin @(posedge clk); #1; end
    scan_en=0; sram_init_done=0;
    @(posedge clk); #1;
    $finish;
  end
endmodule
