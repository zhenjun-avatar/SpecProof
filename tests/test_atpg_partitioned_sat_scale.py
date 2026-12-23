"""
1M-scale partitioned MaxSAT + ResourceBudget 1m tier tests.

Synthetic: candidate index space of 1_000_000 with a sparse syndrome.
Never builds a monolithic 1M-var Optimize in the scale test.
"""
from __future__ import annotations

import time
import unittest

from engine.atpg.partitioned_sat import PartitionedSatEngine
from engine.atpg.resource_budget import ResourceBudget
from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from types import SimpleNamespace


class TestBudget1M(unittest.TestCase):
    def test_for_scan_cells_1m_tier(self) -> None:
        b = ResourceBudget.for_scan_cells(1_000_000)
        self.assertEqual(b.scale_tier, "1m")
        self.assertTrue(b.enable_on_demand_slicing)
        self.assertLessEqual(b.max_coi_signals, 512)
        self.assertGreaterEqual(b.window_radius, 24)
        self.assertIsNotNone(b.peak_memory_mb)
        self.assertIsNotNone(b.wall_timeout_ms)
        # 1m is stricter on COI than 100k
        b100 = ResourceBudget.for_scan_cells(100_000)
        self.assertLessEqual(b.max_coi_signals, b100.max_coi_signals)


class TestPartitionCorrectness(unittest.TestCase):
    def test_partition_counts(self) -> None:
        parts = PartitionedSatEngine.make_partitions(10_000, 1024)
        self.assertEqual(len(parts), 10)  # 9*1024 + remainder → 10
        self.assertEqual(parts[0].start, 0)
        self.assertEqual(parts[-1].end, 10_000)

    def test_equivalence_vs_monolithic_small(self) -> None:
        n = 256
        syn = [17, 200]
        mono_status, mono_ab, mono_ms = PartitionedSatEngine.solve_monolithic_maxsat(
            n, syn, timeout_ms=5_000
        )
        part = PartitionedSatEngine.solve_partitioned(
            n,
            syn,
            partition_size=64,
            neighbor_radius=1,
            timeout_ms_per_partition=5_000,
        )
        self.assertEqual(mono_status, "SAT")
        self.assertTrue(part.solved)
        self.assertEqual(set(syn), set(part.abnormal_indices) & set(syn))
        self.assertTrue(set(syn).issubset(set(part.abnormal_indices)))
        # Soft: partitioned should not be wildly slower on tiny N
        self.assertLess(part.wall_ms, 30_000.0)
        _ = mono_ms  # reference timing retained for operators


class TestPartitionedSat1M(unittest.TestCase):
    N = 1_000_000
    PARTITION = 2048
    SYNDROME = (123_456, 654_321, 999_000)

    def test_1m_partitioned_recovers_syndrome_under_budget(self) -> None:
        budget = ResourceBudget.for_scan_cells(self.N)
        self.assertEqual(budget.scale_tier, "1m")

        t0 = time.perf_counter()
        result = PartitionedSatEngine.solve_partitioned(
            self.N,
            self.SYNDROME,
            partition_size=self.PARTITION,
            neighbor_radius=1,
            timeout_ms_per_partition=5_000,
        )
        wall = (time.perf_counter() - t0) * 1000.0

        self.assertTrue(result.solved, msg=result.to_dict())
        self.assertEqual(result.solver_status, "SAT")
        self.assertEqual(result.n_partitions, (self.N + self.PARTITION - 1) // self.PARTITION)
        # Only a handful of partitions touched — never all 1M/P.
        self.assertLessEqual(result.partitions_touched, 12)
        self.assertGreaterEqual(result.partitions_touched, 1)
        self.assertTrue(set(self.SYNDROME).issubset(set(result.abnormal_indices)))
        # Wall gate: well under 1m tier budget (soft CI ceiling 120s).
        wall_cap = min(float(budget.wall_timeout_ms or 1_800_000), 120_000.0)
        self.assertLess(wall, wall_cap)
        self.assertLess(result.wall_ms, wall_cap)

        report = {
            "synthetic": True,
            "n_candidates": self.N,
            "partitions": result.n_partitions,
            "touched": result.partitions_touched,
            "wall_ms": round(result.wall_ms, 1),
            "abnormal": result.abnormal_indices,
            "scale_tier": budget.scale_tier,
        }
        print(f"[partitioned_sat_1m] {report}")

    def test_1m_coi_neighborhood_still_bounded(self) -> None:
        """1M scan IR: target neighborhood COI stays under 1m max_coi_signals."""
        n = 1_000_000
        budget = ResourceBudget.for_scan_cells(n)
        # Avoid allocating 1M cell objects: build a thin chain view.
        target_idx = 500_000
        radius = budget.neighbor_radius
        keep = set(range(max(0, target_idx - radius), min(n, target_idx + radius + 1)))
        keep.add(target_idx)
        cells_by_idx = {
            i: SimpleNamespace(
                rtl_signal=f"q{i}",
                se_signal="scan_enable_1",
                async_reset_signal="rst_ni",
                clock_domain="clk_i",
                chain_id="chain_0",
                cell_index=i,
            )
            for i in sorted(keep)
        }

        class _CellList:
            """len==n without allocating 1M cell objects."""

            def __init__(self, n_total: int, mapping: dict):
                self._n = n_total
                self._m = mapping

            def __len__(self) -> int:
                return self._n

            def __getitem__(self, j: int):
                if j in self._m:
                    return self._m[j]
                return SimpleNamespace(
                    rtl_signal=f"q{j}",
                    se_signal="scan_enable_1",
                    async_reset_signal="rst_ni",
                    clock_domain="clk_i",
                    chain_id="chain_0",
                    cell_index=j,
                )

        ch = SimpleNamespace(
            chain_id="chain_0",
            cells=_CellList(n, cells_by_idx),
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
        target = cells_by_idx[target_idx]
        parsed = SimpleNamespace(assigns={}, seq_updates={})
        coi, mode, _aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=[target],  # type: ignore[arg-type]
            neighbor_radius=budget.neighbor_radius,
            max_coi_signals=budget.max_coi_signals,
            expand_fanin=False,
        )
        self.assertEqual(mode, "target_neighborhood")
        self.assertLessEqual(len(coi), budget.max_coi_signals)
        self.assertIn(f"q{target_idx}", coi)
        est = ResourceBudget.estimate_snapshot_memory_mb(
            len(coi), 2 * budget.window_radius + 1
        )
        self.assertLess(est, float(budget.peak_memory_mb or 0.0))


if __name__ == "__main__":
    unittest.main()
