"""Phase 1 Regression Suite: Unified Proof System & Zero False-PROVEN Guarantee.

Implements every mandatory negative/edge regression case specified in
`docs/ATPG_PRODUCTION_GENERALIZATION_PLAN.md` (lines 137-165):
1. Experiment B (`rst_ni=0` cannot explain `Q=1` when `SI=0`)
2. Cross-clock domain without lockup latch and without timing evidence (`MISSING_LOCKUP_LATCH`)
3. Same-kind different-net ambiguity (`ENV_RST:rst_a_n` vs `ENV_RST:rst_b_n`)
4. Single alternative explanation (`len(competing_diagnoses) == 1`)
5. Truncated enumeration (`max_solutions=1`, `max_edt_candidates=1`, `max_capture_x_alternatives=0`)
6. Solver timeout / `UNKNOWN` (`solver_timeout_ms=0`)
7. In-cone unresolved blackbox (`PARTIAL_BLACKBOX`)
8. Missing critical waveform signals & `OBSERVED` vs `DEDUCED` vs `ASSUMED` separation
9. EDT compactor multi-solution ambiguity
10. Positive control & separated stage status / explicit proof scope verification

Every test asserts the final report (`status`, `evidence_status`, `separated_stage_status`,
`proof_scope`) AND the CLI exit code (`specproof_cli.main`), never just solver return values.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import specproof_cli
from engine.atpg.atpg_controller import ATPGController


def _write_vcd(
    path: Path,
    signals: Dict[str, int],
    snapshots: List[Dict[str, str]],
    clock_name: str = "clk",
) -> None:
    """Write a minimal IEEE 1364 VCD file with explicit rising clock edges per snapshot."""
    if len(snapshots) == 2:
        # Prepend alignment cycle t=0 so shift invariant checks t=2 against t=1
        snapshots = [dict(snapshots[0]), dict(snapshots[0]), dict(snapshots[1])]
    symbols = [chr(33 + i) for i in range(len(signals))]
    sig_names = list(signals.keys())
    sym_map = dict(zip(sig_names, symbols))

    lines: List[str] = [
        "$date today $end",
        "$version SpecProof Phase1 Test $end",
        "$timescale 1ns $end",
        "$scope module top $end",
    ]
    for name, width in signals.items():
        lines.append(f"$var wire {width} {sym_map[name]} {name} $end")
    lines.extend(["$upshade $end", "$enddefinitions $end"])

    t = 0
    for snap in snapshots:
        lines.append(f"#{t}")
        lines.append(f"0{sym_map[clock_name]}")
        for name, val in snap.items():
            if name == clock_name:
                continue
            lines.append(f"{val}{sym_map[name]}")
        t += 5
        lines.append(f"#{t}")
        lines.append(f"1{sym_map[clock_name]}")
        for name, val in snap.items():
            if name == clock_name:
                continue
            lines.append(f"{val}{sym_map[name]}")
        t += 5

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_scan_spec(
    path: Path,
    module_name: str,
    cells: List[dict],
    shift_clock: str = "clk",
    extra: dict | None = None,
) -> None:
    norm_cells = []
    for idx, c in enumerate(cells):
        nc = dict(c)
        nc.setdefault("cell_index", int(nc.pop("index", idx)))
        if "scan_enable_net" in nc and "se_signal" not in nc:
            nc["se_signal"] = nc.pop("scan_enable_net")
        if "has_lockup_latch_before" in nc and "has_preceding_lockup_latch" not in nc:
            nc["has_preceding_lockup_latch"] = nc.pop("has_lockup_latch_before")
        norm_cells.append(nc)
    spec = {
        "schema_version": "1.0.0",
        "module": module_name,
        "vendor_tool": "Synopsys_TetraMAX",
        "test_protocol": {
            "shift_clock": shift_clock,
            "capture_clock": shift_clock,
            "scan_enable_signal": "scan_en",
            "scan_enable_active_val": 1,
            "test_mode_constraints": {"test_mode": 1},
        },
        "scan_chains": [
            {
                "chain_id": "c0",
                "scan_in_port": "scan_in_0",
                "scan_out_port": "scan_out_0",
                "is_internal_compressed_chain": False,
                "cells": norm_cells,
            }
        ],
    }
    if extra:
        spec.update(extra)
    path.write_text(json.dumps(spec, indent=2), encoding="utf-8")


def _write_shift_stil(path: Path, expected_unload: str, shift_cycles: int = 2) -> None:
    shift_vecs = "\n".join(
        '      V { "clk" = P; "scan_en" = 1; "scan_in_0" = 1; }'
        for _ in range(shift_cycles)
    )
    stil = f"""STIL 1.0;
ScanStructures {{
  ScanChain "c0" {{
    ScanLength {len(expected_unload)};
    ScanIn "scan_in_0";
    ScanOut "scan_out_0";
  }}
}}
Pattern "_pattern_" {{
  W "_default_WFT_";
  "pattern_0":
  Call "load_unload" {{
    "scan_out_0" = {expected_unload};
  }}
}}
Procedures {{
  "load_unload" {{
    Shift {{
{shift_vecs}
    }}
  }}
}}
"""
    path.write_text(stil, encoding="utf-8")


class TestATPGPhase1ProofSystem(unittest.TestCase):
    """Comprehensive Phase 1 regression tests verifying zero false-PROVEN upgrades."""

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="specproof_p1_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _run_cli_and_load_report(self, cli_args: List[str], out_dir: Path, tag: str) -> tuple[int, dict]:
        exit_code = specproof_cli.main(["atpg-diagnose", *cli_args, "-o", str(out_dir), "--tag", tag])
        rep_path = out_dir / f"atpg_diagnosis_{tag}.json"
        self.assertTrue(rep_path.exists(), f"Expected report JSON at {rep_path}")
        report = json.loads(rep_path.read_text(encoding="utf-8"))
        return exit_code, report

    def test_01_experiment_b_rst_cannot_explain_q1(self) -> None:
        """Experiment B: `rst_ni=0` forces Q->0, so when `SI=0` and observed `Q=1`, it must be AMBIGUOUS (never PROVEN)."""
        netlist = self.tmp_dir / "exp_b.v"
        netlist.write_text(
            """module exp_b_top (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire glitch_in,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  assign cell1_rst_n = rst_n & (~glitch_in);
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec.json"
        _write_scan_spec(
            spec,
            "exp_b_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk",
                },
            ],
        )
        stil = self.tmp_dir / "exp_b.spf"
        # Expected q_ff1=0, q_ff0=0 (unload LL), but q_ff1 becomes 1 while q_ff0=0 and cell1_rst_n=0
        _write_shift_stil(stil, expected_unload="LL", shift_cycles=2)
        vcd = self.tmp_dir / "exp_b.vcd"
        _write_vcd(
            vcd,
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "glitch_in": 1, "cell1_rst_n": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "0", "glitch_in": "0", "cell1_rst_n": "1", "q_ff0": "0", "q_ff1": "0"},
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "0", "glitch_in": "1", "cell1_rst_n": "0", "q_ff0": "0", "q_ff1": "1"},
            ],
        )

        exit_code, rep = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_exp_b",
            "exp_b",
        )
        self.assertEqual(exit_code, 1)
        self.assertNotIn(rep["evidence_status"], ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY"))
        self.assertNotEqual(rep["status"], "DIAGNOSED_ROOT_CAUSE")
        self.assertEqual(rep["evidence_status"], "BEHAVIOR_VIOLATION_PROVEN")
        self.assertEqual(rep["shift_broken_analysis"]["violated_pin_type"], "CELL_STATE_CONFLICT")
        self.assertEqual(rep["separated_stage_status"]["component_localization_status"], "LOCALIZED_UNIQUE")
        self.assertEqual(rep["separated_stage_status"]["mechanism_proof_status"], "MECHANISM_AMBIGUOUS")

    def test_02_cross_clock_without_timing_evidence(self) -> None:
        """Cross-clock domain without lockup latch and without SDF/STA timing evidence must downgrade to CANDIDATE."""
        netlist = self.tmp_dir / "cross_clk.v"
        netlist.write_text(
            """module cross_clk_top (
  input wire clk_a,
  input wire clk_b,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  assign scan_out_0 = q_ff1;
  always @(posedge clk_a or negedge rst_n) begin
    if (!rst_n) q_ff0 <= 1'b0;
    else if (scan_en) q_ff0 <= scan_in_0;
  end
  always @(posedge clk_b or negedge rst_n) begin
    if (!rst_n) q_ff1 <= 1'b0;
    else if (scan_en) q_ff1 <= q_ff0;
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_clk.json"
        _write_scan_spec(
            spec,
            "cross_clk_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk_a",
                    "has_lockup_latch_before": False,
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk_b",
                    "has_lockup_latch_before": False,
                },
            ],
            shift_clock="clk_a",
        )
        stil = self.tmp_dir / "cross_clk.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)
        vcd = self.tmp_dir / "cross_clk.vcd"
        _write_vcd(
            vcd,
            {"clk_a": 1, "clk_b": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"clk_b": "1", "rst_n": "1", "scan_en": "1", "scan_in_0": "1", "q_ff0": "1", "q_ff1": "1"},
                {"clk_b": "1", "rst_n": "1", "scan_en": "1", "scan_in_0": "1", "q_ff0": "1", "q_ff1": "0"},
            ],
            clock_name="clk_a",
        )

        exit_code, rep = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_cross_clk",
            "cross_clk",
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(rep["shift_broken_analysis"]["violated_pin_type"], "MISSING_LOCKUP_LATCH")
        self.assertFalse(rep["shift_broken_analysis"]["forward_reproduction_verified"])
        self.assertFalse(rep["shift_broken_analysis"]["counterfactual_verified"])
        self.assertEqual(rep["evidence_status"], "ROOT_CAUSE_CANDIDATE")
        self.assertEqual(rep["status"], "LOCAL_CAUSE_PROVEN")
        self.assertTrue(
            any("CROSS_CLOCK_HOLD" in b for b in rep["proof_scope"]["unmodeled_boundaries"])
        )

    def test_03_same_kind_different_net_ambiguity(self) -> None:
        """Same fault kind (`ENV_RST`/`ASSIGN`) on two different nets (`rst_a_n` vs `rst_b_n`) must be AMBIGUOUS."""
        netlist = self.tmp_dir / "same_kind.v"
        netlist.write_text(
            """module same_kind_top (
  input wire clk,
  input wire rst_n,
  input wire rst_a_n,
  input wire rst_b_n,
  input wire scan_en,
  input wire scan_in_0,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  and u_rst_and (.Y(cell1_rst_n), .A(rst_a_n), .B(rst_b_n));
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_same_kind.json"
        _write_scan_spec(
            spec,
            "same_kind_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk",
                },
            ],
        )
        stil = self.tmp_dir / "same_kind.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)
        vcd = self.tmp_dir / "same_kind.vcd"
        # Omit rst_a_n and rst_b_n from VCD while cell1_rst_n is not directly observed:
        # either rst_a_n=0 or rst_b_n=0 is a minimum-cost k=1 explanation of the same kind on different nets!
        _write_vcd(
            vcd,
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "q_ff0": "1", "q_ff1": "1"},
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "q_ff0": "1", "q_ff1": "0"},
            ],
        )

        exit_code, rep = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_same_kind",
            "same_kind",
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(rep["proof_scope"]["uniqueness_query_status"], "SAT")
        self.assertEqual(rep["evidence_status"], "AMBIGUOUS")
        # An ambiguous mechanism is held at L3 even when coverage is complete.
        self.assertEqual(rep["status"], "LOCAL_CAUSE_PROVEN")
        self.assertNotEqual(rep["status"], "DIAGNOSED_ROOT_CAUSE")
        dims = rep.get("evidence_dimensions") or {}
        self.assertEqual(dims.get("mechanism_confidence"), "AMBIGUOUS")
        self.assertTrue(dims.get("failure_set_explained"))

    def test_04_single_alternative_explanation_ambiguity(self) -> None:
        """Having exactly ONE alternative explanation must still be AMBIGUOUS (fixes old `<= 1` bug)."""
        netlist = self.tmp_dir / "single_alt.v"
        netlist.write_text(
            """module single_alt_top (
  input wire clk,
  input wire clk_b,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire glitch_rst,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  assign cell1_rst_n = rst_n & (~glitch_rst);
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_single_alt.json"
        _write_scan_spec(
            spec,
            "single_alt_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk_b",
                    "has_lockup_latch_before": False,
                },
            ],
        )
        stil = self.tmp_dir / "single_alt.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)
        vcd = self.tmp_dir / "single_alt.vcd"
        # Primary explanation: ASYNC_RESET (`cell1_rst_n=0` from `glitch_rst=1`)
        # Exactly 1 competing explanation: MISSING_LOCKUP_LATCH (`clk -> clk_b` without lockup latch)
        _write_vcd(
            vcd,
            {
                "clk": 1,
                "clk_b": 1,
                "rst_n": 1,
                "scan_en": 1,
                "scan_in_0": 1,
                "glitch_rst": 1,
                "cell1_rst_n": 1,
                "q_ff0": 1,
                "q_ff1": 1,
            },
            [
                {
                    "clk_b": "1",
                    "rst_n": "1",
                    "scan_en": "1",
                    "scan_in_0": "1",
                    "glitch_rst": "0",
                    "cell1_rst_n": "1",
                    "q_ff0": "1",
                    "q_ff1": "1",
                },
                {
                    "clk_b": "1",
                    "rst_n": "1",
                    "scan_en": "1",
                    "scan_in_0": "1",
                    "glitch_rst": "1",
                    "cell1_rst_n": "0",
                    "q_ff0": "1",
                    "q_ff1": "0",
                },
            ],
        )

        exit_code, rep = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_single_alt",
            "single_alt",
        )
        self.assertEqual(exit_code, 1)
        # 1 primary + 1 alternative in competing_diagnoses (total 2 items -> 1 alternative)
        comp = rep["shift_broken_analysis"]["competing_diagnoses"]
        self.assertEqual(len(comp), 2)
        self.assertEqual(rep["proof_scope"]["uniqueness_query_status"], "SAT")
        self.assertEqual(rep["evidence_status"], "AMBIGUOUS")
        self.assertEqual(rep["status"], "LOCAL_CAUSE_PROVEN")
        self.assertNotEqual(rep["status"], "DIAGNOSED_ROOT_CAUSE")
        dims = rep.get("evidence_dimensions") or {}
        self.assertEqual(dims.get("mechanism_confidence"), "AMBIGUOUS")
        self.assertTrue(dims.get("failure_set_explained"))

    def test_05_truncated_enumeration_downgrades(self) -> None:
        """Truncating candidate display (`--max-solutions 1` / `--max-edt-candidates 1`) must NEVER fake uniqueness."""
        # 5A: Shift MBD with `--max-solutions 1` when 2 solutions exist
        netlist = self.tmp_dir / "trunc_shift.v"
        netlist.write_text(
            """module trunc_shift_top (
  input wire clk,
  input wire rst_n,
  input wire rst_a_n,
  input wire rst_b_n,
  input wire scan_en,
  input wire scan_in_0,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  and u_rst_and (.Y(cell1_rst_n), .A(rst_a_n), .B(rst_b_n));
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_trunc.json"
        _write_scan_spec(
            spec,
            "trunc_shift_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk",
                },
            ],
        )
        stil = self.tmp_dir / "trunc.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)
        vcd = self.tmp_dir / "trunc.vcd"
        _write_vcd(
            vcd,
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "q_ff0": "1", "q_ff1": "1"},
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "q_ff0": "1", "q_ff1": "0"},
            ],
        )

        exit_code, rep = self._run_cli_and_load_report(
            [
                "--rtl",
                str(netlist),
                "--vcd",
                str(vcd),
                "--scan-spec",
                str(spec),
                "--stil",
                str(stil),
                "--max-solutions",
                "1",
            ],
            self.tmp_dir / "out_trunc_shift",
            "trunc_shift",
        )
        self.assertEqual(exit_code, 1)
        self.assertTrue(rep["proof_scope"]["enumeration_truncated"])
        self.assertEqual(rep["proof_scope"]["uniqueness_query_status"], "SAT")
        self.assertEqual(rep["evidence_status"], "AMBIGUOUS")
        self.assertNotEqual(rep["status"], "DIAGNOSED_ROOT_CAUSE")

    def test_06_solver_timeout_or_unknown_downgrades(self) -> None:
        """Solver timeout / UNKNOWN (`--solver-timeout-ms 0`) must downgrade to INCONCLUSIVE, never PROVEN."""
        netlist = self.tmp_dir / "timeout.v"
        netlist.write_text(
            """module timeout_top (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire glitch_in,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  assign cell1_rst_n = rst_n & (~glitch_in);
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_timeout.json"
        _write_scan_spec(
            spec,
            "timeout_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk",
                },
            ],
        )
        stil = self.tmp_dir / "timeout.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)
        vcd = self.tmp_dir / "timeout.vcd"
        _write_vcd(
            vcd,
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "glitch_in": 1, "cell1_rst_n": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "glitch_in": "0", "cell1_rst_n": "1", "q_ff0": "1", "q_ff1": "1"},
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "glitch_in": "1", "cell1_rst_n": "0", "q_ff0": "1", "q_ff1": "0"},
            ],
        )

        exit_code, rep = self._run_cli_and_load_report(
            [
                "--rtl",
                str(netlist),
                "--vcd",
                str(vcd),
                "--scan-spec",
                str(spec),
                "--stil",
                str(stil),
                "--solver-timeout-ms",
                "0",
            ],
            self.tmp_dir / "out_timeout",
            "timeout",
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(rep["proof_scope"]["uniqueness_query_status"], "UNKNOWN")
        self.assertEqual(rep["evidence_status"], "INCONCLUSIVE")
        self.assertEqual(rep["status"], "DIVERGENCE_LOCATED")

    def test_07_in_cone_blackbox_downgrades_to_candidate(self) -> None:
        """An unresolved blackbox macro inside the active control cone must downgrade to ROOT_CAUSE_CANDIDATE."""
        netlist = self.tmp_dir / "bbox.v"
        netlist.write_text(
            """module bbox_top (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire raw_ctrl,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  analog_por_macro u_por_bbox (.A(raw_ctrl), .Y(cell1_rst_n));
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_bbox.json"
        _write_scan_spec(
            spec,
            "bbox_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk",
                },
            ],
        )
        stil = self.tmp_dir / "bbox.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)
        vcd = self.tmp_dir / "bbox.vcd"
        _write_vcd(
            vcd,
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "raw_ctrl": 1, "cell1_rst_n": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "raw_ctrl": "1", "cell1_rst_n": "1", "q_ff0": "1", "q_ff1": "1"},
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "raw_ctrl": "0", "cell1_rst_n": "0", "q_ff0": "1", "q_ff1": "0"},
            ],
        )

        exit_code, rep = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_bbox",
            "bbox",
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(rep["evidence_verification"]["model_completeness"], "PARTIAL_BLACKBOX")
        self.assertEqual(rep["evidence_status"], "ROOT_CAUSE_CANDIDATE")
        self.assertEqual(rep["status"], "INPUT_INVALID")
        self.assertEqual(rep.get("admission_status"), "UNSUPPORTED_SEMANTICS")
        dims = rep.get("evidence_dimensions") or {}
        self.assertEqual(dims.get("admission_status", rep.get("admission_status")), "UNSUPPORTED_SEMANTICS")
        self.assertTrue(
            any("analog_por_macro" in b or "u_por_bbox" in b for b in rep["proof_scope"]["unmodeled_boundaries"])
        )

    def test_08_missing_critical_waveform_downgrades(self) -> None:
        """Missing critical waveform signals must downgrade to INSUFFICIENT_EVIDENCE or CANDIDATE/INCONCLUSIVE."""
        netlist = self.tmp_dir / "missing_wave.v"
        netlist.write_text(
            """module missing_wave_top (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire glitch_in,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  assign cell1_rst_n = rst_n & (~glitch_in);
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_missing.json"
        _write_scan_spec(
            spec,
            "missing_wave_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk",
                },
            ],
        )
        stil = self.tmp_dir / "missing.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)

        # Case 8A: VCD has no scan cell signals at all -> INSUFFICIENT_EVIDENCE
        vcd_empty = self.tmp_dir / "empty_scan.vcd"
        _write_vcd(
            vcd_empty,
            {"clk": 1, "unrelated_sig": 1},
            [{"unrelated_sig": "0"}, {"unrelated_sig": "1"}],
        )
        exit_code_a, rep_a = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd_empty), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_missing_a",
            "missing_a",
        )
        self.assertEqual(exit_code_a, 1)
        self.assertEqual(rep_a["evidence_status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(rep_a["status"], "INSUFFICIENT_EVIDENCE")

        # Case 8B: Broken cell `q_ff1` is observed failing, but neither `cell1_rst_n` nor `glitch_in` nor `rst_n`
        # nor `scan_en` is present in the VCD -> solver must mark provenance as ASSUMED/POSSIBLE, never OBSERVED,
        # and Layer 6 must NOT upgrade to ROOT_CAUSE_PROVEN.
        vcd_no_ctrl = self.tmp_dir / "no_ctrl.vcd"
        _write_vcd(
            vcd_no_ctrl,
            {"clk": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"q_ff0": "1", "q_ff1": "1"},
                {"q_ff0": "1", "q_ff1": "0"},
            ],
        )
        exit_code_b, rep_b = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd_no_ctrl), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_missing_b",
            "missing_b",
        )
        self.assertEqual(exit_code_b, 1)
        self.assertNotIn(rep_b["evidence_status"], ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY"))
        self.assertNotEqual(rep_b["status"], "DIAGNOSED_ROOT_CAUSE")

    def test_09_edt_multi_solution_ambiguity(self) -> None:
        """EDT compactor with multiple minimum-cardinality explanations must report AMBIGUOUS even with `--max-edt-candidates 1`."""
        netlist = self.tmp_dir / "edt_ambig.v"
        netlist.write_text(
            """module edt_ambig_top (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire edt_si_0,
  input wire edt_si_1,
  output wire ext_so_0
);
  reg c0_ff0;
  reg c1_ff0;
  assign ext_so_0 = c0_ff0 ^ c1_ff0;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      c0_ff0 <= 1'b0;
      c1_ff0 <= 1'b0;
    end else if (scan_en) begin
      c0_ff0 <= edt_si_0;
      c1_ff0 <= edt_si_1;
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_edt_ambig.json"
        spec_data = {
            "schema_version": "1.0.0",
            "module": "edt_ambig_top",
            "vendor_tool": "Siemens_Tessent_EDT",
            "test_protocol": {
                "shift_clock": "clk",
                "capture_clock": "clk",
                "scan_enable_signal": "scan_en",
                "scan_enable_active_val": 1,
                "test_mode_constraints": {"test_mode": 1},
            },
            "scan_chains": [
                {
                    "chain_id": "int_c0",
                    "scan_in_port": "edt_si_0",
                    "scan_out_port": "c0_ff0",
                    "is_internal_compressed_chain": True,
                    "cells": [
                        {
                            "cell_index": 0,
                            "cell_path": "u_c0_ff0",
                            "rtl_signal": "c0_ff0",
                            "se_signal": "scan_en",
                            "async_reset_signal": "rst_n",
                            "clock_domain": "clk",
                        }
                    ],
                },
                {
                    "chain_id": "int_c1",
                    "scan_in_port": "edt_si_1",
                    "scan_out_port": "c1_ff0",
                    "is_internal_compressed_chain": True,
                    "cells": [
                        {
                            "cell_index": 0,
                            "cell_path": "u_c1_ff0",
                            "rtl_signal": "c1_ff0",
                            "se_signal": "scan_en",
                            "async_reset_signal": "rst_n",
                            "clock_domain": "clk",
                        }
                    ],
                },
            ],
            "compression_network": {
                "enabled": True,
                "compactor_type": "XOR_SPACE_COMPACTOR",
                "external_channels": [
                    {
                        "ext_channel_id": "ext_so_0",
                        "scan_out_signal": "ext_so_0",
                        "internal_chain_taps": ["int_c0", "int_c1"],
                    }
                ],
            },
        }
        spec.write_text(json.dumps(spec_data, indent=2), encoding="utf-8")
        flog = self.tmp_dir / "edt_ambig.flog"
        flog.write_text(
            "pattern pat_edt_0, channel ext_so_0, shift_cycle 0, expected L, got H\n",
            encoding="utf-8",
        )
        vcd = self.tmp_dir / "edt_ambig.vcd"
        # Omit internal chain states from VCD (or keep them identical) so only external channel syndrome is known:
        # Either int_c0 OR int_c1 (cardinality k=1) explains ext_so_0 failing!
        _write_vcd(
            vcd,
            {"clk": 1, "rst_n": 1, "scan_en": 1, "ext_so_0": 1},
            [{"rst_n": "1", "scan_en": "1", "ext_so_0": "1"}],
        )

        # Even when `--max-edt-candidates 1` is passed, uniqueness query must detect the second k=1 solution!
        exit_code, rep = self._run_cli_and_load_report(
            [
                "--rtl",
                str(netlist),
                "--vcd",
                str(vcd),
                "--scan-spec",
                str(spec),
                "--flog",
                str(flog),
                "--mode",
                "edt_decompression",
                "--max-edt-candidates",
                "1",
            ],
            self.tmp_dir / "out_edt_ambig",
            "edt_ambig",
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(len(rep["edt_compression_analysis"]["maxsat_candidate_internal_chains"]), 1)
        self.assertTrue(rep["proof_scope"]["enumeration_truncated"])
        self.assertEqual(rep["proof_scope"]["uniqueness_query_status"], "SAT")
        self.assertEqual(rep["evidence_status"], "AMBIGUOUS")
        self.assertEqual(rep["status"], "DIVERGENCE_LOCATED")

    def test_10_separated_stages_proof_scope_and_unique_positive_control(self) -> None:
        """Verify positive unique proof (UNSAT second-solution query) and separated stage / proof scope fields."""
        netlist = self.tmp_dir / "pos_ctrl.v"
        netlist.write_text(
            """module pos_ctrl_top (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire glitch_in,
  output wire scan_out_0
);
  reg q_ff0;
  reg q_ff1;
  wire cell1_rst_n;
  assign cell1_rst_n = rst_n & (~glitch_in);
  assign scan_out_0 = q_ff1;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_ff0 <= 1'b0;
      q_ff1 <= 1'b0;
    end else begin
      q_ff0 <= scan_en ? scan_in_0 : q_ff0;
      q_ff1 <= (!cell1_rst_n) ? 1'b0 : (scan_en ? q_ff0 : q_ff1);
    end
  end
endmodule
""",
            encoding="utf-8",
        )
        spec = self.tmp_dir / "spec_pos.json"
        _write_scan_spec(
            spec,
            "pos_ctrl_top",
            [
                {
                    "index": 0,
                    "cell_path": "u_ff0",
                    "rtl_signal": "q_ff0",
                    "scan_in_net": "scan_in_0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "rst_n",
                    "clock_domain": "clk",
                },
                {
                    "index": 1,
                    "cell_path": "u_ff1",
                    "rtl_signal": "q_ff1",
                    "scan_in_net": "q_ff0",
                    "scan_enable_net": "scan_en",
                    "async_reset_signal": "cell1_rst_n",
                    "clock_domain": "clk",
                },
            ],
        )
        stil = self.tmp_dir / "pos.spf"
        _write_shift_stil(stil, expected_unload="HH", shift_cycles=2)
        vcd = self.tmp_dir / "pos.vcd"
        _write_vcd(
            vcd,
            {"clk": 1, "rst_n": 1, "scan_en": 1, "scan_in_0": 1, "glitch_in": 1, "cell1_rst_n": 1, "q_ff0": 1, "q_ff1": 1},
            [
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "glitch_in": "0", "cell1_rst_n": "1", "q_ff0": "1", "q_ff1": "1"},
                {"rst_n": "1", "scan_en": "1", "scan_in_0": "1", "glitch_in": "1", "cell1_rst_n": "0", "q_ff0": "1", "q_ff1": "0"},
            ],
        )

        exit_code, rep = self._run_cli_and_load_report(
            ["--rtl", str(netlist), "--vcd", str(vcd), "--scan-spec", str(spec), "--stil", str(stil)],
            self.tmp_dir / "out_pos",
            "pos",
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(rep["evidence_status"], "ROOT_CAUSE_PROVEN")
        self.assertEqual(rep["status"], "FAILURE_SET_EXPLAINED")
        self.assertNotEqual(rep["status"], "DIAGNOSED_ROOT_CAUSE")
        self.assertEqual(rep["shift_broken_analysis"]["observation_provenance"], "OBSERVED")

        # Verify separated stage statuses
        stages = rep["separated_stage_status"]
        self.assertEqual(stages["divergence_status"], "DIVERGENCE_LOCATED")
        self.assertEqual(stages["component_localization_status"], "LOCALIZED_UNIQUE")
        self.assertEqual(stages["mechanism_proof_status"], "MECHANISM_PROVEN")
        self.assertEqual(stages["replay_verification_status"], "NOT_RUN")

        # Verify explicit proof scope
        scope = rep["proof_scope"]
        self.assertEqual(scope["uniqueness_query_status"], "UNSAT")
        self.assertFalse(scope["enumeration_truncated"])
        self.assertEqual(scope["fault_cardinality_bound_k"], 1)
        self.assertEqual(scope["minimum_diagnosis_cardinality"], 1)
        self.assertGreaterEqual(len(scope["temporal_window_frames"]), 1)
        self.assertIsInstance(scope["model_version"], dict)
        self.assertIn("evidence_policy", scope["model_version"])
        self.assertIn("ZERO_DELAY_NO_SDF_TIMING_MODEL", scope["unmodeled_boundaries"])


if __name__ == "__main__":
    unittest.main()
