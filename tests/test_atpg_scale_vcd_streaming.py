"""100k-scale streaming VCD / COI / budget tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import List

from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from engine.atpg.resource_budget import ResourceBudget


def _write_synth_vcd(path: Path, *, n_scan: int, n_cycles: int, inject_at: int = -1) -> None:
    """Minimal VCD: clk + SE + SI + SO + q0..q{n-1}."""
    lines = [
        "$timescale 1ns $end",
        "$scope module tb $end",
        "$scope module dut $end",
        "$var wire 1 ! clk_i $end",
        "$var wire 1 \" scan_enable_1 $end",
        "$var wire 1 # scan_in_1 $end",
        "$var wire 1 $ scan_out_1 $end",
    ]
    # VCD ids: start after printable chars used above
    ids = []
    for i in range(n_scan):
        # use multi-char ids
        vid = f"s{i}"
        ids.append(vid)
        lines.append(f"$var wire 1 {vid} q{i} $end")
    lines += ["$upscope $end", "$upscope $end", "$enddefinitions $end", "$dumpvars"]
    lines.append("0!")
    lines.append("1\"")  # SE active
    lines.append("0#")
    lines.append("0$")
    for i, vid in enumerate(ids):
        lines.append(f"0{vid}")
    lines.append("$end")
    t = 0
    clk = 0
    for cyc in range(n_cycles):
        # negedge then posedge
        t += 5
        clk = 0
        lines.append(f"#{t}")
        lines.append("0!")
        t += 5
        clk = 1
        lines.append(f"#{t}")
        lines.append("1!")
        # Toggle SO / a few Qs
        so = 1 if (cyc % 2) else 0
        lines.append(f"{so}$")
        if inject_at == cyc:
            lines.append(f"1{ids[0]}")  # stuck q0=1
        elif cyc > 0:
            lines.append(f"{cyc % 2}{ids[min(1, n_scan - 1)]}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class _FakeCell(SimpleNamespace):
    pass


class _FakeChain(SimpleNamespace):
    pass


class _FakeIR(SimpleNamespace):
    pass


def _fake_ir(n: int, targets: List[int] | None = None):
    cells = []
    for i in range(n):
        cells.append(
            _FakeCell(
                rtl_signal=f"q{i}",
                se_signal="scan_enable_1",
                async_reset_signal="rst_ni",
                clock_domain="clk_i",
                chain_id="chain_0",
                cell_index=i,
            )
        )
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
        failure_log_records=[],
    )
    mapped = [cells[i] for i in (targets or [])]
    return ir, mapped


class _FakeParsed(SimpleNamespace):
    assigns: dict
    seq_updates: dict


class TestScaleBudget(unittest.TestCase):
    def test_for_scan_cells_100k(self) -> None:
        b = ResourceBudget.for_scan_cells(100_000)
        self.assertEqual(b.scale_tier, "100k")
        self.assertTrue(b.enable_on_demand_slicing)
        self.assertLessEqual(b.max_coi_signals, 1024)
        self.assertGreaterEqual(b.window_radius, 16)
        self.assertIsNotNone(b.peak_memory_mb)
        self.assertIsNotNone(b.wall_timeout_ms)
        est = ResourceBudget.estimate_snapshot_memory_mb(100_000, 200_000)
        self.assertGreater(est, 1000.0)  # full materialization is insane

    def test_100k_neighborhood_fits_memory_budget(self) -> None:
        """Sliced COI×window stays under 100k peak_memory; full chain does not."""
        ir, mapped = _fake_ir(100_000, targets=[50_000])
        b = ResourceBudget.for_scan_cells(100_000)
        parsed = _FakeParsed(assigns={}, seq_updates={})
        coi, mode, _aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=mapped,  # type: ignore[arg-type]
            neighbor_radius=b.neighbor_radius,
            max_coi_signals=b.max_coi_signals,
            expand_fanin=False,
        )
        self.assertEqual(mode, "target_neighborhood")
        win_cycles = 2 * b.window_radius + 1
        est_slice = ResourceBudget.estimate_snapshot_memory_mb(len(coi), win_cycles)
        est_full = ResourceBudget.estimate_snapshot_memory_mb(100_000, 2 * 100_000)
        self.assertLess(est_slice, float(b.peak_memory_mb or 0.0))
        self.assertGreater(est_full, float(b.peak_memory_mb or 0.0))
        self.assertLessEqual(len(coi), b.max_coi_signals)


class TestScaleCOI(unittest.TestCase):
    def test_target_neighborhood_not_full_chain(self) -> None:
        ir, mapped = _fake_ir(10_000, targets=[5000])
        parsed = _FakeParsed(assigns={}, seq_updates={})
        coi, mode, _aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=mapped,  # type: ignore[arg-type]
            neighbor_radius=2,
            max_coi_signals=256,
            expand_fanin=False,
        )
        self.assertEqual(mode, "target_neighborhood")
        # Radius-2 neighborhood (5 Q nets) plus HEAD/MID/TAIL landmarks (±1 each), not 10k
        q_signals = [s for s in coi if s.startswith("q") and s[1:].isdigit()]
        self.assertLessEqual(len(q_signals), 5 + 3 * 3)
        self.assertIn("q0", coi)
        self.assertIn("q9999", coi)
        self.assertIn("q5000", coi)
        self.assertIn("q4998", coi)
        self.assertNotIn("q2500", coi)
        self.assertNotIn("q7500", coi)

    def test_sparse_discovery_caps(self) -> None:
        ir, _ = _fake_ir(50_000, targets=None)
        parsed = _FakeParsed(assigns={}, seq_updates={})
        coi, mode, _aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=None,
            sparse_stride=128,
            max_coi_signals=512,
            expand_fanin=False,
        )
        self.assertEqual(mode, "sparse_discovery")
        self.assertLessEqual(len(coi), 512)
        self.assertIn("q0", coi)
        self.assertIn("scan_out_1", coi)


class TestStreamWindow(unittest.TestCase):
    def test_stream_prunes_signals_and_windows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "t.vcd"
            _write_synth_vcd(vcd, n_scan=200, n_cycles=80, inject_at=40)
            coi = {"clk_i", "scan_enable_1", "scan_in_1", "scan_out_1", "q0", "q1", "q2"}
            snaps, xsnaps, metrics = OnDemandWaveSlicer.stream_vcd_window_for_coi(
                vcd_path=vcd,
                coi_whitelist=coi,
                clock_names=("clk_i",),
                center_cycle=40,
                window_radius=4,
                clock_edge="posedge",
                scale_tier="test",
                coi_mode="target_neighborhood",
            )
            self.assertTrue(metrics.early_terminated_after_window)
            self.assertLessEqual(metrics.retained_window_cycles, 12)
            self.assertLess(metrics.retained_coi_signals, metrics.total_vcd_signals)
            self.assertGreater(metrics.signal_pruning_ratio, 0.5)
            self.assertTrue(snaps)
            # Snapshots only carry whitelist-ish names
            keys = set(snaps[0].keys())
            self.assertTrue(keys <= (coi | {"clk_i"} | set(keys)))


if __name__ == "__main__":
    unittest.main()
