// ============================================================================
// Foundry Gate-Level Simulation Primitives (`tsmc7nm_sim_primitives.v`)
// Used by `iverilog` to simulate the structural gate-level netlist (`gate_scan_core.v`).
// ============================================================================
`timescale 1ns / 1ps

module INV_X1 (input wire A, output wire Y);
  assign Y = ~A;
endmodule

module AND2_X1 (input wire A1, input wire A2, output wire Y);
  assign Y = A1 & A2;
endmodule

module NAND2_X1 (input wire A1, input wire A2, output wire Y);
  assign Y = ~(A1 & A2);
endmodule

module OR2_X1 (input wire A1, input wire A2, output wire Y);
  assign Y = A1 | A2;
endmodule

module XOR2_X1 (input wire A1, input wire A2, output wire Y);
  assign Y = A1 ^ A2;
endmodule

module AOI21_X1 (input wire A1, input wire A2, input wire B, output wire Y);
  assign Y = ~((A1 & A2) | B);
endmodule

module SDFFRPQ_X1 (
    input  wire CK,
    input  wire D,
    input  wire SI,
    input  wire SE,
    input  wire RN,
    output reg  Q,
    output wire QN
);
  assign QN = ~Q;
  always @(posedge CK or negedge RN) begin
    if (!RN) Q <= 1'b0;
    else     Q <= SE ? SI : D;
  end
endmodule

module LOCKUP_LATCHN_X1 (
    input  wire CK,
    input  wire D,
    output reg  Q
);
  always @(*) begin
    if (!CK) Q = D;
  end
endmodule
