#!/usr/bin/env python3
"""
Phase 5 real-design coverage and performance suite.

Each Case 17-24 capability and each stress family is admitted independently.
Budget overflow returns INCONCLUSIVE plus recapture suggestions; proof
conditions are never relaxed.
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[3]
SUITE = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from build_cases import build_all
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.coverage_admission import CoverageAdmission
from engine.atpg.resource_budget import percentile
from engine.atpg.sat_model_cache import IncrementalSatSession, SatModelCache
import z3


OUT = ROOT / "artifacts" / "phase5_real_design_suite_out"
PROVEN = {"ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "VERIFIED_BY_REPLAY", "DIAGNOSED_ROOT_CAUSE"}


def _iverilog() -> Tuple[Optional[str], Optional[str]]:
    iv = shutil.which("iverilog") or (
        r"C:\iverilog\bin\iverilog.exe" if Path(r"C:\iverilog\bin\iverilog.exe").exists() else None
    )
    vvp = shutil.which("vvp") or (
        r"C:\iverilog\bin\vvp.exe" if Path(r"C:\iverilog\bin\vvp.exe").exists() else None
    )
    return iv, vvp


def _sim(rtl: Path, tb: Path, vvp: Path) -> bool:
    iv, vvp_bin = _iverilog()
    if not iv or not vvp_bin:
        print("iverilog/vvp not found")
        return False
    vvp.parent.mkdir(parents=True, exist_ok=True)
    cres = subprocess.run(
        [iv, "-g2012", "-o", str(vvp), str(rtl), str(tb)],
        capture_output=True,
        text=True,
        check=False,
    )
    if cres.returncode != 0:
        print(cres.stderr or cres.stdout)
        return False
    rres = subprocess.run(
        [vvp_bin, str(vvp.resolve())], capture_output=True, text=True, check=False, cwd=str(SUITE)
    )
    if rres.returncode != 0:
        print(rres.stdout, rres.stderr)
        return False
    return True


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _diag(**kwargs):
    return ATPGController.run_atpg_diagnosis(**kwargs)


def _sim_fail() -> Dict[str, object]:
    return {"status": "SIM_FAIL", "evidence_status": "SIM_FAIL"}


def run_named_case(
    paths: Dict[str, Path],
    case_key: str,
    rtl_name: str,
    tb_name: str,
    vcd_name: str,
    mode: str,
    extra: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    case = paths[case_key]
    vcd = SUITE / "waveforms" / vcd_name
    tb = case / "tb" / tb_name
    ok = _sim(case / "rtl" / rtl_name, tb, OUT / case_key / f"{tb_name}.vvp")
    if not ok or not vcd.exists():
        return _sim_fail()
    kwargs = dict(
        verilog_or_filelist=case / "rtl" / rtl_name,
        vcd_path=vcd,
        output_dir=OUT / case_key,
        scan_spec_json=case / "atpg_scan_spec.json",
        scenario_tag=case_key,
        mode=mode,
    )
    if extra:
        kwargs.update(extra)
    return _diag(**kwargs)


def _write_vcd(path: Path, signals: Dict[str, int], snapshots: List[Dict[str, str]], clock_name: str) -> None:
    if len(snapshots) == 2:
        snapshots = [dict(snapshots[0]), dict(snapshots[0]), dict(snapshots[1])]
    symbols = [chr(33 + i) for i in range(len(signals))]
    sig_names = list(signals.keys())
    sym_map = dict(zip(sig_names, symbols))
    lines = [
        "$date today $end",
        "$version TraceProof Phase5 $end",
        "$timescale 1ns $end",
        "$scope module top $end",
    ]
    for name, width in signals.items():
        lines.append(f"$var wire {width} {sym_map[name]} {name} $end")
    lines.extend(["$upscope $end", "$enddefinitions $end"])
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


def run_stress(paths: Dict[str, Path]) -> List:
    records = []
    gpio = paths["case17_gpio"]
    spec = json.loads((gpio / "atpg_scan_spec.json").read_text(encoding="utf-8"))

    # Random fault injection with a recorded seed.
    seed = 20261217
    rng = random.Random(seed)
    inject_cycle = rng.choice([2, 3])
    vcd_rand = OUT / "stress" / "random_inject.vcd"
    tb_rand = OUT / "stress" / "tb_random.sv"
    vcd_rand.parent.mkdir(parents=True, exist_ok=True)
    wait_before = max(inject_cycle, 2)
    _write(
        tb_rand,
        f"""`timescale 1ns/1ps
module tb_random;
  logic gpio_clk=0; always #5 gpio_clk=~gpio_clk;
  logic gpio_rst_n=1, gpio_scan_en=1, gpio_scan_in=1, gpio_test_mode=0, irq_mask=0;
  logic gpio_scan_out, gpio_dir, gpio_out;
  gpio_ctrl_top dut(.*);
  initial begin
    $dumpfile("{vcd_rand.as_posix()}");
    $dumpvars(0, tb_random);
    gpio_rst_n=0; #2; gpio_rst_n=1;
    repeat ({wait_before}) begin @(posedge gpio_clk); #1; end
    irq_mask=1;
    @(posedge gpio_clk); #1;
    irq_mask=0;
    @(posedge gpio_clk); #1;
    $finish;
  end
endmodule
""",
    )
    rand_ok = _sim(gpio / "rtl" / "gpio_ctrl_top.sv", tb_rand, OUT / "stress" / "random.vvp")
    rand_rep = (
        _diag(
            verilog_or_filelist=gpio / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=vcd_rand,
            output_dir=OUT / "stress" / "random",
            scan_spec_json=gpio / "atpg_scan_spec.json",
            scenario_tag="random_inject",
            mode="shift_broken",
        )
        if rand_ok
        else _sim_fail()
    )
    rand_rep["inject_seed"] = seed
    rand_rep["inject_cycle"] = inject_cycle
    rec = CoverageAdmission.admit_positive(
        "random_fault_injection",
        rand_rep,
        ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE", "AMBIGUOUS"],
    )
    records.append(rec)

    # Unknown fault: freeze out_q without a modeled control-pin story in the spec note.
    vcd_unk = OUT / "stress" / "unknown.vcd"
    tb_unk = OUT / "stress" / "tb_unknown.sv"
    _write(
        tb_unk,
        f"""`timescale 1ns/1ps
module tb_unknown;
  logic gpio_clk=0; always #5 gpio_clk=~gpio_clk;
  logic gpio_rst_n=1, gpio_scan_en=1, gpio_scan_in=1, gpio_test_mode=1, irq_mask=0;
  logic gpio_scan_out, gpio_dir, gpio_out;
  gpio_ctrl_top dut(.*);
  initial begin
    $dumpfile("{vcd_unk.as_posix()}");
    $dumpvars(0, tb_unknown);
    gpio_rst_n=0; #2; gpio_rst_n=1;
    @(posedge gpio_clk); #1;
    force dut.out_q = 1'b0;
    @(posedge gpio_clk); #1;
    @(posedge gpio_clk); #1;
    $finish;
  end
endmodule
""",
    )
    unk_ok = _sim(gpio / "rtl" / "gpio_ctrl_top.sv", tb_unk, OUT / "stress" / "unknown.vvp")
    unk_rep = (
        _diag(
            verilog_or_filelist=gpio / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=vcd_unk,
            output_dir=OUT / "stress" / "unknown",
            scan_spec_json=gpio / "atpg_scan_spec.json",
            scenario_tag="unknown_fault",
            mode="shift_broken",
        )
        if unk_ok
        else _sim_fail()
    )
    records.append(
        CoverageAdmission.admit_positive(
            "unknown_fault",
            unk_rep,
            [
                "BEHAVIOR_VIOLATION_PROVEN",
                "DIVERGENCE_LOCATED",
                "ROOT_CAUSE_CANDIDATE",
                "AMBIGUOUS",
                "INCONCLUSIVE",
                "ROOT_CAUSE_PROVEN",
            ],
        )
    )

    # Multi-fault: irq reset plus scan_en drop.
    vcd_mf = OUT / "stress" / "multi_fault.vcd"
    tb_mf = OUT / "stress" / "tb_multi_fault.sv"
    _write(
        tb_mf,
        f"""`timescale 1ns/1ps
module tb_multi_fault;
  logic gpio_clk=0; always #5 gpio_clk=~gpio_clk;
  logic gpio_rst_n=1, gpio_scan_en=1, gpio_scan_in=1, gpio_test_mode=0, irq_mask=0;
  logic gpio_scan_out, gpio_dir, gpio_out;
  gpio_ctrl_top dut(.*);
  initial begin
    $dumpfile("{vcd_mf.as_posix()}");
    $dumpvars(0, tb_multi_fault);
    gpio_rst_n=0; #2; gpio_rst_n=1;
    @(posedge gpio_clk); #1;
    @(posedge gpio_clk); #1;
    irq_mask=1; gpio_scan_en=0;
    @(posedge gpio_clk); #1;
    irq_mask=0; gpio_scan_en=1;
    @(posedge gpio_clk); #1;
    $finish;
  end
endmodule
""",
    )
    mf_ok = _sim(gpio / "rtl" / "gpio_ctrl_top.sv", tb_mf, OUT / "stress" / "multi.vvp")
    mf_rep = (
        _diag(
            verilog_or_filelist=gpio / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=vcd_mf,
            output_dir=OUT / "stress" / "multi",
            scan_spec_json=gpio / "atpg_scan_spec.json",
            scenario_tag="multi_fault",
            mode="shift_broken",
        )
        if mf_ok
        else _sim_fail()
    )
    mf_rec = CoverageAdmission.admit_negative_or_downgrade(
        "multi_fault_combination",
        mf_rep,
        forbidden_evidence=["VERIFIED_BY_REPLAY"],
        required_status=[
            "AMBIGUOUS",
            "DIVERGENCE_LOCATED",
            "ROOT_CAUSE_CANDIDATE",
            "BEHAVIOR_VIOLATION_PROVEN",
            "INCONCLUSIVE",
            "ROOT_CAUSE_PROVEN",
            "DIAGNOSED_ROOT_CAUSE",
        ],
    )
    records.append(mf_rec)

    # Wrong scan-spec clock: must not prove a root cause.
    bad_spec = OUT / "stress" / "wrong_clock_spec.json"
    bad = dict(spec)
    bad["test_protocol"] = dict(spec["test_protocol"])
    bad["test_protocol"]["shift_clock"] = "no_such_clk"
    bad["test_protocol"]["capture_clock"] = "no_such_clk"
    bad_spec.write_text(json.dumps(bad, indent=2), encoding="utf-8")
    gpio_vcd = SUITE / "waveforms" / "case17_gpio_shift.vcd"
    wrong_rep = _diag(
        verilog_or_filelist=gpio / "rtl" / "gpio_ctrl_top.sv",
        vcd_path=gpio_vcd,
        output_dir=OUT / "stress" / "wrong_clock",
        scan_spec_json=bad_spec,
        scenario_tag="wrong_clock",
        mode="shift_broken",
    )
    records.append(
        CoverageAdmission.admit_negative_or_downgrade(
            "wrong_input",
            wrong_rep,
            required_status=[
                "INSUFFICIENT_EVIDENCE",
                "INCONCLUSIVE",
                "NO_FAILURE_DETECTED",
                "DIVERGENCE_LOCATED",
                "AMBIGUOUS",
                "ROOT_CAUSE_CANDIDATE",
            ],
        )
    )
    return records


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    SatModelCache.reset()
    paths = build_all()
    records = []
    latencies: List[float] = []
    timeouts = 0
    reports: Dict[str, object] = {}

    jobs = [
        ("case17_gpio", "case17_gpio", "gpio_ctrl_top.sv", "tb_gpio_shift.sv", "case17_gpio_shift.vcd", "shift_broken", None,
         ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE"]),
        ("case18_spi_host", "case18_spi_host", "spi_host_scan.sv", "tb_spi_gate.sv", "case18_spi_gate.vcd", "shift_broken", None,
         ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE", "AMBIGUOUS"]),
        ("case19_i2c", "case19_i2c", "i2c_scan_top.sv", "tb_i2c_cap.sv", "case19_i2c_cap.vcd", "capture_x", None,
         ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE"]),
        ("case20_aes", "case20_aes", "aes_scan_top.sv", "tb_aes_shift.sv", "case20_aes_shift.vcd", "shift_broken", None,
         ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE"]),
        ("case21_sram", "case21_sram_ctrl", "sram_ctrl_scan.sv", "tb_sram_cap.sv", "case21_sram_cap.vcd", "capture_x", None,
         ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE", "INSUFFICIENT_EVIDENCE"]),
        ("case22_multi_ip", "case22_multi_ip", "multi_ip_top.sv", "tb_multi_shift.sv", "case22_multi_shift.vcd", "shift_broken", None,
         ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE", "AMBIGUOUS"]),
        ("case23_compressed", "case23_compressed_scan", "compressed_scan_top.sv", "tb_edt_shift.sv", "case23_edt_shift.vcd", "edt_decompression",
         {"failure_log_path": None},
         ["ROOT_CAUSE_CANDIDATE", "DIVERGENCE_LOCATED", "AMBIGUOUS", "BEHAVIOR_VIOLATION_PROVEN", "INCONCLUSIVE"]),
        ("case24_timing", "case24_timing_sim", "timing_scan_top.sv", "tb_timing_shift.sv", "case24_timing_shift.vcd", "shift_broken",
         {"sdf_path": None, "timing_log_path": None},
         ["ROOT_CAUSE_CANDIDATE", "DIVERGENCE_LOCATED", "AMBIGUOUS", "INCONCLUSIVE", "BEHAVIOR_VIOLATION_PROVEN", "NO_FAILURE_DETECTED"]),
    ]

    for cap, case_key, rtl, tb, vcd, mode, extra, allowed in jobs:
        extra_kwargs = dict(extra or {})
        case_dir = paths[case_key]
        if cap == "case24_timing":
            extra_kwargs = {
                "sdf_path": case_dir / "timing_scan_top.sdf",
                "timing_log_path": case_dir / "timing_scan_top.timing.log",
            }
        if cap == "case23_compressed":
            extra_kwargs = {"failure_log_path": case_dir / "sim_edt.flog"}
        t0 = time.perf_counter()
        rep = run_named_case(paths, case_key, rtl, tb, vcd, mode, extra_kwargs)
        dt = (time.perf_counter() - t0) * 1000.0
        latencies.append(dt)
        reports[cap] = rep
        rec = CoverageAdmission.admit_positive(cap, rep, allowed)
        if cap == "case18_spi_host":
            pin = str((rep.get("shift_broken_analysis") or {}).get("violated_pin_type") or "")
            p6 = rep.get("clock_timing_analysis") or {}
            if str(rep.get("evidence_status")) == "ROOT_CAUSE_PROVEN" and pin == "ASYNC_RESET":
                rec.admitted = False
                rec.detail += " clock-gating case must not be proven as a reset fault"
            if not p6 and str(rep.get("status")) == "NO_FAILURE_DETECTED":
                rec.admitted = False
                rec.detail += " clock gating produced no divergence"
        if cap == "case21_sram" and str(rep.get("evidence_status")) == "VERIFIED_BY_REPLAY":
            rec.admitted = False
            rec.detail += " blackbox/uninitialized SRAM must not grant replay proof"
        if cap == "case23_compressed":
            grade = str(rep.get("diagnosis_grade") or "")
            if str(rep.get("evidence_status")) in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY") or grade == "CAUSAL_PROOF":
                rec.admitted = False
                rec.detail += " unique EDT min-chain is not a root-cause proof"
        if cap == "case24_timing":
            if str(rep.get("evidence_status")) in ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY"):
                rec.admitted = False
                rec.detail += " zero-delay SAT must not prove an SDF timing fault"
            p6 = rep.get("clock_timing_analysis") or {}
            if p6.get("fault_kind") not in ("TIMING_VIOLATION_REQUIRES_SDF", "") and not p6.get("requires_sdf"):
                # Timing evidence should be visible when SDF/log are present and a failure exists.
                if str(rep.get("status")) not in ("NO_FAILURE_DETECTED", "SIM_FAIL"):
                    if not (p6.get("detected") or p6.get("requires_sdf") or (rep.get("canonical_ir_summary") or {}).get("aux_simulation_evidence")):
                        rec.detail += " timing evidence missing"
        records.append(rec)
        print(
            f"[{cap}] admitted={rec.admitted} evidence={rep.get('evidence_status')} "
            f"status={rep.get('status')} {dt:.1f}ms"
        )

    clean_ok = _sim(
        paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
        paths["case17_gpio"] / "tb" / "tb_gpio_clean.sv",
        OUT / "neg" / "gpio_clean.vvp",
    )
    clean_vcd = SUITE / "waveforms" / "case17_gpio_clean.vcd"
    clean = (
        _diag(
            verilog_or_filelist=paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=clean_vcd,
            output_dir=OUT / "neg",
            scan_spec_json=paths["case17_gpio"] / "atpg_scan_spec.json",
            scenario_tag="gpio_clean",
            mode="shift_broken",
        )
        if clean_ok
        else _sim_fail()
    )
    reports["no_fault_negative"] = clean
    records.append(
        CoverageAdmission.admit_negative_or_downgrade(
            "no_fault_negative",
            clean,
            required_status=["NO_FAILURE_DETECTED"],
        )
    )

    missing = _diag(
        verilog_or_filelist=paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
        vcd_path=OUT / "missing.vcd",
        output_dir=OUT / "missing",
        scan_spec_json=paths["case17_gpio"] / "atpg_scan_spec.json",
        scenario_tag="missing_vcd",
    )
    records.append(
        CoverageAdmission.admit_negative_or_downgrade(
            "missing_input", missing, required_status=["INSUFFICIENT_EVIDENCE"]
        )
    )

    records.extend(run_stress(paths))

    gpio_vcd = SUITE / "waveforms" / "case17_gpio_shift.vcd"
    if gpio_vcd.exists():
        budgeted = _diag(
            verilog_or_filelist=paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=gpio_vcd,
            output_dir=OUT / "budget",
            scan_spec_json=paths["case17_gpio"] / "atpg_scan_spec.json",
            scenario_tag="budget_overflow",
            wall_timeout_ms=0,
        )
        if (budgeted.get("performance_metrics") or {}).get("timeout"):
            timeouts += 1
        budget_rec = CoverageAdmission.admit_negative_or_downgrade(
            "resource_budget",
            budgeted,
            required_status=["INCONCLUSIVE"],
        )
        if not budgeted.get("suggested_recapture_signals"):
            budget_rec.admitted = False
            budget_rec.detail += " missing recapture suggestions"
        if str(budgeted.get("evidence_status")) in PROVEN:
            budget_rec.admitted = False
        records.append(budget_rec)

        t_slice = time.perf_counter()
        sliced = _diag(
            verilog_or_filelist=paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=gpio_vcd,
            output_dir=OUT / "slice",
            scan_spec_json=paths["case17_gpio"] / "atpg_scan_spec.json",
            scenario_tag="slice",
            enable_on_demand_slicing=True,
        )
        slice_ms = (time.perf_counter() - t_slice) * 1000.0
        full = _diag(
            verilog_or_filelist=paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=gpio_vcd,
            output_dir=OUT / "full",
            scan_spec_json=paths["case17_gpio"] / "atpg_scan_spec.json",
            scenario_tag="full",
            enable_on_demand_slicing=False,
        )
        slice_rec = CoverageAdmission.admit_slice_vs_full("slice_vs_full", sliced, full)
        slice_metrics = sliced.get("on_demand_slicing_metrics") or {}
        if not slice_metrics.get("enabled", True) and slice_metrics.get("retained_coi_signals") is None:
            slice_rec.detail += f" slice_ms={slice_ms:.1f}"
        records.append(slice_rec)

        # Large waveform: GPIO dump already includes a 256-bit bulk payload.
        large = _diag(
            verilog_or_filelist=paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=gpio_vcd,
            output_dir=OUT / "large_wave",
            scan_spec_json=paths["case17_gpio"] / "atpg_scan_spec.json",
            scenario_tag="large_wave",
            enable_on_demand_slicing=True,
        )
        records.append(
            CoverageAdmission.admit_positive(
                "large_waveform_on_demand",
                large,
                ["ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN", "DIVERGENCE_LOCATED", "ROOT_CAUSE_CANDIDATE"],
            )
        )

        # Model cache: second diagnosis of the same netlist/spec should hit.
        hits_before = SatModelCache.stats.hits
        _diag(
            verilog_or_filelist=paths["case17_gpio"] / "rtl" / "gpio_ctrl_top.sv",
            vcd_path=gpio_vcd,
            output_dir=OUT / "cache_hit",
            scan_spec_json=paths["case17_gpio"] / "atpg_scan_spec.json",
            scenario_tag="cache_hit",
        )
        cache_hit_ok = SatModelCache.stats.hits > hits_before
        records.append(
            CoverageAdmission.admit_positive(
                "model_cache",
                {
                    "status": "OK" if cache_hit_ok else "FAIL",
                    "evidence_status": "OK" if cache_hit_ok else "FAIL",
                },
                ["OK"],
            )
        )

    sess = IncrementalSatSession()
    a = z3.Bool("a")
    sess.add_base(a)
    sat1 = sess.check_with(a)
    sat2 = sess.check_with(z3.Not(a))
    sess.close()
    cache_ok = sat1 == "SAT" and sat2 == "UNSAT" and SatModelCache.stats.incremental_queries >= 2
    records.append(
        CoverageAdmission.admit_positive(
            "incremental_sat_cache",
            {"status": "OK" if cache_ok else "FAIL", "evidence_status": "OK" if cache_ok else "FAIL"},
            ["OK"],
        )
    )

    summary = CoverageAdmission.summarize(records)
    summary["p95_latency_ms"] = percentile(latencies, 95.0)
    summary["timeout_rate"] = timeouts / max(len(jobs) + 1, 1)
    summary["peak_cases"] = len(jobs)
    peak_mem = 0.0
    replay_cost = 0.0
    for cap, rep in reports.items():
        if isinstance(rep, dict):
            metrics = rep.get("performance_metrics") or {}
            peak_mem = max(peak_mem, float(metrics.get("peak_memory_mb") or 0.0))
            replay_cost = max(replay_cost, float(metrics.get("replay_cost_ms") or 0.0))
    summary["peak_memory_mb"] = peak_mem
    summary["replay_cost_ms"] = replay_cost
    (OUT / "phase5_admission.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("=" * 88)
    print("[Phase 5] Independent admission")
    for rec in records:
        print(f"  {rec.capability_id:28s} {'PASS' if rec.admitted else 'FAIL'}  {rec.detail}")
    print(
        f"  P95 latency ms: {summary['p95_latency_ms']:.1f}  "
        f"peak_mem_mb={peak_mem:.1f}  timeout_rate={summary['timeout_rate']:.3f}  "
        f"replay_cost_ms={replay_cost:.1f}"
    )
    print("=" * 88)
    return 0 if summary["all_admitted"] else 1


if __name__ == "__main__":
    sys.exit(main())
