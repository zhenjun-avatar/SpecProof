"""Step-1 COI: seed-safe trim, bounded fan-in, gate-level pin aliases."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Set


from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer


class _FakeCell(SimpleNamespace):
    pass


class _FakeChain(SimpleNamespace):
    pass


class _FakeIR(SimpleNamespace):
    pass


class _Ast(SimpleNamespace):
    fanin: Set[str]


def _fake_ir(n: int, *, targets: List[int] | None = None, with_cell_path: bool = False):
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
                cell_path=f"_{100000 + i}_" if with_cell_path else "",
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
    return ir, mapped, cells


def _flood_seq_updates(seed_names: List[str], n_internal: int = 8000) -> Dict[str, _Ast]:
    """Each seed fans into many `_0xxxx_` nets that themselves fan into more (depth≥2)."""
    seq: Dict[str, _Ast] = {}
    internals = [f"_{i:05d}_" for i in range(n_internal)]
    for s in seed_names:
        # 1-hop: seed → first batch of internals
        hop1 = internals[:200]
        seq[s] = _Ast(fanin=set(hop1))
    for i, name in enumerate(internals):
        # 2-hop+ : internals → further internals (must NOT be pulled in at depth=1)
        nxt = internals[i + 1 : i + 4] if i + 1 < len(internals) else []
        seq[name] = _Ast(fanin=set(nxt))
    return seq


class TestCOISeedProtection(unittest.TestCase):
    def test_trim_keeps_scan_seeds_over_ascii_internal_nets(self) -> None:
        """Regression: `_00000_` must not ASCII-evict scan Q seeds when COI overflows."""
        ir, mapped, cells = _fake_ir(64, targets=[32])
        seed_q = [c.rtl_signal for c in cells[30:35]]
        parsed = SimpleNamespace(assigns={}, seq_updates=_flood_seq_updates(seed_q, n_internal=6000))
        coi, mode, _aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=mapped,  # type: ignore[arg-type]
            neighbor_radius=2,
            max_coi_signals=128,
            expand_fanin=True,
            fanin_depth=1,
        )
        self.assertEqual(mode, "target_neighborhood")
        self.assertLessEqual(len(coi), 128)
        for q in ("q30", "q31", "q32", "q33", "q34"):
            self.assertIn(q, coi, msg=f"scan seed {q} must survive trim")
        # Some internals may remain if budget allows, but seeds are mandatory.
        self.assertTrue(any(s.startswith("_") for s in coi) or len(coi) <= 128)

    def test_fanin_is_true_one_hop_not_transitive(self) -> None:
        ir, mapped, _cells = _fake_ir(8, targets=[4])
        # q4 → mid_a ; mid_a → deep_b  → deep_b must be absent at depth=1
        seq = {
            "q4": _Ast(fanin={"mid_a"}),
            "mid_a": _Ast(fanin={"deep_b"}),
            "deep_b": _Ast(fanin={"deeper_c"}),
        }
        parsed = SimpleNamespace(assigns={}, seq_updates=seq)
        coi, _mode, _aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=mapped,  # type: ignore[arg-type]
            neighbor_radius=1,
            max_coi_signals=256,
            expand_fanin=True,
            fanin_depth=1,
        )
        self.assertIn("mid_a", coi)
        self.assertNotIn("deep_b", coi)
        self.assertNotIn("deeper_c", coi)

        coi2, _, _ = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=mapped,  # type: ignore[arg-type]
            neighbor_radius=1,
            max_coi_signals=256,
            expand_fanin=True,
            fanin_depth=2,
        )
        self.assertIn("mid_a", coi2)
        self.assertIn("deep_b", coi2)
        self.assertNotIn("deeper_c", coi2)

    def test_cell_path_q_and_scd_aliases(self) -> None:
        ir, mapped, _cells = _fake_ir(5, targets=[3], with_cell_path=True)
        parsed = SimpleNamespace(assigns={}, seq_updates={})
        coi, mode, aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,  # type: ignore[arg-type]
            ir,  # type: ignore[arg-type]
            target_cells=mapped,  # type: ignore[arg-type]
            neighbor_radius=1,
            max_coi_signals=512,
            expand_fanin=False,
        )
        self.assertEqual(mode, "target_neighborhood")
        # Target cell_path=_100003_
        self.assertIn("_100003_/Q", coi)
        self.assertEqual(aliases.get("_100003_/Q"), "q3")
        self.assertIn("_100003_/SCD", coi)
        # SCD of cell 3 binds to previous cell rtl (q2)
        self.assertEqual(aliases.get("_100003_/SCD"), "q2")
        self.assertEqual(aliases.get("_100003_/SI"), "q2")

    def test_stream_applies_pin_aliases_to_canonical_rtl(self) -> None:
        """Instance-only VCD dump still populates rtl_signal via signal_aliases."""
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "inst.vcd"
            vcd.write_text(
                "\n".join(
                    [
                        "$timescale 1ns $end",
                        "$scope module tb $end",
                        "$scope module dut $end",
                        "$var wire 1 ! clk_i $end",
                        "$scope module _115906_ $end",
                        "$var wire 1 * Q $end",
                        "$var wire 1 ) SCD $end",
                        "$upscope $end",
                        "$upscope $end",
                        "$upscope $end",
                        "$enddefinitions $end",
                        "$dumpvars",
                        "0!",
                        "0*",
                        "1)",
                        "$end",
                        "#10",
                        "1!",
                        "1*",
                        "0)",
                        "#20",
                        "0!",
                        "#30",
                        "1!",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            whitelist = {
                "clk_i",
                "_115906_/Q",
                "_115906_/SCD",
                "broken_q",
                "prev_q",
            }
            aliases = {
                "_115906_/Q": "broken_q",
                "_115906__/Q": "broken_q",
                "_115906_/SCD": "prev_q",
                "_115906__/SCD": "prev_q",
            }
            snaps, _x, metrics = OnDemandWaveSlicer.stream_vcd_window_for_coi(
                vcd_path=vcd,
                coi_whitelist=whitelist,
                clock_names=("clk_i",),
                center_cycle=0,
                window_radius=4,
                clock_edge="posedge",
                signal_aliases=aliases,
            )
            self.assertGreaterEqual(len(snaps), 1)
            self.assertIn("broken_q", snaps[0])
            self.assertIn("prev_q", snaps[0])
            self.assertEqual(snaps[0]["broken_q"], 1)
            self.assertEqual(snaps[0]["prev_q"], 0)
            self.assertGreater(metrics.retained_coi_signals, 0)


if __name__ == "__main__":
    unittest.main()
