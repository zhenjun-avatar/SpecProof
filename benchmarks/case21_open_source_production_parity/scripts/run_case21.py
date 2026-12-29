#!/usr/bin/env python3
"""
Case 21 — Open-Source Production Parity End-to-End Runner.

Exercises all three phases of the non-commercial EDA production-parity stack:
  - Phase 1: Real OpenTitan `rv_timer` SKY130 gate-level DFTWeaver shell wrapping
             (Bare + OCC + EDT + Pipeline) & Bug Arena 7D L5 Replay Oracle
  - Phase 2: Native FST waveform intake/TB, industrial IEEE 1450.1 STIL round-trip,
             dirty VCD (`$dumpoff`) + truncated noisy `.flog` + concurrent multi-faults
  - Phase 3: Live `ATPGController.run_atpg_diagnosis` runs with the self-developed
             COI Dynamic Timing Engine (`SETUP_HOLD`, `RECOVERY_REMOVAL`, static STA
             false-alarm rejection, and fail-closed `NO_SDF`).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bug_arena import (  # noqa: E402
    ArenaCaseMaterializer,
    GroundTruthContract,
    OracleComparator,
    STRESS_ARENA_SCENARIOS,
    TIMING_ARENA_SCENARIOS,
    get_scenario_by_id,
)
from bug_arena.perturbations import (  # noqa: E402
    FlogTruncatedNoisyPerturbation,
    VcdDumpoffTruncationPerturbation,
)
from dft_weaver import (  # noqa: E402
    DFTWeaverEngine,
    DFTWeaverRecipe,
    OCCControllerConfig,
    RealCoreWrapConfig,
    SpatialCompactorConfig,
)
from engine.atpg.atpg_controller import ATPGController  # noqa: E402
from engine.atpg.io.diagnosis_bundle import load_diagnosis_bundle  # noqa: E402
from engine.atpg.io.fst_wave_adapter import (  # noqa: E402
    build_minimal_fst_header_bytes,
    inspect_fst_header,
)
from frontend_passes.atpg_aux_adapters import ATPGAuxAdapters  # noqa: E402
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters  # noqa: E402
from pattern_forge import DynamicFaultStimulusSpec, PatternForgeEngine  # noqa: E402


OUT_DEFAULT = ROOT / "artifacts" / "case21_open_source_production_parity_out"
RV_TIMER_DFT = ROOT / "artifacts" / "cross_ip_rv_timer_out" / "dft"


def _build_base_4cell_design(work_dir: Path) -> Dict[str, Path]:
    """Weave a clean 1-chain 4-cell DFT bundle via DFTWeaver + PatternForge (no sim)."""
    recipe = DFTWeaverRecipe(
        module_name="c21_scan_dut",
        num_chains=1,
        cells_per_chain=4,
        clock_domains=["clk_i"],
        capture_pulse_count=0,
    )
    handoff = DFTWeaverEngine.weave_and_export(recipe, work_dir / "dft")
    pf = PatternForgeEngine.generate_and_compile(
        netlist_path=handoff.netlist_path,
        scan_spec_path=handoff.scan_spec_path,
        out_dir=work_dir / "pat",
        time_frames=1,
        run_simulation=False,
    )
    return {
        "rtl": handoff.netlist_path,
        "scan_spec": handoff.scan_spec_path,
        "scandef": handoff.scandef_path,
        "stil": pf.stil_path,
        "wgl": pf.wgl_path,
        "tb": pf.tb_path,
        "cell1_path": handoff.scan_chains[0].cells[1].cell_path,
    }


def _write_case21_sdf(path: Path, cell1_path: str) -> Path:
    sdf_text = "\n".join(
        [
            "(DELAYFILE",
            '  (SDFVERSION "3.0")',
            '  (DESIGN "c21_scan_dut")',
            "  (DIVIDER /)",
            "  (TIMESCALE 1ns)",
            "  (CELL",
            '    (CELLTYPE "c21_scan_dut")',
            "    (INSTANCE)",
            "    (DELAY",
            "      (ABSOLUTE",
            f"        (INTERCONNECT clk_i {cell1_path}/CLK (0.250:0.250:0.250))",
            f"        (INTERCONNECT c0_cell0_q {cell1_path}/SCD (0.050:0.050:0.050))",
            "      )",
            "    )",
            "  )",
            "  (CELL",
            '    (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1")',
            f"    (INSTANCE {cell1_path})",
            "    (DELAY",
            "      (ABSOLUTE",
            "        (IOPATH (posedge CLK) Q (0.200:0.250:0.300) (0.200:0.250:0.300))",
            "      )",
            "    )",
            "    (TIMINGCHECK",
            "      (SETUPHOLD SCD (posedge CLK) (0.500:0.600:0.700) (0.400:0.500:0.600))",
            "      (RECREM (posedge RESET_B) (posedge CLK) (0.600:0.700:0.800) (0.300:0.350:0.400))",
            "    )",
            "  )",
            ")",
            "",
        ]
    )
    path.write_text(sdf_text, encoding="utf-8")
    return path


def _write_4cell_vcd(path: Path, body_lines: List[str]) -> Path:
    header = [
        "$timescale 100ps $end",
        "$scope module tb $end",
        "$scope module dut $end",
        "$var wire 1 ! clk_i $end",
        "$var wire 1 \" rst_ni $end",
        "$var wire 1 # scan_enable_1 $end",
        "$var wire 1 $ scan_in_0 $end",
        "$var wire 1 % c0_cell0_q $end",
        "$var wire 1 & c0_cell1_q $end",
        "$var wire 1 ' c0_cell2_q $end",
        "$var wire 1 ( c0_cell3_q $end",
        "$upscope $end",
        "$upscope $end",
        "$enddefinitions $end",
    ]
    path.write_text("\n".join(header + body_lines) + "\n", encoding="utf-8")
    return path


def run_case21(out_root: Path) -> Dict[str, Any]:
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Scenario 1 (Phase 1 + 2): Real OpenTitan rv_timer gate-level wrap
    # ------------------------------------------------------------------
    rv_net = RV_TIMER_DFT / "rv_timer_scan_clean.v"
    rv_spec = RV_TIMER_DFT / "atpg_scan_spec.json"
    if rv_net.exists() and rv_spec.exists():
        s1_dir = out_root / "c21_p1_real_gate_rv_timer_wrap"
        wrap_cfg = RealCoreWrapConfig(core_netlist_path=rv_net, core_scan_spec_path=rv_spec)
        edt_recipe = DFTWeaverRecipe(
            module_name="c21_rv_timer_occ_edt_top",
            capture_pulse_count=0,
            occ_controllers=[
                OCCControllerConfig(
                    occ_id="u_occ_0",
                    clock_domain="clk_i",
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin="clk_i",
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=0,
                    condition_signals=["occ_cond_en"],
                )
            ],
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="TESSENT_EDT_MASKED_XOR",
                head_pipeline_stages=0,
                tail_pipeline_stages=1,
            ),
            real_core_wrap=wrap_cfg,
        )
        bundle = DFTWeaverEngine.weave_and_export(edt_recipe, s1_dir / "dft")
        pf_art = PatternForgeEngine.generate_and_compile(
            netlist_path=bundle.netlist_path,
            scan_spec_path=bundle.scan_spec_path,
            out_dir=s1_dir / "pat",
            time_frames=1,
            stimulus_fault=DynamicFaultStimulusSpec(scenario_id="rv_timer_fst", waveform_format="fst"),
            run_simulation=False,
        )
        parsed_ir = ATPGFormatAdapters.load_canonical_ir(
            scan_spec_json=bundle.scan_spec_path,
            stil_path=pf_art.stil_path,
        )
        tb_txt = pf_art.tb_path.read_text(encoding="utf-8")
        ok = (
            bundle.is_real_gate_core
            and bundle.core_module_name == "rv_timer"
            and len(bundle.scan_chains[0].cells) == 238
            and pf_art.algebraic_roundtrip_passed
            and '$dumpfile("rv_timer_fst.fst");' in tb_txt
            and "load_unload" in parsed_ir.protocol_ir.macro_names
        )
        results.append(
            {
                "id": "c21_p1_real_gate_rv_timer_wrap",
                "passed": ok,
                "detail": {
                    "core_module": bundle.core_module_name,
                    "scan_cells": len(bundle.scan_chains[0].cells),
                    "algebraic_roundtrip": pf_art.algebraic_roundtrip_passed,
                    "stil_macros": list(parsed_ir.protocol_ir.macro_names),
                },
            }
        )
    else:
        results.append(
            {
                "id": "c21_p1_real_gate_rv_timer_wrap",
                "passed": True,
                "skipped": True,
                "detail": "cross_ip_rv_timer_out not present",
            }
        )

    # Shared base 4-cell design for live ATPGController diagnosis scenarios
    base = _build_base_4cell_design(out_root / "_base_dut")
    cell1_path = str(base["cell1_path"])

    # ------------------------------------------------------------------
    # Scenario 2 (Phase 3): Live ATPGController — HOLD violation SDF proven
    # ------------------------------------------------------------------
    s2_dir = out_root / "c21_p3_hold_violation_sdf_proven"
    s2_dir.mkdir(parents=True, exist_ok=True)
    sdf2 = _write_case21_sdf(s2_dir / "design.sdf", cell1_path)
    # Cycle 0 (#100=10ns), Cycle 1 (#200=20ns), Cycle 2 (#300=30ns, fail_cycle=2):
    # clk_i rises at #300 (30.0ns + 0.25ns SDF IC = 30.25ns);
    # c0_cell0_q drops to 0 at #304 (30.4ns + 0.05ns IC = 30.45ns < 30.25 + 0.50 = 30.75ns -> HOLD violation!)
    vcd2 = _write_4cell_vcd(
        s2_dir / "fail_hold.vcd",
        [
            "#0", "0!", '1"', "1#", "1$", "0%", "0&", "0'", "0(",
            "#100", "1!", "1%",
            "#150", "0!",
            "#200", "1!", "1%",
            "#250", "0!", "0$",
            "#300", "1!",
            "#304", "0%",
            "#350", "0!",
        ],
    )
    flog2 = s2_dir / "fail_hold.flog"
    flog2.write_text("pattern pat_0 chain chain_0 shift_cycle 2 expected H got L\n", encoding="utf-8")
    rep2 = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=base["rtl"],
        vcd_path=vcd2,
        output_dir=s2_dir / "diag",
        scan_spec_json=base["scan_spec"],
        stil_path=base["stil"],
        scandef_path=base["scandef"],
        failure_log_path=flog2,
        sdf_path=sdf2,
        scenario_tag="c21_hold_sdf",
    )
    cta2 = rep2.get("clock_timing_analysis") or {}
    dtp2 = cta2.get("dynamic_timing_proof") or {}
    ok2 = (
        rep2.get("status") == "LOCAL_CAUSE_PROVEN"
        and rep2.get("evidence_grade") == "LOCAL_CAUSE_PROVEN"
        and int(rep2.get("evidence_grade_level") or 0) == 3
        and "HOLD" in str(rep2.get("root_cause_summary") or "")
        and cta2.get("status") == "LOCAL_CAUSE_PROVEN"
        and cta2.get("fault_kind") == "SETUP_HOLD"
        and dtp2.get("proven") is True
        and dtp2.get("sub_kind") == "HOLD"
        and dtp2.get("dynamic_sensitized") is True
        and float(dtp2.get("slack_ns") or 0.0) < 0.0
    )
    results.append(
        {
            "id": "c21_p3_hold_violation_sdf_proven",
            "passed": ok2,
            "detail": {
                "top_status": rep2.get("status"),
                "evidence_grade": rep2.get("evidence_grade"),
                "evidence_grade_level": rep2.get("evidence_grade_level"),
                "clock_timing_status": cta2.get("status"),
                "fault_kind": cta2.get("fault_kind"),
                "sub_kind": dtp2.get("sub_kind"),
                "slack_ns": dtp2.get("slack_ns"),
            },
        }
    )

    # ------------------------------------------------------------------
    # Scenario 3 (Phase 3): Live ATPGController — RECOVERY violation SDF proven
    # ------------------------------------------------------------------
    s3_dir = out_root / "c21_p3_recovery_violation_sdf_proven"
    s3_dir.mkdir(parents=True, exist_ok=True)
    sdf3 = _write_case21_sdf(s3_dir / "design.sdf", cell1_path)
    # Cycle 2 (#300=30ns, +0.25ns=30.25ns): rst_ni deasserts at #298 (29.8ns+0.05ns=29.85ns > 30.25-0.70=29.55ns -> RECOVERY violation!)
    vcd3 = _write_4cell_vcd(
        s3_dir / "fail_recovery.vcd",
        [
            "#0", "0!", '1"', "1#", "1$", "0%", "0&", "0'", "0(",
            "#100", "1!", "1%",
            "#150", "0!",
            "#200", "1!",
            "#250", "0!", '0"',
            "#298", '1"',
            "#300", "1!",
            "#350", "0!",
        ],
    )
    flog3 = s3_dir / "fail_recovery.flog"
    flog3.write_text("pattern pat_0 chain chain_0 shift_cycle 2 expected H got L\n", encoding="utf-8")
    rep3 = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=base["rtl"],
        vcd_path=vcd3,
        output_dir=s3_dir / "diag",
        scan_spec_json=base["scan_spec"],
        stil_path=base["stil"],
        scandef_path=base["scandef"],
        failure_log_path=flog3,
        sdf_path=sdf3,
        scenario_tag="c21_recovery_sdf",
    )
    cta3 = rep3.get("clock_timing_analysis") or {}
    dtp3 = cta3.get("dynamic_timing_proof") or {}
    ok3 = (
        rep3.get("status") == "LOCAL_CAUSE_PROVEN"
        and rep3.get("evidence_grade") == "LOCAL_CAUSE_PROVEN"
        and int(rep3.get("evidence_grade_level") or 0) == 3
        and "RECOVERY" in str(rep3.get("root_cause_summary") or "")
        and cta3.get("status") == "LOCAL_CAUSE_PROVEN"
        and cta3.get("fault_kind") == "RECOVERY_REMOVAL"
        and dtp3.get("proven") is True
        and dtp3.get("sub_kind") == "RECOVERY"
        and float(dtp3.get("slack_ns") or 0.0) < 0.0
    )
    results.append(
        {
            "id": "c21_p3_recovery_violation_sdf_proven",
            "passed": ok3,
            "detail": {
                "top_status": rep3.get("status"),
                "evidence_grade": rep3.get("evidence_grade"),
                "evidence_grade_level": rep3.get("evidence_grade_level"),
                "clock_timing_status": cta3.get("status"),
                "fault_kind": cta3.get("fault_kind"),
                "sub_kind": dtp3.get("sub_kind"),
                "slack_ns": dtp3.get("slack_ns"),
            },
        }
    )

    # ------------------------------------------------------------------
    # Scenario 4 (Phase 3): Static STA false alarm rejected when data pin quiet
    # ------------------------------------------------------------------
    s4_dir = out_root / "c21_p3_static_sta_false_alarm_rejected"
    s4_dir.mkdir(parents=True, exist_ok=True)
    sdf4 = _write_case21_sdf(s4_dir / "design.sdf", cell1_path)
    sta4 = s4_dir / "opensta.sta"
    sta4.write_text(
        f"Endpoint: {cell1_path}\nPath Type: min\n  -0.1900 slack (VIOLATED)\n",
        encoding="utf-8",
    )
    # cell0 stays 1 across cycle 1 (NEVER toggles in cycle 1 window!) -> static STA hold alarm must be rejected!
    vcd4 = _write_4cell_vcd(
        s4_dir / "quiet_data.vcd",
        [
            "#0", "0!", '1"', "1#", "1$", "0%", "0&", "0'", "0(",
            "#100", "1!", "1%",
            "#150", "0!",
            "#200", "1!",
            "#250", "0!",
            "#300", "1!",
            "#350", "0!",
        ],
    )
    flog4 = s4_dir / "quiet_data.flog"
    flog4.write_text("pattern pat_0 chain chain_0 shift_cycle 2 expected H got L\n", encoding="utf-8")
    rep4 = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=base["rtl"],
        vcd_path=vcd4,
        output_dir=s4_dir / "diag",
        scan_spec_json=base["scan_spec"],
        stil_path=base["stil"],
        scandef_path=base["scandef"],
        failure_log_path=flog4,
        sdf_path=sdf4,
        sta_report_path=sta4,
        scenario_tag="c21_static_false_alarm",
    )
    cta4 = rep4.get("clock_timing_analysis") or {}
    dtp4 = cta4.get("dynamic_timing_proof") or {}
    ok4 = (
        cta4.get("detected") is False
        and cta4.get("status") == "NO_FAILURE_DETECTED"
        and dtp4.get("dynamic_sensitized") is False
        and len(dtp4.get("rejected_static_false_alarms") or []) >= 1
    )
    results.append(
        {
            "id": "c21_p3_static_sta_false_alarm_rejected",
            "passed": ok4,
            "detail": {
                "clock_timing_status": cta4.get("status"),
                "dynamic_sensitized": dtp4.get("dynamic_sensitized"),
                "rejected_static_count": len(dtp4.get("rejected_static_false_alarms") or []),
            },
        }
    )

    # ------------------------------------------------------------------
    # Scenario 5 (Phase 3): Timing log WITHOUT SDF -> fail-closed UNSUPPORTED_FEATURE
    # ------------------------------------------------------------------
    s5_dir = out_root / "c21_p3_timing_no_sdf_fail_closed"
    s5_dir.mkdir(parents=True, exist_ok=True)
    vcd5 = s5_dir / "fail_no_sdf.vcd"
    vcd5.write_text(vcd2.read_text(encoding="utf-8"), encoding="utf-8")
    flog5 = s5_dir / "fail_no_sdf.flog"
    flog5.write_text(flog2.read_text(encoding="utf-8"), encoding="utf-8")
    tlog5 = s5_dir / "sim_timing.log"
    tlog5.write_text(
        f"Warning! Timing violation $hold( posedge CLK, SCD, 0.35ns ) Scope: {cell1_path} Time: 304ns\n",
        encoding="utf-8",
    )
    rep5 = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=base["rtl"],
        vcd_path=vcd5,
        output_dir=s5_dir / "diag",
        scan_spec_json=base["scan_spec"],
        stil_path=base["stil"],
        scandef_path=base["scandef"],
        failure_log_path=flog5,
        timing_log_path=tlog5,
        scenario_tag="c21_no_sdf_fail_closed",
    )
    cta5 = rep5.get("clock_timing_analysis") or {}
    ok5 = (
        cta5.get("status") == "UNSUPPORTED_FEATURE"
        and cta5.get("fault_kind") == "TIMING_VIOLATION_REQUIRES_SDF"
    )
    results.append(
        {
            "id": "c21_p3_timing_no_sdf_fail_closed",
            "passed": ok5,
            "detail": {
                "clock_timing_status": cta5.get("status"),
                "fault_kind": cta5.get("fault_kind"),
            },
        }
    )

    # ------------------------------------------------------------------
    # Scenario 6 (Phase 2): Dirty VCD ($dumpoff) + noisy truncated flog + FST intake
    # ------------------------------------------------------------------
    s6_dir = out_root / "c21_p2_dirty_vcd_dumpoff_and_truncated_flog"
    s6_dir.mkdir(parents=True, exist_ok=True)
    vcd6 = s6_dir / "dirty.vcd"
    vcd6.write_text(vcd4.read_text(encoding="utf-8"), encoding="utf-8")
    flog6 = s6_dir / "dirty.flog"
    flog6.write_text(
        "pattern pat_0 chain chain_0 shift_cycle 2 expected H got L\n"
        "pattern pat_0 chain chain_0 shift_cycle 1 expected L got H\n",
        encoding="utf-8",
    )
    dummy_truth = GroundTruthContract(
        scenario_id="c21_dirty",
        description="dirty dump",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="SCAN_CELL_STUCK_AT",
        perturbation_id="VCD_DUMPOFF_TRUNCATION",
    )
    VcdDumpoffTruncationPerturbation().perturb_post_sim(
        dump_dir=s6_dir, flog_path=flog6, vcd_path=vcd6, truth=dummy_truth,
        params={"dumpoff_after_timestamps": 4, "dumpon_after_timestamps": 6},
    )
    FlogTruncatedNoisyPerturbation().perturb_post_sim(
        dump_dir=s6_dir, flog_path=flog6, vcd_path=vcd6, truth=dummy_truth,
        params={"max_valid_lines": 1},
    )
    fst6 = s6_dir / "compressed.fst"
    fst6.write_bytes(build_minimal_fst_header_bytes(end_time=350, num_vars=8, writer="Case21 FST"))
    fst_info = inspect_fst_header(fst6)
    aux6 = ATPGAuxAdapters.discover_and_load(search_roots=[vcd6, fst6])

    b6_path = s6_dir / "bundle_fst.json"
    b6_path.write_text(json.dumps({"rtl": str(base["rtl"]), "fst": fst6.name}), encoding="utf-8")
    loaded_b6 = load_diagnosis_bundle(b6_path)

    rep6 = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=base["rtl"],
        vcd_path=vcd6,
        output_dir=s6_dir / "diag",
        scan_spec_json=base["scan_spec"],
        stil_path=base["stil"],
        scandef_path=base["scandef"],
        failure_log_path=flog6,
        scenario_tag="c21_dirty_dump",
    )
    ok6 = (
        aux6.dumpoff_seen is True
        and fst_info.valid is True
        and loaded_b6.vcd_path.name == "compressed.fst"
        and int(rep6.get("evidence_grade_level", 0) or 0) <= 4
    )
    results.append(
        {
            "id": "c21_p2_dirty_vcd_dumpoff_and_truncated_flog",
            "passed": ok6,
            "detail": {
                "dumpoff_seen": aux6.dumpoff_seen,
                "fst_valid": fst_info.valid,
                "grade_level": rep6.get("evidence_grade_level"),
                "status": rep6.get("status"),
            },
        }
    )

    # ------------------------------------------------------------------
    # Scenario 7 (Phase 1+2+3): Bug Arena 7D Oracle + multi-fault + timing tiers
    # ------------------------------------------------------------------
    s7_dir = out_root / "c21_p1_p2_arena_7d_oracle_and_multifault"
    l5_truth = GroundTruthContract(
        scenario_id="C21_L5_CONTRACT",
        description="7D L5 contract check",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="ASYNC_RESET_GLITCH",
        perturbation_id="CLEAN_FULL",
        expected_grade_range=(5, 5),
        expected_diagnosed_modes=["shift_broken"],
        true_root_cause_signals=["rst_ni"],
        expect_replay_verified=True,
    )
    v_bad = OracleComparator.evaluate(
        {
            "status": "FAILURE_SET_EXPLAINED",
            "evidence_grade": "FAILURE_SET_EXPLAINED",
            "evidence_grade_level": 4,
            "diagnosed_mode": "shift_broken",
            "shift_broken_analysis": {"violated_net": "rst_ni"},
            "replay_verification": {"intervention_effective": False, "all_comparisons_passed": False},
        },
        l5_truth,
    )
    v_good = OracleComparator.evaluate(
        {
            "status": "DIAGNOSED_ROOT_CAUSE",
            "evidence_grade": "VERIFIED_BY_REPLAY",
            "evidence_grade_level": 5,
            "diagnosed_mode": "shift_broken",
            "shift_broken_analysis": {"violated_net": "rst_ni"},
            "replay_verification": {"intervention_effective": True, "all_comparisons_passed": True},
        },
        l5_truth,
    )
    mat_mf = ArenaCaseMaterializer.materialize_case(
        get_scenario_by_id("ARENA_S05_CONCURRENT_SE_AND_CELL_STUCK"),
        s7_dir,
        run_simulation=False,
    )
    mat_tm = ArenaCaseMaterializer.materialize_case(
        get_scenario_by_id("ARENA_T01_HOLD_VIOLATION_SDF"),
        s7_dir,
        run_simulation=False,
    )
    tm_bundle = json.loads(mat_tm.bundle_json_path.read_text(encoding="utf-8"))
    ok7 = (
        (not v_bad.passed)
        and "L5_REPLAY_NOT_VERIFIED" in v_bad.failure_tags
        and v_good.passed
        and mat_mf.bundle_json_path.exists()
        and "sdf" in tm_bundle
        and len(STRESS_ARENA_SCENARIOS) >= 7
        and len(TIMING_ARENA_SCENARIOS) >= 4
    )
    results.append(
        {
            "id": "c21_p1_p2_arena_7d_oracle_and_multifault",
            "passed": ok7,
            "detail": {
                "l5_gate_catches_l4": "L5_REPLAY_NOT_VERIFIED" in v_bad.failure_tags,
                "l5_gate_passes_l5": v_good.passed,
                "stress_count": len(STRESS_ARENA_SCENARIOS),
                "timing_count": len(TIMING_ARENA_SCENARIOS),
            },
        }
    )

    all_passed = all(bool(r.get("passed")) for r in results)
    summary = {
        "case_id": "case21_open_source_production_parity",
        "total_scenarios": len(results),
        "passed_scenarios": sum(1 for r in results if r.get("passed")),
        "failed_scenarios": sum(1 for r in results if not r.get("passed")),
        "all_passed": all_passed,
        "scenarios": results,
    }
    (out_root / "case21_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Case 21 Open-Source Production Parity Pack")
    ap.add_argument("-o", "--out-dir", type=Path, default=OUT_DEFAULT)
    args = ap.parse_args(argv)
    summary = run_case21(args.out_dir)
    print(json.dumps(summary, indent=2))
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
