"""
§5.3 hypothesis competition + InterventionPlan event-window PI force.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from engine.atpg.design_replay_engine import DesignReplayEngine, ReplayRequest
from engine.atpg.hypothesis_competition import HypothesisCompetitionEngine
from engine.atpg.intervention_plan import InterventionPlan, build_intervention_plan_from_diagnosis
from engine.atpg.multi_fault_diagnosis import FailureAtom, MultiFaultDiagnosisSolver
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import CanonicalScanCell, CanonicalScanChain, CausalIR


class TestHypothesisCompetition(unittest.TestCase):
    def test_two_x_origins_keep_competing_candidates(self) -> None:
        atoms = [
            FailureAtom(
                failure_id="f0",
                pattern_id="p0",
                chain_or_channel="so",
                shift_cycle=1,
                expected_symbol="H",
                simulated_symbol="X",
                is_x_mismatch=True,
                source="failure_log",
            )
        ]
        cx = {
            "forward_reproduction_verified": True,
            "counterfactual_verified": False,
            "affected_scan_cells": ["q1"],
            "root_x_sources": [{"signal": "pi_a", "category": "PRIMARY_INPUT_X"}],
            "alternative_x_sources": ["pi_b"],
            "masked_innocent_x_sources": [],
        }
        res = HypothesisCompetitionEngine.compete(
            atoms=atoms,
            capture_x_analysis=cx,
            sampling_policy={
                "calibration_status": "DECLARED",
                "candidate_hypotheses": ["POST_EDGE+NEXT_EDGE_SETTLED"],
            },
        )
        kinds = {h.kind for h in res.hypotheses}
        self.assertIn("CAPTURE_X", kinds)
        self.assertIn("SAMPLING", kinds)
        ids = [h.hypothesis_id for h in res.hypotheses]
        self.assertIn("capture_x:pi_a", ids)
        self.assertIn("capture_x_alt:pi_b", ids)
        # Must not collapse alternatives just because one root SAT'd
        alt = next(h for h in res.hypotheses if h.hypothesis_id == "capture_x_alt:pi_b")
        self.assertEqual(alt.status, "CANDIDATE")
        self.assertTrue(res.inseparable or len(res.competing_active_ids) >= 1)

    def test_protocol_residual_stays_unverified(self) -> None:
        res = HypothesisCompetitionEngine.compete(
            atoms=[],
            capture_x_analysis={
                "root_x_sources": [{"signal": "pi", "category": "PRIMARY_INPUT_X"}],
                "forward_reproduction_verified": True,
            },
            admission_statuses=["PROTOCOL_MISMATCH"],
            protocol_audit={"protocol_mismatch": True},
        )
        proto = [h for h in res.hypotheses if h.kind == "PROTOCOL"]
        self.assertTrue(proto)
        self.assertTrue(all(h.status == "UNVERIFIED" and not h.verified for h in proto))

    def test_compete_updates_causal_ir_ambiguity(self) -> None:
        cir = CausalIR(status="PROVEN_TO_ORIGIN", terminal_origins=["pi_a"])
        HypothesisCompetitionEngine.compete(
            atoms=[],
            causal_ir=cir,
            capture_x_analysis={
                "forward_reproduction_verified": True,
                "counterfactual_verified": False,
                "root_x_sources": [
                    {"signal": "pi_a", "category": "PRIMARY_INPUT_X"},
                    {"signal": "pi_b", "category": "PRIMARY_INPUT_X"},
                ],
                "alternative_x_sources": [],
            },
        )
        active = [h for h in cir.hypotheses if h.status == "ACTIVE"]
        self.assertGreaterEqual(len(active), 2)
        self.assertEqual(cir.status, "AMBIGUOUS")

    def test_phase9_report_includes_competition_field(self) -> None:
        report = {
            "diagnosed_mode": "capture_x_mismatch",
            "admission_statuses": [],
            "capture_x_mismatch_analysis": {
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
                "affected_scan_cells": ["q0"],
                "root_x_sources": [{"signal": "async_pi", "category": "PRIMARY_INPUT_X"}],
                "alternative_x_sources": ["other_pi"],
            },
            "failure_coordinates": {},
            "on_demand_slicing_metrics": {"static_inverse_mappings": []},
        }
        # Empty flog → vacuous atoms, but competition still recorded on report
        MultiFaultDiagnosisSolver.diagnose_from_report_context(report=report)
        self.assertIn("hypothesis_competition", report)
        self.assertGreaterEqual(len(report["hypothesis_competition"]["hypotheses"]), 2)

    def test_intervention_plan_carries_event_window(self) -> None:
        ir = CanonicalScanIR(module="dut")
        ir.scan_chains["c0"] = CanonicalScanChain(
            "c0", "si", "so", [CanonicalScanCell("c0", i, f"u/c{i}", f"q{i}") for i in range(8)]
        )
        plan = build_intervention_plan_from_diagnosis(
            diagnosed_mode="capture_x_mismatch",
            scan_ir=ir,
            root_x_signals=["async_pi"],
            event_window=(12, 12),
        )
        self.assertEqual(plan.event_window_start, 12)
        self.assertEqual(plan.event_window_end, 12)

    def test_event_window_force_block_emitted(self) -> None:
        ir = CanonicalScanIR(module="dut")
        ir.shift_clock = "clk"
        ir.scan_enable_signal = "scan_en"
        ir.scan_enable_active_val = 1
        ir.test_mode_constraints["rst_n"] = 1
        ir.scan_chains["c0"] = CanonicalScanChain(
            "c0", "si", "so", [CanonicalScanCell("c0", 0, "u/q0", "q0")]
        )
        plan = InterventionPlan(
            plan_id="t",
            diagnosed_mode="capture_x_mismatch",
            target_type="PRIMARY_INPUT",
            target_objects=["async_pi"],
            event_window_start=5,
            event_window_end=5,
            full_unmasked_compare_scope=8,
            healthy_values={"async_pi": 1},
            status="READY",
        )
        req = ReplayRequest(
            diagnosed_mode="capture_x_mismatch",
            output_dir=Path("."),
            scenario_tag="evt_win",
            root_x_signals=["async_pi"],
            scan_ir=ir,
            intervention_plan=plan,
        )
        tb = (
            "module tb;\n"
            "  reg clk, scan_en, rst_n;\n"
            "  wire async_pi;\n"
            "  dut uut();\n"
            "endmodule\n"
        )
        block = DesignReplayEngine._event_window_force_block(req, tb, "tb", "uut")
        # Protocol-phase gate: SE inactive (+ rst inactive), not raw t=0 cycle counter.
        self.assertIn("scan_en", block)
        self.assertIn("!== 1'b1", block)
        self.assertIn("force", block)
        self.assertIn("1'b1", block)
        self.assertNotIn("tp_replay_cyc", block)
        xbound = DesignReplayEngine._x_bound_protocol_block(req, tb, "tb", "uut")
        self.assertIn("scan_en", xbound)
        self.assertIn("force", xbound)

    def test_event_window_reset_synced_fallback_without_se(self) -> None:
        ir = CanonicalScanIR(module="dut")
        ir.shift_clock = "clk"
        ir.test_mode_constraints["rst_n"] = 1
        plan = InterventionPlan(
            plan_id="t2",
            diagnosed_mode="capture_x_mismatch",
            target_type="PRIMARY_INPUT",
            target_objects=["async_pi"],
            event_window_start=5,
            event_window_end=5,
            full_unmasked_compare_scope=8,
            healthy_values={"async_pi": 0},
            status="READY",
        )
        req = ReplayRequest(
            diagnosed_mode="capture_x_mismatch",
            output_dir=Path("."),
            scenario_tag="evt_fallback",
            root_x_signals=["async_pi"],
            scan_ir=ir,
            intervention_plan=plan,
        )
        tb = (
            "module tb;\n"
            "  reg clk, rst_n;\n"
            "  wire async_pi;\n"
            "  dut uut();\n"
            "endmodule\n"
        )
        block = DesignReplayEngine._event_window_force_block(req, tb, "tb", "uut")
        self.assertIn("tp_replay_cyc", block)
        self.assertIn("tp_replay_armed", block)
        self.assertIn("wait (tb.rst_n === 1'b1)", block)
        self.assertIn("tp_replay_cyc >= 5", block)


if __name__ == "__main__":
    unittest.main()
