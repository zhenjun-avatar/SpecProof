#!/usr/bin/env python3
"""
Case 14 — Production Phase 2 Verification Suite (`run_case14.py`).

Tests the 3 production-grade Phase 2 upgrades on a pure structural Gate-Level Verilog Netlist
(`gate_scan_core.v`) + Foundry Liberty (`.lib`) library (`tsmc7nm_stdcells.lib`):
  1. Phase 2A (`GateLibertyCompiler` + Pure-Netlist Scan Chain & Lockup Latch Extraction):
     - Compiles `SDFFRPQ_X1`, `LOCKUP_LATCHN_X1`, `AOI21_X1`, `AND2_X1`, `XOR2_X1`, `INV_X1`
       solely from `tsmc7nm_stdcells.lib` without any RTL `assign` or `always_ff` in `gate_scan_core.v`!
     - Automatically traces `scan_in_0 -> u_sdff_0 -> u_sdff_1 -> [u_lockup_1_2] -> u_sdff_2 -> u_sdff_3`
       and detects `has_preceding_lockup_latch = True` on `u_sdff_2`.
  2. Phase 2B (`OnDemandWaveSlicer` Static `(Pattern, Shift_Cycle) -> ScanCell` Inverse Mapping
     & COI Signal Pruning):
     - Given `.flog` failure `pattern pat_gate_0, chain sc_scan_in_0, shift_cycle 1, expected H, got X`,
       analytically maps `shift_cycle=1` on a 4-cell chain to `cell_index = (4 - 1) - 1 = 2`
       (`u_top/u_sdff_2`, net `q_ff2`) in ZERO waveform time!
     - Slices the VCD by COI signal whitelist, pruning out the unrelated `bg_w0..bg_w7` background nets.
  3. End-to-End Gate-Level Shift Broken (`AOI21_X1` reset glitch) & Capture Dual-Rail X-Pollution
     (`sram_uninit_rdata` unmasked vs `analog_pll_lock_x` masked).
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor


def _run_iverilog(files: list[Path], vvp_out: Path) -> bool:
    iv = shutil.which("iverilog") or r"C:\iverilog\bin\iverilog.exe"
    vvp = shutil.which("vvp") or r"C:\iverilog\bin\vvp.exe"
    c = subprocess.run(
        [iv, "-g2012", "-o", str(vvp_out)] + [str(f) for f in files],
        capture_output=True,
        text=True,
        check=False,
    )
    if c.returncode != 0:
        print("iverilog error:", c.stderr)
        return False
    r = subprocess.run([vvp, str(vvp_out)], capture_output=True, text=True, check=False)
    return r.returncode == 0


def main() -> int:
    case_dir = ROOT / "benchmarks" / "case14_production_gate_liberty_atpg"
    lib_path = case_dir / "lib" / "tsmc7nm_stdcells.lib"
    sim_prim_path = case_dir / "rtl" / "tsmc7nm_sim_primitives.v"
    gate_netlist = case_dir / "rtl" / "gate_scan_core.v"
    out_dir = ROOT / "artifacts" / "case14_production_gate_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Verify Phase 2A: Pure Gate-Level + Liberty (.lib) Scan Topology & Lockup Latch Extraction
    auto_spec_path = out_dir / "gate_auto_scan_spec.json"
    ir, parsed = ScanTopologyExtractor.extract_from_netlist(
        verilog_or_filelist=gate_netlist,
        liberty_path=lib_path,
        output_spec_path=auto_spec_path,
    )

    chain = next(iter(ir.scan_chains.values()))
    cells = chain.cells
    lockup_detected = len(cells) == 4 and cells[2].has_preceding_lockup_latch and cells[2].rtl_signal == "q_ff2"

    # 2. Simulate Gate-Level Shift Broken (`AOI21_X1` reset glitch on `u_sdff_2`)
    vcd_14a = out_dir / "sim_14a_gate_shift_broken.vcd"
    tb_14a = out_dir / "tb_14a_gate_shift.sv"
    tb_14a.write_text(
        f"""`timescale 1ns / 1ps
module tb_14a_gate_shift;
  logic clk = 0;
  always #5 clk = ~clk;
  logic rst_n = 1, scan_en = 1, test_mode = 1, scan_in_0 = 1, scan_out_0;
  logic glitch_en_a = 0, glitch_en_b = 0;
  logic sram_uninit_rdata = 0, sram_read_en = 0, analog_pll_lock_x = 0, analog_iso_en = 0;
  logic bg_in_0 = 1, bg_in_1 = 0, bg_out_0;

  gate_scan_core dut (.*);

  initial begin
    $dumpfile("{vcd_14a.as_posix()}");
    $dumpvars(0, tb_14a_gate_shift);
    rst_n = 0; #2; rst_n = 1;
    @(posedge clk); #1; bg_in_0 = ~bg_in_0;
    @(posedge clk); #1; bg_in_1 = ~bg_in_1;
    // Trigger AOI21_X1 reset glitch before shift cycle 3
    glitch_en_a = 1; glitch_en_b = 1;
    @(posedge clk); #1;
    glitch_en_a = 0; glitch_en_b = 0;
    @(posedge clk); #1;
    $finish;
  end
endmodule
""",
        encoding="utf-8",
    )
    _run_iverilog([sim_prim_path, gate_netlist, tb_14a], out_dir / "sim_14a.vvp")

    rep_14a = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=gate_netlist,
        vcd_path=vcd_14a,
        output_dir=out_dir,
        liberty_path=lib_path,
        enable_on_demand_slicing=True,
        scenario_tag="14a_gate_shift_broken",
    )

    # 3. Simulate Gate-Level Capture X-Pollution + `.flog` Static Inverse Mapping & COI Slicing
    vcd_14b = out_dir / "sim_14b_gate_capture_x.vcd"
    flog_14b = out_dir / "sim_14b_gate_capture.flog"
    # On a 4-cell chain (indices 0,1,2,3), `shift_cycle 1` unloads `cell_index = (4 - 1) - 1 = 2` (`u_sdff_2`)!
    flog_14b.write_text(
        f"pattern pat_gate_0, chain {chain.chain_id}, shift_cycle 1, expected H, got X\n",
        encoding="utf-8",
    )
    tb_14b = out_dir / "tb_14b_gate_capture_x.sv"
    tb_14b.write_text(
        f"""`timescale 1ns / 1ps
module tb_14b_gate_capture_x;
  logic clk = 0;
  always #5 clk = ~clk;
  logic rst_n = 1, scan_en = 1, test_mode = 1, scan_in_0 = 1, scan_out_0;
  logic glitch_en_a = 0, glitch_en_b = 0;
  logic sram_uninit_rdata = 0, sram_read_en = 1, analog_pll_lock_x = 0, analog_iso_en = 0;
  logic bg_in_0 = 1, bg_in_1 = 1, bg_out_0;

  gate_scan_core dut (.*);

  initial begin
    $dumpfile("{vcd_14b.as_posix()}");
    $dumpvars(0, tb_14b_gate_capture_x);
    rst_n = 0; #2; rst_n = 1;
    @(posedge clk); #1;
    @(posedge clk); #1;
    // Capture cycle (scan_en = 0): inject X on both sram_uninit_rdata and analog_pll_lock_x
    scan_en = 0;
    sram_uninit_rdata = 1'bx;
    analog_pll_lock_x = 1'bx;
    sram_read_en = 1;
    analog_iso_en = 0;
    @(posedge clk); #1;
    $finish;
  end
endmodule
""",
        encoding="utf-8",
    )
    _run_iverilog([sim_prim_path, gate_netlist, tb_14b], out_dir / "sim_14b.vvp")

    rep_14b = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=gate_netlist,
        vcd_path=vcd_14b,
        output_dir=out_dir,
        liberty_path=lib_path,
        failure_log_path=flog_14b,
        enable_on_demand_slicing=True,
        scenario_tag="14b_gate_capture_x",
        mode="capture_x",
    )

    slicing = rep_14b.get("on_demand_slicing_metrics", {})
    inv_maps = slicing.get("static_inverse_mappings", [])

    print("=" * 96)
    print("[Case 14] Phase 2 Production Gate-Level + Liberty (.lib) + On-Demand COI Slicer Suite")
    print("=" * 96)
    print(
        f"  [Phase 2A Gate+Lib] : Extracted {len(cells)} SDFFRPQ_X1 cells; "
        f"u_sdff_2 lockup_latch={lockup_detected}, AOI21_X1 reset net='{cells[2].async_reset_signal}'"
    )
    if inv_maps:
        m0 = inv_maps[0]
        print(
            f"  [Phase 2B InvMap]   : .flog (chain={m0['chain_or_channel']}, shift_cycle={m0['shift_cycle']}) "
            f"--> cell #{m0['mapped_cell_index']} ({m0['mapped_cell_path']}, RTL='{m0['mapped_rtl_signal']}')"
        )
    print(
        f"  [Phase 2B Slicer]   : VCD signals={slicing.get('retained_coi_signals')}/{slicing.get('total_vcd_signals')} "
        f"(pruned {slicing.get('signal_pruning_ratio', 0)*100:.1f}% unrelated nets)"
    )
    print(f"  [14A Gate Shift]    : {rep_14a.get('root_cause_summary')}")
    print(f"  [14B Gate Capture-X]: {rep_14b.get('root_cause_summary')}")
    print("=" * 96)

    ok_2a = lockup_detected and cells[2].async_reset_signal == "cell2_rst_n"
    ok_2b = (
        bool(inv_maps)
        and inv_maps[0]["mapped_cell_index"] == 2
        and inv_maps[0]["mapped_rtl_signal"] == "q_ff2"
        and slicing.get("signal_pruning_ratio", 0.0) > 0.20
    )
    ok_14a = (
        rep_14a.get("status") == "DIAGNOSED_ROOT_CAUSE"
        and rep_14a.get("diagnosed_mode") == "shift_broken"
        and rep_14a.get("shift_broken_analysis", {}).get("violated_net") == "cell2_rst_n"
    )
    cx = rep_14b.get("capture_x_mismatch_analysis", {})
    ok_14b = (
        rep_14b.get("status") == "DIAGNOSED_ROOT_CAUSE"
        and rep_14b.get("diagnosed_mode") == "capture_x_mismatch"
        and [r["signal"] for r in cx.get("root_x_sources", [])] == ["sram_uninit_rdata"]
        and "analog_pll_lock_x" in cx.get("masked_innocent_x_sources", [])
    )

    if ok_2a and ok_2b and ok_14a and ok_14b:
        print("[Case 14] PASS — Phase 2 Gate-Level + Liberty (.lib) + On-Demand COI Slicer Verified!")
        return 0

    print(f"[Case 14] FAIL — ok_2a={ok_2a}, ok_2b={ok_2b}, ok_14a={ok_14a}, ok_14b={ok_14b}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
