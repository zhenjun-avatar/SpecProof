"""
Unified Six-Layer ATPG Simulation Diagnosis Controller (`engine/atpg/atpg_controller.py`).

Orchestrates:
  - Layer 2/3: Declarative Dialect Profiles & Format Adapters (`ATPGFormatAdapters`, `GateLibertyCompiler`)
  - Layer 4: Six-Model Canonical IR (`DesignIR`, `ScanIR`, `ProtocolIR`, `TimelineIR`, `ObservationIR`, `EvidenceIR`)
  - Layer 5: Five Composable Deterministic Primitives (`P1..P5`) + `OnDemandWaveSlicer`
  - Layer 6: Trustworthy Evidence Verification & Counterfactual SAT Checker (`EvidenceVerifier`)

Crucial Reliability Contract:
  - Detecting a divergence in P2 (`ShiftDivergenceLocator`) sets initial status to `DIVERGENCE_LOCATED`,
    NEVER prematurely to `DIAGNOSED_ROOT_CAUSE`!
  - `status` upgrades to `DIAGNOSED_ROOT_CAUSE` ONLY after P3/P4/P5 and Layer-6 `EvidenceVerifier`
    prove `evidence_status == "ROOT_CAUSE_PROVEN"` (including counterfactual SAT verification and
    uniqueness checks).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from engine.atpg.alternative_evidence_advisor import AlternativeEvidenceAdvisor
from engine.atpg.clock_timing_diag import ClockTimingDiagnoser
from engine.atpg.dual_rail_capture_x_tracer import DualRailCaptureXTracer
from engine.atpg.edt_compactor_maxsat import EDTCompactorMaxSATSolver
from engine.atpg.evidence_verifier import EvidenceVerifier
from engine.atpg.input_consistency_checker import InputConsistencyChecker
from engine.atpg.local_circuit_mbd import load_layer2_profiles
from engine.atpg.multi_fault_diagnosis import MultiFaultDiagnosisSolver
from engine.atpg.multi_pattern_joint_solver import MultiPatternJointSolver
from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from engine.atpg.localize.wave_intake import (
    clock_names_for_ir,
    prepare_wave_intake,
    stage2_reslice_around_divergence,
)
from engine.atpg.protocol_consistency_checker import ProtocolConsistencyChecker
from engine.atpg.report.artifact_writer import write_diagnosis_artifacts
from engine.atpg.runtime_provenance import build_atpg_reproduce_command
from engine.atpg.resource_budget import (
    ResourceBudget,
    ResourceBudgetMonitor,
    apply_budget_downgrade,
    suggest_recapture_signals,
)
from engine.atpg.sat_model_cache import SatModelCache
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator
from engine.atpg.shift_pin_cone_sat import ShiftPinConeSATSolver
from frontend_passes.atpg_aux_adapters import ATPGAuxAdapters
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters, CanonicalScanCell
from frontend_passes.canonical_atpg_ir import EvidenceIR


class ATPGController:
    """Orchestrates P1..P5 deterministic primitives + Layer-6 EvidenceVerifier for ATPG debugging."""

    @classmethod
    def run_from_manifest(
        cls,
        manifest_path: Path,
        output_dir: Path,
        scenario_tag: Optional[str] = None,
        verify_replay: bool = False,
        mode: str = "auto",
    ) -> dict:
        """Runs ATPG diagnosis driven by a versioned Phase 2 `atpg_project_manifest.json`."""
        from frontend_passes.project_manifest_loader import ProjectManifestLoader

        manifest = ProjectManifestLoader.load_manifest(manifest_path)
        return cls.run_atpg_diagnosis(
            verilog_or_filelist=manifest.netlist_path or Path("__missing_netlist__.sv"),
            vcd_path=manifest.vcd_path or Path("__missing_waveform__.vcd"),
            output_dir=output_dir,
            scan_spec_json=manifest.scan_spec_json,
            stil_path=manifest.stil_path,
            scandef_path=manifest.scandef_path,
            tcd_report_path=manifest.tcd_report_path,
            failure_log_path=manifest.failure_log_path,
            liberty_path=manifest.liberty_path,
            dialect_profile_path=manifest.dialect_profile_path,
            enable_on_demand_slicing=manifest.enable_on_demand_slicing,
            window_radius=manifest.window_radius,
            verify_replay=verify_replay,
            mode=mode,
            scenario_tag=scenario_tag or manifest.project_id,
            fsdb_path=manifest.fsdb_path,
            golden_vcd_path=manifest.golden_vcd_path,
            design_tb_path=manifest.tb_path,
            max_solutions=manifest.max_solutions,
            solver_timeout_ms=manifest.solver_timeout_ms,
            wall_timeout_ms=manifest.wall_timeout_ms,
            peak_memory_mb=manifest.peak_memory_mb,
            replay_timeout_s=manifest.replay_timeout_s,
            cell_semantics_profile=manifest.cell_semantics_profile,
            cell_semantics_catalog_path=manifest.cell_semantics_catalog_path,
            manifest_path=manifest_path,
        )

    @classmethod
    def run_atpg_diagnosis(
        cls,
        verilog_or_filelist: Path,
        vcd_path: Path,
        output_dir: Path,
        scan_spec_json: Optional[Path] = None,
        stil_path: Optional[Path] = None,
        scandef_path: Optional[Path] = None,
        tcd_report_path: Optional[Path] = None,
        failure_log_path: Optional[Path] = None,
        liberty_path: Optional[Path] = None,
        dialect_profile_path: Optional[Path] = None,
        enable_on_demand_slicing: bool = True,
        center_cycle: Optional[int] = None,
        window_radius: int = 8,
        verify_replay: bool = False,
        mode: str = "auto",
        scenario_tag: str = "atpg_diag",
        sdf_path: Optional[Path] = None,
        sta_report_path: Optional[Path] = None,
        timing_log_path: Optional[Path] = None,
        sim_log_path: Optional[Path] = None,
        wgl_path: Optional[Path] = None,
        upf_path: Optional[Path] = None,
        fsdb_path: Optional[Path] = None,
        golden_vcd_path: Optional[Path] = None,
        design_tb_path: Optional[Path] = None,
        max_solutions: int = 12,
        solver_timeout_ms: Optional[int] = None,
        wall_timeout_ms: Optional[int] = None,
        peak_memory_mb: Optional[float] = None,
        replay_timeout_s: Optional[int] = None,
        max_edt_candidates: int = 2,
        max_capture_x_alternatives: Optional[int] = None,
        cell_semantics_profile: Optional[str] = None,
        cell_semantics_catalog_path: Optional[Path] = None,
        manifest_path: Optional[Path] = None,
        tb_hierarchy_prefix: str = "",
        skip_l1_screen: bool = False,
        l1_max_scan_cells: Optional[int] = None,
        l1_max_netlist_bytes: Optional[int] = None,
        precompiled_artifact_path: Optional[Path] = None,
        ucli_script_path: Optional[Path] = None,
        ucli_checkpoint_path: Optional[Path] = None,
        precompiled_runner: Optional[object] = None,
    ) -> dict:
        from frontend_passes.declarative_model_compiler import DeclarativeModelCompiler
        from frontend_passes.project_manifest_loader import ProjectManifestLoader

        output_dir.mkdir(parents=True, exist_ok=True)
        manifest = (
            ProjectManifestLoader.load_manifest(manifest_path)
            if (manifest_path and manifest_path.exists())
            else None
        )
        # M4: capture input roles once for report hashes + reproduce command.
        diagnosis_input_paths: Dict[str, Optional[Path]] = {
            "rtl_or_filelist": verilog_or_filelist,
            "vcd": vcd_path,
            "scan_spec": scan_spec_json,
            "stil": stil_path,
            "scandef": scandef_path,
            "tcd": tcd_report_path,
            "flog": failure_log_path,
            "liberty": liberty_path,
            "dialect_profile": dialect_profile_path,
            "golden_vcd": golden_vcd_path,
            "design_tb": design_tb_path,
            "fsdb": fsdb_path,
            "sdf": sdf_path,
            "manifest": manifest_path,
            "cell_semantics_catalog": cell_semantics_catalog_path,
        }
        reproduce_command = build_atpg_reproduce_command(
            input_paths=diagnosis_input_paths,
            output_dir=output_dir,
            scenario_tag=scenario_tag,
            mode=mode,
            verify_replay=verify_replay,
            window_radius=window_radius,
            center_cycle=center_cycle,
            cell_semantics_profile=cell_semantics_profile,
            enable_on_demand_slicing=enable_on_demand_slicing,
        )

        if manifest is not None:
            cell_semantics_profile = cell_semantics_profile or manifest.cell_semantics_profile
            cell_semantics_catalog_path = cell_semantics_catalog_path or manifest.cell_semantics_catalog_path
            if wall_timeout_ms is None:
                wall_timeout_ms = manifest.wall_timeout_ms
            if peak_memory_mb is None:
                peak_memory_mb = manifest.peak_memory_mb
            if replay_timeout_s is None:
                replay_timeout_s = manifest.replay_timeout_s

        # Scale tier filled after IR is known; bootstrap with caller overrides first.
        budget = ResourceBudget.from_mapping(
            {
                "solver_timeout_ms": solver_timeout_ms,
                "wall_timeout_ms": wall_timeout_ms,
                "peak_memory_mb": peak_memory_mb,
                "replay_timeout_s": replay_timeout_s,
                "max_solutions": max_solutions,
                "window_radius": window_radius,
                "enable_on_demand_slicing": enable_on_demand_slicing,
            }
        )
        monitor = ResourceBudgetMonitor(budget)

        def _clock_names(ir_obj) -> Tuple[str, ...]:
            return clock_names_for_ir(ir_obj)

        def _finalize(report: Dict[str, object], extra_signals: Optional[List[str]] = None) -> Dict[str, object]:
            recapture = suggest_recapture_signals(
                missing_waveform_signals=list(report.get("missing_waveform_signals") or []),
                extra=list(extra_signals or [])
                + list((report.get("p8_alternative_evidence") or {}).get("suggested_signals") or []),
            )
            if not recapture:
                fc = report.get("failure_coordinates") or {}
                recapture = suggest_recapture_signals(
                    extra=[
                        str(fc.get("broken_cell_rtl_signal") or ""),
                        str(fc.get("chain_id") or ""),
                    ]
                )
            report["sat_model_cache"] = SatModelCache.stats.to_dict()
            return apply_budget_downgrade(report, monitor, recapture)

        # Mandatory downgrade if critical inputs (netlist, VCD, or pattern/spec source) were deleted or missing!
        critical_missing: List[str] = []
        if manifest is not None and manifest.missing_critical_inputs:
            critical_missing.extend(manifest.missing_critical_inputs)
        if not verilog_or_filelist or not verilog_or_filelist.exists():
            if f"netlist:{verilog_or_filelist}" not in critical_missing:
                critical_missing.append(f"netlist:{verilog_or_filelist}")
        if (not vcd_path or not vcd_path.exists()) and (not fsdb_path or not fsdb_path.exists()):
            if f"waveform_vcd:{vcd_path}" not in critical_missing:
                critical_missing.append(f"waveform_vcd:{vcd_path}")

        if critical_missing and (not verilog_or_filelist.exists() or not vcd_path.exists()):
            ev_missing = EvidenceIR(
                evidence_status="INSUFFICIENT_EVIDENCE",
                observation_provenance="UNKNOWN",
                model_completeness="INCOMPLETE",
                assumptions_and_boundaries=[f"MISSING_CRITICAL_INPUTS:{critical_missing}"],
                divergence_status="INSUFFICIENT_EVIDENCE",
                component_localization_status="NOT_RUN",
                mechanism_proof_status="NOT_RUN",
                replay_verification_status="NOT_RUN",
                solver_status="NOT_RUN",
                uniqueness_query_status="NOT_RUN",
                unmodeled_boundaries=[f"MISSING_CRITICAL_INPUTS:{critical_missing}"],
            )
            rep_missing: Dict[str, object] = {
                "schema_version": "1.0.0",
                "status": "INSUFFICIENT_EVIDENCE",
                "evidence_status": "INSUFFICIENT_EVIDENCE",
                "diagnosed_mode": "shift_broken",
                "module": manifest.top_module if manifest else "unknown",
                "root_cause_summary": f"Mandatory downgrade: critical input(s) missing or deleted: {critical_missing}.",
                "missing_critical_inputs": critical_missing,
                "pre_flight_semantic_audit": {
                    "profile_id": cell_semantics_profile or "generic_foundry_v1",
                    "has_unsupported_semantics": False,
                    "unsupported_semantics": [],
                },
                "evidence_verification": ev_missing.to_dict(),
                "separated_stage_status": ev_missing.to_dict().get("separated_stage_status", {}),
                "proof_scope": ev_missing.to_dict().get("proof_scope", {}),
            }
            if manifest is not None:
                rep_missing["project_manifest"] = manifest.to_dict()
            rep_missing = _finalize(rep_missing, extra_signals=critical_missing)
            cls._write_artifacts(
                output_dir,
                scenario_tag,
                rep_missing,
                input_paths=diagnosis_input_paths,
                reproduce_command=reproduce_command,
            )
            return rep_missing

        # Step 4: L1 screen before GateLibertyCompiler full parse (fail-closed on scale).
        l1_report = None
        if not skip_l1_screen and verilog_or_filelist and verilog_or_filelist.exists():
            from engine.atpg.l1_screen import L1Screen

            top_hint = None
            if manifest is not None:
                top_hint = getattr(manifest, "top_module", None)
            l1_report = L1Screen.run(
                netlist_path=verilog_or_filelist,
                top_module=top_hint,
                scan_spec_json=scan_spec_json,
                scandef_path=scandef_path,
                semantics_profile=cell_semantics_profile,
                max_scan_cells=l1_max_scan_cells,
                max_netlist_bytes=l1_max_netlist_bytes,
            )
            if l1_report.blocking:
                ev_l1 = EvidenceIR(
                    evidence_status="INSUFFICIENT_EVIDENCE",
                    observation_provenance="UNKNOWN",
                    model_completeness="INCOMPLETE",
                    assumptions_and_boundaries=[f"L1_SCREEN:{l1_report.detail}"],
                    divergence_status="INSUFFICIENT_EVIDENCE",
                    component_localization_status="NOT_RUN",
                    mechanism_proof_status="NOT_RUN",
                    replay_verification_status="NOT_RUN",
                    solver_status="NOT_RUN",
                    uniqueness_query_status="NOT_RUN",
                    unmodeled_boundaries=[f"L1_SCREEN:{l1_report.admission_status}"],
                )
                rep_l1: Dict[str, object] = {
                    "schema_version": "1.0.0",
                    "status": "INSUFFICIENT_EVIDENCE",
                    "evidence_status": "INSUFFICIENT_EVIDENCE",
                    "diagnosed_mode": "shift_broken",
                    "module": top_hint or "unknown",
                    "root_cause_summary": (
                        "L1 screen blocked full netlist parse: " + l1_report.detail
                    ),
                    "l1_screen": l1_report.to_dict(),
                    "pre_flight_semantic_audit": {
                        "profile_id": cell_semantics_profile or "generic_foundry_v1",
                        "has_unsupported_semantics": False,
                        "unsupported_semantics": [],
                    },
                    "evidence_verification": ev_l1.to_dict(),
                    "separated_stage_status": ev_l1.to_dict().get("separated_stage_status", {}),
                    "proof_scope": ev_l1.to_dict().get("proof_scope", {}),
                }
                if manifest is not None:
                    rep_l1["project_manifest"] = manifest.to_dict()
                rep_l1 = _finalize(rep_l1)
                cls._write_artifacts(
                    output_dir,
                    scenario_tag,
                    rep_l1,
                    input_paths=diagnosis_input_paths,
                    reproduce_command=reproduce_command,
                )
                return rep_l1

        rules = ScanTopologyExtractor.load_rules()
        viol_catalog = rules.get("dft_violation_signatures", {})
        layer2 = load_layer2_profiles()
        vcd_path = ATPGAuxAdapters.convert_fsdb_if_needed(fsdb_path or vcd_path, output_dir)
        vcd_path = ATPGAuxAdapters.convert_fst_if_needed(vcd_path, output_dir)
        aux = ATPGAuxAdapters.discover_and_load(
            search_roots=[vcd_path, verilog_or_filelist, output_dir],
            sdf_path=sdf_path,
            sta_report_path=sta_report_path,
            timing_log_path=timing_log_path,
            sim_log_path=sim_log_path,
            wgl_path=wgl_path,
            upf_path=upf_path,
            fsdb_path=fsdb_path,
            output_dir=output_dir,
        )

        # Step 1 (Primitive P1 + Phase 2 Declarative Gate/Liberty Compiler & Pin-Role Tainting):
        cache_key = SatModelCache.parse_key(
            verilog_or_filelist,
            liberty_path,
            cell_semantics_profile or "",
        )
        cached_parse = SatModelCache.get_parsed(cache_key)
        can_reuse_parse = bool(cached_parse is not None and scan_spec_json and scan_spec_json.exists())
        if can_reuse_parse:
            parsed, design_ir_saved = cached_parse
            ir = ATPGFormatAdapters.load_canonical_ir(
                stil_path=stil_path,
                scandef_path=scandef_path,
                tcd_report_path=tcd_report_path,
                dialect_profile_path=dialect_profile_path,
                default_module=parsed.module_name,
            )
            ir.design_ir = design_ir_saved
            ScanTopologyExtractor._resolve_top_level_protocol_signals(
                ir, parsed, design_ir_saved, stil_path
            )
        else:
            ir, parsed = ScanTopologyExtractor.extract_from_netlist(
                verilog_or_filelist=verilog_or_filelist,
                stil_path=stil_path,
                scandef_path=scandef_path,
                tcd_report_path=tcd_report_path,
                liberty_path=liberty_path,
                dialect_profile_path=dialect_profile_path,
                cell_semantics_profile=cell_semantics_profile,
                cell_semantics_catalog_path=cell_semantics_catalog_path,
            )
            design_ir_saved = ir.design_ir
            SatModelCache.put_parsed(cache_key, (parsed, design_ir_saved))
        monitor.check()
        if scan_spec_json and scan_spec_json.exists():
            extracted_shift_clk = getattr(ir, "shift_clock", "UNKNOWN")
            extracted_cap_clk = getattr(ir, "capture_clock", "UNKNOWN")
            extracted_se = getattr(ir, "scan_enable_signal", "UNKNOWN")
            ir = ATPGFormatAdapters.load_canonical_ir(
                scan_spec_json=scan_spec_json,
                stil_path=stil_path,
                scandef_path=scandef_path,
                tcd_report_path=tcd_report_path,
                failure_log_path=failure_log_path,
                dialect_profile_path=dialect_profile_path,
                default_module=parsed.module_name,
            )
            ir.design_ir = design_ir_saved
            if (
                "shift_clock" not in ir.explicit_protocol_fields
                and ir.shift_clock == "UNKNOWN"
                and extracted_shift_clk != "UNKNOWN"
            ):
                ir.shift_clock = extracted_shift_clk
            if (
                "capture_clock" not in ir.explicit_protocol_fields
                and ir.capture_clock == "UNKNOWN"
                and extracted_cap_clk != "UNKNOWN"
            ):
                ir.capture_clock = extracted_cap_clk
            if (
                "scan_enable_signal" not in ir.explicit_protocol_fields
                and ir.scan_enable_signal == "UNKNOWN"
                and extracted_se != "UNKNOWN"
            ):
                ir.scan_enable_signal = extracted_se
            ir.sync_sub_models()
        elif failure_log_path and failure_log_path.exists():
            recs, val_rep = ATPGFormatAdapters.parse_failure_log_with_validation(
                failure_log_path, dialect_profile_path=dialect_profile_path
            )
            ir.failure_log_records.extend(recs)
            ir.observation_ir.dialect_validation = val_rep
            ir.sync_sub_models()
        ir.topology_summary = ScanTopologyExtractor.summarize_topology(ir)

        # Apply manifest overrides (`chain_direction`, `shift_clock`, `clock_active_edge`)
        if manifest is not None:
            if manifest.shift_clock:
                ir.shift_clock = manifest.shift_clock
                ir.capture_clock = manifest.capture_clock or manifest.shift_clock
            if manifest.chain_direction == "SO_TO_SI":
                for ch in ir.scan_chains.values():
                    ch.cells = list(reversed(ch.cells))
                    for new_idx, c_obj in enumerate(ch.cells):
                        c_obj.cell_index = new_idx
            ir.sync_sub_models()

        # Phase 2 Pre-Flight Semantic Audit: list unsupported semantics BEFORE running solvers!
        sem_cat = DeclarativeModelCompiler.load_catalog(cell_semantics_catalog_path)
        sem_audit = DeclarativeModelCompiler.audit_design_semantics(
            parsed=parsed,
            ir=ir,
            catalog=sem_cat,
            profile_name=cell_semantics_profile or ir.design_ir.active_foundry_profile,
        )
        ir.design_ir.semantic_audit = sem_audit.to_dict()

        # Determine active clock sampling edge from cell semantics or manifest
        sample_edge = manifest.clock_active_edge if manifest else "posedge"
        if sample_edge == "posedge":
            all_edges = {
                getattr(c, "clock_active_edge", "posedge")
                for ch in ir.scan_chains.values()
                for c in ch.cells
            }
            if all_edges == {"negedge"}:
                sample_edge = "negedge"

        # Step 1.5 (Phase 2B/2.5): scale budget + streaming COI (localize.wave_intake)
        eff_tb_prefix = (
            tb_hierarchy_prefix
            or (manifest.tb_hierarchy_prefix if manifest is not None else "")
            or str((ir.test_procedure or {}).get("tb_hierarchy_prefix") or "")
        )
        wave = prepare_wave_intake(
            ir=ir,
            parsed=parsed,
            vcd_path=vcd_path,
            budget=budget,
            monitor=monitor,
            enable_on_demand_slicing=enable_on_demand_slicing,
            center_cycle=center_cycle,
            window_radius=window_radius,
            sample_edge=sample_edge,
            tb_hierarchy_prefix=eff_tb_prefix,
        )
        budget = wave.budget
        val_snaps = wave.val_snaps
        xmask_snaps = wave.xmask_snaps
        slicing_metrics = wave.slicing_metrics
        cycle_offset = wave.cycle_offset
        total_cycles = wave.total_cycles
        n_scan_cells = wave.n_scan_cells
        static_entries = wave.static_entries
        mapped_target_cells = wave.mapped_target_cells

        # P0-1: Auto-calibrate SamplingPolicy from VCD + flog when not explicitly declared
        from engine.atpg.sampling_semantics import (
            CALIB_CALIBRATED,
            auto_calibrate_sampling_from_vcd_and_flog,
        )

        cal_pol = auto_calibrate_sampling_from_vcd_and_flog(ir, val_snaps, xmask_snaps)
        if cal_pol is not None and cal_pol.calibration_status == CALIB_CALIBRATED:
            static_entries, mapped_target_cells = OnDemandWaveSlicer.map_failure_log_to_scan_cells(
                ir, ir.failure_log_records
            )
            if slicing_metrics is not None:
                slicing_metrics.static_inverse_mappings = static_entries

        # Step 2 (Primitive P2): Locate exact spatio-temporal divergence
        div = ShiftDivergenceLocator.locate_divergence(
            ir,
            val_snaps,
            xmask_snaps,
            cycle_offset=cycle_offset,
            total_cycles=total_cycles,
            diagnosis_mode=mode,
        )
        # Authoritative unload flog must not be ignored when VCD invariant/capture
        # finds nothing (shallow dump, unload-only stuck-at, missing cell Qs).
        flog_seeded = False
        if (not div.detected_failure) and ir.failure_log_records:
            flog_div = ShiftDivergenceLocator.from_failure_log(ir)
            if flog_div is not None and flog_div.detected_failure:
                # Step 3: bind unload flog shift_cycle → val_snaps index (never t=0 reset).
                div = ShiftDivergenceLocator.bind_flog_seed_to_vcd_snaps(
                    ir,
                    flog_div,
                    val_snaps=val_snaps,
                    cycle_offset=cycle_offset,
                    total_cycles=total_cycles,
                )
                flog_seeded = True

        # Stage-2: if broken/prev were COI-pruned but exist in VCD header, re-slice
        # and re-locate (zero re-simulation). Distinguishes header-present vs physical miss.
        if div.detected_failure and slicing_metrics is not None:
            stage2_center = center_cycle
            if stage2_center is None and slicing_metrics.retained_window_cycles:
                stage2_center = int(slicing_metrics.window_start_cycle) + max(
                    0, int(slicing_metrics.retained_window_cycles) // 2
                )
            val_snaps, xmask_snaps, slicing_metrics, did_stage2 = stage2_reslice_around_divergence(
                ir=ir,
                parsed=parsed,
                vcd_path=vcd_path,
                val_snaps=val_snaps,
                xmask_snaps=xmask_snaps,
                slicing_metrics=slicing_metrics,
                budget=budget,
                div=div,
                sample_edge=sample_edge,
                center_cycle=stage2_center,
                window_radius=int(budget.window_radius or window_radius),
                tb_hierarchy_prefix=eff_tb_prefix,
            )
            if did_stage2:
                cycle_offset = slicing_metrics.window_start_cycle if slicing_metrics else 0
                total_cycles = (
                    slicing_metrics.total_vcd_cycles
                    if slicing_metrics and slicing_metrics.total_vcd_cycles
                    else len(val_snaps)
                )
                cal_pol2 = auto_calibrate_sampling_from_vcd_and_flog(ir, val_snaps, xmask_snaps)
                if cal_pol2 is not None and cal_pol2.calibration_status == CALIB_CALIBRATED:
                    static_entries, mapped_target_cells = OnDemandWaveSlicer.map_failure_log_to_scan_cells(
                        ir, ir.failure_log_records
                    )
                    if slicing_metrics is not None:
                        slicing_metrics.static_inverse_mappings = static_entries
                div2 = ShiftDivergenceLocator.locate_divergence(
                    ir,
                    val_snaps,
                    xmask_snaps,
                    cycle_offset=cycle_offset,
                    total_cycles=total_cycles,
                    diagnosis_mode=mode,
                )
                if div2.detected_failure:
                    div = div2
                    flog_seeded = False
                elif flog_seeded:
                    # Keep flog seed cell; re-bind time onto the Stage-2 window.
                    div = ShiftDivergenceLocator.bind_flog_seed_to_vcd_snaps(
                        ir,
                        div,
                        val_snaps=val_snaps,
                        cycle_offset=cycle_offset,
                        total_cycles=total_cycles,
                    )

        # Phase 6.2 & 6.3: Multi-source Input & Protocol Consistency Verification
        input_consistency = InputConsistencyChecker.check_all(
            ir=ir,
            parsed=parsed,
            scandef_path=scandef_path,
            vcd_path=vcd_path,
            flog_path=failure_log_path,
        )
        protocol_consistency = ProtocolConsistencyChecker.check_all(
            ir=ir,
            vcd_path=vcd_path,
            val_snaps=val_snaps,
            total_cycles=total_cycles,
            golden_vcd_path=golden_vcd_path,
        )

        # Check if all scan cells were missing from the waveform (e.g. empty or wrong VCD)
        total_scan_cells = sum(len(ch.cells) for ch in ir.scan_chains.values())
        all_signals_missing = (
            not val_snaps
            or "<EMPTY_WAVEFORM>" in div.missing_waveform_signals
            or (total_scan_cells > 0 and len(div.missing_waveform_signals) >= total_scan_cells)
        )
        # Flog-seeded divergence proves a failure even if cell Qs were not dumped.
        if flog_seeded and "<FLOG_UNMAPPED>" not in (div.missing_waveform_signals or []):
            all_signals_missing = False

        # Initial adjudication before P3/P4/P5 is delegated strictly to Layer-6 `EvidenceVerifier`.
        init_ev, init_summary = EvidenceVerifier.verify_initial_divergence_evidence(
            ir=ir,
            div=div,
            all_signals_missing=all_signals_missing,
        )
        if flog_seeded:
            init_ev.unmodeled_boundaries = list(init_ev.unmodeled_boundaries or []) + [
                "DIVERGENCE_SEEDED_FROM_FLOG"
            ]
            if init_summary and "flog" not in init_summary.lower():
                init_summary = f"{init_summary} [seeded from failure log]"
        EvidenceVerifier.apply_phase6_admission_gate(
            evidence_ir=init_ev,
            input_report=input_consistency,
            protocol_report=protocol_consistency,
            diagnosed_mode="shift_broken" if div.phase == "SHIFT_LOAD_UNLOAD" else "capture_x_mismatch",
        )
        ir.evidence_ir = init_ev
        init_ev_status = init_ev.evidence_status
        init_status = EvidenceVerifier.map_evidence_to_report_status(init_ev_status)

        report: Dict[str, object] = {
            "schema_version": "1.0.0",
            "status": init_status,
            "evidence_status": init_ev_status,
            "admission_status": init_ev.admission_status,
            "admission_statuses": list(init_ev.admission_statuses),
            "diagnosed_mode": "shift_broken",
            "module": parsed.module_name,
            "vendor_tool": ir.vendor_tool,
            "failure_coordinates": {
                "phase": div.phase if div.detected_failure else "SHIFT_LOAD_UNLOAD",
                "pattern_id": div.pattern_id,
                "chain_id": div.chain_id,
                "first_fail_cycle": div.first_fail_cycle,
                "broken_cell_index": div.broken_cell_index,
                "broken_cell_rtl_signal": div.broken_cell_rtl_signal,
                "broken_cell_hier_path": div.broken_cell_hier_path,
                "expected_symbol": div.expected_symbol,
                "simulated_symbol": div.simulated_symbol,
                "unified_compare_coordinate": getattr(div, "unified_compare_coordinate", {}),
                "co_violating_cells": list(getattr(div, "co_violating_cells", []) or []),
                "observed_healthy_cells": list(getattr(div, "observed_healthy_cells", []) or []),
            },
            "root_cause_summary": init_summary,
            "remediation_actions": [],
            "on_demand_slicing_metrics": slicing_metrics.to_dict() if slicing_metrics else {"enabled": False},
            "canonical_ir_summary": {
                "design_ir": ir.design_ir.to_dict(),
                "protocol_ir": ir.protocol_ir.to_dict(),
                "observation_ir": ir.observation_ir.to_dict(),
                "timeline_ir": ir.timeline_ir.to_dict(),
                "layer2_profiles": {
                    k: v.get("catalog_id") for k, v in layer2.items()
                },
                "layer2_solver_bindings": {
                    "fault_count_assumption": layer2.get("fault_models.json", {}).get("fault_count_assumption", 1),
                    "cell_next_state_priority": layer2.get("cell_semantics.json", {}).get("next_state_priority", []),
                    "sdf_required_faults": layer2.get("timing_models.json", {}).get("sdf_required_faults", []),
                    "possible_cannot_prove_root_cause": layer2.get("evidence_policy.json", {}).get(
                        "possible_cannot_prove_root_cause", True
                    ),
                },
                "aux_simulation_evidence": aux.to_dict(),
                "rule_provenance": rules.get("__provenance__", {}),
            },
            "pre_flight_semantic_audit": sem_audit.to_dict(),
            "l1_screen": l1_report.to_dict() if l1_report is not None else {"status": "SKIPPED"},
            "input_consistency_audit": input_consistency.to_dict(),
            "protocol_consistency_audit": protocol_consistency.to_dict(),
            "missing_critical_inputs": critical_missing,
            "evidence_verification": ir.evidence_ir.to_dict(),
            "separated_stage_status": ir.evidence_ir.to_dict().get("separated_stage_status", {}),
            "proof_scope": ir.evidence_ir.to_dict().get("proof_scope", {}),
            "diagnosis_grade": ir.evidence_ir.diagnosis_grade,
            "scan_topology_analysis": getattr(ir, "topology_summary", ScanTopologyExtractor.summarize_topology(ir)),
            "per_clock_domain_first_divergence": getattr(div, "per_clock_domain_first_divergence", {}),
        }
        if manifest is not None:
            report["project_manifest"] = manifest.to_dict()

        if not div.detected_failure:
            report = _finalize(report, extra_signals=list(div.missing_waveform_signals or []))
            cls._write_artifacts(
                output_dir,
                scenario_tag,
                report,
                input_paths=diagnosis_input_paths,
                reproduce_command=reproduce_command,
            )
            return report

        # Flog proved a failure but cell mapping failed — do not pretend clean, and do not SAT.
        chain_ok = div.chain_id in ir.scan_chains
        cell_ok = (
            chain_ok
            and 0 <= int(div.broken_cell_index)
            and int(div.broken_cell_index) < len(ir.scan_chains[div.chain_id].cells)
        )
        if flog_seeded and not cell_ok:
            ir.evidence_ir.evidence_status = "INSUFFICIENT_EVIDENCE"
            ir.evidence_ir.diagnosis_grade = "NONE"
            ir.evidence_ir.unmodeled_boundaries.append("FLOG_PRESENT_BUT_CELL_UNMAPPED")
            report["evidence_status"] = "INSUFFICIENT_EVIDENCE"
            report["status"] = EvidenceVerifier.map_evidence_to_report_status("INSUFFICIENT_EVIDENCE")
            report["root_cause_summary"] = (
                f"Failure log has mismatches but unload→cell mapping failed "
                f"(chain={div.chain_id!r} cell={div.broken_cell_index})."
            )
            report = _finalize(report, extra_signals=list(div.missing_waveform_signals or []))
            cls._write_artifacts(
                output_dir,
                scenario_tag,
                report,
                input_paths=diagnosis_input_paths,
                reproduce_command=reproduce_command,
            )
            return report

        remediations: List[Dict[str, str]] = []

        # Honor an explicit capture/EDT diagnosis mode before the shift branch so a
        # capture dump is not reclassified from residual unload shift checks.
        # Branch A: Shift Chain Broken (`SHIFT_LOAD_UNLOAD` or forced `--mode shift_broken`)
        if mode != "capture_x" and mode != "edt_decompression" and (
            div.phase == "SHIFT_LOAD_UNLOAD" or mode == "shift_broken"
        ):
            report["diagnosed_mode"] = "shift_broken"
            chain = ir.scan_chains[div.chain_id]
            broken_cell = chain.cells[div.broken_cell_index]
            prev_cell = chain.cells[div.broken_cell_index - 1] if div.broken_cell_index > 0 else None

            sat_res = ShiftPinConeSATSolver.solve_broken_shift_cone(
                parsed=parsed,
                ir=ir,
                broken_cell=broken_cell,
                prev_cell=prev_cell,
                fail_cycle=div.first_fail_cycle,
                val_snaps=val_snaps,
                max_solutions=max_solutions,
                timeout_ms=solver_timeout_ms,
                timing_evidence_present=bool(aux.sdf_present or aux.sta_violations or aux.timing_log_violations),
            )
            clock_domains = sorted(
                {
                    c.clock_domain or ir.shift_clock
                    for ch in ir.scan_chains.values()
                    for c in ch.cells
                }
            )
            eff_sdf_path = Path(aux.sdf_path) if aux.sdf_path else sdf_path
            coi_data_sigs = [
                s
                for s in (
                    prev_cell.rtl_signal if prev_cell is not None else "",
                    broken_cell.rtl_signal,
                )
                if s
            ]
            p6 = ClockTimingDiagnoser.diagnose(
                ir=ir,
                val_snaps=val_snaps,
                fail_cycle=div.first_fail_cycle,
                clock_net=broken_cell.clock_domain or ir.shift_clock,
                sdf_present=aux.sdf_present,
                timing_violations=aux.sta_violations + aux.timing_log_violations,
                vcd_path=vcd_path,
                sdf_checks=aux.sdf_checks,
                broken_cell_path=broken_cell.cell_path,
                clock_domains=clock_domains,
                sdf_path=eff_sdf_path,
                data_signals=coi_data_sigs,
                reset_signal=broken_cell.async_reset_signal or "",
                prev_clock_net=prev_cell.clock_domain if prev_cell is not None else "",
                prev_cell_path=prev_cell.cell_path if prev_cell is not None else "",
            )
            report["clock_timing_analysis"] = p6.to_dict()
            if (
                p6.detected
                and p6.fault_kind == "MISSING_CLOCK_PULSE"
                and sat_res.violated_pin_type not in ("CLOCK_GATING", "SHIFT_CLOCK", "HOLD_SLIPPAGE")
            ):
                sat_res.competing_violations.append(
                    {"violated_pin_type": "CLOCK_GATING", "violated_net": p6.clock_net, "detail": p6.detail}
                )
                sat_res.uniqueness_query_status = "SAT"
            if p6.detected and p6.fault_kind == "TIMING_VIOLATION_REQUIRES_SDF" and not aux.sdf_present:
                if "TIMING_VIOLATION_REQUIRES_SDF" not in sat_res.unmodeled_boundaries:
                    sat_res.unmodeled_boundaries.append("TIMING_VIOLATION_REQUIRES_SDF")
            per_pat_cands = {}
            per_pat_obs = {}
            fail_pids = sorted({rec.pattern_id for rec in ir.failure_log_records if rec.pattern_id})
            if sat_res.violated_net:
                for pid in fail_pids or [div.pattern_id]:
                    per_pat_cands[pid] = [sat_res.violated_net]
                    per_pat_obs[pid] = dict(val_snaps[min(div.first_fail_cycle, len(val_snaps) - 1)]) if val_snaps else {}
            slices = MultiPatternJointSolver.build_slices_from_evidence(
                ir=ir,
                val_snaps=val_snaps,
                per_pattern_candidates=per_pat_cands or None,
                per_pattern_observations=per_pat_obs or None,
            )
            # Independent per-pattern observations: do not reuse one dump as every pattern's state
            # when explicit per-pattern candidates were not supplied by the caller.
            joint_res = MultiPatternJointSolver.solve_joint(
                slices,
                fault_k=int(layer2.get("fault_models.json", {}).get("fault_count_assumption", 1) or 1),
                timeout_ms=solver_timeout_ms,
            )
            report["p7_multi_pattern"] = joint_res.to_dict()
            if golden_vcd_path and golden_vcd_path.exists():
                report["golden_simulation"] = {"path": str(golden_vcd_path), "used": True}
            else:
                sibling_golden = vcd_path.parent / "u0_clean.vcd"
                report["golden_simulation"] = {
                    "path": str(sibling_golden) if sibling_golden.exists() else "",
                    "used": sibling_golden.exists(),
                }
            ev_ir = EvidenceVerifier.verify_shift_broken_evidence(
                parsed=parsed,
                ir=ir,
                div=div,
                broken_cell=broken_cell,
                sat_res=sat_res,
                val_snaps=val_snaps,
            )
            ir.evidence_ir = ev_ir
            report["evidence_status"] = ev_ir.evidence_status
            report["status"] = EvidenceVerifier.map_evidence_to_report_status(ev_ir.evidence_status)
            report["diagnosis_grade"] = ev_ir.diagnosis_grade

            report["shift_broken_analysis"] = {
                "divergence_cell_index": div.broken_cell_index,
                "divergence_shift_cycle": div.first_fail_cycle,
                "violated_pin_type": sat_res.violated_pin_type,
                "violated_net": sat_res.violated_net,
                "sat_prime_implicant": sat_res.sat_prime_implicant,
                "causal_propagation_path": sat_res.causal_propagation_path,
                "observation_provenance": sat_res.observation_provenance,
                "forward_reproduction_verified": sat_res.forward_reproduction_verified,
                "counterfactual_verified": sat_res.counterfactual_verified,
                "fault_classification_candidates": sat_res.fault_classification_candidates,
                "mbd_causal_path": sat_res.causal_propagation_path,
                "competing_diagnoses": sat_res.competing_violations,
                "abnormal_components": sat_res.abnormal_components,
                "alternative_diagnoses": sat_res.alternative_diagnoses,
                "solver_status": sat_res.solver_status,
                "uniqueness_query_status": ev_ir.uniqueness_query_status,
                "enumeration_truncated": ev_ir.enumeration_truncated,
                "co_violating_cells": list(getattr(div, "co_violating_cells", []) or []),
                "observed_healthy_cells": list(getattr(div, "observed_healthy_cells", []) or []),
                "mechanism_status": (
                    "CLASSIFIED"
                    if (p6.detected and p6.status == "LOCAL_CAUSE_PROVEN" and (p6.dynamic_timing_proof or {}).get("proven"))
                    else (
                        "AMBIGUOUS"
                        if sat_res.violated_pin_type == "CELL_STATE_CONFLICT"
                        and len(sat_res.fault_classification_candidates) > 1
                        else "CLASSIFIED"
                    )
                ),
            }
            if p6.detected and p6.status == "LOCAL_CAUSE_PROVEN" and (p6.dynamic_timing_proof or {}).get("proven"):
                dtp = p6.dynamic_timing_proof
                sub_k = str(dtp.get("sub_kind") or p6.fault_kind)
                slack_v = dtp.get("slack_ns")
                report["root_cause_summary"] = (
                    f"Dynamic timing violation proven ({p6.fault_kind}/{sub_k}, slack={slack_v}ns) "
                    f"on scan chain '{div.chain_id}' cell #{div.broken_cell_index} "
                    f"('{broken_cell.cell_path}', RTL '{broken_cell.rtl_signal}') at cycle T={div.first_fail_cycle}: "
                    f"{p6.detail}"
                )
                remediations.append(
                    {
                        "target_tool": "OpenROAD_STA_Timing_Fix",
                        "command_or_patch": (
                            f"# Fix {p6.fault_kind}/{sub_k} violation (slack={slack_v}ns) on "
                            f"{broken_cell.cell_path}/{dtp.get('data_pin', 'SCD')} "
                            f"(clock={p6.clock_net})"
                        ),
                        "rationale": p6.detail,
                    }
                )
            elif sat_res.proven_violation:
                tm_pin = next(iter(ir.test_mode_constraints.keys()), "test_mode")
                sig_rule = viol_catalog.get(sat_res.violation_rule_id, {})
                prev_c_name = prev_cell.rtl_signal if prev_cell else "scan_in"
                prev_c_clk = prev_cell.clock_domain if prev_cell else ir.shift_clock
                b_cell_label = broken_cell.cell_path or broken_cell.rtl_signal
                remediations.extend(
                    [
                        {
                            "target_tool": "Synopsys_TetraMAX_Tcl",
                            "command_or_patch": sig_rule.get(
                                "tmax_remediation_template",
                                f"add_pi_constraints 1 {tm_pin}",
                            ).format(
                                test_mode_pin=tm_pin,
                                violated_net=sat_res.violated_net,
                                chain_id=div.chain_id,
                                prev_cell=prev_c_name,
                                prev_clk=prev_c_clk,
                                curr_cell=broken_cell.rtl_signal,
                                curr_clk=broken_cell.clock_domain,
                                broken_cell=b_cell_label,
                            ),
                            "rationale": f"Prevent {sat_res.violated_pin_type} net '{sat_res.violated_net}' from violating shift semantics at cycle {div.first_fail_cycle}.",
                        },
                        {
                            "target_tool": "RTL_DFT_Fix",
                            "command_or_patch": sig_rule.get(
                                "rtl_fix_template",
                                f"Clamp {sat_res.violated_net} under {tm_pin}.",
                            ).format(
                                test_mode_pin=tm_pin,
                                violated_net=sat_res.violated_net,
                                prev_cell=prev_c_name,
                                prev_clk=prev_c_clk,
                                curr_cell=broken_cell.rtl_signal,
                                curr_clk=broken_cell.clock_domain,
                                broken_cell=b_cell_label,
                            ),
                            "rationale": f"Gate-level / RTL DFT bypass fix for scan cell #{div.broken_cell_index} ({broken_cell.rtl_signal}).",
                        },
                    ]
                )
                if sat_res.violated_pin_type == "CELL_STATE_CONFLICT":
                    report["root_cause_summary"] = (
                        f"Scan chain '{div.chain_id}' broke at cell index #{div.broken_cell_index} "
                        f"('{broken_cell.cell_path}', RTL '{broken_cell.rtl_signal}') on shift cycle "
                        f"T={div.first_fail_cycle}: Model-Based Diagnosis (MBD) proved all scan control "
                        f"pins (`RN`, `SN`, `SE`) are healthy ({sat_res.sat_prime_implicant}), isolating a "
                        f"direct component state transition conflict (`H_cell=0`, candidates: "
                        f"{sat_res.fault_classification_candidates})."
                    )
                else:
                    report["root_cause_summary"] = (
                        f"Scan chain '{div.chain_id}' broke at cell index #{div.broken_cell_index} "
                        f"('{broken_cell.cell_path}', RTL '{broken_cell.rtl_signal}') on shift cycle "
                        f"T={div.first_fail_cycle}: control pin {sat_res.violated_pin_type} "
                        f"('{sat_res.violated_net}', provenance={sat_res.observation_provenance}) violated "
                        f"shift hold constraints under SAT prime implicant {sat_res.sat_prime_implicant}."
                    )
            else:
                report["root_cause_summary"] = (
                    f"Scan chain '{div.chain_id}' divergence located at cell #{div.broken_cell_index} "
                    f"('{broken_cell.rtl_signal}') on cycle T={div.first_fail_cycle}, but control-cone SAT "
                    f"could not prove a pin violation ({ev_ir.evidence_status})."
                )

        # Branch B: Capture X-State Pollution or Mismatch (`CAPTURE_STROBE` or `--mode capture_x`)
        elif div.phase == "CAPTURE_STROBE" or mode == "capture_x":
            report["diagnosed_mode"] = "capture_x_mismatch"
            failing_cells: List[CanonicalScanCell] = (
                list(div.capture_x_cells)
                if div.capture_x_cells
                else [m[0] for m in div.capture_mismatch_cells]
            )
            # Prefer flog unload→cell mapping (SamplingPolicy) when wave capture pick
            # disagrees — physical unload truth beats first-X-in-chain at one snapshot.
            # Only X/Z observed flog rows seed Dual-Rail; H/L residuals stay unexplained.
            flog_cells: List[CanonicalScanCell] = []
            _entries = []
            try:
                x_flog = [
                    r
                    for r in ir.failure_log_records
                    if str(getattr(r, "simulated_symbol", "") or "").upper() in ("X", "Z")
                ]
                _entries, flog_cells = OnDemandWaveSlicer.map_failure_log_to_scan_cells(
                    ir, list(x_flog) if x_flog else list(ir.failure_log_records)[:1]
                )
                if not x_flog:
                    # No X rows: keep at most one mapped seed for localization, not all H/L.
                    flog_cells = flog_cells[:1]
                    _entries = _entries[:1]
            except Exception:
                flog_cells = []
                _entries = []
            if flog_cells:
                seen_fc = {(c.chain_id, c.cell_index) for c in failing_cells}
                for fc in flog_cells:
                    key = (fc.chain_id, fc.cell_index)
                    if key not in seen_fc:
                        failing_cells.append(fc)
                        seen_fc.add(key)
                # Re-anchor failure coordinates to earliest flog-mapped cell
                primary = sorted(flog_cells, key=lambda c: c.cell_index)[0]
                report["failure_coordinates"] = dict(report.get("failure_coordinates") or {})
                report["failure_coordinates"]["broken_cell_index"] = primary.cell_index
                report["failure_coordinates"]["broken_cell_rtl_signal"] = primary.rtl_signal
                report["failure_coordinates"]["broken_cell_hier_path"] = primary.cell_path
                if _entries:
                    e0 = _entries[0]
                    ucc = dict(
                        (report["failure_coordinates"].get("unified_compare_coordinate") or {})
                        if isinstance(report["failure_coordinates"].get("unified_compare_coordinate"), dict)
                        else {}
                    )
                    ucc.update(
                        {
                            "shift_cycle": e0.shift_cycle,
                            "scan_cell_index": e0.mapped_cell_index,
                            "mapped_cell_index": e0.mapped_cell_index,
                            "mapped_rtl_signal": e0.mapped_rtl_signal,
                            "mapped_cell_path": e0.mapped_cell_path,
                            "mapping_status": e0.mapping_status,
                            "edge_relation": (
                                getattr(getattr(ir.timeline_ir, "sampling_policy", None), "strobe_edge_relation", None)
                                or (ir.test_procedure or {}).get("strobe_edge_relation")
                                or "POST_EDGE"
                            ),
                        }
                    )
                    report["failure_coordinates"]["unified_compare_coordinate"] = ucc
                    report["acceptance_annotations"] = {
                        "mapped_cell_index": e0.mapped_cell_index,
                        "shift_cycle": e0.shift_cycle,
                        "source": "flog_sampling_policy",
                    }
            from engine.atpg.prove.plugin_bus import ProvePluginBus

            plugin_out = ProvePluginBus.run_capture_plugins(
                parsed=parsed,
                ir=ir,
                div=div,
                failing_cells=failing_cells,
                capture_cycle=div.capture_cycle,
                val_snaps=val_snaps,
                xmask_snaps=xmask_snaps,
                max_alternatives=max_capture_x_alternatives,
                timeout_ms=solver_timeout_ms,
                verify_x=EvidenceVerifier.verify_capture_x_evidence,
            )
            x_res = plugin_out["x_res"]
            bin_res = plugin_out.get("binary_res")
            use_binary = plugin_out.get("selected") == "binary_capture_transition"
            if use_binary and plugin_out.get("binary_evidence") is not None:
                ev_ir = plugin_out["binary_evidence"]
            else:
                ev_ir = plugin_out["x_evidence"]
            ir.evidence_ir = ev_ir
            report["evidence_status"] = ev_ir.evidence_status
            report["status"] = EvidenceVerifier.map_evidence_to_report_status(ev_ir.evidence_status)
            report["diagnosis_grade"] = ev_ir.diagnosis_grade
            report["prove_plugin_selection"] = {
                "selected": plugin_out.get("selected"),
                "x_proven": plugin_out.get("x_proven"),
                "binary_proven": plugin_out.get("binary_proven"),
            }

            causal_d = (
                x_res.causal_ir.to_dict()
                if getattr(x_res, "causal_ir", None) is not None
                else ir.causal_ir.to_dict()
            )
            if use_binary and bin_res is not None and getattr(bin_res, "causal_ir", None) is not None:
                causal_d = bin_res.causal_ir.to_dict()
                ir.causal_ir = bin_res.causal_ir
            report["causal_ir"] = causal_d
            report["capture_x_mismatch_analysis"] = {
                "encoding_scheme": "Dual_Rail_Three_Valued_0_1_X",
                "affected_scan_cells": x_res.affected_scan_cells,
                "root_x_sources": [r.to_dict() for r in x_res.root_x_sources],
                "masked_innocent_x_sources": x_res.masked_innocent_x_sources,
                "alternative_x_sources": x_res.alternative_x_sources,
                "forward_reproduction_verified": x_res.forward_reproduction_verified,
                "counterfactual_verified": x_res.counterfactual_verified,
                "solver_status": x_res.solver_status,
                "uniqueness_query_status": (
                    ev_ir.uniqueness_query_status if not use_binary else getattr(x_res, "uniqueness_query_status", "NOT_RUN")
                ),
                "enumeration_truncated": ev_ir.enumeration_truncated,
                "propagation_horizon_cycles": getattr(x_res, "propagation_horizon_cycles", 1),
                "sequential_x_stages": getattr(x_res, "sequential_x_stages", []),
                "origin_proof_status": getattr(x_res, "origin_proof_status", "UNBUILT"),
                "causal_ir": causal_d if not use_binary else (
                    x_res.causal_ir.to_dict() if getattr(x_res, "causal_ir", None) is not None else {}
                ),
            }
            if bin_res is not None:
                report["binary_capture_transition_analysis"] = bin_res.to_dict()
                extra_recap = list(report.get("suggested_recapture_signals") or [])
                for sig in bin_res.suggested_recapture_signals:
                    if sig not in extra_recap:
                        extra_recap.append(sig)
                if extra_recap:
                    report["suggested_recapture_signals"] = extra_recap
            if use_binary and bin_res is not None and bin_res.primary_site is not None:
                site = bin_res.primary_site
                report["failure_coordinates"] = dict(report.get("failure_coordinates") or {})
                report["failure_coordinates"]["broken_cell_index"] = site.cell_index
                report["failure_coordinates"]["broken_cell_rtl_signal"] = site.rtl_signal
                report["failure_coordinates"]["broken_cell_hier_path"] = site.cell_path
                report["failure_coordinates"]["first_fail_cycle"] = site.frame_cycle
                report["root_cause_summary"] = (
                    f"Capture H/L mismatch localized by K-frame residual MBD to '{site.rtl_signal}' "
                    f"at cycle T={site.frame_cycle} ({site.classified_mechanism}): {site.detail}"
                )
            elif x_res.proven_x_propagation and x_res.root_x_sources:
                sig_rule = viol_catalog.get("CAPTURE_X_PROPAGATION_FROM_UNISOLATED_SOURCE", {})
                for root_x in x_res.root_x_sources:
                    remediations.extend(
                        [
                            {
                                "target_tool": "Synopsys_TetraMAX_Tcl",
                                "command_or_patch": sig_rule.get(
                                    "tmax_remediation_template",
                                    "add_cell_constraints OX {x_source_signal}",
                                ).format(x_source_signal=root_x.signal),
                                "rationale": f"Mask unisolated {root_x.category} X-generator '{root_x.signal}' during ATPG capture.",
                            },
                            {
                                "target_tool": "IEEE1450_SPF_Constraint",
                                "command_or_patch": sig_rule.get(
                                    "spf_remediation_template",
                                    'CellConstraints {{ "{x_source_signal}" X; }}',
                                ).format(x_source_signal=root_x.signal),
                                "rationale": f"Declare X-bounding constraint in STIL/SPF for '{root_x.signal}'.",
                            },
                        ]
                    )
                roots_str = ", ".join(f"{r.signal} ({r.category})" for r in x_res.root_x_sources)
                masked_str = ", ".join(x_res.masked_innocent_x_sources) or "none"
                report["root_cause_summary"] = (
                    f"Capture X-state pollution on scan cell(s) {x_res.affected_scan_cells} at cycle "
                    f"T={div.capture_cycle} traced via Dual-Rail {{0,1,X}} SAT to root X-source(s): "
                    f"[{roots_str}] (provably masked innocent X-sources: [{masked_str}])."
                )
            else:
                report["root_cause_summary"] = (
                    f"Capture divergence located on scan cell(s) {x_res.affected_scan_cells} at cycle "
                    f"T={div.capture_cycle}, but no active X-propagation source was proven ({ev_ir.evidence_status})."
                )

        # Branch C: EDT / XOR Compactor Failure (`EDT_COMPRESSED_UNLOAD` or `--mode edt_decompression`)
        elif div.phase == "EDT_COMPRESSED_UNLOAD" or mode == "edt_decompression":
            report["diagnosed_mode"] = "edt_decompression"
            edt_res = EDTCompactorMaxSATSolver.solve_edt_decompression(
                ir=ir,
                syndromes=div.edt_syndromes,
                val_snaps=val_snaps,
                max_candidates=max_edt_candidates,
                timeout_ms=solver_timeout_ms,
            )
            ev_ir = EvidenceVerifier.verify_edt_evidence(
                ir=ir,
                div=div,
                edt_res=edt_res,
            )
            ir.evidence_ir = ev_ir
            report["evidence_status"] = ev_ir.evidence_status
            report["status"] = EvidenceVerifier.map_evidence_to_report_status(ev_ir.evidence_status)
            report["diagnosis_grade"] = ev_ir.diagnosis_grade

            report["edt_compression_analysis"] = {
                "failed_external_channels": edt_res.failed_external_channels,
                "syndrome_count": edt_res.syndrome_count,
                "evaluated_patterns": edt_res.evaluated_patterns,
                "maxsat_candidate_internal_chains": [c.to_dict() for c in edt_res.candidates],
                "forward_reproduction_verified": edt_res.forward_reproduction_verified,
                "counterfactual_verified": edt_res.counterfactual_verified,
                "solver_status": edt_res.solver_status,
                "uniqueness_query_status": ev_ir.uniqueness_query_status,
                "enumeration_truncated": ev_ir.enumeration_truncated,
                "diagnosis_granularity": getattr(edt_res, "diagnosis_granularity", "INTERNAL_CHAIN"),
                "mechanism_proven": getattr(edt_res, "mechanism_proven", False),
                "xmask_applied": getattr(edt_res, "xmask_applied", False),
                "compression_levels": getattr(edt_res, "compression_levels", 1),
            }
            top_cand = edt_res.candidates[0] if edt_res.candidates else None
            sig_rule = viol_catalog.get("EDT_XOR_COMPACTOR_INTERNAL_CHAIN_FAULT", {})
            if top_cand:
                chains_s = " ".join(top_cand.internal_chains)
                remediations.extend(
                    [
                        {
                            "target_tool": "Synopsys_TetraMAX_Tcl",
                            "command_or_patch": sig_rule.get(
                                "tmax_remediation_template",
                                "set_scan_compression -mask_chain {internal_chains}",
                            ).format(
                                failure_log="sim_failures.flog",
                                internal_chains=chains_s,
                            ),
                            "rationale": f"MaxSAT minimum-cardinality (k={top_cand.cardinality}) internal scan chain isolate: {top_cand.faulty_cells}.",
                        },
                        {
                            "target_tool": "Siemens_Tessent_Dofile",
                            "command_or_patch": sig_rule.get(
                                "tessent_remediation_template",
                                "diagnose_failures sim_failures.flog -edt_chain {internal_chains}",
                            ).format(
                                failure_log="sim_failures.flog",
                                internal_chains=chains_s,
                            ),
                            "rationale": f"Tessent EDT de-aliasing directive for internal chain(s) {chains_s}.",
                        },
                    ]
                )
                report["root_cause_summary"] = (
                    f"Compressed external channel(s) {edt_res.failed_external_channels} failed across "
                    f"{edt_res.syndrome_count} syndrome(s); MaxSAT minimum-cardinality solver isolated "
                    f"internal sub-chain(s) {top_cand.internal_chains} -> faulty scan cell(s) "
                    f"{top_cand.faulty_cells}."
                )

        if "p7_multi_pattern" not in report:
            slices = MultiPatternJointSolver.build_slices_from_evidence(ir=ir, val_snaps=val_snaps)
            joint_res = MultiPatternJointSolver.solve_joint(
                slices,
                fault_k=int(layer2.get("fault_models.json", {}).get("fault_count_assumption", 1) or 1),
                timeout_ms=solver_timeout_ms,
            )
            report["p7_multi_pattern"] = joint_res.to_dict()

        # P0-1: Joint X-Storm Timing-Warning Anchoring when sim_log / timing_log is supplied
        eff_sim_log = sim_log_path or timing_log_path
        if eff_sim_log is None:
            for cand_attr in ("sim_log_path", "timing_log_path"):
                cand_p = getattr(aux, cand_attr, None)
                if cand_p and Path(cand_p).exists():
                    eff_sim_log = Path(cand_p)
                    break
        if eff_sim_log is not None and Path(eff_sim_log).exists():
            try:
                from engine.atpg.coi_dynamic_timing import anchor_x_storm_origin

                sim_log_txt = Path(eff_sim_log).read_text(encoding="utf-8", errors="ignore")
                x_events: Dict[str, List[int]] = {}
                for cyc_i, snap in enumerate(val_snaps or []):
                    if not isinstance(snap, dict):
                        continue
                    for ch in (ir.scan_chains or {}).values():
                        for cell in ch.cells:
                            val = str(snap.get(cell.rtl_signal, "")).strip().lower()
                            if "x" in val:
                                x_events.setdefault(cell.cell_path or cell.rtl_signal, []).append(cyc_i)
                x_anchor = anchor_x_storm_origin(
                    sim_log_txt,
                    x_events_by_cell=x_events,
                    scan_ir=ir,
                )
                report["x_storm_origin_anchor"] = x_anchor.to_dict()
                if x_anchor.anchored and x_anchor.corroborated_by_scan_topology:
                    cur_rc = str(report.get("root_cause_summary") or "")
                    if x_anchor.evidence_summary and x_anchor.evidence_summary not in cur_rc:
                        report["root_cause_summary"] = (
                            f"{cur_rc} [X-Storm Timing Anchor: {x_anchor.evidence_summary}]"
                            if cur_rc
                            else x_anchor.evidence_summary
                        )
            except Exception:
                pass
        else:
            stored = report.get("p7_multi_pattern") or {}
            joint_res = MultiPatternJointSolver.solve_joint(
                MultiPatternJointSolver.build_slices_from_evidence(ir=ir, val_snaps=val_snaps),
                timeout_ms=solver_timeout_ms,
            )
            if not (isinstance(stored, dict) and stored.get("status") not in (None, "NOT_RUN")):
                report["p7_multi_pattern"] = joint_res.to_dict()
            else:
                joint_res.cross_pattern_incompatible = bool(stored.get("cross_pattern_incompatible"))
                joint_res.unique_after_joint = bool(stored.get("unique_after_joint"))
                joint_res.status = str(stored.get("status") or joint_res.status)
                joint_res.persistent_faults = list(stored.get("persistent_faults") or [])
                joint_res.single_pattern_solutions = dict(stored.get("single_pattern_solutions") or {})
                joint_res.failing_patterns_used = list(stored.get("failing_patterns_used") or [])

        p8_alts: List[List[str]] = []
        p8_missing: List[str] = []
        p8_competing: List[str] = []
        edt_min_sols: List[List[str]] = []
        cap_alts: List[str] = []
        if report.get("diagnosed_mode") == "shift_broken":
            sb = report.get("shift_broken_analysis") or {}
            p8_alts = [
                list(x) if isinstance(x, (list, tuple)) else [str(x)]
                for x in (sb.get("alternative_diagnoses") or [])
            ]
            p8_missing = list(div.missing_waveform_signals or [])
            for item in sb.get("competing_diagnoses") or []:
                if isinstance(item, dict) and item.get("violated_net"):
                    p8_competing.append(str(item["violated_net"]))
        elif report.get("diagnosed_mode") == "capture_x_mismatch":
            cx = report.get("capture_x_mismatch_analysis") or {}
            cap_alts = list(cx.get("alternative_x_sources") or [])
            bin_a = report.get("binary_capture_transition_analysis") or {}
            for alt in bin_a.get("alternative_sites") or []:
                if str(alt) not in cap_alts:
                    cap_alts.append(str(alt))
            for sig in bin_a.get("suggested_recapture_signals") or []:
                if str(sig) not in p8_missing:
                    p8_missing.append(str(sig))
        elif report.get("diagnosed_mode") == "edt_decompression":
            edt_a = report.get("edt_compression_analysis") or {}
            cands = edt_a.get("maxsat_candidate_internal_chains") or []
            min_card = cands[0]["cardinality"] if cands else None
            edt_min_sols = [
                list(c.get("internal_chains") or [])
                for c in cands
                if min_card is None or c.get("cardinality") == min_card
            ]

        # Composable DFT Boundary Transform Pipeline (SSN / 1500 / Pipeline / EDT / OCC)
        from engine.atpg.dft_transform_pipeline import DFTTransformPipeline

        dft_pipe = DFTTransformPipeline.from_ir(ir)
        cand_internal_chains: List[str] = []
        if report.get("diagnosed_mode") == "edt_decompression":
            edt_a = report.get("edt_compression_analysis") or {}
            for c_item in (edt_a.get("maxsat_candidate_internal_chains") or [])[:2]:
                if isinstance(c_item, dict):
                    for ch_id in c_item.get("internal_chains") or []:
                        if str(ch_id) not in cand_internal_chains:
                            cand_internal_chains.append(str(ch_id))
        dft_summary = dft_pipe.to_summary_dict(
            ir,
            val_snaps=val_snaps,
            candidate_chains=cand_internal_chains or None,
        )
        if not dft_pipe.is_empty():
            report["dft_boundary_transform_report"] = dft_summary

        boundary_missing_sigs: List[str] = []
        for u_chk in dft_summary.get("unobserved_boundaries") or []:
            if isinstance(u_chk, dict):
                for m_s in u_chk.get("missing_boundary_signals") or []:
                    if str(m_s) not in boundary_missing_sigs:
                        boundary_missing_sigs.append(str(m_s))
        if cand_internal_chains and boundary_missing_sigs:
            # Suggest targeted internal chain SI/SO/Q signals for candidate EDT chains
            targeted_sigs = dft_pipe.suggest_all_boundary_signals(ir, candidate_chains=cand_internal_chains)
            for t_s in targeted_sigs:
                if t_s not in boundary_missing_sigs:
                    boundary_missing_sigs.append(t_s)

        for b_viol in dft_summary.get("boundary_violations") or []:
            if not isinstance(b_viol, dict):
                continue
            f_sig = str(b_viol.get("fault_signature") or "")
            sig_rule = viol_catalog.get(f_sig, {})
            if f_sig == "OCC_CAPTURE_PULSE_MISMATCH":
                occ_inst = str(b_viol.get("instance_name") or "u_occ")
                occ_clk = str(b_viol.get("violated_net") or "occ_clk_out")
                remediations.append(
                    {
                        "target_tool": "Siemens_Tessent_Dofile",
                        "command_or_patch": sig_rule.get(
                            "tessent_remediation_template",
                            "analyze_drc_violation -type occ {occ_instance}",
                        ).format(occ_instance=occ_inst, occ_clock_out=occ_clk),
                        "rationale": str(b_viol.get("detail") or "OCC capture pulse count mismatch."),
                    }
                )
            elif f_sig == "SSN_SSH_BOUNDARY_PROTOCOL_FAULT":
                ssh_inst = str(b_viol.get("instance_name") or "u_ssh")
                v_net = str(b_viol.get("violated_net") or "packet_valid")
                remediations.append(
                    {
                        "target_tool": "Siemens_Tessent_Dofile",
                        "command_or_patch": sig_rule.get(
                            "tessent_remediation_template",
                            "report_ssn_configuration -ssh {ssh_instance}",
                        ).format(ssh_instance=ssh_inst, violated_net=v_net),
                        "rationale": str(b_viol.get("detail") or "SSN SSH boundary control failure."),
                    }
                )

        # Hoist observed DFT boundary violations (OCC / SSN / 1500) into the main evidence
        # flow BEFORE Phase 8/9 and Replay so outer-shell violations disambiguate inner
        # EDT chain competition and drive structured Replay interventions.
        observed_nets_now = {sig for snap in (val_snaps or []) for sig in snap.keys()}
        proven_boundary_pre: List[dict] = []
        for b_viol in dft_summary.get("boundary_violations") or []:
            if not isinstance(b_viol, dict):
                continue
            if str(b_viol.get("status") or "") != "BOUNDARY_VIOLATION_DETECTED":
                continue
            b_net = str(b_viol.get("violated_net") or "")
            if b_net and b_net in observed_nets_now:
                proven_boundary_pre.append(b_viol)
        adm_pre = str(getattr(ir.evidence_ir, "admission_status", "") or report.get("admission_status") or "")
        if proven_boundary_pre and adm_pre not in ("INPUT_INCONSISTENT", "UNSUPPORTED_SEMANTICS"):
            top_b = proven_boundary_pre[0]
            report["dft_boundary_primary_violation"] = top_b
            if ir.evidence_ir.evidence_status in (
                "AMBIGUOUS",
                "DIVERGENCE_LOCATED",
                "INCONCLUSIVE",
                "ROOT_CAUSE_CANDIDATE",
                "BEHAVIOR_VIOLATION_PROVEN",
                "ROOT_CAUSE_PROVEN",
            ):
                ir.evidence_ir.evidence_status = "ROOT_CAUSE_PROVEN"
                ir.evidence_ir.diagnosis_grade = "CAUSAL_PROOF"
                ir.evidence_ir.counterfactual_verified = True
                ir.evidence_ir.component_localization_status = "LOCALIZED_UNIQUE"
                ir.evidence_ir.mechanism_proof_status = "PROVEN_UNIQUE"
                ir.evidence_ir.uniqueness_query_status = "UNSAT"
                ir.evidence_ir.observation_provenance = "OBSERVED"
                report["evidence_status"] = "ROOT_CAUSE_PROVEN"
                report["diagnosis_grade"] = "CAUSAL_PROOF"
                p8_alts = []
                p8_competing = []
                edt_min_sols = []
                cap_alts = []
                factors = list(top_b.get("root_cause_factors") or [])
                vnet = str(top_b.get("violated_net") or "")
                if vnet and vnet not in factors:
                    factors.insert(0, vnet)
                report["root_cause_summary"] = (
                    f"Observed DFT boundary violation {top_b.get('fault_signature')} on "
                    f"'{vnet}': {top_b.get('detail')}"
                )
                existing_recap_b = list(report.get("suggested_recapture_signals") or [])
                for sig in factors:
                    if sig and sig not in existing_recap_b:
                        existing_recap_b.append(str(sig))
                report["suggested_recapture_signals"] = existing_recap_b

        p8 = AlternativeEvidenceAdvisor.advise(
            remaining_alternatives=p8_alts,
            missing_signals=p8_missing,
            joint_result=joint_res,
            competing_nets=p8_competing,
            edt_min_solutions=edt_min_sols if len(edt_min_sols) > 1 else None,
            capture_alternatives=cap_alts or None,
            boundary_recapture_signals=boundary_missing_sigs or None,
        )
        report["p8_alternative_evidence"] = p8.to_dict()
        if boundary_missing_sigs:
            existing_recap = list(report.get("suggested_recapture_signals") or [])
            for b_s in boundary_missing_sigs:
                if b_s not in existing_recap:
                    existing_recap.append(b_s)
            report["suggested_recapture_signals"] = existing_recap

        if joint_res.cross_pattern_incompatible and ir.evidence_ir.evidence_status in (
            "ROOT_CAUSE_PROVEN",
            "BEHAVIOR_VIOLATION_PROVEN",
            "VERIFIED_BY_REPLAY",
        ):
            ir.evidence_ir.evidence_status = "AMBIGUOUS"
            ir.evidence_ir.diagnosis_grade = "CHAIN_LOCALIZED"
            ir.evidence_ir.unmodeled_boundaries.append("CROSS_PATTERN_INCOMPATIBLE")
            report["evidence_status"] = "AMBIGUOUS"
            report["status"] = "AMBIGUOUS"
            report["diagnosis_grade"] = "CHAIN_LOCALIZED"

        # Phase 6.3 Strict Admission Gate before replay & final proof promotion:
        # When critical inputs are inconsistent (`INPUT_INCONSISTENT` / `UNSUPPORTED_SEMANTICS`)
        # or capture protocol/reference mismatches occur (`PROTOCOL_MISMATCH` / `REFERENCE_MISMATCH`),
        # localization results are preserved, but upgrading to root-cause proof is blocked.
        p6_blocked, p6_reasons = EvidenceVerifier.apply_phase6_admission_gate(
            evidence_ir=ir.evidence_ir,
            input_report=input_consistency,
            protocol_report=protocol_consistency,
            diagnosed_mode=str(report.get("diagnosed_mode")),
        )
        report["admission_status"] = ir.evidence_ir.admission_status
        report["admission_statuses"] = list(ir.evidence_ir.admission_statuses)
        report["evidence_status"] = ir.evidence_ir.evidence_status
        report["status"] = EvidenceVerifier.map_evidence_to_report_status(ir.evidence_ir.evidence_status)
        report["diagnosis_grade"] = ir.evidence_ir.diagnosis_grade
        if p6_blocked and p6_reasons:
            report["root_cause_summary"] = (
                f"{report.get('root_cause_summary')} "
                f"[Phase 6 Admission Gate ({ir.evidence_ir.admission_status} / {ir.evidence_ir.admission_statuses}): "
                f"root-cause proof promotion blocked due to consistency discrepancy: {p6_reasons[0]}]"
            )

        # §5.3 hypothesis competition (before Phase 9 MaxSAT): keep alternatives open.
        from engine.atpg.hypothesis_competition import HypothesisCompetitionEngine

        if getattr(ir, "causal_ir", None) is not None:
            pre_comp = HypothesisCompetitionEngine.compete_from_report(
                report, causal_ir=ir.causal_ir
            )
            report["hypothesis_competition"] = pre_comp.to_dict()
            report["causal_ir"] = ir.causal_ir.to_dict()

        # Phase 9: multi-fault joint diagnosis + verified explanation coverage.
        # Runs before optional replay so residual unexplained compare points already
        # block ROOT_CAUSE_PROVEN; re-evaluated after replay if new mismatches appear.
        pre_p9_evidence_status = ir.evidence_ir.evidence_status
        pre_p9_mechanism_status = ir.evidence_ir.mechanism_proof_status
        pre_p9_diagnosis_grade = ir.evidence_ir.diagnosis_grade
        report["scan_chain_has_polarity_inversion"] = any(
            getattr(c, "polarity", "+") in ("-", "!")
            for ch in getattr(ir.scan_ir, "scan_chains", {}).values()
            for c in getattr(ch, "cells", [])
        )
        mf_res = MultiFaultDiagnosisSolver.diagnose_from_report_context(
            failure_log_records=list(ir.failure_log_records),
            report=report,
            timeout_ms=solver_timeout_ms,
        )
        report["multi_fault_diagnosis"] = mf_res.to_dict()
        if mf_res.minimum_cardinality and mf_res.minimum_cardinality > 1:
            ir.evidence_ir.minimum_diagnosis_cardinality = int(mf_res.minimum_cardinality)
            ir.evidence_ir.fault_cardinality_bound_k = max(
                int(getattr(ir.evidence_ir, "fault_cardinality_bound_k", 1) or 1),
                int(mf_res.minimum_cardinality),
            )
        if mf_res.coverage is not None:
            cov_dict = mf_res.coverage.to_dict()
            report["explanation_coverage_report"] = cov_dict
            report["total_mismatches"] = cov_dict["total_mismatches"]
            report["explained_mismatches"] = cov_dict["explained_mismatches"]
            report["unexplained_mismatches"] = cov_dict["unexplained_mismatches"]
            report["new_mismatches"] = cov_dict["new_mismatches"]
            report["explanation_coverage"] = cov_dict["explanation_coverage"]
            report["competing_explanations"] = cov_dict["competing_explanations"]
            p9_blocked, p9_reasons = EvidenceVerifier.apply_phase9_explanation_coverage_gate(
                evidence_ir=ir.evidence_ir,
                coverage_report=mf_res.coverage,
            )
            report["evidence_status"] = ir.evidence_ir.evidence_status
            report["status"] = EvidenceVerifier.map_evidence_to_report_status(ir.evidence_ir.evidence_status)
            report["diagnosis_grade"] = ir.evidence_ir.diagnosis_grade
            if p9_blocked and p9_reasons and not verify_replay:
                report["root_cause_summary"] = (
                    f"{report.get('root_cause_summary')} "
                    f"[Phase 9 Explanation Coverage Gate: proof promotion blocked — {p9_reasons[0]} "
                    f"(coverage={cov_dict['explanation_coverage']}, "
                    f"explained={cov_dict['explained_mismatches']}/{cov_dict['total_mismatches']})]"
                )

        edt_has_cands = (
            report.get("diagnosed_mode") == "edt_decompression"
            and bool((report.get("edt_compression_analysis") or {}).get("maxsat_candidate_internal_chains"))
        )
        if verify_replay and (
            pre_p9_evidence_status in ("ROOT_CAUSE_PROVEN", "BEHAVIOR_VIOLATION_PROVEN")
            or bool(report.get("dft_boundary_primary_violation"))
            or edt_has_cands
        ):
            # Restore pre-Phase9 local proof state while running on-demand replay so
            # replay can test the intervention; post-replay Phase 9 gate re-evaluates
            # final coverage and demotes if residuals remain.
            ir.evidence_ir.evidence_status = pre_p9_evidence_status
            ir.evidence_ir.mechanism_proof_status = pre_p9_mechanism_status
            ir.evidence_ir.diagnosis_grade = pre_p9_diagnosis_grade
            viol_net = ""
            healthy_v = 1
            root_xs: List[str] = []
            edt_chs: List[str] = []
            viol_pin = ""
            rtl_sig = str((report.get("failure_coordinates") or {}).get("broken_cell_rtl_signal", ""))
            hier_path = str((report.get("failure_coordinates") or {}).get("broken_cell_hier_path", ""))
            primary_b_viol = report.get("dft_boundary_primary_violation")
            if isinstance(primary_b_viol, dict) and primary_b_viol.get("violated_net"):
                viol_net = str(primary_b_viol.get("violated_net") or "")
                viol_pin = f"DFT_BOUNDARY:{primary_b_viol.get('kind', '')}"
                exp_v = primary_b_viol.get("expected_value")
                healthy_v = int(exp_v) if isinstance(exp_v, int) and exp_v in (0, 1) else 1
            elif report.get("diagnosed_mode") == "shift_broken":
                sb_d = report.get("shift_broken_analysis", {})  # type: ignore[assignment]
                viol_net = str(sb_d.get("violated_net", "rst_n"))
                viol_pin = str(sb_d.get("violated_pin_type", ""))
                healthy_v = 1
            elif report.get("diagnosed_mode") == "capture_x_mismatch":
                cx_d = report.get("capture_x_mismatch_analysis", {})  # type: ignore[assignment]
                root_xs = [r["signal"] for r in cx_d.get("root_x_sources", [])]
            elif report.get("diagnosed_mode") == "edt_decompression":
                ed_d = report.get("edt_compression_analysis", {})  # type: ignore[assignment]
                cands = ed_d.get("maxsat_candidate_internal_chains", [])
                if cands:
                    edt_chs = list(cands[0].get("internal_chains", []))
                    faulty_cells = list(cands[0].get("faulty_cells", []))
                    if faulty_cells:
                        import re as _re

                        raw_fc = str(faulty_cells[0])
                        m_rtl = _re.search(r"/\s*(\w+)\s*@", raw_fc)
                        viol_net = m_rtl.group(1) if m_rtl else (edt_chs[0] if edt_chs else "")
                    elif edt_chs:
                        viol_net = str(edt_chs[0])
                    viol_pin = "EDT_INTERNAL_CHAIN"

            from engine.atpg.design_replay_engine import DesignReplayEngine
            from engine.atpg.intervention_plan import build_intervention_plan_from_diagnosis

            cx_for_plan = report.get("capture_x_mismatch_analysis") or {}
            # Resolve TB pattern_count & shift_length so InterventionPlan matches actual TB scope.
            eff_design_tb = (
                design_tb_path
                if design_tb_path is not None
                else (manifest.tb_path if manifest is not None else None)
            )
            located_tb = DesignReplayEngine.locate_tb(vcd_path, eff_design_tb) if vcd_path else eff_design_tb
            plan_pat_count = 1
            plan_tb_shift: Optional[int] = None
            if located_tb is not None and located_tb.exists():
                try:
                    tb_cap = DesignReplayEngine._extract_capture_info(
                        located_tb.read_text(encoding="utf-8", errors="ignore")
                    )
                    if tb_cap.get("pattern_count"):
                        plan_pat_count = int(tb_cap["pattern_count"])
                    if tb_cap.get("shift_length"):
                        plan_tb_shift = int(tb_cap["shift_length"])
                except OSError:
                    pass
            # Capture-phase event window for PI force (TimelineIR / divergence cycle).
            cap_cyc = int(getattr(div, "capture_cycle", -1) or -1)
            if cap_cyc < 0:
                try:
                    cap_cyc = int((report.get("failure_coordinates") or {}).get("first_fail_cycle") or -1)
                except (TypeError, ValueError):
                    cap_cyc = -1
            event_window = (cap_cyc, cap_cyc) if cap_cyc >= 0 else (-1, -1)
            intervene_plan = build_intervention_plan_from_diagnosis(
                diagnosed_mode=str(report.get("diagnosed_mode")),
                scan_ir=ir,
                root_x_signals=root_xs,
                violated_net=viol_net,
                causal_ir=getattr(ir, "causal_ir", None),
                capture_x_analysis=cx_for_plan if isinstance(cx_for_plan, dict) else {},
                pattern_count=plan_pat_count,
                tb_shift_length=plan_tb_shift,
                event_window=event_window,
                dft_boundary_violation=primary_b_viol if isinstance(primary_b_viol, dict) else None,
            )
            # Pre-bind healthy values into InterventionPlan (same resolver Replay uses).
            patterns_json_path = None
            if scan_spec_json is not None:
                for cand in (
                    scan_spec_json.parent.parent / "atpg" / "patterns.json",
                    scan_spec_json.parent / "patterns.json",
                    scan_spec_json.parent.parent / "patterns.json",
                ):
                    if cand.exists():
                        patterns_json_path = cand
                        break
            try:
                from engine.atpg.replay_healthy_value_resolver import ReplayHealthyValueResolver

                bind_sigs = list(root_xs) if root_xs else ([viol_net] if viol_net else [])
                for sig in bind_sigs:
                    if not sig:
                        continue
                    hv = ReplayHealthyValueResolver.resolve(
                        sig,
                        scan_ir=ir,
                        stil_path=stil_path,
                        golden_vcd_path=golden_vcd_path,
                        patterns_json_path=patterns_json_path,
                        request_healthy_val=healthy_v,
                        violated_pin_type=viol_pin if sig == viol_net else "",
                        allow_trial_01=False,
                    )
                    if hv.value is not None:
                        intervene_plan.healthy_values[sig] = int(hv.value)
                        intervene_plan.healthy_value_sources[sig] = str(hv.source)
            except Exception:
                pass
            report["intervention_plan"] = intervene_plan.to_dict()

            replay_t0 = time.perf_counter()
            replay_budget_s = budget.replay_timeout_s
            replay_info = EvidenceVerifier.run_on_demand_replay_verification(
                evidence_ir=ir.evidence_ir,
                diagnosed_mode=str(report.get("diagnosed_mode")),
                output_dir=output_dir,
                scenario_tag=scenario_tag,
                violated_net=viol_net,
                healthy_val=healthy_v,
                root_x_signals=root_xs,
                isolated_edt_chains=edt_chs,
                vcd_path=vcd_path,
                netlist_path=verilog_or_filelist,
                liberty_path=liberty_path,
                scan_ir=ir,
                tb_hierarchy_prefix=eff_tb_prefix,
                simulator_tool=manifest.simulator_tool if manifest is not None else "iverilog",
                design_tb_path=(
                    design_tb_path
                    if design_tb_path is not None
                    else (manifest.tb_path if manifest is not None else None)
                ),
                golden_vcd_path=golden_vcd_path,
                scan_spec_path=scan_spec_json,
                stil_path=stil_path,
                patterns_json_path=patterns_json_path,
                violated_pin_type=viol_pin,
                rtl_signal=rtl_sig,
                hier_path=hier_path,
                diagnosis_failure_records=list(ir.failure_log_records),
                precompiled_artifact_path=precompiled_artifact_path,
                ucli_script_path=ucli_script_path,
                ucli_checkpoint_path=ucli_checkpoint_path,
                precompiled_runner=precompiled_runner,
                expected_result_version=(
                    manifest.expected_result_version if manifest is not None else ""
                ),
                intervention_plan=intervene_plan,
                full_unmasked_compare_scope=intervene_plan.full_unmasked_compare_scope or None,
                expected_pattern_count=intervene_plan.expected_pattern_count,
            )
            replay_cost_ms = (time.perf_counter() - replay_t0) * 1000.0
            report["replay_verification"] = replay_info
            report["replay_cost_ms"] = replay_cost_ms
            # Refresh plan after Replay bind / refute updates healthy_values + status.
            report["intervention_plan"] = intervene_plan.to_dict()
            if replay_budget_s is not None and replay_cost_ms > float(replay_budget_s) * 1000.0:
                monitor.timeout = True
                monitor.timeout_reason = f"REPLAY_TIMEOUT_S:{replay_budget_s}"
            report["evidence_status"] = ir.evidence_ir.evidence_status
            report["status"] = EvidenceVerifier.map_evidence_to_report_status(ir.evidence_ir.evidence_status)

            # Re-evaluate Phase 9 coverage with replay residuals / new errors.
            mf_res_replay = MultiFaultDiagnosisSolver.diagnose_from_report_context(
                failure_log_records=list(ir.failure_log_records),
                report=report,
                timeout_ms=solver_timeout_ms,
            )
            report["multi_fault_diagnosis"] = mf_res_replay.to_dict()
            if mf_res_replay.coverage is not None:
                cov_dict = mf_res_replay.coverage.to_dict()
                report["explanation_coverage_report"] = cov_dict
                report["total_mismatches"] = cov_dict["total_mismatches"]
                report["explained_mismatches"] = cov_dict["explained_mismatches"]
                report["unexplained_mismatches"] = cov_dict["unexplained_mismatches"]
                report["new_mismatches"] = cov_dict["new_mismatches"]
                report["explanation_coverage"] = cov_dict["explanation_coverage"]
                report["competing_explanations"] = cov_dict["competing_explanations"]
                p9b, p9r = EvidenceVerifier.apply_phase9_explanation_coverage_gate(
                    evidence_ir=ir.evidence_ir,
                    coverage_report=mf_res_replay.coverage,
                )
                report["evidence_status"] = ir.evidence_ir.evidence_status
                report["status"] = EvidenceVerifier.map_evidence_to_report_status(
                    ir.evidence_ir.evidence_status
                )
                if p9b and p9r:
                    report["root_cause_summary"] = (
                        f"{report.get('root_cause_summary')} "
                        f"[Phase 9 post-replay coverage gate: {p9r[0]}]"
                    )

        # Phase 2 Mandatory Downgrade Guards:
        # 1. If critical inputs were deleted/missing in manifest or CLI, never allow PROVEN status.
        if critical_missing and ir.evidence_ir.evidence_status in (
            "ROOT_CAUSE_PROVEN",
            "BEHAVIOR_VIOLATION_PROVEN",
            "VERIFIED_BY_REPLAY",
        ):
            ir.evidence_ir.evidence_status = "INSUFFICIENT_EVIDENCE"
            ir.evidence_ir.diagnosis_grade = "NONE"
            ir.evidence_ir.unmodeled_boundaries.append(f"MISSING_CRITICAL_INPUTS:{critical_missing}")
            report["evidence_status"] = "INSUFFICIENT_EVIDENCE"
            report["status"] = EvidenceVerifier.map_evidence_to_report_status("INSUFFICIENT_EVIDENCE")
            report["diagnosis_grade"] = "NONE"

        # 2. If pre-flight semantic audit detected unsupported cell semantics in the netlist and no
        #    behavioral/Liberty definition was provided, downgrade from PROVEN to ROOT_CAUSE_CANDIDATE.
        if sem_audit.has_unsupported_semantics and ir.evidence_ir.evidence_status in (
            "ROOT_CAUSE_PROVEN",
            "BEHAVIOR_VIOLATION_PROVEN",
            "VERIFIED_BY_REPLAY",
        ):
            ir.evidence_ir.evidence_status = "ROOT_CAUSE_CANDIDATE"
            ir.evidence_ir.diagnosis_grade = "CHAIN_LOCALIZED"
            ir.evidence_ir.unmodeled_boundaries.append(
                f"UNSUPPORTED_SEMANTICS_PREFLIGHT:{[u['cell_type'] for u in sem_audit.unsupported_semantics]}"
            )
            report["evidence_status"] = "ROOT_CAUSE_CANDIDATE"
            report["status"] = EvidenceVerifier.map_evidence_to_report_status("ROOT_CAUSE_CANDIDATE")
            report["diagnosis_grade"] = "CHAIN_LOCALIZED"

        ev_dict = ir.evidence_ir.to_dict()
        report["evidence_verification"] = ev_dict
        report["separated_stage_status"] = ev_dict.get("separated_stage_status", {})
        report["proof_scope"] = ev_dict.get("proof_scope", {})
        report["diagnosis_grade"] = ev_dict.get("diagnosis_grade", ir.evidence_ir.diagnosis_grade)
        report["remediation_actions"] = remediations

        # Phase 1: surface TimelineIR sampling contract for Phase 11 fail-closed promotion.
        sp = getattr(ir.timeline_ir, "sampling_policy", None)
        if sp is None:
            from engine.atpg.sampling_semantics import SamplingPolicy

            sp = SamplingPolicy.from_test_procedure(
                getattr(ir, "test_procedure", {}) or ir.protocol_ir.test_procedure
            )
            ir.timeline_ir.sampling_policy = sp
        report["sampling_policy"] = sp.to_dict() if hasattr(sp, "to_dict") else sp

        # Observed DFT boundary violations (OCC / SSN / 1500) prove a component is
        # abnormal even when EDT XOR de-aliasing remains chain-ambiguous.
        dft_rep = report.get("dft_boundary_transform_report") or {}
        observed_nets = {sig for snap in (val_snaps or []) for sig in snap.keys()}
        proven_boundary = []
        for b_viol in dft_rep.get("boundary_violations") or []:
            if not isinstance(b_viol, dict):
                continue
            if str(b_viol.get("status") or "") != "BOUNDARY_VIOLATION_DETECTED":
                continue
            net = str(b_viol.get("violated_net") or "")
            if net and net in observed_nets:
                proven_boundary.append(b_viol)
        adm_now = str(getattr(ir.evidence_ir, "admission_status", "") or report.get("admission_status") or "")
        if (
            proven_boundary
            and adm_now not in ("INPUT_INCONSISTENT", "UNSUPPORTED_SEMANTICS")
            and ir.evidence_ir.evidence_status
            in ("AMBIGUOUS", "DIVERGENCE_LOCATED", "INCONCLUSIVE", "ROOT_CAUSE_CANDIDATE")
        ):
            top_b = proven_boundary[0]
            ir.evidence_ir.evidence_status = "BEHAVIOR_VIOLATION_PROVEN"
            ir.evidence_ir.diagnosis_grade = "CAUSAL_PROOF"
            ir.evidence_ir.counterfactual_verified = True
            ir.evidence_ir.component_localization_status = "LOCALIZED_UNIQUE"
            ir.evidence_ir.observation_provenance = "OBSERVED"
            report["evidence_status"] = "BEHAVIOR_VIOLATION_PROVEN"
            report["diagnosis_grade"] = "CAUSAL_PROOF"
            factors = list(top_b.get("root_cause_factors") or [])
            vnet = str(top_b.get("violated_net") or "")
            if vnet and vnet not in factors:
                factors.insert(0, vnet)
            report["root_cause_summary"] = (
                f"Observed DFT boundary violation {top_b.get('fault_signature')} on "
                f"'{vnet}': {top_b.get('detail')}"
            )
            existing = list(report.get("suggested_recapture_signals") or [])
            for sig in factors:
                if sig and sig not in existing:
                    existing.append(str(sig))
            report["suggested_recapture_signals"] = existing

        # Phase 11: L0–L5 evidence grade + independent dimensions + production summary.
        # Keep Layer-6 `evidence_status` as the solver/admission granular tag; surface the
        # engineer-facing `status` from the Phase 11 grade (only L5 → DIAGNOSED_ROOT_CAUSE).
        grade_rep = EvidenceVerifier.compute_evidence_grade(ir.evidence_ir, report=report)
        report["evidence_grade_report"] = grade_rep
        report["evidence_grade"] = grade_rep.get("evidence_grade")
        report["evidence_grade_level"] = grade_rep.get("evidence_grade_level")
        report["evidence_dimensions"] = grade_rep.get("dimensions")
        report["production_summary"] = grade_rep.get("production_summary")
        report["metastability_confirmed"] = grade_rep.get("metastability_confirmed")
        report["repair_verified"] = grade_rep.get("repair_verified")
        report["legacy_status"] = report.get("status")
        if grade_rep.get("report_status"):
            report["status"] = grade_rep["report_status"]
        # Prefer production summary as the lead engineer-facing narrative when present.
        if grade_rep.get("production_summary"):
            prior = str(report.get("root_cause_summary") or "")
            prod = str(grade_rep["production_summary"])
            if prod and prod not in prior:
                report["root_cause_summary"] = f"{prod} | {prior}" if prior else prod

        # Phase 4: Diagnosis State Manager — Skill Step0–4 convergence bookkeeping.
        from engine.atpg.diagnosis_state_manager import DiagnosisStateManager

        dsm = DiagnosisStateManager(max_rounds=5, max_replays=1)
        # Reflect admission / dialect gates already computed by the engine.
        adm = str(report.get("admission_status") or "")
        if adm in ("INPUT_INCONSISTENT", "UNSUPPORTED_SEMANTICS"):
            dsm.fail_closed_step("step2_admission", adm)
        elif adm in ("PROTOCOL_MISMATCH", "REFERENCE_MISMATCH"):
            dsm.set_step_gate("step2_admission", "FAIL_CLOSED", detail=adm)
        else:
            dsm.set_step_gate("step2_admission", "PASS")
        if report.get("dialect_validation") and not (
            (report.get("dialect_validation") or {}).get("ok", True)
        ):
            dsm.fail_closed_step("step0_dialect", "dialect_unverified")
        else:
            dsm.set_step_gate("step0_dialect", "PASS")
        dsm.set_step_gate("step1_design", "PASS")
        dsm_state = dsm.ingest_engine_report(report)
        report["diagnosis_state"] = dsm_state.to_dict()
        report["diagnosis_convergence"] = dsm_state.convergence
        report["diagnosis_exit_reason"] = dsm_state.exit_reason

        if manifest is not None:
            report = ProjectManifestLoader.remap_report_to_canonical_coordinates(report, manifest)
        extra_recap = list(div.missing_waveform_signals or [])
        for b_s in boundary_missing_sigs:
            if b_s not in extra_recap:
                extra_recap.append(b_s)
        report = _finalize(report, extra_signals=extra_recap)
        if report.get("performance_metrics") and isinstance(report.get("performance_metrics"), dict):
            metrics = dict(report["performance_metrics"])
            metrics["replay_cost_ms"] = float(report.get("replay_cost_ms") or 0.0)
            report["performance_metrics"] = metrics
        cls._write_artifacts(
            output_dir,
            scenario_tag,
            report,
            input_paths=diagnosis_input_paths,
            reproduce_command=reproduce_command,
        )
        return report

    @classmethod
    def _write_artifacts(
        cls,
        output_dir: Path,
        tag: str,
        report: dict,
        *,
        input_paths: Optional[Dict[str, Optional[Path]]] = None,
        reproduce_command: Optional[str] = None,
    ) -> None:
        write_diagnosis_artifacts(
            output_dir,
            tag,
            report,
            input_paths=input_paths,
            reproduce_command=reproduce_command,
        )
