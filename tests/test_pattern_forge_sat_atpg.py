"""
Unit tests for Z3 Good-vs-Faulty Miter SAT-ATPG (`pattern_forge`).

Verifies:
  1. Expression parser + Kleene/Z3 backends agree on gated Boolean cones.
  2. Miter ATPG sensitizes an AND-gated PI fault (`en=1`) that a blind checkerboard
     assignment would miss.
  3. K=2 LOC transition faults require launch/capture constraints.
  4. End-to-end PatternForge coverage + U0 golden simulation on a weaver netlist.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from dft_weaver import DFTWeaverEngine, DFTWeaverRecipe
from frontend_passes.canonical_atpg_ir import CanonicalScanCell, CanonicalScanChain
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from pattern_forge.combinational_model import CombinationalCaptureModel, CombinationalExprParser
from pattern_forge.fault_model import enumerate_faults_for_frames
from pattern_forge.generators import CoreCubeGeneratorEngine
from pattern_forge.ir import ATPGFaultSite
from pattern_forge.miter_atpg import Z3MiterSATATPG
from pattern_forge.verifier import PatternForgeEngine


def _cell(chain_id: str, idx: int, sig: str, d_expr: str) -> CanonicalScanCell:
    return CanonicalScanCell(
        chain_id=chain_id,
        cell_index=idx,
        cell_path=f"u/{sig}",
        rtl_signal=sig,
        d_expr_override=d_expr,
    )


def _gated_and_ir() -> CanonicalScanIR:
    """victim_pi is observable at c0 only when en_pi=1: D_c0 = en_pi & victim_pi."""
    ch = CanonicalScanChain(
        chain_id="chain_0",
        scan_in_port="scan_in_0",
        scan_out_port="scan_out_0",
        cells=[
            _cell("chain_0", 0, "c0_q", "(en_pi & victim_pi)"),
            _cell("chain_0", 1, "c1_q", "c0_q"),
        ],
    )
    return CanonicalScanIR(
        module="gated_and_core",
        shift_clock="clk",
        capture_clock="clk",
        scan_enable_signal="scan_enable",
        scan_chains={"chain_0": ch},
    )


def _toggle_ir() -> CanonicalScanIR:
    ch = CanonicalScanChain(
        chain_id="chain_0",
        scan_in_port="scan_in_0",
        scan_out_port="scan_out_0",
        cells=[
            _cell("chain_0", 0, "c0_q", "(~c0_q)"),
            _cell("chain_0", 1, "c1_q", "c0_q"),
        ],
    )
    return CanonicalScanIR(
        module="toggle_core",
        shift_clock="clk",
        capture_clock="clk",
        scan_enable_signal="scan_enable",
        scan_chains={"chain_0": ch},
    )


class TestPatternForgeSatAtpg(unittest.TestCase):
    def test_01_parser_kleene_and_z3_agree_on_gated_mux(self) -> None:
        expr = CombinationalExprParser.parse("en_pi ? (a_pi & b_q) : (~b_q)")
        env_k = {"en_pi": "1", "a_pi": "1", "b_q": "0"}
        self.assertEqual(CombinationalExprParser.eval_kleene(expr, env_k), "0")
        env_k["b_q"] = "1"
        self.assertEqual(CombinationalExprParser.eval_kleene(expr, env_k), "1")
        # When both mux arms agree, an X select still yields that agreed value.
        agree = CombinationalExprParser.parse("en_pi ? b_q : b_q")
        self.assertEqual(
            CombinationalExprParser.eval_kleene(agree, {"en_pi": "X", "b_q": "1"}),
            "1",
        )

    def test_02_miter_sensitizes_and_gated_pi_fault(self) -> None:
        ir = _gated_and_ir()
        model = CombinationalCaptureModel.from_scan_ir(ir)
        fault = ATPGFaultSite(
            fault_id="STUCK_AT_0:victim_pi",
            fault_model="STUCK_AT_0",
            target_signal="victim_pi",
            observation_cell_signal="",
            observation_chain_id="",
            observation_cell_index=-1,
            stuck_bool=False,
        )
        solver = Z3MiterSATATPG(extract_care_bits=True)
        solved = solver.solve_fault(ir, model, fault, time_frames=1)
        self.assertTrue(solved.sat, solved.unsat_reason)
        self.assertEqual(solved.care_pi_frame0.get("en_pi"), "1")
        self.assertEqual(solved.care_pi_frame0.get("victim_pi"), "1")

        blocked = solver.pattern_detects_fault(
            ir,
            model,
            fault,
            load_bits={"chain_0": ["0", "0"]},
            pi_frame0={"en_pi": "0", "victim_pi": "1"},
            pi_frame1={},
            time_frames=1,
        )
        self.assertFalse(blocked)

        opened = solver.pattern_detects_fault(
            ir,
            model,
            fault,
            load_bits={"chain_0": ["0", "0"]},
            pi_frame0={"en_pi": "1", "victim_pi": "1"},
            pi_frame1={},
            time_frames=1,
        )
        self.assertTrue(opened)

    def test_03_k2_loc_transition_requires_launch_and_capture(self) -> None:
        ir = _toggle_ir()
        model = CombinationalCaptureModel.from_scan_ir(ir)
        faults = enumerate_faults_for_frames(ir, model, time_frames=2)
        str_fault = next(f for f in faults if f.fault_id == "TRANSITION_STR:c0_q")
        solver = Z3MiterSATATPG(extract_care_bits=False)
        solved = solver.solve_fault(ir, model, str_fault, time_frames=2)
        self.assertTrue(solved.sat, solved.unsat_reason)
        # Toggle: Q1 = ~Q0, Q2 = Q0. STR on c0 needs Q1=0 and Q2=1 => Q0=1.
        self.assertEqual(solved.care_load_bits["chain_0"][0], "1")
        self.assertTrue(
            solver.pattern_detects_fault(
                ir,
                model,
                str_fault,
                solved.care_load_bits,
                solved.care_pi_frame0,
                solved.care_pi_frame1,
                time_frames=2,
            )
        )

    def test_04_orchestrator_coverage_and_u0_golden_sim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe = DFTWeaverRecipe(
                module_name="sat_atpg_u0_top",
                num_chains=2,
                cells_per_chain=3,
            )
            bundle = DFTWeaverEngine.weave_and_export(recipe, root / "dft")
            art = PatternForgeEngine.generate_and_compile(
                netlist_path=bundle.netlist_path,
                scan_spec_path=bundle.scan_spec_path,
                out_dir=root / "pat",
                run_simulation=True,
            )
            self.assertTrue(art.algebraic_roundtrip_passed)
            self.assertIsNotNone(art.atpg_coverage)
            assert art.atpg_coverage is not None
            self.assertGreater(art.atpg_coverage.total_faults, 0)
            self.assertGreater(art.atpg_coverage.detected_faults, 0)
            self.assertGreaterEqual(art.atpg_coverage.fault_coverage_ratio, 0.8)
            wgl = art.wgl_path.read_text(encoding="utf-8")
            self.assertIn("pat_flush_0", wgl)
            self.assertIn("pat_atpg_0", wgl)
            if art.golden_u0_mismatches is not None:
                self.assertEqual(art.golden_u0_mismatches, 0)

            cubes, cov = CoreCubeGeneratorEngine.generate_atpg_pattern_set(
                __import__(
                    "frontend_passes.atpg_format_adapters", fromlist=["ATPGFormatAdapters"]
                ).ATPGFormatAdapters.load_canonical_ir(scan_spec_json=bundle.scan_spec_path),
                time_frames=1,
            )
            self.assertGreaterEqual(len(cubes), 2)
            self.assertEqual(cov.detected_faults, art.atpg_coverage.detected_faults)


if __name__ == "__main__":
    unittest.main()
