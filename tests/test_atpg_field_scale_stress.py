"""
Field-scale stress: ~100k scan cells + logical-GB waveform streaming.

Synthetic (no EDA license). Declares 100k VCD signals; timeline is sparse.
Asserts COI×window footprint stays under ResourceBudget 100k tier while a
full-materialization estimate exceeds 1 GB.
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional, Sequence

from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from engine.atpg.resource_budget import ResourceBudget, _rss_mb


def _write_scale_vcd_streaming(
    path: Path,
    *,
    n_scan: int,
    n_cycles: int,
    active_q: Sequence[int],
    inject_at: int = -1,
) -> dict:
    """
    Stream-write a large-header VCD without holding the whole file in RAM.

    Declares `n_scan` q* vars (field-scale header). Dumpvars + value changes
    only for clk/controls + `active_q` (sparse body).
    """
    active = sorted({int(i) for i in active_q if 0 <= int(i) < n_scan})
    t0 = time.perf_counter()
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("$timescale 1ns $end\n")
        fh.write("$scope module tb $end\n")
        fh.write("$scope module dut $end\n")
        fh.write("$var wire 1 ! clk_i $end\n")
        fh.write("$var wire 1 \" scan_enable_1 $end\n")
        fh.write("$var wire 1 # scan_in_1 $end\n")
        fh.write("$var wire 1 $ scan_out_1 $end\n")
        for i in range(n_scan):
            fh.write(f"$var wire 1 s{i} q{i} $end\n")
        fh.write("$upscope $end\n$upscope $end\n$enddefinitions $end\n")
        fh.write("$dumpvars\n")
        fh.write("0!\n1\"\n0#\n0$\n")
        for i in active:
            fh.write(f"0s{i}\n")
        fh.write("$end\n")
        t = 0
        for cyc in range(n_cycles):
            t += 5
            fh.write(f"#{t}\n0!\n")
            t += 5
            fh.write(f"#{t}\n1!\n")
            fh.write(f"{1 if (cyc % 2) else 0}$\n")
            if inject_at == cyc and active:
                fh.write(f"1s{active[0]}\n")
            elif cyc > 0 and len(active) > 1:
                fh.write(f"{cyc % 2}s{active[1]}\n")
    wall_ms = (time.perf_counter() - t0) * 1000.0
    size_mb = path.stat().st_size / (1024.0 * 1024.0)
    return {
        "write_wall_ms": wall_ms,
        "file_size_mb": size_mb,
        "n_scan_declared": n_scan,
        "n_cycles": n_cycles,
        "n_active_q": len(active),
    }


def _fake_ir(n: int, targets: Optional[List[int]] = None):
    cells = []
    for i in range(n):
        cells.append(
            SimpleNamespace(
                rtl_signal=f"q{i}",
                se_signal="scan_enable_1",
                async_reset_signal="rst_ni",
                clock_domain="clk_i",
                chain_id="chain_0",
                cell_index=i,
            )
        )
    ch = SimpleNamespace(
        chain_id="chain_0",
        cells=cells,
        scan_in_port="scan_in_1",
        scan_out_port="scan_out_1",
        is_internal_compressed_chain=False,
    )
    ir = SimpleNamespace(
        shift_clock="clk_i",
        capture_clock="clk_i",
        scan_enable_signal="scan_enable_1",
        test_mode_constraints={},
        known_x_sources=[],
        compression_network={},
        scan_chains={"chain_0": ch},
        failure_log_records=[],
    )
    mapped = [cells[i] for i in (targets or [])]
    return ir, mapped


class TestFieldScale100kGbWave(unittest.TestCase):
    """100k-cell declared VCD + logical ≥1GB full-snapshot estimate."""

    N_CELLS = 100_000
    N_CYCLES = 2_048
    CENTER = 1_024
    TARGET = 50_000

    def test_100k_streaming_under_budget_logical_gb(self) -> None:
        budget = ResourceBudget.for_scan_cells(self.N_CELLS)
        self.assertEqual(budget.scale_tier, "100k")

        logical_full_mb = ResourceBudget.estimate_snapshot_memory_mb(
            self.N_CELLS, self.N_CYCLES
        )
        self.assertGreaterEqual(
            logical_full_mb,
            1024.0,
            msg=f"full materialization should be ≥1GB, got {logical_full_mb:.1f}MB",
        )

        ir, mapped = _fake_ir(self.N_CELLS, targets=[self.TARGET])
        parsed = SimpleNamespace(assigns={}, seq_updates={})
        coi, mode, _aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=mapped,  # type: ignore[arg-type]
            neighbor_radius=budget.neighbor_radius,
            max_coi_signals=budget.max_coi_signals,
            expand_fanin=False,
        )
        self.assertEqual(mode, "target_neighborhood")
        self.assertLessEqual(len(coi), budget.max_coi_signals)

        active_q = [
            int(s[1:])
            for s in coi
            if s.startswith("q") and s[1:].isdigit()
        ]
        rss_before = _rss_mb()
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "field_100k.vcd"
            meta = _write_scale_vcd_streaming(
                vcd,
                n_scan=self.N_CELLS,
                n_cycles=self.N_CYCLES,
                active_q=active_q,
                inject_at=self.CENTER,
            )
            t0 = time.perf_counter()
            snaps, _x, metrics = OnDemandWaveSlicer.stream_vcd_window_for_coi(
                vcd_path=vcd,
                coi_whitelist=coi,
                clock_names=("clk_i",),
                center_cycle=self.CENTER,
                window_radius=budget.window_radius,
                clock_edge="posedge",
                scale_tier=budget.scale_tier,
                neighbor_radius=budget.neighbor_radius,
                coi_mode=mode,
            )
            stream_ms = (time.perf_counter() - t0) * 1000.0
            rss_after = _rss_mb()

        self.assertTrue(metrics.early_terminated_after_window)
        self.assertLessEqual(
            metrics.retained_window_cycles,
            2 * budget.window_radius + 3,
        )
        self.assertLess(
            metrics.estimated_snapshot_mb,
            float(budget.peak_memory_mb or 0.0),
        )
        self.assertLess(metrics.estimated_snapshot_mb, 64.0)
        self.assertTrue(snaps)
        self.assertGreater(metrics.signal_pruning_ratio, 0.9)
        # Header declares 100k vars; file body stays sparse (well under 1GB on disk).
        self.assertLess(meta["file_size_mb"], 512.0)
        # Streaming wall should finish in minutes on CI laptops (soft gate).
        wall_cap = float(budget.wall_timeout_ms or 900_000)
        self.assertLess(stream_ms, min(wall_cap, 180_000.0))
        # RSS growth soft check when platform reports memory.
        if rss_before > 0 and rss_after > 0:
            growth = rss_after - rss_before
            self.assertLess(
                growth,
                float(budget.peak_memory_mb or 6144.0),
                msg=f"RSS grew {growth:.1f}MB (before={rss_before:.1f})",
            )

        report = {
            "synthetic": True,
            "n_cells": self.N_CELLS,
            "logical_full_snapshot_mb": round(logical_full_mb, 1),
            "retained_snapshot_mb": metrics.estimated_snapshot_mb,
            "file_size_mb": round(meta["file_size_mb"], 3),
            "stream_ms": round(stream_ms, 1),
            "write_ms": round(meta["write_wall_ms"], 1),
            "early_terminated": metrics.early_terminated_after_window,
            "coi_signals": len(coi),
            "total_vcd_signals": metrics.total_vcd_signals,
        }
        # Keep a one-line fingerprint for operators reading pytest -s.
        print(f"[field_scale_100k] {report}")


if __name__ == "__main__":
    unittest.main()
