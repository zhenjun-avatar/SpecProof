"""
Arena Case Materializer (`bug_arena/generator.py`).

Orchestrates `DFTWeaver` (Engine 1) + `PatternForge` (Engine 2) + `FaultInjectorPlugin`
+ `DumpPerturbationPlugin` and writes two strictly isolated directory trees:
  - `case_<id>/dump/`  (Blind customer-style dump + `bundle.json` consumed by `SpecProof`)
  - `case_<id>/truth/` (Sealed `ground_truth.json` consumed ONLY by `OracleComparator`)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from bug_arena.catalog.builtin_scenarios import build_topology_preset
from bug_arena.injectors import INJECTOR_REGISTRY
from bug_arena.models import (
    ArenaScenarioSpec,
    GroundTruthContract,
    MaterializedArenaCase,
)
from bug_arena.perturbations import PERTURBATION_REGISTRY
from dft_weaver.exporter import DFTWeaverEngine
from pattern_forge.ir import DynamicFaultStimulusSpec
from pattern_forge.verifier import PatternForgeEngine


class ArenaCaseMaterializer:
    """Materializes a declarative `ArenaScenarioSpec` into isolated `dump/` and `truth/` folders."""

    @classmethod
    def materialize_case(
        cls,
        spec: ArenaScenarioSpec,
        out_root: Path,
        *,
        run_simulation: bool = True,
    ) -> MaterializedArenaCase:
        case_root = Path(out_root) / spec.scenario_id
        dump_dir = case_root / "dump"
        truth_dir = case_root / "truth"
        dump_dir.mkdir(parents=True, exist_ok=True)
        truth_dir.mkdir(parents=True, exist_ok=True)

        # Neutral module name in dump/ so module name never leaks the fault type!
        neutral_mod_name = f"dut_{spec.scenario_id.lower()[:8]}"
        recipe = build_topology_preset(spec.topology_preset, module_name=neutral_mod_name)
        stim = DynamicFaultStimulusSpec(scenario_id="customer_sim")
        truth = GroundTruthContract(
            scenario_id=spec.scenario_id,
            description=spec.description,
            topology_preset=spec.topology_preset,
            fault_injector_id=spec.fault_injector_id,
            perturbation_id=spec.perturbation_id,
        )

        # 1. Apply Axis F: Fault Injector Plugin
        inj_cls = INJECTOR_REGISTRY.get(spec.fault_injector_id)
        if inj_cls is None:
            raise KeyError(f"Unregistered fault_injector_id: {spec.fault_injector_id!r}")
        inj_cls().apply(recipe, stim, truth, dict(spec.injector_params))

        # 2. Apply Axis P (pre-sim): Dump Perturbation Plugin
        pert_cls = PERTURBATION_REGISTRY.get(spec.perturbation_id)
        if pert_cls is None:
            raise KeyError(f"Unregistered perturbation_id: {spec.perturbation_id!r}")
        pert_plugin = pert_cls()
        pert_plugin.configure_pre_sim(recipe, stim, truth, dict(spec.perturbation_params))

        # Scan-spec capture window must match PatternForge/TB time_frames, otherwise
        # SpecProof classifies extra K=2 capture pulses as shift cycles.
        # Real gate-level shift-flush scenarios (`time_frames == 0`) keep 0 capture pulses.
        if recipe.real_core_wrap is not None and int(spec.time_frames) == 0:
            recipe.capture_pulse_count = 0
        else:
            recipe.capture_pulse_count = max(int(recipe.capture_pulse_count or 1), int(spec.time_frames or 1))
            for occ in recipe.occ_controllers:
                occ.expected_capture_pulses = max(
                    int(occ.expected_capture_pulses or 1), int(recipe.capture_pulse_count)
                )

        if spec.verify_replay and (not truth.expect_zero_failure) and truth.expected_admission_passed:
            truth.expect_replay_verified = True
            if truth.perturbation_id != "PASS1_BOUNDARY_CULL":
                truth.expected_grade_range = (5, 5)
            elif truth.supports_pass2_recapture:
                truth.pass2_expected_grade_range = (5, 5)

        # 3. Run Engine 1 (`DFTWeaver`) into `dump/`
        handoff = DFTWeaverEngine.weave_and_export(recipe, dump_dir)

        # 4. Run Engine 2 (`PatternForge`) into `dump/`
        pf_art = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=dump_dir,
            time_frames=spec.time_frames,
            stimulus_fault=stim,
            run_simulation=run_simulation,
        )

        # 5. Apply Axis P (post-sim): Log noise / L0 corruption
        flog_p = pf_art.flog_path or (dump_dir / "customer_sim.flog")
        use_fst = (stim.waveform_format or "vcd").strip().lower() == "fst"
        fst_p = pf_art.fst_path or (dump_dir / "customer_sim.fst")
        vcd_p = pf_art.vcd_path or (dump_dir / "customer_sim.vcd")
        pert_plugin.perturb_post_sim(
            dump_dir=dump_dir,
            flog_path=flog_p,
            vcd_path=vcd_p,
            truth=truth,
            params=dict(spec.perturbation_params),
        )

        # 6. Write standard `bundle.json` inside `dump/`
        bundle_path = dump_dir / "bundle.json"
        bundle_payload = {
            "schema_version": "1.0.0",
            "bundle_id": spec.scenario_id,
            "rtl": handoff.netlist_path.name,
            "scan_spec": handoff.scan_spec_path.name,
            "stil": pf_art.stil_path.name,
            "wgl": pf_art.wgl_path.name,
            "scandef": handoff.scandef_path.name,
            "tcd": handoff.tcd_path.name,
            "flog": flog_p.name,
            "tb": pf_art.tb_path.name,
            "mode": "auto",
            "verify_replay": bool(spec.verify_replay),
        }
        if use_fst:
            bundle_payload["fst"] = fst_p.name
        else:
            bundle_payload["vcd"] = vcd_p.name
        sdf_hits = sorted(dump_dir.glob("*.sdf"))
        if sdf_hits:
            bundle_payload["sdf"] = sdf_hits[0].name
        if recipe.real_core_wrap is not None:
            repo_root = Path(__file__).resolve().parents[1]
            lib_cand = (
                repo_root
                / "artifacts"
                / "case16_opentitan_uart_atpg_out"
                / "sky130_fd_sc_hd__tt_025C_1v80.lib"
            )
            if lib_cand.exists():
                bundle_payload["liberty"] = str(lib_cand)
        bundle_path.write_text(json.dumps(bundle_payload, indent=2), encoding="utf-8")

        # 7. Optional Pass-2 Recapture dump if `truth.supports_pass2_recapture` is True
        pass2_dump_dir: Optional[Path] = None
        pass2_bundle_path: Optional[Path] = None
        if truth.supports_pass2_recapture:
            pass2_dump_dir = case_root / "dump_pass2"
            pass2_dump_dir.mkdir(parents=True, exist_ok=True)
            handoff_p2 = DFTWeaverEngine.weave_and_export(recipe, pass2_dump_dir)
            stim_p2 = DynamicFaultStimulusSpec(
                scenario_id="customer_sim_pass2",
                kind=stim.kind,
                glitch_shift_cycle=stim.glitch_shift_cycle,
                target_signal=stim.target_signal,
                flog_dialect_profile=stim.flog_dialect_profile,
                observability_mode="FULL",
            )
            pf_art_p2 = PatternForgeEngine.generate_and_compile(
                netlist_path=handoff_p2.netlist_path,
                scan_spec_path=handoff_p2.scan_spec_path,
                out_dir=pass2_dump_dir,
                time_frames=spec.time_frames,
                stimulus_fault=stim_p2,
                run_simulation=run_simulation,
            )
            flog_p2 = pf_art_p2.flog_path or (pass2_dump_dir / "customer_sim_pass2.flog")
            vcd_p2 = pf_art_p2.vcd_path or (pass2_dump_dir / "customer_sim_pass2.vcd")
            pass2_bundle_path = pass2_dump_dir / "bundle.json"
            pass2_bundle_payload = {
                "schema_version": "1.0.0",
                "bundle_id": f"{spec.scenario_id}_PASS2",
                "rtl": handoff_p2.netlist_path.name,
                "vcd": vcd_p2.name,
                "scan_spec": handoff_p2.scan_spec_path.name,
                "stil": pf_art_p2.stil_path.name,
                "wgl": pf_art_p2.wgl_path.name,
                "scandef": handoff_p2.scandef_path.name,
                "tcd": handoff_p2.tcd_path.name,
                "flog": flog_p2.name,
                "tb": pf_art_p2.tb_path.name,
                "mode": "auto",
                "verify_replay": bool(spec.verify_replay),
            }
            pass2_bundle_path.write_text(
                json.dumps(pass2_bundle_payload, indent=2), encoding="utf-8"
            )

        # 8. Write sealed `ground_truth.json` inside `truth/`
        gt_path = truth_dir / "ground_truth.json"
        gt_path.write_text(json.dumps(truth.to_dict(), indent=2), encoding="utf-8")

        return MaterializedArenaCase(
            scenario_id=spec.scenario_id,
            case_root=case_root,
            dump_dir=dump_dir,
            truth_dir=truth_dir,
            bundle_json_path=bundle_path,
            ground_truth_path=gt_path,
            ground_truth=truth,
            pass2_dump_dir=pass2_dump_dir,
            pass2_bundle_json_path=pass2_bundle_path,
        )
