"""
Recursive Red-Blue Co-Evolution Explorer & Delta-Debugging Shrinker
(`bug_arena/recursive_explorer.py`).

Implements the 4-loop `Bug Arena <-> SpecProof` rolling recursion architecture:
  1. Feedback-Guided Explorer: mutates topology (unbalanced chains, `Q_N` polarity
     inversions, higher EDT compression ratios, head/tail boundary cell indices,
     multi-fault concurrency, and progressive VCD signal culling) guided by
     `SpecProof`'s internal cliff telemetry (`competing_diagnoses`, `explanation_coverage`,
     grade drops).
  2. Self-Driving `Pass-1 -> Pass-2` Interactive Recapture Loop: feeds ONLY the
     `suggested_recapture_signals` requested by `SpecProof` on Round-1 back into
     Round-2 simulation to test whether `SpecProof` asks the right questions.
  3. Automatic Delta-Debugging Case Shrinker (`ArenaShrinker`): binary-reduces any
     discovered P0/P1 blind spot down to a minimal cell/chain reproducer bundle.
  4. Quantified Capability Frontier Matrix (`capability_frontier.json` / `.md`):
     reports P0 hallucination rate, observability degradation curve, compression &
     multi-fault recall, recapture convergence rate, and shrunk blind spots.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from bug_arena.injectors import INJECTOR_REGISTRY
from bug_arena.metamorphic import MetamorphicOracle
from bug_arena.models import GroundTruthContract
from bug_arena.oracle import OracleComparator
from bug_arena.pure_python_sim import PurePythonScanSimulator
from dft_weaver import (
    DFTWeaverEngine,
    DFTWeaverRecipe,
    OCCControllerConfig,
    SpatialCompactorConfig,
)
from engine.atpg.atpg_controller import ATPGController
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge import DynamicFaultStimulusSpec, PatternForgeEngine
from pattern_forge.generators import CoreCubeGeneratorEngine
from pattern_forge.lifters import ProtocolLifterPipeline


@dataclass
class ExplorerSpecimen:
    specimen_id: str
    generation: int = 0
    parent_id: str = "seed"
    topology_kind: str = "BARE_MULTI_CHAIN"  # BARE_MULTI_CHAIN | UNBALANCED_INVERTED | EDT_COMPRESSED | OCC_EDT
    chain_lengths: List[int] = field(default_factory=lambda: [4, 4])
    inverted_cells: List[Tuple[int, int]] = field(default_factory=list)
    fault_injector_id: str = "SCAN_CELL_STUCK_AT"
    injector_params: Dict[str, Any] = field(default_factory=lambda: {"chain_index": 0, "cell_index": 1, "stuck_value": 0})
    vcd_drop_ratio: float = 0.0  # 0.0 = full VCD; 0.5 = 50% internal Q dropped; 1.0 = PASS1_BOUNDARY_ONLY
    enable_self_driving_recapture: bool = False

    @property
    def total_cells(self) -> int:
        return sum(self.chain_lengths)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "specimen_id": self.specimen_id,
            "generation": self.generation,
            "parent_id": self.parent_id,
            "topology_kind": self.topology_kind,
            "chain_lengths": list(self.chain_lengths),
            "inverted_cells": [list(x) for x in self.inverted_cells],
            "fault_injector_id": self.fault_injector_id,
            "injector_params": dict(self.injector_params),
            "vcd_drop_ratio": self.vcd_drop_ratio,
            "enable_self_driving_recapture": self.enable_self_driving_recapture,
        }


@dataclass
class SpecimenEvalResult:
    specimen: ExplorerSpecimen
    triage_bucket: str  # CLEAN_PROVEN | EXPECTED_AMBIGUITY_BOUNDARY | P1_BLIND_SPOT | P0_HALLUCINATION
    oracle_passed: bool
    observed_grade_level: int
    observed_status: str
    observed_mode: str
    competing_count: int
    explanation_coverage: float
    cliff_score: float
    failure_tags: List[str] = field(default_factory=list)
    monotonicity_passed: bool = True
    recapture_converged: Optional[bool] = None
    pass2_grade_level: Optional[int] = None
    requested_recapture_signals: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "specimen": self.specimen.to_dict(),
            "triage_bucket": self.triage_bucket,
            "oracle_passed": self.oracle_passed,
            "observed_grade_level": self.observed_grade_level,
            "observed_status": self.observed_status,
            "observed_mode": self.observed_mode,
            "competing_count": self.competing_count,
            "explanation_coverage": round(self.explanation_coverage, 4),
            "cliff_score": round(self.cliff_score, 3),
            "failure_tags": list(self.failure_tags),
            "monotonicity_passed": self.monotonicity_passed,
            "recapture_converged": self.recapture_converged,
            "pass2_grade_level": self.pass2_grade_level,
            "requested_recapture_signals": list(self.requested_recapture_signals),
        }


def _build_recipe_for_specimen(spec: ExplorerSpecimen, module_name: str) -> DFTWeaverRecipe:
    lengths = [max(2, int(x)) for x in (spec.chain_lengths or [4, 4])]
    inv = [(int(c), int(k)) for (c, k) in (spec.inverted_cells or []) if 0 <= int(c) < len(lengths) and 0 <= int(k) < lengths[int(c)]]
    comp = SpatialCompactorConfig(
        enabled=(spec.topology_kind in ("EDT_COMPRESSED", "OCC_EDT")),
        compactor_type="TESSENT_EDT_MASKED_XOR",
        head_pipeline_stages=0,
        tail_pipeline_stages=1 if spec.topology_kind in ("EDT_COMPRESSED", "OCC_EDT") else 0,
    )
    occs = (
        [
            OCCControllerConfig(
                occ_id="u_occ_0",
                clock_domain="clk_i",
                fast_clock_pin="pll_fast_clk",
                slow_clock_pin="clk_i",
                clock_out_net="occ_clk_out",
                expected_capture_pulses=1,
                condition_signals=["occ_cond_en"],
            )
        ]
        if spec.topology_kind == "OCC_EDT"
        else []
    )
    return DFTWeaverRecipe(
        module_name=module_name,
        num_chains=len(lengths),
        cells_per_chain=max(lengths),
        chain_lengths=lengths,
        inverted_cells=inv,
        occ_controllers=occs,
        spatial_compactor=comp,
    )


def _apply_deterministic_vcd_drop(vcd_path: Path, drop_ratio: float) -> None:
    """Deterministically drop a fraction `0 < drop_ratio < 1` of internal `*_q`/`*_d` VCD signals."""
    if drop_ratio <= 0.0 or drop_ratio >= 1.0 or not vcd_path.exists():
        return
    var_re = re.compile(r"^\$var\s+\S+\s+\d+\s+(\S+)\s+([^\s\$]+)")
    lines = vcd_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    internal_vars: List[Tuple[str, str]] = []
    for ln in lines:
        m = var_re.match(ln.strip())
        if m and (m.group(2).endswith("_q") or m.group(2).endswith("_d")):
            internal_vars.append((m.group(1), m.group(2)))
        if "$enddefinitions" in ln:
            break
    n_drop = int(round(len(internal_vars) * drop_ratio))
    # Drop from the tail of internal vars deterministically
    dropped_ids = {vid for (vid, _name) in internal_vars[-n_drop:]} if n_drop > 0 else set()
    if not dropped_ids:
        return

    out: List[str] = []
    in_hdr = True
    for ln in lines:
        s = ln.strip()
        if in_hdr:
            m = var_re.match(s)
            if m and m.group(1) in dropped_ids:
                continue
            if "$enddefinitions" in ln:
                in_hdr = False
            out.append(ln)
            continue
        if s and s[0] in "01xXzZ" and s[1:] in dropped_ids:
            continue
        out.append(ln)
    vcd_path.write_text("\n".join(out) + "\n", encoding="utf-8")


class ArenaShrinker:
    """Delta-debugging binary reducer for minimizing discovered P0/P1 failing specimens."""

    @classmethod
    def shrink(
        cls,
        specimen: ExplorerSpecimen,
        target_tags: Sequence[str],
        work_dir: Path,
    ) -> Tuple[ExplorerSpecimen, SpecimenEvalResult]:
        want = set(target_tags)
        best_spec = copy.deepcopy(specimen)
        best_res = ArenaRecursiveExplorer.evaluate_specimen(best_spec, work_dir / "shrink_init")

        def _still_reproduces(cand: ExplorerSpecimen, tag_suffix: str) -> Optional[SpecimenEvalResult]:
            res = ArenaRecursiveExplorer.evaluate_specimen(cand, work_dir / f"try_{tag_suffix}")
            if res.triage_bucket in ("P0_HALLUCINATION", "P1_BLIND_SPOT"):
                if not want or (set(res.failure_tags) & want):
                    return res
            return None

        # 1) Try removing Q_N polarity inversions if not needed to reproduce
        if best_spec.inverted_cells:
            cand = copy.deepcopy(best_spec)
            cand.inverted_cells = []
            r = _still_reproduces(cand, "no_inv")
            if r is not None:
                best_spec, best_res = cand, r

        # 2) Try restoring full VCD observability (0.0 drop) if bug still reproduces
        if 0.0 < best_spec.vcd_drop_ratio < 1.0:
            cand = copy.deepcopy(best_spec)
            cand.vcd_drop_ratio = 0.0
            r = _still_reproduces(cand, "no_drop")
            if r is not None:
                best_spec, best_res = cand, r

        # 3) Binary-shrink chain count down toward 2 (or 1 for non-dual injectors)
        min_chains = 2 if "DUAL" in best_spec.fault_injector_id or "EDT" in best_spec.topology_kind else 1
        while len(best_spec.chain_lengths) > min_chains:
            new_n = max(min_chains, len(best_spec.chain_lengths) // 2)
            if new_n == len(best_spec.chain_lengths):
                break
            cand = copy.deepcopy(best_spec)
            cand.chain_lengths = cand.chain_lengths[:new_n]
            if "chain_index" in cand.injector_params:
                cand.injector_params["chain_index"] = min(
                    int(cand.injector_params["chain_index"]), new_n - 1
                )
            r = _still_reproduces(cand, f"chains_{new_n}")
            if r is not None:
                best_spec, best_res = cand, r
            else:
                break

        # 4) Binary-shrink per-chain cell lengths down toward 3
        step = 0
        while max(best_spec.chain_lengths) > 3 and step < 4:
            step += 1
            cand = copy.deepcopy(best_spec)
            cand.chain_lengths = [max(3, L // 2) for L in cand.chain_lengths]
            c_idx = int(cand.injector_params.get("chain_index", 0))
            max_cell = cand.chain_lengths[min(c_idx, len(cand.chain_lengths) - 1)] - 1
            if "cell_index" in cand.injector_params:
                cand.injector_params["cell_index"] = min(int(cand.injector_params["cell_index"]), max_cell)
            if "glitch_cycle" in cand.injector_params:
                cand.injector_params["glitch_cycle"] = min(int(cand.injector_params["glitch_cycle"]), max_cell)
            cand.inverted_cells = [
                (ci, ki)
                for (ci, ki) in cand.inverted_cells
                if ci < len(cand.chain_lengths) and ki < cand.chain_lengths[ci]
            ]
            r = _still_reproduces(cand, f"len_{step}")
            if r is not None:
                best_spec, best_res = cand, r
            else:
                break

        best_spec.specimen_id = f"{specimen.specimen_id}_SHRUNK"
        return best_spec, best_res


class ArenaRecursiveExplorer:
    """Rolling recursive Red-Blue explorer between `Bug Arena` and `SpecProof`."""

    @classmethod
    def evaluate_specimen(
        cls,
        spec: ExplorerSpecimen,
        case_dir: Path,
    ) -> SpecimenEvalResult:
        case_dir = Path(case_dir)
        dump_dir = case_dir / "dump"
        diag_dir = case_dir / "diag_pass1"
        dump_dir.mkdir(parents=True, exist_ok=True)
        diag_dir.mkdir(parents=True, exist_ok=True)

        mod_name = f"dut_{re.sub(r'[^a-z0-9_]', '', spec.specimen_id.lower())[:16]}"
        recipe = _build_recipe_for_specimen(spec, mod_name)
        stim = DynamicFaultStimulusSpec(scenario_id="rec_sim")
        truth = GroundTruthContract(
            scenario_id=spec.specimen_id,
            description=f"Recursive specimen {spec.specimen_id}",
            topology_preset=spec.topology_kind,
            fault_injector_id=spec.fault_injector_id,
            perturbation_id="PASS1_BOUNDARY_CULL" if spec.vcd_drop_ratio >= 1.0 else "CLEAN_FULL",
        )

        inj_cls = INJECTOR_REGISTRY[spec.fault_injector_id]
        inj_cls().apply(recipe, stim, truth, dict(spec.injector_params))

        if spec.vcd_drop_ratio >= 1.0:
            stim.observability_mode = "PASS1_BOUNDARY_ONLY"
            truth.expected_grade_range = (1, 3)
        elif spec.vcd_drop_ratio > 0.0:
            truth.expected_grade_range = (1, 4)

        handoff = DFTWeaverEngine.weave_and_export(recipe, dump_dir)
        ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)
        cubes, _ = CoreCubeGeneratorEngine.generate_atpg_pattern_set(ir, time_frames=1)
        wavetable = ProtocolLifterPipeline.lift_cubes_to_wavetable(ir, cubes)
        pf_art = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=dump_dir,
            cubes=cubes,
            time_frames=1,
            stimulus_fault=stim,
            run_simulation=False,
        )

        vcd_p = dump_dir / "rec_sim.vcd"
        flog_p = dump_dir / "rec_sim.flog"
        PurePythonScanSimulator.simulate_to_vcd_and_flog(
            recipe=recipe,
            ir=ir,
            wavetable=wavetable,
            stim=stim,
            vcd_out_path=vcd_p,
            flog_out_path=flog_p,
        )
        if 0.0 < spec.vcd_drop_ratio < 1.0:
            _apply_deterministic_vcd_drop(vcd_p, spec.vcd_drop_ratio)

        rep_p1 = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=handoff.netlist_path,
            vcd_path=vcd_p,
            output_dir=diag_dir,
            scan_spec_json=handoff.scan_spec_path,
            stil_path=pf_art.stil_path,
            wgl_path=pf_art.wgl_path,
            scandef_path=handoff.scandef_path,
            tcd_report_path=handoff.tcd_path,
            failure_log_path=flog_p,
            scenario_tag=spec.specimen_id,
        )

        verdict = OracleComparator.evaluate(rep_p1, truth, is_pass2=False)
        grade_lvl = int(rep_p1.get("evidence_grade_level", 0) or 0)
        status = str(rep_p1.get("status", "UNKNOWN"))
        mode = str(rep_p1.get("diagnosed_mode", "UNKNOWN"))

        sb = rep_p1.get("shift_broken_analysis") or {}
        competing_cnt = len(sb.get("competing_diagnoses") or []) + len(sb.get("alternative_diagnoses") or [])
        cov_rep = rep_p1.get("explanation_coverage_report") or {}
        exp_cov = float(cov_rep.get("explanation_coverage", 1.0 if grade_lvl >= 4 else 0.5) or 0.0)

        failure_tags = list(verdict.failure_tags)
        # Strict Full-Observability Capability Cliff Checks (beyond loose L2..L5 smoke bounds):
        if spec.vcd_drop_ratio == 0.0:
            if (
                spec.fault_injector_id == "SCAN_CELL_STUCK_AT"
                and exp_cov < 0.5
            ):
                failure_tags.append("FULL_VCD_L4_COVERAGE_LOSS")
            if spec.fault_injector_id == "CONCURRENT_SE_DROP_AND_CELL_STUCK":
                rep_txt = json.dumps(rep_p1)
                missing_concurrent = [s for s in truth.true_root_cause_signals if s not in rep_txt]
                if missing_concurrent:
                    failure_tags.append("CONCURRENT_SECONDARY_FAULT_MASKED")
        mono_ok = True
        recap_converged: Optional[bool] = None
        p2_grade: Optional[int] = None
        req_sigs: List[str] = [str(x) for x in (rep_p1.get("suggested_recapture_signals") or [])]
        b_rep = rep_p1.get("dft_boundary_transform_report") or {}
        if isinstance(b_rep, dict):
            for s in b_rep.get("recommended_boundary_recapture_signals") or []:
                if str(s) not in req_sigs:
                    req_sigs.append(str(s))

        # Loop 2: True Self-Driving Pass-1 -> Pass-2 Interactive Recapture Recursion!
        if spec.enable_self_driving_recapture and spec.vcd_drop_ratio >= 1.0:
            p2_dump = case_dir / "dump_pass2_self_driven"
            p2_diag = case_dir / "diag_pass2_self_driven"
            p2_dump.mkdir(parents=True, exist_ok=True)
            p2_diag.mkdir(parents=True, exist_ok=True)
            vcd_p2 = p2_dump / "rec_sim_p2.vcd"
            flog_p2 = p2_dump / "rec_sim_p2.flog"
            # Feed ONLY `req_sigs` requested by SpecProof in Pass-1!
            PurePythonScanSimulator.simulate_to_vcd_and_flog(
                recipe=recipe,
                ir=ir,
                wavetable=wavetable,
                stim=stim,
                vcd_out_path=vcd_p2,
                flog_out_path=flog_p2,
                extra_recapture_signals=req_sigs,
            )
            rep_p2 = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=handoff.netlist_path,
                vcd_path=vcd_p2,
                output_dir=p2_diag,
                scan_spec_json=handoff.scan_spec_path,
                stil_path=pf_art.stil_path,
                wgl_path=pf_art.wgl_path,
                scandef_path=handoff.scandef_path,
                tcd_report_path=handoff.tcd_path,
                failure_log_path=flog_p2,
                scenario_tag=f"{spec.specimen_id}_SELF_P2",
            )
            p2_grade = int(rep_p2.get("evidence_grade_level", 0) or 0)
            # Monotonicity check: Pass-1 (fewer signals) must have grade <= Pass-2 (more signals)!
            mono_chk = MetamorphicOracle.check_observability_monotonicity(rep_p2, rep_p1)
            mono_ok = mono_chk.passed
            if not mono_ok:
                failure_tags.append("MONOTONICITY_VIOLATION_P1_GT_P2")
            recap_converged = bool(len(req_sigs) > 0 and p2_grade >= grade_lvl and p2_grade >= 2)
            if not recap_converged:
                failure_tags.append("SELF_RECAPTURE_DID_NOT_CONVERGE")

        # Triage into strict severity buckets
        is_p0 = (
            "OVER_CLAIMED_GRADE_HALLUCINATION" in failure_tags
            or "L0_ADMISSION_LEAK" in failure_tags
            or not mono_ok
        )
        if is_p0:
            bucket = "P0_HALLUCINATION"
        elif failure_tags:
            bucket = "P1_BLIND_SPOT"
        elif spec.vcd_drop_ratio > 0.0 and grade_lvl <= 3:
            bucket = "EXPECTED_AMBIGUITY_BOUNDARY"
        else:
            bucket = "CLEAN_PROVEN"

        # Fitness / cliff-proximity score guiding next generation mutations
        cliff_score = (
            (5.0 if is_p0 else 0.0)
            + (3.0 if bucket == "P1_BLIND_SPOT" else 0.0)
            + (0.8 * min(competing_cnt, 4))
            + (1.5 * max(0.0, 1.0 - exp_cov))
            + (1.0 if grade_lvl <= 2 else 0.0)
        )

        return SpecimenEvalResult(
            specimen=spec,
            triage_bucket=bucket,
            oracle_passed=(len(failure_tags) == 0),
            observed_grade_level=grade_lvl,
            observed_status=status,
            observed_mode=mode,
            competing_count=competing_cnt,
            explanation_coverage=exp_cov,
            cliff_score=cliff_score,
            failure_tags=failure_tags,
            monotonicity_passed=mono_ok,
            recapture_converged=recap_converged,
            pass2_grade_level=p2_grade,
            requested_recapture_signals=req_sigs,
        )

    @classmethod
    def seed_population(cls) -> List[ExplorerSpecimen]:
        """Generation-0 frontier probes targeting previously untested structural & observability edges."""
        return [
            ExplorerSpecimen(
                specimen_id="GEN0_HEAD_CELL0_STUCK",
                topology_kind="BARE_MULTI_CHAIN",
                chain_lengths=[5, 5],
                fault_injector_id="SCAN_CELL_STUCK_AT",
                injector_params={"chain_index": 0, "cell_index": 0, "stuck_value": 1},
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_TAIL_CELL_LAST_STUCK",
                topology_kind="BARE_MULTI_CHAIN",
                chain_lengths=[5, 5],
                fault_injector_id="SCAN_CELL_STUCK_AT",
                injector_params={"chain_index": 1, "cell_index": 4, "stuck_value": 0},
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_UNBALANCED_QN_INVERTED",
                topology_kind="UNBALANCED_INVERTED",
                chain_lengths=[3, 7],
                inverted_cells=[(1, 2)],
                fault_injector_id="SCAN_CELL_STUCK_AT",
                injector_params={"chain_index": 1, "cell_index": 2, "stuck_value": 0},
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_VCD_DROP_50PCT",
                topology_kind="BARE_MULTI_CHAIN",
                chain_lengths=[6, 6],
                fault_injector_id="ASYNC_RESET_GLITCH",
                injector_params={"glitch_cycle": 2},
                vcd_drop_ratio=0.50,
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_SELF_RECAPTURE_EDT",
                topology_kind="EDT_COMPRESSED",
                chain_lengths=[4, 4, 4, 4],
                fault_injector_id="SCAN_CELL_STUCK_AT",
                injector_params={"chain_index": 1, "cell_index": 1, "stuck_value": 0},
                vcd_drop_ratio=1.0,
                enable_self_driving_recapture=True,
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_SELF_RECAPTURE_OCC",
                topology_kind="OCC_EDT",
                chain_lengths=[4, 4, 4, 4],
                fault_injector_id="OCC_PULSE_TRUNCATION",
                injector_params={},
                vcd_drop_ratio=1.0,
                enable_self_driving_recapture=True,
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_EDT_8X_COMPRESSION",
                topology_kind="EDT_COMPRESSED",
                chain_lengths=[4] * 8,
                fault_injector_id="SCAN_CELL_STUCK_AT",
                injector_params={"chain_index": 5, "cell_index": 2, "stuck_value": 0},
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_CONCURRENT_MULTIFAULT",
                topology_kind="BARE_MULTI_CHAIN",
                chain_lengths=[5, 5],
                fault_injector_id="CONCURRENT_SE_DROP_AND_CELL_STUCK",
                injector_params={"glitch_cycle": 1, "chain_index": 0, "cell_index": 3, "stuck_value": 0},
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_DUAL_CHAIN_STUCK_EDT_12X",
                topology_kind="EDT_COMPRESSED",
                chain_lengths=[6] * 12,
                fault_injector_id="DUAL_CHAIN_STUCK_AT",
                injector_params={"cell_index": 2, "stuck_value": 0},
            ),
            ExplorerSpecimen(
                specimen_id="GEN0_DUAL_CHAIN_UNBALANCED_INVERTED",
                topology_kind="UNBALANCED_INVERTED",
                chain_lengths=[4, 8, 6],
                inverted_cells=[(0, 1), (1, 3)],
                fault_injector_id="DUAL_CHAIN_STUCK_AT",
                injector_params={"cell_index": 1, "stuck_value": 1},
            ),
        ]

    @classmethod
    def mutate_top_cliff_specimens(
        cls,
        ranked_results: Sequence[SpecimenEvalResult],
        next_gen: int,
        max_children: int = 4,
    ) -> List[ExplorerSpecimen]:
        """Feedback-guided mutation: push highest-cliff specimens toward steeper edges."""
        children: List[ExplorerSpecimen] = []
        for idx, parent_res in enumerate(ranked_results[:max_children]):
            p = parent_res.specimen
            child = copy.deepcopy(p)
            child.generation = next_gen
            child.parent_id = p.specimen_id
            child.specimen_id = f"GEN{next_gen}_M{idx}_{p.topology_kind[:6]}"

            if idx % 3 == 0:
                # Escalate structural asymmetry + Q_N inversion
                child.chain_lengths = [L + (2 if i % 2 == 1 else 0) for i, L in enumerate(child.chain_lengths)]
                c_t = int(child.injector_params.get("chain_index", 0)) % len(child.chain_lengths)
                inv_pair = (c_t, min(1, child.chain_lengths[c_t] - 1))
                if inv_pair not in child.inverted_cells:
                    child.inverted_cells.append(inv_pair)
            elif idx % 3 == 1:
                # Escalate observability pressure (cull 50% or 75% VCD signals)
                if child.vcd_drop_ratio < 0.75:
                    child.vcd_drop_ratio = round(min(0.75, child.vcd_drop_ratio + 0.50), 2)
            else:
                # Escalate compression ratio or move fault to chain tail boundary
                if child.topology_kind == "EDT_COMPRESSED" and len(child.chain_lengths) < 12:
                    child.chain_lengths = list(child.chain_lengths) + [4, 4, 4, 4]
                    child.injector_params["chain_index"] = len(child.chain_lengths) - 2
                elif "cell_index" in child.injector_params:
                    c_t = int(child.injector_params.get("chain_index", 0)) % len(child.chain_lengths)
                    child.injector_params["cell_index"] = child.chain_lengths[c_t] - 1

            children.append(child)
        return children

    @classmethod
    def run_exploration(
        cls,
        out_dir: Path,
        *,
        generations: int = 2,
        children_per_gen: int = 4,
    ) -> Dict[str, Any]:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        all_results: List[SpecimenEvalResult] = []
        population = cls.seed_population()

        for gen in range(max(1, int(generations))):
            gen_results: List[SpecimenEvalResult] = []
            for spec in population:
                res = cls.evaluate_specimen(spec, out_dir / f"gen_{gen}" / spec.specimen_id)
                gen_results.append(res)
                all_results.append(res)

            # Sort descending by cliff_score so next generation mutates around highest ambiguity/failures
            ranked = sorted(gen_results, key=lambda r: r.cliff_score, reverse=True)
            if gen + 1 < generations:
                population = cls.mutate_top_cliff_specimens(
                    ranked, next_gen=gen + 1, max_children=children_per_gen
                )

        # Loop 3: Automatically shrink discovered P0/P1 blind spots (up to 3 unique tag signatures)
        shrunk_records: List[Dict[str, Any]] = []
        seen_tag_sets: Set[Tuple[str, ...]] = set()
        for res in all_results:
            if res.triage_bucket in ("P0_HALLUCINATION", "P1_BLIND_SPOT"):
                sig = tuple(sorted(res.failure_tags))
                if sig in seen_tag_sets or len(shrunk_records) >= 3:
                    continue
                seen_tag_sets.add(sig)
                s_spec, s_res = ArenaShrinker.shrink(
                    res.specimen,
                    res.failure_tags,
                    out_dir / "shrunk_reproducers" / res.specimen.specimen_id,
                )
                shrunk_records.append(
                    {
                        "original_specimen_id": res.specimen.specimen_id,
                        "original_total_cells": res.specimen.total_cells,
                        "shrunk_total_cells": s_spec.total_cells,
                        "cell_reduction_ratio": round(
                            1.0 - (s_spec.total_cells / max(1, res.specimen.total_cells)), 3
                        ),
                        "failure_tags": list(s_res.failure_tags),
                        "shrunk_specimen": s_spec.to_dict(),
                    }
                )

        frontier = cls._compile_capability_frontier(all_results, shrunk_records, generations)
        (out_dir / "capability_frontier.json").write_text(
            json.dumps(frontier, indent=2), encoding="utf-8"
        )
        (out_dir / "capability_frontier.md").write_text(
            cls._render_frontier_markdown(frontier), encoding="utf-8"
        )
        return frontier

    @staticmethod
    def _compile_capability_frontier(
        results: Sequence[SpecimenEvalResult],
        shrunk: Sequence[Dict[str, Any]],
        generations: int,
    ) -> Dict[str, Any]:
        total = max(1, len(results))
        p0_cnt = sum(1 for r in results if r.triage_bucket == "P0_HALLUCINATION")
        p1_cnt = sum(1 for r in results if r.triage_bucket == "P1_BLIND_SPOT")
        mono_ok_cnt = sum(1 for r in results if r.monotonicity_passed)

        # Observability degradation curve
        obs_tiers: Dict[str, List[SpecimenEvalResult]] = {
            "full_100pct": [r for r in results if r.specimen.vcd_drop_ratio == 0.0],
            "partial_25_75pct": [r for r in results if 0.0 < r.specimen.vcd_drop_ratio < 1.0],
            "boundary_only_pass1": [r for r in results if r.specimen.vcd_drop_ratio >= 1.0],
        }
        obs_curve = {}
        for k, group in obs_tiers.items():
            if not group:
                continue
            obs_curve[k] = {
                "count": len(group),
                "avg_grade_level": round(sum(r.observed_grade_level for r in group) / len(group), 2),
                "oracle_pass_rate": round(sum(1 for r in group if r.oracle_passed) / len(group), 3),
            }

        recap_runs = [r for r in results if r.recapture_converged is not None]
        recap_summary = {
            "tested_count": len(recap_runs),
            "converged_count": sum(1 for r in recap_runs if r.recapture_converged),
            "convergence_rate": round(
                sum(1 for r in recap_runs if r.recapture_converged) / max(1, len(recap_runs)), 3
            )
            if recap_runs
            else None,
            "avg_pass2_grade": round(
                sum((r.pass2_grade_level or 0) for r in recap_runs) / max(1, len(recap_runs)), 2
            )
            if recap_runs
            else None,
        }

        return {
            "generations_executed": generations,
            "total_specimens_evaluated": len(results),
            "p0_hallucination_count": p0_cnt,
            "p0_hallucination_rate": round(p0_cnt / total, 4),
            "p1_blind_spot_count": p1_cnt,
            "monotonicity_pass_rate": round(mono_ok_cnt / total, 4),
            "observability_degradation_curve": obs_curve,
            "self_driving_recapture_summary": recap_summary,
            "shrunk_blind_spots": list(shrunk),
            "all_specimens": [r.to_dict() for r in results],
        }

    @staticmethod
    def _render_frontier_markdown(frontier: Dict[str, Any]) -> str:
        lines = [
            "# SpecProof × Bug Arena — Recursive Capability Frontier Report",
            "",
            f"- **Generations Executed**: `{frontier['generations_executed']}`",
            f"- **Total Specimens Evaluated**: `{frontier['total_specimens_evaluated']}`",
            f"- **P0 Hallucination / Over-Claim Rate**: `{frontier['p0_hallucination_rate'] * 100:.2f}%` (`{frontier['p0_hallucination_count']}` cases)",
            f"- **Observability Monotonicity Pass Rate**: `{frontier['monotonicity_pass_rate'] * 100:.2f}%`",
            f"- **P1 Blind Spots Discovered**: `{frontier['p1_blind_spot_count']}`",
            "",
            "## 1. Observability Degradation Curve",
            "",
            "| Observability Tier | Cases | Avg Evidence Grade | Oracle Pass Rate |",
            "|---|---:|---:|---:|",
        ]
        for tier_id, stats in (frontier.get("observability_degradation_curve") or {}).items():
            lines.append(
                f"| `{tier_id}` | {stats['count']} | L{stats['avg_grade_level']} | {stats['oracle_pass_rate'] * 100:.1f}% |"
            )

        rec = frontier.get("self_driving_recapture_summary") or {}
        lines.extend(
            [
                "",
                "## 2. Self-Driving Pass-1 → Pass-2 Recapture Recursion",
                "",
                f"- Tested: `{rec.get('tested_count', 0)}`, Converged: `{rec.get('converged_count', 0)}`, "
                f"Avg Pass-2 Grade: `L{rec.get('avg_pass2_grade')}`",
                "",
                "## 3. Discovered & Shrunk Blind Spots",
                "",
            ]
        )
        shrunk = frontier.get("shrunk_blind_spots") or []
        if not shrunk:
            lines.append("- None discovered in this run.")
        else:
            for s in shrunk:
                lines.append(
                    f"- **`{s['original_specimen_id']}`** → shrunk `{s['original_total_cells']}` → "
                    f"`{s['shrunk_total_cells']}` cells (`{s['cell_reduction_ratio'] * 100:.0f}%` reduction), "
                    f"tags: `{s['failure_tags']}`"
                )
        lines.append("")
        return "\n".join(lines)
