"""
Phase 2: CausalIR + cross-frame origin classification.

Exit criteria (ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION §8 / §5.2):
  - Modeled sequential Q is never a terminal BLACKBOX_OUTPUT
  - 2-FF sync + PI X → root is PI (generic names; no IP hardcoding)
  - CausalIR records path / forwarders / terminal origins
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engine.atpg.dual_rail_capture_x_tracer import DualRailCaptureXTracer
from engine.atpg.evidence_verifier import EvidenceVerifier
from engine.atpg.shift_divergence_locator import ShiftDivergenceResult
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import CanonicalScanCell, CausalIR
from frontend_passes.verilog_parser import VerilogASTCompiler


class TestPhase2CausalIR(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tp_p2_"))

    def _write_sync2(self) -> Path:
        src = self.tmp / "sync2.v"
        src.write_text(
            """module sync2 (
  input wire clk,
  input wire rst_n,
  input wire async_pi,
  input wire scan_en,
  output wire q_out
);
  reg sync_a, sync_b;
  assign q_out = sync_b;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      sync_a <= 1'b0;
      sync_b <= 1'b0;
    end else if (scan_en) begin
      sync_a <= sync_a;
      sync_b <= sync_a;
    end else begin
      sync_a <= async_pi;
      sync_b <= sync_a;
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        return src

    def test_modeled_seq_q_never_blackbox_category(self) -> None:
        parsed = VerilogASTCompiler().parse_file(self._write_sync2())
        ir = CanonicalScanIR(module="sync2")
        from frontend_passes.canonical_atpg_ir import CanonicalScanChain

        ir.scan_chains["c0"] = CanonicalScanChain(
            chain_id="c0",
            scan_in_port="si",
            scan_out_port="so",
            cells=[
                CanonicalScanCell("c0", 0, "u/sync_a", "sync_a"),
                CanonicalScanCell("c0", 1, "u/sync_b", "sync_b"),
            ],
        )
        cat = DualRailCaptureXTracer._classify_origin(parsed, ir, "sync_a")
        self.assertEqual(cat, "SEQUENTIAL_FORWARDER")
        self.assertNotEqual(cat, "BLACKBOX_OUTPUT")
        self.assertEqual(
            DualRailCaptureXTracer._classify_origin(parsed, ir, "async_pi"),
            "PRIMARY_INPUT_X",
        )

    def test_two_ff_sync_attributes_pi_origin(self) -> None:
        """Generic 2-FF sync: failing stage-2 cell; origin must be PI, not sync_a."""
        parsed = VerilogASTCompiler().parse_file(self._write_sync2())
        from frontend_passes.canonical_atpg_ir import CanonicalScanChain

        ir = CanonicalScanIR(module="sync2")
        ir.scan_chains["c0"] = CanonicalScanChain(
            chain_id="c0",
            scan_in_port="si",
            scan_out_port="so",
            cells=[
                CanonicalScanCell("c0", 0, "u/sync_a", "sync_a"),
                CanonicalScanCell("c0", 1, "u/sync_b", "sync_b"),
            ],
        )
        # t=0 idle; t=1 PI=X capture into sync_a; t=2 sync_b captures X from sync_a
        val_snaps = [
            {"rst_n": 1, "async_pi": 0, "scan_en": 0, "sync_a": 0, "sync_b": 0, "clk": 1},
            {"rst_n": 1, "async_pi": 0, "scan_en": 0, "sync_a": 0, "sync_b": 0, "clk": 1},
            {"rst_n": 1, "async_pi": 0, "scan_en": 0, "sync_a": 0, "sync_b": 0, "clk": 1},
        ]
        xmask = [
            {"rst_n": 0, "async_pi": 1, "scan_en": 0, "sync_a": 0, "sync_b": 0, "clk": 0},
            {"rst_n": 0, "async_pi": 1, "scan_en": 0, "sync_a": 1, "sync_b": 0, "clk": 0},
            {"rst_n": 0, "async_pi": 0, "scan_en": 0, "sync_a": 1, "sync_b": 1, "clk": 0},
        ]
        cell = CanonicalScanCell("c0", 1, "u/sync_b", "sync_b")
        res = DualRailCaptureXTracer.trace_capture_x_sources(
            parsed=parsed,
            ir=ir,
            failing_cells=[cell],
            capture_cycle=2,
            val_snaps=val_snaps,
            xmask_snaps=xmask,
        )
        root_names = [r.signal for r in res.root_x_sources]
        root_cats = {r.signal: r.category for r in res.root_x_sources}
        self.assertIn(
            "async_pi",
            root_names,
            msg=f"roots={root_names} cats={root_cats} stages={res.sequential_x_stages} "
            f"origin={res.origin_proof_status} masked={res.masked_innocent_x_sources} "
            f"alts={res.alternative_x_sources}",
        )
        self.assertNotIn("sync_a", root_names)
        self.assertNotEqual(root_cats.get("async_pi"), "BLACKBOX_OUTPUT")
        self.assertIn(root_cats.get("async_pi"), ("PRIMARY_INPUT_X", "CDC_METASTABLE"))
        self.assertTrue(
            "sync_a" in res.sequential_x_stages or "sync_b" in res.sequential_x_stages
        )
        self.assertEqual(res.origin_proof_status, "PROVEN_TO_ORIGIN")
        self.assertIsNotNone(res.causal_ir)
        assert res.causal_ir is not None
        self.assertIn("async_pi", res.causal_ir.terminal_origins)
        self.assertEqual(res.causal_ir.status, "PROVEN_TO_ORIGIN")

    def test_forwarder_only_refuses_proven_in_verifier(self) -> None:
        from engine.atpg.dual_rail_capture_x_tracer import (
            DualRailCaptureXResult,
            RootXSourceFinding,
        )
        from frontend_passes.verilog_parser import VerilogASTCompiler

        parsed = VerilogASTCompiler().parse_file(self._write_sync2())
        ir = CanonicalScanIR(module="sync2")
        x_res = DualRailCaptureXResult(
            proven_x_propagation=True,
            affected_scan_cells=["sync_b"],
            root_x_sources=[
                RootXSourceFinding(signal="sync_a", category="SEQUENTIAL_FORWARDER")
            ],
            counterfactual_verified=True,
            is_unique_cut=True,
            solver_status="SAT",
            uniqueness_query_status="UNSAT",
            origin_proof_status="FORWARDER_ONLY",
            causal_ir=CausalIR(status="INSUFFICIENT", sequential_forwarders=["sync_a"]),
        )
        div = ShiftDivergenceResult(
            detected_failure=True,
            phase="CAPTURE_STROBE",
            capture_cycle=2,
        )
        ev = EvidenceVerifier.verify_capture_x_evidence(parsed, ir, div, x_res)
        self.assertNotEqual(ev.evidence_status, "ROOT_CAUSE_PROVEN")
        self.assertEqual(ev.evidence_status, "ROOT_CAUSE_CANDIDATE")

    def test_phase4_multicycle_requires_exogenous_root(self) -> None:
        """Tighten the old soft multicycle gate: sram_x must be the terminal root."""
        src = self.tmp / "seq_x.v"
        src.write_text(
            """module seq_x (
  input wire clk,
  input wire rst_n,
  input wire sram_x,
  input wire scan_en,
  output wire q_scan
);
  reg sync_ff, q_scan_r;
  assign q_scan = q_scan_r;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      sync_ff <= 1'b0;
      q_scan_r <= 1'b0;
    end else begin
      sync_ff <= sram_x;
      q_scan_r <= scan_en ? sync_ff : q_scan_r;
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        parsed = VerilogASTCompiler().parse_file(src)
        ir = CanonicalScanIR(module="seq_x")
        cell = CanonicalScanCell("sc0", 0, "u_chip/q_scan_r", "q_scan_r")
        val_snaps = [
            {"rst_n": 1, "sram_x": 0, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 1},
            {"rst_n": 1, "sram_x": 1, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 1},
            {"rst_n": 1, "sram_x": 0, "scan_en": 1, "sync_ff": 1, "q_scan_r": 1, "clk": 1},
        ]
        xmask = [
            {"rst_n": 0, "sram_x": 0, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 0},
            {"rst_n": 0, "sram_x": 1, "scan_en": 0, "sync_ff": 0, "q_scan_r": 0, "clk": 0},
            {"rst_n": 0, "sram_x": 0, "scan_en": 0, "sync_ff": 1, "q_scan_r": 1, "clk": 0},
        ]
        res = DualRailCaptureXTracer.trace_capture_x_sources(
            parsed=parsed,
            ir=ir,
            failing_cells=[cell],
            capture_cycle=2,
            val_snaps=val_snaps,
            xmask_snaps=xmask,
        )
        root_names = [r.signal for r in res.root_x_sources]
        self.assertIn("sram_x", root_names, msg=f"roots={root_names} stages={res.sequential_x_stages}")
        self.assertNotIn("sync_ff", root_names)


if __name__ == "__main__":
    unittest.main()
