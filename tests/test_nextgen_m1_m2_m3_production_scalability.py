"""
Next-Gen Production Scalability & Reliability Verification Suite
(`tests/test_nextgen_m1_m2_m3_production_scalability.py`).

Verifies:
  1. Stateful DFT hardware primitives in `DFTWeaver`:
     - Stateful OCC FSM (2-stage synchronizer + pulse counter + negative-level glitch-free latch)
     - Stateful EDT LFSR / Ring-Generator phase-shifter decompressor
     - Stateful IEEE 1500 WIR/WBY shift-update registers & SSN parallel TDM bus pipeline
  2. Milestone M1 (`PatternForge`):
     - `GateConeDAG` bridging `GateLibertyCompiler` on real OpenTitan `rv_timer` SKY130 netlist
     - 64-bit word-parallel 3-valued Kleene simulation (`BitParallelKleeneSim`)
     - Local COI Z3 Miter SAT-ATPG (`solve_gate_fault_in_coi`)
  3. Milestone M2 (`SpecProof`):
     - Streaming COI-filtered SDF parser (`SdfTimingGraph.parse_streaming_for_coi`) pruning non-COI cells
     - Multi-hop COI arrival bound propagation (`propagate_coi_arrival_bounds`)
     - Extensible `DOMAIN_PLUGIN_REGISTRY` & isolated plugin execution
  4. Milestone M3 (`SpecProof` + `Bug Arena`):
     - `TIMING_VIOLATION` L4 candidate explanation in `MultiFaultJointDiagnosis`
     - `IterativeFaultPeeler` residual multi-fault task extraction
     - `MetamorphicOracle` observability monotonicity & obfuscation alpha-invariance
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from bug_arena import MetamorphicOracle
from dft_weaver import (
    DFTWeaverEngine,
    DFTWeaverRecipe,
    FabricShellConfig,
    OCCControllerConfig,
    SSHNodeConfig,
    SpatialCompactorConfig,
)
from engine.atpg.coi_dynamic_timing import COIDynamicTimingEngine, SdfTimingGraph
from engine.atpg.domain_plugins import (
    DOMAIN_PLUGIN_REGISTRY,
    PluginContext,
    run_registered_plugins,
)
from engine.atpg.multi_fault_diagnosis import (
    FailureAtom,
    IterativeFaultPeeler,
    MultiFaultDiagnosisSolver,
)
from frontend_passes.verilog_parser import (
    BinOpNode,
    IdentNode,
    UnaryOpNode,
)
from pattern_forge.gate_cone_atpg import (
    BitParallelKleeneSim,
    FlopCOICone,
    GateConeDAG,
    solve_gate_fault_in_coi,
)


ROOT = Path(__file__).resolve().parents[1]
RV_TIMER_NET = ROOT / "artifacts" / "cross_ip_rv_timer_out" / "dft" / "rv_timer_scan_clean.v"
SKY130_LIB = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "sky130_fd_sc_hd__tt_025C_1v80.lib"


class TestNextGenM1M2M3ProductionScalability(unittest.TestCase):
    def test_01_stateful_occ_lfsr_1500_ssn_hardware_emission(self) -> None:
        """Verifies stateful OCC FSM, LFSR decompressor, 1500 WIR/WBY, and SSN TDM bus RTL."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Stateful OCC + LFSR Phase-Shifter + Stateful SSN TDM Bus
            rec_ssn = DFTWeaverRecipe(
                module_name="stateful_soc_ssn_top",
                num_chains=4,
                cells_per_chain=4,
                occ_controllers=[
                    OCCControllerConfig(
                        occ_id="u_occ_0",
                        clock_domain="clk_i",
                        fast_clock_pin="pll_fast_clk",
                        slow_clock_pin="clk_i",
                        clock_out_net="occ_clk_out",
                        expected_capture_pulses=2,
                        use_stateful_fsm=True,
                    )
                ],
                spatial_compactor=SpatialCompactorConfig(
                    enabled=True,
                    decompressor_type="LFSR_PHASE_SHIFTER",
                    lfsr_width=6,
                    lfsr_taps=[0, 5],
                    tail_pipeline_stages=1,
                ),
                fabric_shell=FabricShellConfig(
                    enabled=True,
                    fabric_type="SSN_PACKET_FABRIC",
                    bus_width=4,
                    ssh_nodes=[SSHNodeConfig(ssh_id="ssh_core0")],
                    use_stateful_fabric=True,
                ),
            )
            b_ssn = DFTWeaverEngine.weave_and_export(rec_ssn, root / "ssn")
            v_ssn = b_ssn.netlist_path.read_text(encoding="utf-8")
            for token in (
                "u_occ_0_se_sync0_q",
                "u_occ_0_pulse_cnt_q",
                "u_occ_0_fast_en_lat_q",
                "reg [5:0] edt_lfsr_q;",
                "reg [3:0] ssn_bus_pipe_q;",
                "reg [3:0] ssn_tdm_slot_cnt_q;",
                "ssn_bus_in_0",
                "ssn_bus_out_3",
            ):
                self.assertIn(token, v_ssn, f"missing stateful RTL token: {token}")

            # 2) Stateful IEEE 1500 WIR/WBY
            rec_1500 = DFTWeaverRecipe(
                module_name="stateful_1500_top",
                num_chains=2,
                cells_per_chain=4,
                fabric_shell=FabricShellConfig(
                    enabled=True,
                    fabric_type="IEEE_1500_WRAPPER",
                    use_stateful_fabric=True,
                ),
            )
            b_1500 = DFTWeaverEngine.weave_and_export(rec_1500, root / "w1500")
            v_1500 = b_1500.netlist_path.read_text(encoding="utf-8")
            for token in ("wir_shift_q", "wir_update_q", "wby_reg_q", "wso_bypass"):
                self.assertIn(token, v_1500)

    def test_02_m1_bit_parallel_kleene_sim_and_coi_sat_atpg(self) -> None:
        """Verifies 64-bit Kleene dual-rail bitmask sim and local COI Z3 SAT-ATPG."""
        # Cone: n1 = a & b; d_out = ~(n1 | c)
        cone = FlopCOICone(
            target_q_signal="q_obs",
            target_d_expr=UnaryOpNode("~", BinOpNode("|", IdentNode("n1"), IdentNode("c"))),
            internal_nodes=[("n1", BinOpNode("&", IdentNode("a"), IdentNode("b")))],
            leaf_inputs=["a", "b", "c"],
        )
        # Lane 0: a=0, b=X, c=0 -> a&b = 0 (0 kills X!), ~(0|0) = 1
        # Lane 1: a=1, b=X, c=0 -> a&b = X, ~(X|0) = X
        # Lane 2: a=1, b=X, c=1 -> a&b = X, ~(X|1) = 0 (1 kills X in OR!)
        v_out, x_out = BitParallelKleeneSim.eval_cone_parallel(
            cone,
            input_val_masks={"a": 0b110, "b": 0b000, "c": 0b100},
            input_x_masks={"a": 0b000, "b": 0b111, "c": 0b000},
            width=3,
        )
        self.assertEqual((v_out & 1, x_out & 1), (1, 0))  # Lane 0 = 1
        self.assertEqual(((v_out >> 1) & 1, (x_out >> 1) & 1), (0, 1))  # Lane 1 = X
        self.assertEqual(((v_out >> 2) & 1, (x_out >> 2) & 1), (0, 0))  # Lane 2 = 0

        # Local COI Z3 Miter SAT-ATPG for n1 stuck-at-0 (requires a=1, b=1, c=0)
        sol = solve_gate_fault_in_coi(cone, fault_net="n1", stuck_val=0)
        self.assertTrue(sol.sat)
        self.assertEqual(sol.leaf_assignment["a"], 1)
        self.assertEqual(sol.leaf_assignment["b"], 1)
        self.assertEqual(sol.leaf_assignment["c"], 0)
        self.assertNotEqual(sol.good_val, sol.faulty_val)

        # Real OpenTitan rv_timer SKY130 gate netlist cone extraction (if artifacts present)
        if RV_TIMER_NET.exists() and SKY130_LIB.exists():
            dag = GateConeDAG.from_gate_netlist(RV_TIMER_NET, liberty_path=SKY130_LIB)
            self.assertGreater(len(dag.comb_expr_by_net), 100)
            self.assertGreater(len(dag.flop_q_signals), 100)
            non_trivial = None
            for q_sig in sorted(dag.flop_d_expr_by_q.keys()):
                c_rv = dag.extract_flop_coi(q_sig, max_depth=8, max_nodes=64)
                if c_rv is not None and len(c_rv.internal_nodes) >= 1:
                    non_trivial = c_rv
                    break
            self.assertIsNotNone(non_trivial)

    def test_03_m2_streaming_coi_sdf_multihop_and_domain_plugins(self) -> None:
        """Verifies streaming COI SDF pruning, multi-hop delay bounds, and DomainSolverPlugin registry."""
        # Build a synthetic 200-cell SDF where only 2 cells belong to COI
        cell_blocks = [
            "(DELAYFILE",
            '  (SDFVERSION "3.0")',
            "  (TIMESCALE 1ns)",
            "  (CELL",
            '    (CELLTYPE "chip")',
            "    (INSTANCE)",
            "    (DELAY (ABSOLUTE",
            "      (INTERCONNECT n0 u_coi/g1/A (0.100:0.100:0.100))",
            "      (INTERCONNECT n1 u_coi/ff1/D (0.150:0.150:0.150))",
            "      (INTERCONNECT n_noise u_noise_99/A (0.999:0.999:0.999))",
            "    ))",
            "  )",
            "  (CELL",
            '    (CELLTYPE "sky130_fd_sc_hd__buf_1")',
            "    (INSTANCE u_coi/g1)",
            "    (DELAY (ABSOLUTE (IOPATH A X (0.200:0.250:0.300) (0.350:0.400:0.450))))",
            "  )",
            "  (CELL",
            '    (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1")',
            "    (INSTANCE u_coi/ff1)",
            "    (TIMINGCHECK (HOLD D (posedge CLK) (0.400:0.400:0.400)))",
            "  )",
        ]
        for i in range(150):
            cell_blocks.append(
                f'  (CELL (CELLTYPE "sky130_fd_sc_hd__inv_1") (INSTANCE u_noise_{i}) '
                f"(DELAY (ABSOLUTE (IOPATH A Y (0.1:0.1:0.1)))))"
            )
        cell_blocks.append(")")

        with tempfile.TemporaryDirectory() as tmp:
            sdf_p = Path(tmp) / "big.sdf"
            sdf_p.write_text("\n".join(cell_blocks) + "\n", encoding="utf-8")
            g = SdfTimingGraph.parse_streaming_for_coi(sdf_p, ["u_coi/g1", "u_coi/ff1"])
            self.assertTrue(g.streaming_coi_filtered)
            self.assertEqual(g.skipped_non_coi_cells, 150)
            self.assertEqual(len(g.timing_checks), 1)
            self.assertEqual(len(g.interconnects), 2)

            # Multi-hop arrival bound propagation: anchor=10.0 + ic(0.10) + io([0.25, 0.40]) + final_ic(0.15) = [10.50, 10.65]
            t_min, t_max = COIDynamicTimingEngine.propagate_coi_arrival_bounds(
                g,
                anchor_time_ns=10.0,
                path_hops=[("u_coi/g1", "A", "X")],
                dst_instance="u_coi/ff1",
                dst_pin="D",
            )
            self.assertAlmostEqual(t_min, 10.50, places=4)
            self.assertAlmostEqual(t_max, 10.65, places=4)

        # Domain plugin registry check
        self.assertIn("dynamic_timing_coi", DOMAIN_PLUGIN_REGISTRY)
        self.assertIn("shift_broken_sat", DOMAIN_PLUGIN_REGISTRY)
        ctx = PluginContext(
            mode="shift_broken",
            report={
                "clock_timing_analysis": {
                    "detected": True,
                    "status": "LOCAL_CAUSE_PROVEN",
                    "dynamic_timing_proof": {"proven": True, "dynamic_sensitized": True},
                }
            },
        )
        p_res = run_registered_plugins(ctx)
        self.assertTrue(any(r.plugin_id == "dynamic_timing_coi" and r.detected for r in p_res))

    def test_04_m3_timing_l4_coverage_fault_peeling_and_metamorphic_oracle(self) -> None:
        """Verifies TIMING_VIOLATION L4 coverage, IterativeFaultPeeler, and MetamorphicOracle."""
        atoms = [
            FailureAtom(failure_id="f0", chain_or_channel="chain_0", shift_cycle=2, mapped_cell_index=1),
            FailureAtom(failure_id="f1", chain_or_channel="chain_0", shift_cycle=1, mapped_cell_index=2),
            FailureAtom(failure_id="f2", chain_or_channel="chain_1", shift_cycle=3, mapped_cell_index=0),
        ]
        t_cand = MultiFaultDiagnosisSolver.build_timing_candidate_explanation(
            atoms=atoms,
            clock_timing_analysis={
                "fault_kind": "SETUP_HOLD",
                "clock_net": "clk_i",
                "dynamic_timing_proof": {
                    "proven": True,
                    "dynamic_sensitized": True,
                    "violation_kind": "SETUP_HOLD",
                    "sub_kind": "HOLD",
                    "target_instance": "u_core/c0_cell1_ff",
                    "slack_ns": -0.30,
                },
            },
            chain_id="chain_0",
            broken_cell_index=1,
        )
        self.assertEqual(t_cand.kind, "TIMING_VIOLATION")
        self.assertEqual(set(t_cand.verified_failure_ids), {"f0", "f1"})

        # IterativeFaultPeeler extracts unexplained chain_1 atom `f2` as secondary task!
        tasks = IterativeFaultPeeler.peel_residual_tasks(atoms, t_cand.verified_failure_ids)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].chain_or_channel, "chain_1")
        self.assertEqual(tasks[0].residual_failure_ids, ["f2"])

        # MetamorphicOracle: observability monotonicity
        v_mono_ok = MetamorphicOracle.check_observability_monotonicity(
            {"evidence_grade_level": 4}, {"evidence_grade_level": 2}
        )
        self.assertTrue(v_mono_ok.passed)
        v_mono_bad = MetamorphicOracle.check_observability_monotonicity(
            {"evidence_grade_level": 2}, {"evidence_grade_level": 4}
        )
        self.assertFalse(v_mono_bad.passed)

        # MetamorphicOracle: obfuscation alpha-invariance
        v_obf, s_obf, sig_map = MetamorphicOracle.obfuscate_netlist_and_spec(
            "wire c0_cell1_q; assign c0_cell1_q = 1'b0;",
            {"scan_chains": [{"cells": [{"rtl_signal": "c0_cell1_q"}]}]},
        )
        self.assertIn("u_syn_n_0000", v_obf)
        self.assertEqual(sig_map["c0_cell1_q"], "u_syn_n_0000")
        v_inv = MetamorphicOracle.check_obfuscation_invariance(
            {
                "diagnosed_mode": "shift_broken",
                "evidence_grade_level": 3,
                "failure_coordinates": {"broken_cell_rtl_signal": "c0_cell1_q"},
            },
            {
                "diagnosed_mode": "shift_broken",
                "evidence_grade_level": 3,
                "failure_coordinates": {"broken_cell_rtl_signal": "u_syn_n_0000"},
            },
            sig_map,
        )
        self.assertTrue(v_inv.passed, v_inv.violations)


if __name__ == "__main__":
    unittest.main()
