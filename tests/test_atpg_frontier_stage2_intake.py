"""Step-2: Causal Frontier COI + Stage-2 header-aware re-slice."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import List

from engine.atpg.localize.wave_intake import (
    prepare_wave_intake,
    select_causal_frontier_targets,
    stage2_reslice_around_divergence,
)
from engine.atpg.on_demand_wave_slicer import (
    OnDemandSlicingMetrics,
    OnDemandWaveSlicer,
    StaticInverseMappingEntry,
)
from engine.atpg.resource_budget import ResourceBudget, ResourceBudgetMonitor
from engine.atpg.shift_divergence_locator import ShiftDivergenceResult


class _FakeCell(SimpleNamespace):
    pass


class _FakeChain(SimpleNamespace):
    pass


class _FakeIR(SimpleNamespace):
    pass


def _cells(n: int, *, with_path: bool = False) -> List[_FakeCell]:
    out = []
    for i in range(n):
        out.append(
            _FakeCell(
                rtl_signal=f"q{i}",
                se_signal="scan_enable_1",
                async_reset_signal="rst_ni",
                clock_domain="clk_i",
                chain_id="chain_0",
                cell_index=i,
                cell_path=f"_{100000 + i}_" if with_path else "",
                polarity="+",
                reg_bit=0,
            )
        )
    return out


class TestCausalFrontier(unittest.TestCase):
    def test_frontier_keeps_earliest_shift_cycles_not_none(self) -> None:
        cells = _cells(100)
        # Simulate cascade: many mapped cells; earliest shift_cycle → near SO (high index)
        entries = []
        mapped = []
        for sc in range(0, 80):
            idx = 99 - sc
            entries.append(
                StaticInverseMappingEntry(
                    pattern_id="p0",
                    chain_or_channel="chain_0",
                    shift_cycle=sc,
                    mapped_chain_id="chain_0",
                    mapped_cell_index=idx,
                    mapped_rtl_signal=f"q{idx}",
                    mapped_cell_path="",
                    tail_inversion_parity=0,
                    cell_level_expected="H",
                    cell_level_simulated="L",
                    mapping_status="MAPPED_OK",
                )
            )
            mapped.append(cells[idx])
        frontier = select_causal_frontier_targets(entries, mapped, max_frontier=16)
        self.assertEqual(len(frontier), 16)
        # Earliest shift_cycle=0 → cell 99 must be first
        self.assertEqual(frontier[0].cell_index, 99)
        self.assertEqual(frontier[1].cell_index, 98)
        idxs = {c.cell_index for c in frontier}
        self.assertIn(99, idxs)
        self.assertIn(98, idxs)  # prev of tail — needed for adjacent-pair locate
        self.assertNotIn(0, idxs)

    def test_prepare_wave_intake_many_mapped_uses_frontier_mode(self) -> None:
        cells = _cells(80)
        ch = _FakeChain(
            chain_id="chain_0",
            cells=cells,
            scan_in_port="scan_in_1",
            scan_out_port="scan_out_1",
            is_internal_compressed_chain=False,
        )
        # Build flog records that map to >64 cells
        from frontend_passes.canonical_atpg_ir import FailureLogRecord, ObservationIR

        flog = []
        for sc in range(0, 70):
            flog.append(
                FailureLogRecord(
                    pattern_id="u4",
                    chain_or_channel="chain_0",
                    shift_cycle=sc,
                    expected_symbol="0" if sc % 2 == 0 else "1",
                    simulated_symbol="1",
                )
            )
        ir = _FakeIR(
            module="t",
            shift_clock="clk_i",
            capture_clock="clk_i",
            scan_enable_signal="scan_enable_1",
            test_mode_constraints={},
            known_x_sources=[],
            compression_network={},
            scan_chains={"chain_0": ch},
            failure_log_records=flog,
            patterns=[],
            test_procedure={},
            protocol_ir=SimpleNamespace(test_procedure={}),
            observation_ir=ObservationIR(failure_log_records=flog),
            edt_configuration_cycles=0,
            timeline_ir=SimpleNamespace(
                _compiled_timeline_obj=None,
                unified_compare_coordinates=[],
                sampling_policy=None,
            ),
        )
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "t.vcd"
            # Dump only tail pair + clocks — what frontier COI must retain
            lines = [
                "$timescale 1ns $end",
                "$scope module tb $end",
                "$var wire 1 ! clk_i $end",
                "$var wire 1 \" scan_enable_1 $end",
                "$var wire 1 # scan_in_1 $end",
                "$var wire 1 $ scan_out_1 $end",
                "$var wire 1 a q79 $end",
                "$var wire 1 b q78 $end",
                "$var wire 1 c q0 $end",
                "$upscope $end",
                "$enddefinitions $end",
                "$dumpvars",
                "0!",
                "1\"",
                "0#",
                "0$",
                "1a",
                "0b",
                "0c",
                "$end",
            ]
            t = 0
            for _ in range(12):
                t += 5
                lines.append(f"#{t}")
                lines.append("0!")
                t += 5
                lines.append(f"#{t}")
                lines.append("1!")
            vcd.write_text("\n".join(lines) + "\n", encoding="utf-8")

            budget = ResourceBudget.from_mapping(
                {
                    "enable_on_demand_slicing": True,
                    "max_coi_signals": 256,
                    "neighbor_radius": 2,
                    "window_radius": 8,
                    "sparse_stride": 58,
                }
            )
            monitor = ResourceBudgetMonitor(budget)
            parsed = SimpleNamespace(assigns={}, seq_updates={}, module_name="t")
            wave = prepare_wave_intake(
                ir=ir,
                parsed=parsed,
                vcd_path=vcd,
                budget=budget,
                monitor=monitor,
                enable_on_demand_slicing=True,
                center_cycle=None,
                window_radius=8,
                sample_edge="posedge",
            )
            self.assertIsNotNone(wave.slicing_metrics)
            self.assertEqual(wave.slicing_metrics.coi_mode, "frontier_neighborhood")
            self.assertGreater(wave.slicing_metrics.frontier_target_count, 0)
            self.assertGreaterEqual(wave.slicing_metrics.frontier_target_count, 1)
            # Tail + prev must be in snaps (not sparse-dropped)
            self.assertTrue(any("q79" in s for s in wave.val_snaps))
            self.assertTrue(any("q78" in s for s in wave.val_snaps))


class TestStage2Reslice(unittest.TestCase):
    def test_stage2_recovers_coi_pruned_prev(self) -> None:
        cells = _cells(5, with_path=True)
        ch = _FakeChain(
            chain_id="chain_0",
            cells=cells,
            scan_in_port="scan_in_1",
            scan_out_port="scan_out_1",
            is_internal_compressed_chain=False,
        )
        ir = _FakeIR(
            shift_clock="clk_i",
            capture_clock="clk_i",
            scan_enable_signal="scan_enable_1",
            test_mode_constraints={},
            known_x_sources=[],
            compression_network={},
            scan_chains={"chain_0": ch},
        )
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "s2.vcd"
            vcd.write_text(
                "\n".join(
                    [
                        "$timescale 1ns $end",
                        "$scope module tb $end",
                        "$scope module dut $end",
                        "$var wire 1 ! clk_i $end",
                        "$var wire 1 a q4 $end",
                        "$var wire 1 b q3 $end",
                        "$upscope $end",
                        "$upscope $end",
                        "$enddefinitions $end",
                        "$dumpvars",
                        "0!",
                        "1a",
                        "0b",
                        "$end",
                        "#10",
                        "1!",
                        "#20",
                        "0!",
                        "#30",
                        "1!",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # Stage-1 snaps only have q4 (prev q3 pruned)
            metrics = OnDemandSlicingMetrics(
                enabled=True,
                vcd_header_available_signals=OnDemandWaveSlicer.scan_vcd_header_signal_names(vcd),
                coi_mode="sparse_discovery",
            )
            self.assertIn("q3", metrics.vcd_header_available_signals)
            self.assertIn("q4", metrics.vcd_header_available_signals)
            div = ShiftDivergenceResult(
                detected_failure=True,
                phase="SHIFT_LOAD_UNLOAD",
                pattern_id="p0",
                chain_id="chain_0",
                first_fail_cycle=1,
                broken_cell_index=4,
                broken_cell_rtl_signal="q4",
                broken_cell_hier_path=cells[4].cell_path,
                expected_symbol="L",
                simulated_symbol="H",
                missing_waveform_signals=["q3"],
            )
            budget = ResourceBudget.from_mapping(
                {"max_coi_signals": 128, "neighbor_radius": 2, "window_radius": 4}
            )
            parsed = SimpleNamespace(assigns={}, seq_updates={})
            val2, _x2, m2, did = stage2_reslice_around_divergence(
                ir=ir,
                parsed=parsed,
                vcd_path=vcd,
                val_snaps=[{"q4": 1, "clk_i": 1}],
                xmask_snaps=[{"q4": 0, "clk_i": 0}],
                slicing_metrics=metrics,
                budget=budget,
                div=div,
                sample_edge="posedge",
                center_cycle=0,
                window_radius=4,
            )
            self.assertTrue(did)
            self.assertTrue(m2.stage2_reslice_triggered)
            self.assertIn("q3", m2.coi_pruned_needed_signals)
            self.assertTrue(any("q3" in s for s in val2))
            self.assertTrue(any("q4" in s for s in val2))

    def test_stage2_marks_physical_missing(self) -> None:
        cells = _cells(3)
        ch = _FakeChain(
            chain_id="chain_0",
            cells=cells,
            scan_in_port="scan_in_1",
            scan_out_port="scan_out_1",
            is_internal_compressed_chain=False,
        )
        ir = _FakeIR(
            shift_clock="clk_i",
            capture_clock="clk_i",
            scan_enable_signal="scan_enable_1",
            test_mode_constraints={},
            known_x_sources=[],
            compression_network={},
            scan_chains={"chain_0": ch},
        )
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "phys.vcd"
            vcd.write_text(
                "\n".join(
                    [
                        "$timescale 1ns $end",
                        "$scope module tb $end",
                        "$var wire 1 ! clk_i $end",
                        "$var wire 1 a q2 $end",
                        # q1 intentionally absent from file
                        "$upscope $end",
                        "$enddefinitions $end",
                        "$dumpvars",
                        "0!",
                        "1a",
                        "$end",
                        "#10",
                        "1!",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            metrics = OnDemandSlicingMetrics(
                vcd_header_available_signals=OnDemandWaveSlicer.scan_vcd_header_signal_names(vcd),
            )
            div = ShiftDivergenceResult(
                detected_failure=True,
                phase="SHIFT_LOAD_UNLOAD",
                pattern_id="p0",
                chain_id="chain_0",
                first_fail_cycle=0,
                broken_cell_index=2,
                broken_cell_rtl_signal="q2",
                expected_symbol="L",
                simulated_symbol="H",
            )
            budget = ResourceBudget.from_mapping({"max_coi_signals": 64, "neighbor_radius": 1})
            val2, _x2, m2, did = stage2_reslice_around_divergence(
                ir=ir,
                parsed=SimpleNamespace(assigns={}, seq_updates={}),
                vcd_path=vcd,
                val_snaps=[{"q2": 1}],
                xmask_snaps=[{"q2": 0}],
                slicing_metrics=metrics,
                budget=budget,
                div=div,
                sample_edge="posedge",
                center_cycle=0,
                window_radius=2,
            )
            self.assertFalse(did)
            self.assertIn("q1", m2.physically_missing_signals)
            self.assertEqual(val2, [{"q2": 1}])


if __name__ == "__main__":
    unittest.main()
