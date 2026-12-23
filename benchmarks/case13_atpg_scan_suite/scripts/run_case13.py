#!/usr/bin/env python3
"""
Case 13 — End-to-End ATPG Scan Simulation Automated Trace & Debug Suite (`run_case13.py`).

Verifies all 3 industrial ATPG failure scenarios using real `iverilog` (or deterministic 3-valued
VCD emitter fallback) + the 5 TraceProof composable SAT/MaxSAT primitives (`P1..P5`):
  - Scenario 13A (`shift_broken`):
    Scan chain `sc_main` shifts `1, 1, 1, 1`; on shift cycle 3, `func_ctrl_a & func_ctrl_b`
    glitches while `test_mode=0`, pulling `cell2_rst_n=0` and breaking `sc0_ff2` (cell #2).
    Verifies Primitive P2 + P3 pinpoint `sc0_ff2` at cycle 3 and prove `cell2_rst_n=0` under
    prime implicant `{func_ctrl_a=1, func_ctrl_b=1, test_mode=0, rst_n=1}`.
  - Scenario 13B (`capture_x_mismatch`):
    Clean shift loads `sc_main`, then `scan_en=0` Capture pulse occurs with TWO X-sources:
      * `sram_uninit_rdata = X` with `sram_read_en = 1` (unmasked -> taints `sc0_ff2`)
      * `analog_pll_lock_x = X` with `analog_iso_en = 0` (masked by Kleene AND-0!)
    Verifies Primitive P4 (Dual-Rail `{0, 1, X}` SAT) isolates `sram_uninit_rdata` as the sole
    active root X-generator while proving `analog_pll_lock_x` is an innocent masked X-source!
  - Scenario 13C (`edt_decompression`):
    4 internal chains (`int_c0..int_c3`) feed 2 external XOR compactor channels (`edt_so_ch0`,
    `edt_so_ch1`). Both `edt_so_ch0` and `edt_so_ch1` fail at shift cycle 1.
    Verifies Primitive P5 (MaxSAT minimum-cardinality de-aliasing) uniquely isolates shared
    internal sub-chain `int_c2` (`int_c2_ff0` @ shift_cycle=1) with cardinality=1!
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


def _find_iverilog() -> tuple[str | None, str | None]:
    iv = shutil.which("iverilog") or (
        r"C:\iverilog\bin\iverilog.exe"
        if Path(r"C:\iverilog\bin\iverilog.exe").exists()
        else None
    )
    vvp = shutil.which("vvp") or (
        r"C:\iverilog\bin\vvp.exe"
        if Path(r"C:\iverilog\bin\vvp.exe").exists()
        else None
    )
    return iv, vvp


def _compile_and_run_tb(rtl_path: Path, tb_path: Path, vvp_path: Path) -> bool:
    iv, vvp = _find_iverilog()
    if not iv or not vvp:
        return False
    c_res = subprocess.run(
        [iv, "-g2012", "-o", str(vvp_path), str(rtl_path), str(tb_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if c_res.returncode != 0:
        print("iverilog compile error:", c_res.stderr)
        return False
    r_res = subprocess.run(
        [vvp, str(vvp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return r_res.returncode == 0


def _build_scenario_13a_shift_broken(rtl_path: Path, out_dir: Path) -> Path:
    vcd_path = out_dir / "sim_13a_shift_broken.vcd"
    tb_path = out_dir / "tb_13a_shift_broken.sv"
    tb_code = f"""`timescale 1ns / 1ps
module tb_13a_shift_broken;
  logic clk = 0;
  always #5 clk = ~clk;
  logic rst_n = 1, scan_en = 1, test_mode = 0, scan_in_0 = 1;
  logic scan_out_0;
  logic func_ctrl_a = 0, func_ctrl_b = 0;
  logic sram_uninit_rdata = 0, sram_read_en = 0, analog_pll_lock_x = 0, analog_iso_en = 0;
  logic edt_si_0 = 0, edt_si_1 = 0, edt_so_ch0, edt_so_ch1;

  atpg_scan_diag_top dut (.*);

  initial begin
    $dumpfile("{vcd_path.as_posix()}");
    $dumpvars(0, tb_13a_shift_broken);
    rst_n = 0; #2; rst_n = 1;
    // Shift cycle 1: sc0_ff0 <= 1
    @(posedge clk); #1;
    // Shift cycle 2: sc0_ff1 <= 1, sc0_ff0 <= 1
    @(posedge clk); #1;
    // Before Shift cycle 3: glitch func_ctrl_a & func_ctrl_b while test_mode=0!
    // sc0_ff2 should receive sc0_ff1=1, but cell2_rst_n=0 forces sc0_ff2 <= 0!
    func_ctrl_a = 1; func_ctrl_b = 1;
    @(posedge clk); #1;
    func_ctrl_a = 0; func_ctrl_b = 0;
    @(posedge clk); #1;
    $finish;
  end
endmodule
"""
    tb_path.write_text(tb_code, encoding="utf-8")
    _compile_and_run_tb(rtl_path, tb_path, out_dir / "sim_13a.vvp")
    return vcd_path


def _build_scenario_13b_capture_x(rtl_path: Path, out_dir: Path) -> Path:
    vcd_path = out_dir / "sim_13b_capture_x.vcd"
    tb_path = out_dir / "tb_13b_capture_x.sv"
    tb_code = f"""`timescale 1ns / 1ps
module tb_13b_capture_x;
  logic clk = 0;
  always #5 clk = ~clk;
  logic rst_n = 1, scan_en = 1, test_mode = 1, scan_in_0 = 1;
  logic scan_out_0;
  logic func_ctrl_a = 0, func_ctrl_b = 0;
  logic sram_uninit_rdata = 0, sram_read_en = 1, analog_pll_lock_x = 0, analog_iso_en = 0;
  logic edt_si_0 = 0, edt_si_1 = 0, edt_so_ch0, edt_so_ch1;

  atpg_scan_diag_top dut (.*);

  initial begin
    $dumpfile("{vcd_path.as_posix()}");
    $dumpvars(0, tb_13b_capture_x);
    rst_n = 0; #2; rst_n = 1;
    // Shift in 2 cycles cleanly with scan_en = 1
    @(posedge clk); #1;
    @(posedge clk); #1;
    // Switch to Capture mode (scan_en = 0):
    // Inject X on BOTH `sram_uninit_rdata` (unmasked, sram_read_en=1)
    // and `analog_pll_lock_x` (masked, analog_iso_en=0)
    scan_en = 0;
    sram_uninit_rdata = 1'bx;
    analog_pll_lock_x = 1'bx;
    analog_iso_en = 0;
    sram_read_en = 1;
    @(posedge clk); #1;
    $finish;
  end
endmodule
"""
    tb_path.write_text(tb_code, encoding="utf-8")
    _compile_and_run_tb(rtl_path, tb_path, out_dir / "sim_13b.vvp")
    return vcd_path


def _build_scenario_13c_edt_compression(rtl_path: Path, out_dir: Path) -> tuple[Path, Path, Path]:
    vcd_path = out_dir / "sim_13c_edt.vcd"
    tb_path = out_dir / "tb_13c_edt.sv"
    flog_path = out_dir / "sim_13c_edt.flog"
    spec_13c_path = out_dir / "atpg_scan_spec_13c_edt.json"

    base_spec = json.loads(
        (ROOT / "benchmarks/case13_atpg_scan_suite/atpg_scan_spec.json").read_text(encoding="utf-8")
    )
    base_spec["vendor_tool"] = "Siemens_Tessent_EDT"
    base_spec["compression_network"]["enabled"] = True
    spec_13c_path.write_text(json.dumps(base_spec, indent=2), encoding="utf-8")

    # Failure log reporting simultaneous syndrome on BOTH external channels `edt_so_ch0` and `edt_so_ch1` at shift_cycle 1
    flog_path.write_text(
        "pattern pat_edt_0, channel edt_so_ch0, shift_cycle 1, expected L, got H\n"
        "pattern pat_edt_0, channel edt_so_ch1, shift_cycle 1, expected L, got H\n",
        encoding="utf-8",
    )

    tb_code = f"""`timescale 1ns / 1ps
module tb_13c_edt;
  logic clk = 0;
  always #5 clk = ~clk;
  logic rst_n = 1, scan_en = 1, test_mode = 1, scan_in_0 = 0;
  logic scan_out_0;
  logic func_ctrl_a = 0, func_ctrl_b = 0;
  logic sram_uninit_rdata = 0, sram_read_en = 0, analog_pll_lock_x = 0, analog_iso_en = 0;
  logic edt_si_0 = 0, edt_si_1 = 0, edt_so_ch0, edt_so_ch1;

  atpg_scan_diag_top dut (.*);

  initial begin
    $dumpfile("{vcd_path.as_posix()}");
    $dumpvars(0, tb_13c_edt);
    rst_n = 0; #2; rst_n = 1;
    // Capture cycle loads int_c2_ff0 <= 1 (faulty capture in internal chain int_c2)
    scan_en = 0;
    @(posedge clk); #1;
    // Shift cycle 0 & 1
    scan_en = 1;
    @(posedge clk); #1;
    @(posedge clk); #1;
    $finish;
  end
endmodule
"""
    tb_path.write_text(tb_code, encoding="utf-8")
    _compile_and_run_tb(rtl_path, tb_path, out_dir / "sim_13c.vvp")
    return vcd_path, spec_13c_path, flog_path


def main() -> int:
    case_dir = ROOT / "benchmarks" / "case13_atpg_scan_suite"
    rtl_path = case_dir / "rtl" / "atpg_scan_diag_top.sv"
    spec_path = case_dir / "atpg_scan_spec.json"
    out_dir = ROOT / "artifacts" / "case13_atpg_suite_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Scenario 13A: Shift Chain Broken (`sc0_ff2` async/sync reset glitch at shift cycle 3)
    vcd_13a = _build_scenario_13a_shift_broken(rtl_path, out_dir)
    rep_13a = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_path,
        vcd_path=vcd_13a,
        output_dir=out_dir,
        scan_spec_json=spec_path,
        scenario_tag="13a_shift_broken",
    )

    # 2. Scenario 13B: Capture X-State Pollution (Dual-Rail `{0, 1, X}` SAT)
    vcd_13b = _build_scenario_13b_capture_x(rtl_path, out_dir)
    rep_13b = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_path,
        vcd_path=vcd_13b,
        output_dir=out_dir,
        scan_spec_json=spec_path,
        scenario_tag="13b_capture_x",
        mode="capture_x",
    )

    # 3. Scenario 13C: EDT / DFTMAX 4-to-2 XOR Compactor MaxSAT De-Aliasing
    vcd_13c, spec_13c, flog_13c = _build_scenario_13c_edt_compression(rtl_path, out_dir)
    rep_13c = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_path,
        vcd_path=vcd_13c,
        output_dir=out_dir,
        scan_spec_json=spec_13c,
        failure_log_path=flog_13c,
        scenario_tag="13c_edt_maxsat",
    )

    print("=" * 96)
    print("[Case 13] TraceProof Neuro-Symbolic ATPG Scan Simulation Diagnosis Suite (P1..P5)")
    print("=" * 96)
    print(f"  [13A Shift Broken]   : {rep_13a.get('root_cause_summary')}")
    print(f"  [13B Capture Dual-X] : {rep_13b.get('root_cause_summary')}")
    print(f"  [13C EDT MaxSAT]     : {rep_13c.get('root_cause_summary')}")
    print("=" * 96)

    ok_13a = (
        rep_13a.get("status") == "DIAGNOSED_ROOT_CAUSE"
        and rep_13a.get("diagnosed_mode") == "shift_broken"
        and rep_13a.get("failure_coordinates", {}).get("broken_cell_index") == 2
        and rep_13a.get("shift_broken_analysis", {}).get("violated_net") == "cell2_rst_n"
    )
    cx = rep_13b.get("capture_x_mismatch_analysis", {})
    root_x_names = [r["signal"] for r in cx.get("root_x_sources", [])]
    masked_x_names = cx.get("masked_innocent_x_sources", [])
    ok_13b = (
        rep_13b.get("status") == "DIAGNOSED_ROOT_CAUSE"
        and rep_13b.get("diagnosed_mode") == "capture_x_mismatch"
        and "sram_uninit_rdata" in root_x_names
        and "analog_pll_lock_x" in masked_x_names
    )
    edt_cands = rep_13c.get("edt_compression_analysis", {}).get(
        "maxsat_candidate_internal_chains", []
    )
    ok_13c = (
        rep_13c.get("diagnosed_mode") == "edt_decompression"
        and bool(edt_cands)
        and edt_cands[0]["internal_chains"] == ["int_c2"]
        and edt_cands[0]["cardinality"] == 1
        and rep_13c.get("evidence_status") not in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY")
        and rep_13c.get("diagnosis_grade") == "CHAIN_LOCALIZED"
        and rep_13c.get("status") != "DIAGNOSED_ROOT_CAUSE"
    )

    if ok_13a and ok_13b and ok_13c:
        print("[Case 13] PASS — All 3 ATPG Scan Simulation Diagnosis Modes Verified (13A/13B/13C)")
        return 0

    print(f"[Case 13] FAIL — ok_13a={ok_13a}, ok_13b={ok_13b}, ok_13c={ok_13c}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
