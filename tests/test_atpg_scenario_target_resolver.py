"""Fail-closed scenario target resolution (no pin-name tables) + blind selects."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from engine.atpg.scenario_target_resolver import resolve_target_rule


class TestScenarioTargetResolver(unittest.TestCase):
    def test_known_x_from_spec(self) -> None:
        spec = {
            "known_x_sources": [
                {"signal": "cio_rx_i", "category": "CDC_METASTABLE"},
            ]
        }
        r = resolve_target_rule(
            {"kind": "KNOWN_X_SOURCE", "fail_closed_if_unresolved": True},
            spec=spec,
            primary_inputs=["clk_i", "rst_ni", "cio_rx_i", "scan_in_1"],
        )
        self.assertTrue(r.ok)
        self.assertEqual(r.x_pin, "cio_rx_i")

    def test_known_x_fail_closed_when_empty(self) -> None:
        r = resolve_target_rule(
            {"kind": "KNOWN_X_SOURCE", "fail_closed_if_unresolved": True},
            spec={"known_x_sources": []},
            primary_inputs=["clk_i"],
        )
        self.assertFalse(r.ok)

    def test_chain_cell_tail(self) -> None:
        spec = {
            "scan_chains": [
                {
                    "cells": [
                        {"cell_index": 0, "cell_path": "_a_"},
                        {"cell_index": 1, "cell_path": "_b_"},
                        {"cell_index": 2, "cell_path": "_c_"},
                    ]
                }
            ]
        }
        r = resolve_target_rule(
            {"kind": "CHAIN_CELL", "select": "TAIL"},
            spec=spec,
        )
        self.assertTrue(r.ok)
        self.assertEqual(r.force_inst, "_c_")
        self.assertEqual(r.cell_index, 2)

    def test_chain_cell_head(self) -> None:
        chain = {"cells": [{"inst": f"c{i}"} for i in range(5)]}
        r = resolve_target_rule({"kind": "CHAIN_CELL", "select": "HEAD"}, chain=chain)
        self.assertTrue(r.ok)
        self.assertEqual(r.force_inst, "c0")
        self.assertEqual(r.cell_index, 0)

    def test_chain_cell_mid(self) -> None:
        chain = {"cells": [{"inst": f"c{i}"} for i in range(5)]}
        r = resolve_target_rule({"kind": "CHAIN_CELL", "select": "MID"}, chain=chain)
        self.assertTrue(r.ok)
        self.assertEqual(r.force_inst, "c2")

    def test_chain_cell_random_deterministic(self) -> None:
        chain = {"cells": [{"inst": f"c{i}"} for i in range(20)]}
        r1 = resolve_target_rule(
            {"kind": "CHAIN_CELL", "select": "RANDOM", "seed": 42},
            chain=chain,
        )
        r2 = resolve_target_rule(
            {"kind": "CHAIN_CELL", "select": "RANDOM", "seed": 42},
            chain=chain,
        )
        r3 = resolve_target_rule(
            {"kind": "CHAIN_CELL", "select": "RANDOM", "seed": 99},
            chain=chain,
        )
        self.assertTrue(r1.ok and r2.ok and r3.ok)
        self.assertEqual(r1.cell_index, r2.cell_index)
        self.assertNotEqual(r1.cell_index, 19)  # must not be hardwired TAIL
        # Different seed should usually differ (not required if tiny n, but n=20).
        self.assertNotEqual(r1.cell_index, r3.cell_index)

    def test_chain_cells_multi_head_mid_tail(self) -> None:
        chain = {"cells": [{"inst": f"c{i}"} for i in range(7)]}
        r = resolve_target_rule(
            {"kind": "CHAIN_CELLS", "select": ["HEAD", "MID", "TAIL"]},
            chain=chain,
        )
        self.assertTrue(r.ok)
        self.assertEqual(r.force_insts, ["c0", "c3", "c6"])
        self.assertEqual(r.cell_indices, [0, 3, 6])

    def test_chain_cells_random_count(self) -> None:
        chain = {"cells": [{"inst": f"c{i}"} for i in range(30)]}
        r = resolve_target_rule(
            {"kind": "CHAIN_CELLS", "select": "RANDOM", "count": 3, "seed": 7},
            chain=chain,
        )
        self.assertTrue(r.ok)
        self.assertEqual(len(r.force_insts), 3)
        self.assertEqual(len(set(r.cell_indices)), 3)

    def test_secondary_clock(self) -> None:
        inv = {
            "controls": [
                {"role": "CLOCK", "net": "clk_i"},
                {"role": "CLOCK", "net": "clk_otp_i"},
            ]
        }
        spec = {"test_protocol": {"shift_clock": "clk_i"}}
        r = resolve_target_rule({"kind": "SECONDARY_CLOCK"}, spec=spec, inventory=inv)
        self.assertTrue(r.ok)
        self.assertEqual(r.x_pin, "clk_otp_i")

    def test_clock_enable_fail_closed(self) -> None:
        r = resolve_target_rule(
            {"kind": "CLOCK_ENABLE", "fail_closed_if_unresolved": True},
            spec={},
            inventory={"controls": []},
        )
        self.assertFalse(r.ok)

    def test_no_name_table_fallback(self) -> None:
        """Resolver must not invent cio_rx_i when Spec has no known_x."""
        r = resolve_target_rule(
            {"kind": "KNOWN_X_SOURCE"},
            spec={},
            primary_inputs=["cio_rx_i", "other_i"],
        )
        self.assertFalse(r.ok)
        self.assertIsNone(r.x_pin)

    def test_uart_spec_fixture_resolves(self) -> None:
        root = Path(__file__).resolve().parents[1]
        spec_path = root / "artifacts" / "case16_opentitan_uart_atpg_out" / "dft" / "atpg_scan_spec.json"
        if not spec_path.exists():
            self.skipTest("Case16 spec missing")
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        r = resolve_target_rule({"kind": "KNOWN_X_SOURCE"}, spec=spec)
        self.assertTrue(r.ok)
        self.assertEqual(r.x_pin, "cio_rx_i")
        r2 = resolve_target_rule({"kind": "CHAIN_CELL", "select": "TAIL"}, spec=spec)
        self.assertTrue(r2.ok)
        self.assertEqual(r2.force_inst, "_4890_")


if __name__ == "__main__":
    unittest.main()
