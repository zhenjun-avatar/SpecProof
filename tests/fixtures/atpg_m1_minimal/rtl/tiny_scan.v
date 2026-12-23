// Minimal 2-cell scan stub for M1 fixture path checks (not a golden sim design).
module tiny_scan (
  input  wire clk,
  input  wire rst_n,
  input  wire scan_en,
  input  wire si,
  output wire so
);
  reg q0, q1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q0 <= 1'b0;
      q1 <= 1'b0;
    end else if (scan_en) begin
      q0 <= si;
      q1 <= q0;
    end
  end
  assign so = q1;
endmodule
