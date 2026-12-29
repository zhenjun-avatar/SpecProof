#!/usr/bin/env python3
"""
Case 22 — Mainstream DFT Hardware Full-Stack Runner.

Exercises all four engines end-to-end across mainstream industrial DFT hardware:
  - Engine 1 (`DFTWeaver`): Dual-Clock + ICG + Lockup Latch + Test Points,
    OCC, Siemens Tessent EDT Masked-XOR + Head/Tail Pipelines, IEEE 1500 Core Wrapper,
    Siemens SSN TDM Packet Fabric, and OPMISR Temporal Signature Compactor.
  - Engine 2 (`PatternForge`): ATPG test cube generation, protocol lifting,
    STIL/WGL/TB emission, Gate 1 algebraic round-trip, and Gate 2 U0 `iverilog` simulation.
  - Engine 3 (`Bug Arena`): Isolated `dump/` vs sealed `truth/` materialization,
    Two-Pass Pass-1 -> Pass-2 recapture loop, and 7D `OracleComparator`.
  - Engine 4 (`SpecProof`): Live `ATPGController.run_atpg_diagnosis` in strict
    black-box mode (`dump/bundle.json`) plus U0 golden clean-baseline verification.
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
    ArenaScenarioSpec,
    ArenaSuiteRunner,
)
from dft_weaver import (  # noqa: E402
    DFTWeaverEngine,
    DFTWeaverRecipe,
    FabricShellConfig,
    OCCControllerConfig,
    SSHNodeConfig,
    SpatialCompactorConfig,
    TestPointSpec,
)
from engine.atpg.atpg_controller import ATPGController  # noqa: E402
from pattern_forge import PatternForgeEngine  # noqa: E402


OUT_DEFAULT = ROOT / "artifacts" / "case22_mainstream_dft_hardware_suite_out"


def _run_u0_golden_fullstack(
    scenario_id: str,
    recipe: DFTWeaverRecipe,
    work_dir: Path,
    expected_transform_kinds: List[str],
) -> Dict[str, Any]:
    """Run DFTWeaver -> PatternForge (Gate 1 + Gate 2 U0 sim) -> SpecProof clean baseline."""
    dft_dir = work_dir / "dft"
    pat_dir = work_dir / "pat"
    diag_dir = work_dir / "specproof_u0"
    dft_dir.mkdir(parents=True, exist_ok=True)
    pat_dir.mkdir(parents=True, exist_ok=True)
    diag_dir.mkdir(parents=True, exist_ok=True)

    # 1. DFTWeaver
    handoff = DFTWeaverEngine.weave_and_export(recipe, dft_dir)
    stack_entries = list(handoff.scan_spec_dict.get("dft_transform_stack") or [])
    stack_kinds = [str(e.get("kind", "")) for e in stack_entries if isinstance(e, dict)]

    # 2. PatternForge (Gate 1 algebraic round-trip + Gate 2 U0 iverilog sim)
    pf_art = PatternForgeEngine.generate_and_compile(
        netlist_path=handoff.netlist_path,
        scan_spec_path=handoff.scan_spec_path,
        out_dir=pat_dir,
        time_frames=1,
        run_simulation=True,
    )

    # 3. SpecProof live diagnosis on golden U0 dump (must report zero failures)
    report = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=handoff.netlist_path,
        vcd_path=pf_art.vcd_path,
        output_dir=diag_dir,
        scan_spec_json=handoff.scan_spec_path,
        stil_path=pf_art.stil_path,
        wgl_path=pf_art.wgl_path,
        scandef_path=handoff.scandef_path,
        tcd_report_path=handoff.tcd_path,
        failure_log_path=pf_art.flog_path,
        design_tb_path=pf_art.tb_path,
        mode="auto",
        verify_replay=False,
        scenario_tag=scenario_id,
    )

    cov_ratio = (
        float(pf_art.atpg_coverage.fault_coverage_ratio)
        if pf_art.atpg_coverage is not None
        else 0.0
    )
    transforms_ok = all(k in stack_kinds for k in expected_transform_kinds)
    artifacts_exist = (
        handoff.netlist_path.exists()
        and handoff.scan_spec_path.exists()
        and handoff.scandef_path.exists()
        and handoff.tcd_path.exists()
        and pf_art.stil_path.exists()
        and pf_art.wgl_path.exists()
        and pf_art.tb_path.exists()
        and pf_art.vcd_path is not None
        and pf_art.vcd_path.exists()
    )
    rep_status = str(report.get("status", ""))
    rep_grade = str(report.get("evidence_grade", ""))
    passed = (
        artifacts_exist
        and transforms_ok
        and bool(pf_art.algebraic_roundtrip_passed)
        and pf_art.golden_u0_mismatches == 0
        and cov_ratio >= 0.99
        and rep_status in ("NO_FAILURE_DETECTED", "NO_FAILURE", "CLEAN_PASS", "PASS", "ALL_PASS")
    )
    return {
        "id": scenario_id,
        "stage": "u0_golden",
        "passed": passed,
        "detail": {
            "module_name": handoff.module_name,
            "num_chains": len(handoff.scan_chains),
            "total_scan_cells": sum(len(c.cells) for c in handoff.scan_chains),
            "dft_transform_stack_kinds": stack_kinds,
            "algebraic_roundtrip_passed": pf_art.algebraic_roundtrip_passed,
            "golden_u0_mismatches": pf_art.golden_u0_mismatches,
            "atpg_fault_coverage": cov_ratio,
            "specproof_status": rep_status,
            "specproof_evidence_grade": rep_grade,
        },
    }


def _run_arena_closed_loop(
    spec: ArenaScenarioSpec,
    cases_dir: Path,
    diag_dir: Path,
) -> Dict[str, Any]:
    """Run Bug Arena materializer (DFTWeaver + PatternForge + Injector) -> SpecProof -> 7D Oracle."""
    mat = ArenaCaseMaterializer.materialize_case(spec, cases_dir, run_simulation=True)
    verdict = ArenaSuiteRunner.run_single_case(mat, diag_dir)
    v_dict = verdict.to_dict()
    detail: Dict[str, Any] = {
        "topology_preset": spec.topology_preset,
        "fault_injector_id": spec.fault_injector_id,
        "perturbation_id": spec.perturbation_id,
        "oracle_passed": verdict.passed,
        "observed_grade": verdict.observed_grade,
        "observed_grade_level": verdict.observed_grade_level,
        "observed_mode": verdict.observed_mode,
        "observed_status": verdict.observed_status,
        "checks": v_dict["checks"],
        "failure_tags": list(verdict.failure_tags),
    }
    if verdict.pass2_verdict is not None:
        detail["pass2"] = verdict.pass2_verdict.to_dict()
    return {
        "id": spec.scenario_id,
        "stage": "arena_closed_loop",
        "passed": bool(verdict.passed),
        "detail": detail,
    }


def build_case22_arena_scenarios() -> List[ArenaScenarioSpec]:
    """Declarative Bug Arena scenarios covering mainstream DFT hardware architectures."""
    return [
        ArenaScenarioSpec(
            scenario_id="c22_arena_dual_clk_icg_missing_te",
            description="Dual-clock + ICG + lockup latch: ICG missing test_enable bypass freezing secondary domain",
            topology_preset="DUAL_CLK_ICG_LOCKUP",
            fault_injector_id="ICG_MISSING_TE",
            perturbation_id="CLEAN_FULL",
            tags=["case22", "clock", "icg", "lockup", "dual_clk"],
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="c22_arena_edt_pipe_xor_tap_stuck",
            description="Tessent EDT Masked-XOR + tail pipeline: internal chain tap stuck-at-0 into spatial compactor",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="EDT_XOR_TAP_STUCK",
            perturbation_id="VCS_LOG_NOISE",
            tags=["case22", "edt", "pipeline", "compactor"],
            injector_params={"chain_index": 0, "stuck_value": 0},
            perturbation_params={"dialect": "siemens_tessent_flog"},
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="c22_arena_occ_edt_pulse_truncation_recapture",
            description="OCC + EDT + pipeline: fast capture pulse truncation with Two-Pass Pass-1 -> Pass-2 recapture",
            topology_preset="OCC_EDT_COMPRESSED",
            fault_injector_id="OCC_PULSE_TRUNCATION",
            perturbation_id="PASS1_BOUNDARY_CULL",
            tags=["case22", "occ", "edt", "pass1", "pass2", "recapture"],
            perturbation_params={"dialect": "siemens_tessent_flog", "enable_pass2": True},
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="c22_arena_ieee1500_wrapper_bypass_stuck",
            description="IEEE 1500 Core Wrapper: WIR instruction stuck in BYPASS instead of INTEST",
            topology_preset="IEEE_1500_WRAPPER_SCAN",
            fault_injector_id="WRAPPER_1500_BYPASS_STUCK",
            perturbation_id="CLEAN_FULL",
            tags=["case22", "ieee1500", "wrapper", "boundary"],
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="c22_arena_ssn_edt_occ_packet_drop",
            description="Siemens SSN + OCC + EDT + Head/Tail pipeline: SSH packet_valid drop during shift",
            topology_preset="SSN_EDT_OCC_SOC",
            fault_injector_id="SSN_PACKET_VALID_DROP",
            perturbation_id="CLEAN_FULL",
            tags=["case22", "ssn", "occ", "edt", "boundary"],
            perturbation_params={"dialect": "siemens_tessent_ssn_core_flog"},
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="c22_arena_opmisr_temporal_signature_fault",
            description="OPMISR temporal signature compactor + tail pipeline: internal chain stuck-at-1 fault",
            topology_preset="OPMISR_TEMPORAL_COMP",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="CLEAN_FULL",
            tags=["case22", "opmisr", "temporal", "stuck_at"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 1},
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="c22_arena_hold_slippage_missing_lockup",
            description="Dual-clock cross-domain shift hold 1-bit shoot-through from missing lockup latch",
            topology_preset="DUAL_CLK_ICG_LOCKUP",
            fault_injector_id="MISSING_LOCKUP_LATCH",
            perturbation_id="CLEAN_FULL",
            tags=["case22", "hold_slippage", "lockup", "dual_clk"],
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="c22_arena_ieee1687_ijtag_sib_closed",
            description="Stateful IEEE 1687 IJTAG SIB network: SIB segment stuck closed/bypassed during scan test",
            topology_preset="IEEE_1687_IJTAG_SIB_SCAN",
            fault_injector_id="IJTAG_SIB_CLOSED_STUCK",
            perturbation_id="CLEAN_FULL",
            tags=["case22", "ijtag", "ieee1687", "sib", "boundary"],
            verify_replay=True,
        ),
    ]


def run_case22(out_root: Path) -> Dict[str, Any]:
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Stage A: DFTWeaver + PatternForge + SpecProof U0 Golden Baselines
    # ------------------------------------------------------------------
    recipe_soc_full = DFTWeaverRecipe(
        module_name="c22_soc_ssn_occ_edt_pipe",
        vendor_tool="Siemens_Tessent_EDT",
        num_chains=4,
        cells_per_chain=4,
        occ_controllers=[
            OCCControllerConfig(
                occ_id="u_occ_0",
                clock_domain="clk_i",
                fast_clock_pin="pll_fast_clk",
                slow_clock_pin="clk_i",
                clock_out_net="occ_clk_out",
                expected_capture_pulses=1,
                condition_signals=["occ_cond_en"],
            )
        ],
        spatial_compactor=SpatialCompactorConfig(
            enabled=True,
            compactor_type="TESSENT_EDT_MASKED_XOR",
            head_pipeline_stages=1,
            tail_pipeline_stages=1,
        ),
        fabric_shell=FabricShellConfig(
            enabled=True,
            fabric_type="SSN_PACKET_FABRIC",
            bus_clock="ssn_bus_clk",
            bus_width=2,
            ssh_nodes=[SSHNodeConfig(ssh_id="ssh_core0")],
        ),
    )
    results.append(
        _run_u0_golden_fullstack(
            scenario_id="c22_dft_pf_u0_soc_ssn_occ_edt_pipe",
            recipe=recipe_soc_full,
            work_dir=out_root / "c22_dft_pf_u0_soc_ssn_occ_edt_pipe",
            expected_transform_kinds=[
                "SSN_PACKET_DEMUX",
                "PIPELINE_SHIFT",
                "SPATIAL_COMPACTOR",
                "OCC_CLOCK_BURST",
            ],
        )
    )

    recipe_opmisr = DFTWeaverRecipe(
        module_name="c22_opmisr_temporal_comp",
        vendor_tool="Siemens_Tessent_EDT",
        num_chains=2,
        cells_per_chain=4,
        spatial_compactor=SpatialCompactorConfig(
            enabled=True,
            compactor_type="OPMISR",
            head_pipeline_stages=0,
            tail_pipeline_stages=1,
        ),
    )
    results.append(
        _run_u0_golden_fullstack(
            scenario_id="c22_dft_pf_u0_opmisr_temporal_comp",
            recipe=recipe_opmisr,
            work_dir=out_root / "c22_dft_pf_u0_opmisr_temporal_comp",
            expected_transform_kinds=[
                "PIPELINE_SHIFT",
                "SPATIAL_COMPACTOR",
            ],
        )
    )

    # ------------------------------------------------------------------
    # Stage B: Bug Arena + SpecProof Closed-Loop Mainstream DFT Faults
    # ------------------------------------------------------------------
    arena_cases_dir = out_root / "arena_cases"
    arena_diag_dir = out_root / "arena_diagnoses"
    arena_cases_dir.mkdir(parents=True, exist_ok=True)
    arena_diag_dir.mkdir(parents=True, exist_ok=True)

    for spec in build_case22_arena_scenarios():
        results.append(_run_arena_closed_loop(spec, arena_cases_dir, arena_diag_dir))

    passed_count = sum(1 for r in results if r["passed"])
    summary = {
        "case_id": "case22_mainstream_dft_hardware_suite",
        "total_scenarios": len(results),
        "passed_scenarios": passed_count,
        "failed_scenarios": len(results) - passed_count,
        "all_passed": passed_count == len(results),
        "scenarios": results,
    }
    (out_root / "case22_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Run Case 22 Mainstream DFT Hardware Full-Stack Suite."
    )
    ap.add_argument("-o", "--out", type=Path, default=OUT_DEFAULT)
    args = ap.parse_args()
    summary = run_case22(args.out)
    print(
        f"[Case 22] Mainstream DFT Hardware Full-Stack: "
        f"{summary['passed_scenarios']}/{summary['total_scenarios']} passed "
        f"(all_passed={summary['all_passed']})"
    )
    for row in summary["scenarios"]:
        status = "PASS" if row["passed"] else "FAIL"
        print(f"  - [{status}] {row['id']} ({row['stage']})")
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
