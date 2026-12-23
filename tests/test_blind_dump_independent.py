"""Blind dump must not depend on injection / force site."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


def _load_emit():
    path = (
        Path(__file__).resolve().parents[1]
        / "benchmarks"
        / "cross_ip_validation"
        / "scripts"
        / "gen_declared_scenario_tb.py"
    )
    spec = importlib.util.spec_from_file_location("gen_declared_scenario_tb", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.emit_scenario_tb


emit_scenario_tb = _load_emit()


def _dumpvars_lines(sv: str) -> list[str]:
    return [ln.strip() for ln in sv.splitlines() if "$dumpvars" in ln]


class TestBlindDumpIndependent(unittest.TestCase):
    def _emit(self, *, force: str | None, forces: list[str] | None, mode: str) -> str:
        qnets = [f"q{i}" for i in range(40)]
        insts = [f"c{i}" for i in range(40)]
        return emit_scenario_tb(
            top="dut_top",
            n_cells=40,
            bits=[i % 2 for i in range(40)],
            inputs=["clk_i", "rst_ni", "scan_enable_1", "scan_in_1"],
            outputs=["scan_out_1"],
            ports={
                "shift_clock": "clk_i",
                "se_signal": "scan_enable_1",
                "se_active": 1,
                "scan_in": "scan_in_1",
                "scan_out": "scan_out_1",
            },
            async_rows=[("rst_ni", 0, 1)],
            scenario_id="t",
            fault_class="SCAN_CELL_STUCK_AT" if force or forces else "NONE",
            vcd=Path("t.vcd"),
            flog=Path("t.flog"),
            x_pin=None,
            force_inst=force,
            force_pin="Q",
            capture_pulses=1,
            dump_mode=mode,
            chain_cell_insts=insts,
            chain_q_nets=qnets,
            force_insts=forces,
            blind_dump=True,
        )

    def test_blind_full_q_nets_same_for_head_and_mid(self) -> None:
        head = self._emit(force="c0", forces=["c0"], mode="blind_scan_q_nets")
        mid = self._emit(force="c20", forces=["c20"], mode="blind_scan_q_nets")
        self.assertEqual(_dumpvars_lines(head), _dumpvars_lines(mid))
        # Force sites differ, dump does not.
        self.assertIn("force dut.c0.Q", head)
        self.assertIn("force dut.c20.Q", mid)
        self.assertNotIn("force dut.c20.Q", head)

    def test_blind_uniform_ignores_force_neighborhood(self) -> None:
        a = self._emit(force="c3", forces=["c3"], mode="blind_scan_q_nets_uniform")
        b = self._emit(force="c37", forces=["c37"], mode="blind_scan_q_nets_uniform")
        self.assertEqual(_dumpvars_lines(a), _dumpvars_lines(b))
        # Must not contain hierarchical force-cell dumpvars(1, dut.cX)
        joined = "\n".join(_dumpvars_lines(a))
        self.assertNotIn("dut.c3", joined)
        self.assertNotIn("dut.c37", joined)

    def test_legacy_anchors_plus_forced_may_differ(self) -> None:
        """Non-blind legacy mode is allowed to enlarge dump around force (contrast)."""
        qnets = [f"q{i}" for i in range(40)]
        insts = [f"c{i}" for i in range(40)]

        def emit(force: str) -> str:
            return emit_scenario_tb(
                top="dut_top",
                n_cells=40,
                bits=[0] * 40,
                inputs=["clk_i", "rst_ni", "scan_enable_1", "scan_in_1"],
                outputs=["scan_out_1"],
                ports={
                    "shift_clock": "clk_i",
                    "se_signal": "scan_enable_1",
                    "se_active": 1,
                    "scan_in": "scan_in_1",
                    "scan_out": "scan_out_1",
                },
                async_rows=[("rst_ni", 0, 1)],
                scenario_id="t",
                fault_class="SCAN_CELL_STUCK_AT",
                vcd=Path("t.vcd"),
                flog=Path("t.flog"),
                x_pin=None,
                force_inst=force,
                force_pin="Q",
                capture_pulses=1,
                dump_mode="scan_q_nets_anchors_plus_forced",
                chain_cell_insts=insts,
                chain_q_nets=qnets,
                force_insts=[force],
                blind_dump=False,
            )

        self.assertNotEqual(_dumpvars_lines(emit("c0")), _dumpvars_lines(emit("c20")))


if __name__ == "__main__":
    unittest.main()
