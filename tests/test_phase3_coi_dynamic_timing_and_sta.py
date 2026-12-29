"""
Phase-3 Verification Suite (`tests/test_phase3_coi_dynamic_timing_and_sta.py`).

Verifies:
  1. IEEE 1497 SDF parser (`SdfTimingGraph`) parses `TIMESCALE`, `IOPATH`,
     `INTERCONNECT`, `SETUP`, `HOLD`, `SETUPHOLD`, `RECOVERY`, `REMOVAL`, `RECREM`,
     and `min:typ:max` corners.
  2. Self-developed `COIDynamicTimingEngine` proves dynamically sensitized:
       - `SETUP_HOLD` (both SETUP and HOLD negative slack)
       - `RECOVERY_REMOVAL` (async reset deassertion near clock edge)
       - `CLOCK_SKEW` (cross-domain launch/capture skew violating hold)
     and **filters out false static STA alarms** when the data pin did NOT toggle!
  3. `ClockTimingDiagnoser` integrates `COIDynamicTimingEngine` (`LOCAL_CAUSE_PROVEN`
     with SDF + VCD) while remaining fail-closed (`UNSUPPORTED_FEATURE`) without SDF.
  4. Commercial & OpenSTA timing-log parsing (VCS, Xcelium, Questa, OpenSTA/PrimeTime).
  5. Bug Arena `timing` tier materialization & OpenROAD `extract_sta_sdf.tcl` presence.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from bug_arena import (
    ArenaCaseMaterializer,
    TIMING_ARENA_SCENARIOS,
    get_scenario_by_id,
)
from engine.atpg.clock_timing_diag import ClockTimingDiagnoser
from engine.atpg.coi_dynamic_timing import (
    COIDynamicTimingEngine,
    SdfTimingGraph,
)
from frontend_passes.atpg_aux_adapters import ATPGAuxAdapters
from frontend_passes.atpg_format_adapters import (
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
)


ROOT = Path(__file__).resolve().parents[1]

SAMPLE_SDF = """\
(DELAYFILE
  (SDFVERSION "3.0")
  (DESIGN "scan_top")
  (DIVIDER /)
  (TIMESCALE 1ns)
  (CELL
    (CELLTYPE "scan_top")
    (INSTANCE)
    (DELAY
      (ABSOLUTE
        (INTERCONNECT clk_i u_core/c0_cell1_ff/CLK (0.200:0.250:0.300))
        (INTERCONNECT si_net u_core/c0_cell1_ff/SCD (0.050:0.050:0.050))
        (INTERCONNECT clk_aux_i u_core/c0_cell2_ff/CLK (1.400:1.500:1.600))
      )
    )
  )
  (CELL
    (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1")
    (INSTANCE u_core/c0_cell0_ff)
    (DELAY
      (ABSOLUTE
        (IOPATH (posedge CLK) Q (0.200:0.250:0.300) (0.200:0.250:0.300))
      )
    )
  )
  (CELL
    (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1")
    (INSTANCE u_core/c0_cell1_ff)
    (DELAY
      (ABSOLUTE
        (IOPATH (posedge CLK) Q (0.200:0.250:0.300) (0.200:0.250:0.300))
      )
    )
    (TIMINGCHECK
      (SETUPHOLD SCD (posedge CLK) (0.500:0.600:0.700) (0.400:0.500:0.600))
      (RECREM (posedge RESET_B) (posedge CLK) (0.600:0.700:0.800) (0.300:0.350:0.400))
    )
  )
  (CELL
    (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1")
    (INSTANCE u_core/c0_cell2_ff)
    (TIMINGCHECK
      (HOLD SCD (posedge CLK) (0.300:0.350:0.400))
    )
  )
)
"""


def _write_vcd(path: Path, body_lines: list[str], *, timescale: str = "100ps") -> Path:
    header = [
        f"$timescale {timescale} $end",
        "$scope module dut $end",
        "$var wire 1 ! clk_i $end",
        "$var wire 1 \" clk_aux_i $end",
        "$var wire 1 # c0_cell0_q $end",
        "$var wire 1 $ rst_ni $end",
        "$upscope $end",
        "$enddefinitions $end",
    ]
    path.write_text("\n".join(header + body_lines) + "\n", encoding="utf-8")
    return path


class TestPhase3CoiDynamicTimingAndSta(unittest.TestCase):
    def test_01_ieee1497_sdf_parser_triplets_and_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdf_p = Path(tmp) / "test.sdf"
            sdf_p.write_text(SAMPLE_SDF, encoding="utf-8")

            g_typ = SdfTimingGraph.parse(sdf_p, corner="typ")
            self.assertAlmostEqual(g_typ.timescale_ns, 1.0)
            self.assertEqual(len(g_typ.interconnects), 3)
            self.assertAlmostEqual(g_typ.interconnect_delay_to("u_core/c0_cell1_ff", "CLK"), 0.250)
            self.assertAlmostEqual(g_typ.clk_to_q_delay("u_core/c0_cell0_ff"), 0.250)

            chks = g_typ.checks_for_instance("u_core/c0_cell1_ff")
            kinds = {c.check_kind: c.limit_ns for c in chks}
            self.assertAlmostEqual(kinds["SETUP"], 0.600)
            self.assertAlmostEqual(kinds["HOLD"], 0.500)
            self.assertAlmostEqual(kinds["RECOVERY"], 0.700)
            self.assertAlmostEqual(kinds["REMOVAL"], 0.350)

            g_max = SdfTimingGraph.parse(sdf_p, corner="max")
            chks_max = {c.check_kind: c.limit_ns for c in g_max.checks_for_instance("u_core/c0_cell1_ff")}
            self.assertAlmostEqual(chks_max["SETUP"], 0.700)

    def test_02_dynamic_hold_setup_recovery_skew_and_false_alarm_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdf_p = root / "test.sdf"
            sdf_p.write_text(SAMPLE_SDF, encoding="utf-8")

            # 1) HOLD violation: clk_i rises at 10.0ns (+0.25ns IC = 10.25ns);
            #    c0_cell0_q toggles at 10.4ns (+0.05ns IC = 10.45ns) < 10.25 + 0.50 = 10.75ns -> slack = -0.30ns
            vcd_hold = _write_vcd(
                root / "hold.vcd",
                ["#0", "0!", '0"', "0#", "1$", "#100", "1!", "#104", "1#", "#150", "0!"],
            )
            p_hold = COIDynamicTimingEngine.analyze(
                sdf_path=sdf_p,
                vcd_path=vcd_hold,
                broken_cell_path="u_core/c0_cell1_ff",
                clock_net="clk_i",
                data_signals=["c0_cell0_q"],
                sampling_window={"window_start": 0, "window_end": 120, "timescale": "100ps"},
            )
            self.assertTrue(p_hold.proven, p_hold.evidence_summary)
            self.assertEqual(p_hold.violation_kind, "SETUP_HOLD")
            self.assertEqual(p_hold.sub_kind, "HOLD")
            self.assertTrue(p_hold.dynamic_sensitized)
            self.assertLess(p_hold.slack_ns or 0.0, 0.0)

            # 2) SETUP violation: clk_i rises at 10.0ns (+0.25ns = 10.25ns);
            #    c0_cell0_q toggles at 9.9ns (+0.05ns = 9.95ns) > 10.25 - 0.60 = 9.65ns -> slack = -0.30ns
            vcd_setup = _write_vcd(
                root / "setup.vcd",
                ["#0", "0!", '0"', "0#", "1$", "#99", "1#", "#100", "1!", "#150", "0!"],
            )
            p_setup = COIDynamicTimingEngine.analyze(
                sdf_path=sdf_p,
                vcd_path=vcd_setup,
                broken_cell_path="u_core/c0_cell1_ff",
                clock_net="clk_i",
                data_signals=["c0_cell0_q"],
                sampling_window={"window_start": 0, "window_end": 120, "timescale": "100ps"},
            )
            self.assertTrue(p_setup.proven, p_setup.evidence_summary)
            self.assertEqual(p_setup.violation_kind, "SETUP_HOLD")
            self.assertEqual(p_setup.sub_kind, "SETUP")
            self.assertLess(p_setup.slack_ns or 0.0, 0.0)

            # 3) RECOVERY violation: rst_ni deasserts at 9.8ns (+0.05 = 9.85ns) before clk at 10.25ns (limit 0.70ns)
            vcd_rec = _write_vcd(
                root / "rec.vcd",
                ["#0", "0!", '0"', "0#", "0$", "#98", "1$", "#100", "1!", "#150", "0!"],
            )
            p_rec = COIDynamicTimingEngine.analyze(
                sdf_path=sdf_p,
                vcd_path=vcd_rec,
                broken_cell_path="u_core/c0_cell1_ff",
                clock_net="clk_i",
                data_signals=["c0_cell0_q"],
                reset_signal="rst_ni",
                sampling_window={"window_start": 0, "window_end": 120, "timescale": "100ps"},
            )
            self.assertTrue(p_rec.proven, p_rec.evidence_summary)
            self.assertEqual(p_rec.violation_kind, "RECOVERY_REMOVAL")
            self.assertEqual(p_rec.sub_kind, "RECOVERY")

            # 4) CLOCK_SKEW hold violation across clk_i -> clk_aux_i (skew = +1.50ns from SDF IC)
            vcd_skew = _write_vcd(
                root / "skew.vcd",
                ["#0", "0!", '0"', "0#", "1$", "#100", "1!", '1"', "#150", "0!", '0"'],
            )
            p_skew = COIDynamicTimingEngine.analyze(
                sdf_path=sdf_p,
                vcd_path=vcd_skew,
                broken_cell_path="u_core/c0_cell2_ff",
                clock_net="clk_aux_i",
                prev_clock_net="clk_i",
                prev_cell_path="u_core/c0_cell0_ff",
                data_signals=["c0_cell0_q"],
                sampling_window={"window_start": 0, "window_end": 120, "timescale": "100ps"},
            )
            self.assertTrue(p_skew.proven, p_skew.evidence_summary)
            self.assertEqual(p_skew.violation_kind, "CLOCK_SKEW")
            self.assertGreater(p_skew.skew_ns or 0.0, 0.0)

            # 5) False static STA alarm filtering: data pin NEVER toggles in window -> rejected!
            vcd_quiet = _write_vcd(
                root / "quiet.vcd",
                ["#0", "0!", '0"', "0#", "1$", "#100", "1!", "#150", "0!"],
            )
            p_quiet = COIDynamicTimingEngine.analyze(
                sdf_path=sdf_p,
                vcd_path=vcd_quiet,
                broken_cell_path="u_core/c0_cell1_ff",
                clock_net="clk_i",
                data_signals=["c0_cell0_q"],
                sampling_window={"window_start": 0, "window_end": 120, "timescale": "100ps"},
                static_sta_violations=[{"kind": "SETUP_HOLD", "instance": "u_core/c0_cell1_ff", "slack": -0.2}],
            )
            self.assertFalse(p_quiet.proven)
            self.assertFalse(p_quiet.dynamic_sensitized)
            self.assertEqual(len(p_quiet.rejected_static_false_alarms), 1)

    def test_03_clock_timing_diagnoser_with_and_without_sdf(self) -> None:
        ir = CanonicalScanIR(module="scan_top", shift_clock="clk_i", capture_clock="clk_i")
        ir.scan_chains["chain_0"] = CanonicalScanChain(
            chain_id="chain_0",
            scan_in_port="si",
            scan_out_port="so",
            cells=[
                CanonicalScanCell(chain_id="chain_0", cell_index=0, cell_path="u_core/c0_cell0_ff", rtl_signal="c0_cell0_q"),
                CanonicalScanCell(chain_id="chain_0", cell_index=1, cell_path="u_core/c0_cell1_ff", rtl_signal="c0_cell1_q"),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdf_p = root / "test.sdf"
            sdf_p.write_text(SAMPLE_SDF, encoding="utf-8")
            vcd_hold = _write_vcd(
                root / "hold.vcd",
                ["#0", "0!", '0"', "0#", "1$", "#100", "1!", "#104", "1#", "#150", "0!"],
            )

            # Without SDF -> fail-closed UNSUPPORTED_FEATURE
            res_no_sdf = ClockTimingDiagnoser.diagnose(
                ir=ir,
                val_snaps=[{"clk_i": 1}],
                fail_cycle=0,
                clock_net="clk_i",
                sdf_present=False,
                timing_violations=[{"kind": "SETUP_HOLD", "time": 100.0}],
                vcd_path=vcd_hold,
                broken_cell_path="u_core/c0_cell1_ff",
            )
            self.assertEqual(res_no_sdf.status, "UNSUPPORTED_FEATURE")

            # With SDF + VCD -> LOCAL_CAUSE_PROVEN with dynamic_timing_proof
            res_with_sdf = ClockTimingDiagnoser.diagnose(
                ir=ir,
                val_snaps=[{"clk_i": 1}],
                fail_cycle=0,
                clock_net="clk_i",
                sdf_present=True,
                sdf_path=sdf_p,
                vcd_path=vcd_hold,
                broken_cell_path="u_core/c0_cell1_ff",
                data_signals=["c0_cell0_q"],
            )
            self.assertTrue(res_with_sdf.detected)
            self.assertEqual(res_with_sdf.fault_kind, "SETUP_HOLD")
            self.assertEqual(res_with_sdf.status, "LOCAL_CAUSE_PROVEN")
            self.assertTrue(res_with_sdf.dynamic_timing_proof.get("proven"))

    def test_04_commercial_and_opensta_timing_log_dialects(self) -> None:
        sample_logs = "\n".join(
            [
                'Warning! Timing violation $hold( posedge CLK, SCD, 0.35ns ) Scope: u_core/c0_cell1_ff Time: 104ns',
                'xmsim: *W,TCHK: Timing violation $recovery( posedge RESET_B, posedge CLK ) in scope u_core/c0_cell1_ff at 98ns',
                '# ** Error: $setup( D, posedge CLK, 0.5ns ) Time: 99ns Instance: u_core/c0_cell1_ff',
                'Endpoint: u_core/c0_cell2_ff (rising edge-triggered flip-flop clocked by clk_i)',
                'Path Type: min',
                '  -0.1450 slack (VIOLATED)',
            ]
        )
        hits = ATPGAuxAdapters._parse_timing_text(sample_logs, "mixed_timing.log")
        self.assertEqual(len(hits), 4)
        kinds = [h["kind"] for h in hits]
        self.assertIn("SETUP_HOLD", kinds)
        self.assertIn("RECOVERY_REMOVAL", kinds)
        self.assertEqual(hits[-1]["instance"], "u_core/c0_cell2_ff")
        self.assertAlmostEqual(float(hits[-1]["slack"]), -0.145)
        self.assertEqual(hits[-1]["sub_kind"], "HOLD")

    def test_05_timing_tier_materialization_and_openroad_sta_script(self) -> None:
        tcl_path = ROOT / "benchmarks" / "cross_ip_validation" / "openroad" / "extract_sta_sdf.tcl"
        self.assertTrue(tcl_path.exists())
        tcl_text = tcl_path.read_text(encoding="utf-8")
        self.assertIn("write_sdf", tcl_text)
        self.assertIn("clock_tree_synthesis", tcl_text)

        self.assertEqual(len(TIMING_ARENA_SCENARIOS), 4)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for spec in TIMING_ARENA_SCENARIOS:
                self.assertEqual(get_scenario_by_id(spec.scenario_id).scenario_id, spec.scenario_id)
                mat = ArenaCaseMaterializer.materialize_case(spec, root, run_simulation=False)
                b = json.loads(mat.bundle_json_path.read_text(encoding="utf-8"))
                if spec.perturbation_id == "SDF_TIMING_ANNOTATION":
                    self.assertIn("sdf", b)
                    self.assertTrue((mat.dump_dir / b["sdf"]).exists())
                elif spec.perturbation_id == "TIMING_LOG_NO_SDF":
                    self.assertNotIn("sdf", b)
                    self.assertTrue((mat.dump_dir / "sim_timing.log").exists())


if __name__ == "__main__":
    unittest.main()
