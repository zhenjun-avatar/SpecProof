"""Flog must seed divergence when VCD invariant/capture finds nothing."""

from __future__ import annotations

import unittest

from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import (
    CanonicalScanCell,
    CanonicalScanChain,
    FailureLogRecord,
)


class TestFlogSeedDivergence(unittest.TestCase):
    def test_from_failure_log_maps_unload_cycle_to_cell(self) -> None:
        ir = CanonicalScanIR(module="dut")
        cells = [CanonicalScanCell("c0", i, f"u/c{i}", f"q{i}") for i in range(8)]
        ir.scan_chains["c0"] = CanonicalScanChain("c0", "si", "so", cells)
        # Many flog rows must not union to cell 0 — seed uses earliest cycle only.
        ir.failure_log_records = [
            FailureLogRecord(
                pattern_id="u4_stuck_at",
                chain_or_channel="c0",
                shift_cycle=cyc,
                expected_symbol="1",
                simulated_symbol="0",
            )
            for cyc in range(8)
        ]
        div = ShiftDivergenceLocator.from_failure_log(ir)
        self.assertIsNotNone(div)
        assert div is not None
        self.assertTrue(div.detected_failure)
        self.assertEqual(div.phase, "SHIFT_LOAD_UNLOAD")
        # Raw flog seed keeps unload shift_cycle until VCD bind.
        self.assertEqual(div.first_fail_cycle, 0)
        self.assertEqual(div.unified_compare_coordinate.get("flog_shift_cycle"), 0)
        # Unload cycle 0 → TAIL (last cell), not HEAD.
        self.assertEqual(div.broken_cell_index, 7)
        self.assertIn(div.chain_id, ir.scan_chains)

    def test_empty_flog_returns_none(self) -> None:
        ir = CanonicalScanIR(module="dut")
        self.assertIsNone(ShiftDivergenceLocator.from_failure_log(ir))

    def test_bind_flog_shift_never_uses_reset_t0(self) -> None:
        """flog shift_cycle=0 must map near unload (n+cap), not VCD snap[0] reset."""
        ir = CanonicalScanIR(module="dut")
        n = 16
        cells = [CanonicalScanCell("c0", i, f"u/c{i}", f"q{i}") for i in range(n)]
        ir.scan_chains["c0"] = CanonicalScanChain("c0", "si", "so", cells)
        ir.scan_enable_signal = "scan_enable_1"
        ir.scan_enable_active_val = 1
        ir.test_procedure = {"capture_pulse_count": 1}
        ir.failure_log_records = [
            FailureLogRecord("u4", "c0", 0, "1", "0"),
        ]
        div = ShiftDivergenceLocator.from_failure_log(ir)
        assert div is not None
        # Window centered near unload: offset=n, 5 snaps covering unload start.
        offset = n  # global cycle of window start ≈ end of load
        snaps = []
        for local in range(5):
            # After offset: one inactive (capture) then SE active unload
            se = 0 if local == 0 else 1
            snaps.append({"scan_enable_1": se, "q15": 0, "q14": 1})
        bound = ShiftDivergenceLocator.bind_flog_seed_to_vcd_snaps(
            ir, div, val_snaps=snaps, cycle_offset=offset, total_cycles=n + 1 + n
        )
        # Must not stay at local index 0 if SE says unload starts later in window.
        self.assertEqual(bound.unified_compare_coordinate.get("flog_shift_cycle"), 0)
        self.assertGreaterEqual(bound.first_fail_cycle, 1)
        self.assertLess(bound.first_fail_cycle, len(snaps))
        self.assertIn(
            bound.unified_compare_coordinate.get("mapping_source"),
            ("se_phase_unload_edge", "n_plus_capture_pulse_count"),
        )

    def test_map_flog_with_capture_heuristic(self) -> None:
        ir = CanonicalScanIR(module="dut")
        cells = [CanonicalScanCell("c0", i, f"u/c{i}", f"q{i}") for i in range(100)]
        ir.scan_chains["c0"] = CanonicalScanChain("c0", "si", "so", cells)
        ir.test_procedure = {"capture_pulse_count": 1}
        local, meta = ShiftDivergenceLocator.map_flog_shift_to_vcd_snap_index(
            ir, 0, val_snaps=None, cycle_offset=0
        )
        # n + capture = 101
        self.assertEqual(local, 101)
        self.assertEqual(meta["mapping_source"], "n_plus_capture_pulse_count")
        self.assertEqual(meta["flog_shift_cycle"], 0)


if __name__ == "__main__":
    unittest.main()
