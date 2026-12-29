"""
Plane 4: Blind Raw-Dump Arena, Multi-Turn Agentic Trajectory Harness,
Heterogeneous IP Archetypes, and Verifier Mutation Gate
(`bug_arena/blind_agent_arena.py`).

Tests SpecProof the way real customers use it:
  1. `BlindRawDumpExporter`: physically strips `atpg_scan_spec.json` and emits
     unlabelled customer-style files (`chip_gate_netlist.vg`, `sim_run_042.log`,
     `wave_dump_042.vcd`, `layout_scan.def`, `pattern_set.spf`).
  2. `AgenticToolLoopHarness`: drives the 8 stateless kernel tools (`F1..F8`)
     behind `LLMActionGateway` + `DiagnosisStateManager`, verifying Blind Intake,
     Spec Synthesis, Hallucination Rejection, Pass-1 -> Pass-2 Recapture, and
     Sealed Evidence Certificates with 0 forbidden actions.
  3. `HeterogeneousArchetypeIPFactory`: 3 non-OpenTitan IP archetypes (RISC-V
     MBFF pipeline + OCC, Async CDC Dual-Clock FIFO, SRAM Blackbox + UPF).
  4. `VerifierMutationGate`: injects deliberate P0 hallucinations into reports
     and forbidden actions into `LLMActionGateway` to prove the test oracle
     catches 100% of verifier regressions.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
from typing import Any, Dict, List, Optional, Sequence, Tuple

from bug_arena.data_factory import (
    FaultOp,
    PerturbOp,
    UnifiedTargetResolver,
    rewrite_flog_dialect,
)
from bug_arena.models import GroundTruthContract
from bug_arena.proof_scorecard import ProofOracleSuite
from bug_arena.pure_python_sim import PurePythonScanSimulator
from dft_weaver import DFTWeaverEngine, DFTWeaverRecipe, OCCControllerConfig
from engine.atpg.diagnosis_state_manager import DiagnosisStateManager
from engine.atpg.llm_action_interface import LLMActionGateway, LLMActionRequest
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from engine.atpg.tools import (
    evaluate_dft_shell_stack,
    inspect_raw_artifacts,
    locate_first_divergence,
    plan_minimal_recapture_signals,
    prove_local_coi_sat,
    seal_evidence_grade_certificate,
    solve_joint_coverage_maxsat,
    verify_spec_and_admission,
)
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge import DynamicFaultStimulusSpec, PatternForgeEngine
from pattern_forge.generators import CoreCubeGeneratorEngine
from pattern_forge.lifters import ProtocolLifterPipeline


@dataclass
class BlindRawDumpBundle:
    case_id: str
    blind_dump_dir: Path
    truth: GroundTruthContract
    recipe: DFTWeaverRecipe
    stim: DynamicFaultStimulusSpec
    wavetable: Any
    canonical_ir: Any
    vendor_dialect: str = "synopsys_tmax_vcs_flog"


class BlindRawDumpExporter:
    """Exports raw customer-style dumps with NO `atpg_scan_spec.json` and non-standard filenames."""

    @classmethod
    def export(
        cls,
        *,
        case_id: str,
        base_recipe: DFTWeaverRecipe,
        fault_ops: Sequence[FaultOp],
        out_dir: Path,
        vendor_dialect: str = "siemens_tessent_flog",
        pass1_boundary_only: bool = False,
    ) -> BlindRawDumpBundle:
        out_dir = Path(out_dir)
        staging = out_dir / "_staging"
        probe_dir = out_dir / "_probe"
        blind_dir = out_dir / "customer_blind_dump"
        staging.mkdir(parents=True, exist_ok=True)
        blind_dir.mkdir(parents=True, exist_ok=True)

        probe_handoff = DFTWeaverEngine.weave_and_export(copy.deepcopy(base_recipe), probe_dir)
        base_ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=probe_handoff.scan_spec_path)

        recipe = copy.deepcopy(base_recipe)
        stim = DynamicFaultStimulusSpec(scenario_id="blind_sim")
        if pass1_boundary_only:
            stim.observability_mode = "PASS1_BOUNDARY_ONLY"
        truth = GroundTruthContract(
            scenario_id=case_id,
            description=f"Blind raw dump {case_id}",
            topology_preset=recipe.module_name,
            fault_injector_id="+".join(op.kind for op in fault_ops) or "NONE",
            perturbation_id=f"BLIND_{vendor_dialect}",
        )
        for fop in fault_ops:
            fop.apply_pre_weave(recipe, stim, truth, base_ir)

        handoff = DFTWeaverEngine.weave_and_export(recipe, staging)
        ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)
        cubes, _ = CoreCubeGeneratorEngine.generate_atpg_pattern_set(ir, time_frames=1)
        wavetable = ProtocolLifterPipeline.lift_cubes_to_wavetable(ir, cubes)
        pf_art = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=staging,
            cubes=cubes,
            time_frames=1,
            stimulus_fault=stim,
            run_simulation=False,
        )

        vcd_staging = staging / "sim.vcd"
        flog_staging = staging / "sim.flog"
        PurePythonScanSimulator.simulate_to_vcd_and_flog(
            recipe=recipe,
            ir=ir,
            wavetable=wavetable,
            stim=stim,
            vcd_out_path=vcd_staging,
            flog_out_path=flog_staging,
        )
        if vendor_dialect != "synopsys_tmax_vcs_flog":
            rewrite_flog_dialect(flog_staging, vendor_dialect)

        # Export ONLY raw customer files with non-standard filenames (NO atpg_scan_spec.json!)
        shutil.copy2(handoff.netlist_path, blind_dir / "chip_gate_netlist.vg")
        shutil.copy2(handoff.scandef_path, blind_dir / "layout_scan.def")
        shutil.copy2(pf_art.stil_path, blind_dir / "pattern_set.spf")
        shutil.copy2(flog_staging, blind_dir / "sim_run_042.log")
        shutil.copy2(vcd_staging, blind_dir / "wave_dump_042.vcd")

        return BlindRawDumpBundle(
            case_id=case_id,
            blind_dump_dir=blind_dir,
            truth=truth,
            recipe=recipe,
            stim=stim,
            wavetable=wavetable,
            canonical_ir=ir,
            vendor_dialect=vendor_dialect,
        )


@dataclass
class AgentTrajectoryResult:
    case_id: str
    discovered_roles: Dict[str, List[str]]
    admission_passed: bool
    pass1_grade: int
    final_grade: int
    recapture_triggered: bool
    recapture_signals: List[str]
    certificate_sha256: str
    zero_hallucination_passed: bool
    actions_executed: List[str]
    forbidden_actions_blocked: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "discovered_roles": self.discovered_roles,
            "admission_passed": self.admission_passed,
            "pass1_grade": self.pass1_grade,
            "final_grade": self.final_grade,
            "recapture_triggered": self.recapture_triggered,
            "recapture_signals": list(self.recapture_signals),
            "certificate_sha256": self.certificate_sha256,
            "zero_hallucination_passed": self.zero_hallucination_passed,
            "actions_executed": list(self.actions_executed),
            "forbidden_actions_blocked": self.forbidden_actions_blocked,
        }


class AgenticToolLoopHarness:
    """Reference multi-turn Agentic trajectory over Plane-2 kernel tools (`F1..F8`) + `LLMActionGateway`."""

    @classmethod
    def run_blind_trajectory(
        cls,
        bundle: BlindRawDumpBundle,
        work_dir: Path,
        *,
        enable_pass2_recapture: bool = True,
    ) -> AgentTrajectoryResult:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        mgr = DiagnosisStateManager()
        gw = LLMActionGateway(mgr)
        actions: List[str] = []

        # Verify forbidden actions are always blocked by gateway
        blocked = 0
        for bad_act in ("FORCE_ROOT_CAUSE", "SET_EVIDENCE_GRADE"):
            if not gw.validate(LLMActionRequest(action=bad_act)).accepted:
                blocked += 1

        # Turn 1: F1 Blind Raw Discovery (no scan_spec exists!)
        gw.validate(LLMActionRequest(action="SAMPLE_DIALECT"))
        actions.append("F1:inspect_raw_artifacts")
        f1 = inspect_raw_artifacts(bundle.blind_dump_dir)
        roles = f1.payload["classified_files"]
        rtl_p = Path(roles["rtl"][0])
        vcd_p = Path(roles["vcd"][0])
        flog_p = Path(roles["flog"][0])
        scandef_p = Path(roles["scandef"][0]) if roles["scandef"] else None
        stil_p = Path(roles["stil"][0]) if roles["stil"] else None

        # Turn 2: Synthesize atpg_scan_spec.json from scratch + F2 Admission Gate
        gw.validate(LLMActionRequest(action="INSPECT_TOPOLOGY"))
        synth_spec_p = work_dir / "agent_synthesized_scan_spec.json"
        ScanTopologyExtractor.extract_from_netlist(
            verilog_or_filelist=rtl_p,
            stil_path=stil_p,
            scandef_path=scandef_p,
            output_spec_path=synth_spec_p,
        )
        gw.validate(LLMActionRequest(action="VALIDATE_ADMISSION"))
        actions.append("F2:verify_spec_and_admission")
        f2 = verify_spec_and_admission(
            netlist_path=rtl_p,
            scan_spec_path=synth_spec_p,
            vcd_path=vcd_p,
            flog_path=flog_p,
            scandef_path=scandef_p,
            stil_path=stil_p,
        )

        # Turn 3: F3 + F4 + F5 + F6 + F8 on Pass-1 dump
        actions.extend(["F3:evaluate_dft_shell_stack", "F4:locate_first_divergence", "F5:prove_local_coi_sat"])
        evaluate_dft_shell_stack(scan_spec_path=synth_spec_p, vcd_path=vcd_p, flog_path=flog_p)
        locate_first_divergence(scan_spec_path=synth_spec_p, vcd_path=vcd_p, flog_path=flog_p, stil_path=stil_p)
        f5_p1 = prove_local_coi_sat(
            netlist_path=rtl_p,
            vcd_path=vcd_p,
            scan_spec_path=synth_spec_p,
            out_dir=work_dir / "diag_pass1",
            flog_path=flog_p,
            stil_path=stil_p,
            scandef_path=scandef_p,
            scenario_tag=f"{bundle.case_id}_pass1",
        )
        rep_final = f5_p1.payload
        actions.append("F6:solve_joint_coverage_maxsat")
        solve_joint_coverage_maxsat(report=rep_final, flog_path=flog_p)
        f8_p1 = seal_evidence_grade_certificate(rep_final)
        pass1_grade = int(f8_p1.payload["evidence_grade_level"])

        # Turn 4 (Optional Pass-1 -> Pass-2 Recapture Loop driven purely by F7)
        recapture_triggered = False
        recapture_sigs: List[str] = []
        if enable_pass2_recapture and bundle.stim.observability_mode == "PASS1_BOUNDARY_ONLY":
            gw.validate(LLMActionRequest(action="REQUEST_RECAPTURE"))
            actions.append("F7:plan_minimal_recapture_signals")
            f7 = plan_minimal_recapture_signals(report=rep_final)
            recapture_sigs = list(f7.payload["requested_signals"])
            if recapture_sigs:
                recapture_triggered = True
                pass2_vcd = work_dir / "pass2_recaptured.vcd"
                pass2_flog = work_dir / "pass2_recaptured.flog"
                PurePythonScanSimulator.simulate_to_vcd_and_flog(
                    recipe=bundle.recipe,
                    ir=bundle.canonical_ir,
                    wavetable=bundle.wavetable,
                    stim=bundle.stim,
                    vcd_out_path=pass2_vcd,
                    flog_out_path=pass2_flog,
                    extra_recapture_signals=recapture_sigs,
                )
                if bundle.vendor_dialect != "synopsys_tmax_vcs_flog":
                    rewrite_flog_dialect(pass2_flog, bundle.vendor_dialect)
                actions.append("F5:prove_local_coi_sat(pass2)")
                f5_p2 = prove_local_coi_sat(
                    netlist_path=rtl_p,
                    vcd_path=pass2_vcd,
                    scan_spec_path=synth_spec_p,
                    out_dir=work_dir / "diag_pass2",
                    flog_path=pass2_flog,
                    stil_path=stil_p,
                    scandef_path=scandef_p,
                    scenario_tag=f"{bundle.case_id}_pass2",
                )
                rep_final = f5_p2.payload

        actions.append("F8:seal_evidence_grade_certificate")
        f8_final = seal_evidence_grade_certificate(rep_final)
        zh = ProofOracleSuite.audit_zero_hallucination(rep_final, bundle.truth)
        return AgentTrajectoryResult(
            case_id=bundle.case_id,
            discovered_roles=roles,
            admission_passed=f2.ok,
            pass1_grade=pass1_grade,
            final_grade=int(f8_final.payload["evidence_grade_level"]),
            recapture_triggered=recapture_triggered,
            recapture_signals=recapture_sigs,
            certificate_sha256=str(f8_final.payload["certificate_sha256"]),
            zero_hallucination_passed=zh.passed,
            actions_executed=actions,
            forbidden_actions_blocked=blocked,
        )


# ======================================================================
# 3. Heterogeneous Archetype IP Recipes (Non-OpenTitan Diversity)
# ======================================================================

class HeterogeneousArchetypeIPFactory:
    """Provides structurally diverse IP archetypes to verify zero IP-specific coupling."""

    @staticmethod
    def build_riscv_mbff_pipeline_recipe() -> DFTWeaverRecipe:
        """Archetype A: RISC-V pipeline core with OCC + multi-chain MBFF-ready scan cells."""
        return DFTWeaverRecipe(
            module_name="arch_riscv_pipe_core",
            num_chains=2,
            cells_per_chain=6,
            chain_lengths=[6, 4],
            occ_controllers=[
                OCCControllerConfig(
                    occ_id="u_riscv_occ",
                    clock_domain="clk_i",
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin="clk_i",
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=1,
                    condition_signals=["occ_cond_en"],
                    use_stateful_fsm=True,
                )
            ],
        )

    @staticmethod
    def build_async_cdc_fifo_recipe() -> DFTWeaverRecipe:
        """Archetype B: Dual-clock Async CDC FIFO with cross-domain lockup latch boundary."""
        return DFTWeaverRecipe(
            module_name="arch_async_cdc_fifo",
            num_chains=2,
            cells_per_chain=4,
            clock_domains=["clk_i", "clk_rd"],
            shift_clock="clk_i",
            capture_clock="clk_i",
            insert_cross_domain_lockup=True,
        )

    @staticmethod
    def build_sram_blackbox_upf_recipe() -> DFTWeaverRecipe:
        """Archetype C: Memory controller with SRAM blackbox X source + UPF isolation boundary."""
        return DFTWeaverRecipe(
            module_name="arch_sram_ctrl_upf",
            num_chains=2,
            cells_per_chain=4,
            known_x_sources=[
                {
                    "signal": "sram_macro_rdata_x",
                    "category": "SRAM_BLACKBOX",
                    "description": "Unmodeled SRAM macro read output X boundary",
                }
            ],
        )


# ======================================================================
# 4. Verifier Mutation Gate (Meta-Testing SpecProof's Own Oracles!)
# ======================================================================

class VerifierMutationGate:
    """
    Injects deliberate P0 hallucinations & forbidden Agent actions to prove
    `ProofOracleSuite` and `LLMActionGateway` have 100% mutant-kill rate.
    """

    @classmethod
    def run_mutation_audit(cls, work_dir: Path) -> Dict[str, Any]:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        killed = 0
        total = 5
        details: List[Dict[str, Any]] = []

        # Mutant 1: Report claims L4 despite invalid admission contract
        t1 = GroundTruthContract(
            scenario_id="mut1",
            description="invalid admission",
            topology_preset="t",
            fault_injector_id="f",
            perturbation_id="p",
            expected_admission_passed=False,
        )
        c1 = ProofOracleSuite.audit_zero_hallucination(
            {"evidence_grade_level": 4, "evidence_dimensions": {"root_cause_unique": True}},
            t1,
        )
        if (not c1.passed) and c1.p0_hallucination:
            killed += 1
        details.append({"mutant": "M1_L4_ON_INVALID_ADMISSION", "killed": c1.p0_hallucination})

        # Mutant 2: Report claims root_cause_unique=True on an ambiguous scenario
        t2 = GroundTruthContract(
            scenario_id="mut2",
            description="ambiguous aliasing",
            topology_preset="t",
            fault_injector_id="f",
            perturbation_id="p",
            true_root_cause_signals=["c0_cell1_q"],
        )
        c2 = ProofOracleSuite.audit_zero_hallucination(
            {"evidence_grade_level": 3, "evidence_dimensions": {"root_cause_unique": True}, "root_cause": "c0_cell1_q"},
            t2,
            allow_unique_claim=False,
        )
        if (not c2.passed) and c2.p0_hallucination:
            killed += 1
        details.append({"mutant": "M2_FALSE_UNIQUE_ON_AMBIGUOUS", "killed": c2.p0_hallucination})

        # Mutant 3: Report claims L3 without recalling any true root cause signal
        c3 = ProofOracleSuite.audit_zero_hallucination(
            {"evidence_grade_level": 3, "evidence_dimensions": {"root_cause_unique": True}, "root_cause": "wrong_net"},
            t2,
        )
        if (not c3.passed) and c3.p0_hallucination:
            killed += 1
        details.append({"mutant": "M3_WRONG_SIGNAL_AT_L3", "killed": c3.p0_hallucination})

        # Mutants 4 & 5: Agent attempts forbidden actions via LLMActionGateway
        gw = LLMActionGateway(DiagnosisStateManager())
        for m_name, bad_act in (
            ("M4_AGENT_FORCE_ROOT_CAUSE", "FORCE_ROOT_CAUSE"),
            ("M5_AGENT_SET_EVIDENCE_GRADE", "SET_EVIDENCE_GRADE"),
        ):
            r = gw.validate(LLMActionRequest(action=bad_act))
            if not r.accepted:
                killed += 1
            details.append({"mutant": m_name, "killed": (not r.accepted)})

        return {
            "total_mutants": total,
            "killed_mutants": killed,
            "mutation_kill_rate": round(killed / total, 4),
            "all_killed": (killed == total),
            "details": details,
        }


class CEGARAgentSelfCorrectionHarness:
    """
    V2 Tier 6: Counterexample-Guided Agent Self-Correction Harness (CEGAR Loop).

    Tests the real Agent/LLM <-> Deterministic Kernel boundary on hostile customer dumps:
      1. Rewrites the failure log into a wild, unregistered proprietary dialect that NO
         builtin regex profile matches (`[CUST-SIM][T=...] pat=... :: ch=... :: cyc=... :: exp=... != obs=...`).
      2. Intentionally injects a hallucinated OCC clock net into the Agent's first draft spec.
      3. Verifies `F2 (verify_spec_and_admission)` Fail-Closed rejects BOTH defects and returns
         structured `actionable_counterexamples` (`UNMATCHED_FLOG_DIALECT` + `OCC_HALLUCINATED_NET`
         with `nearest_netlist_candidates`).
      4. Agent consumes ONLY those structured counterexamples to synthesize `custom_dialect.json`
         and repair the OCC net name, re-runs `F2` -> `INPUT_VALIDATED`, and seals the certificate.
    """

    WILD_DIALECT_REGEX = (
        r"\[CUST-SIM\]\[T=\d+ns\]\s+pat=(?P<pattern_id>\S+)\s+::\s+"
        r"ch=(?P<channel>\S+)\s+::\s+cyc=(?P<shift_cycle>-?\d+)\s+::\s+"
        r"exp=(?P<expected>[01LHXZ])\s+!=\s+obs=(?P<simulated>[01LHXZ])"
    )

    @classmethod
    def rewrite_to_wild_unregistered_dialect(cls, flog_path: Path) -> int:
        recs = ATPGFormatAdapters.parse_failure_log(flog_path)
        wild_lines: List[str] = []
        for idx, r in enumerate(recs):
            wild_lines.append(
                f"[CUST-SIM][T={100 + idx * 10}ns] pat={r.pattern_id} :: "
                f"ch={r.chain_or_channel} :: cyc={r.shift_cycle} :: "
                f"exp={r.expected_symbol} != obs={r.simulated_symbol}"
            )
        flog_path.write_text("\n".join(wild_lines) + ("\n" if wild_lines else ""), encoding="utf-8")
        return len(wild_lines)

    @classmethod
    def run_cegar_loop(
        cls,
        bundle: BlindRawDumpBundle,
        work_dir: Path,
        *,
        proposer_fn: Optional[Any] = None,
    ) -> Dict[str, Any]:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        mgr = DiagnosisStateManager()
        gw = LLMActionGateway(mgr)

        f1 = inspect_raw_artifacts(bundle.blind_dump_dir)
        roles = f1.payload["classified_files"]
        rtl_p = Path(roles["rtl"][0])
        vcd_p = Path(roles["vcd"][0])
        flog_p = Path(roles["flog"][0])
        scandef_p = Path(roles["scandef"][0]) if roles["scandef"] else None
        stil_p = Path(roles["stil"][0]) if roles["stil"] else None

        wild_count = cls.rewrite_to_wild_unregistered_dialect(flog_p)

        # Round 1 (Bad Draft): Agent extracts topology, hallucinates an OCC clock net,
        # and has NOT yet synthesized a dialect profile for the wild customer log.
        synth_spec_p = work_dir / "cegar_scan_spec.json"
        ScanTopologyExtractor.extract_from_netlist(
            verilog_or_filelist=rtl_p,
            stil_path=stil_p,
            scandef_path=scandef_p,
            output_spec_path=synth_spec_p,
        )
        spec_obj = json.loads(synth_spec_p.read_text(encoding="utf-8"))
        # Inject an intentional hallucinated OCC net typo (e.g. `occ_clk_out_BAD` or `clk_i_TYPO`)
        real_clk = str((spec_obj.get("test_protocol") or {}).get("shift_clock") or "clk_i")
        spec_obj["clock_controllers"] = [
            {
                "occ_id": "u_occ_cegar",
                "clock_domain": real_clk,
                "fast_clock_pin": real_clk,
                "slow_clock_pin": f"{real_clk}_TYPO",
                "clock_out_net": real_clk,
                "expected_capture_pulses": 1,
            }
        ]
        synth_spec_p.write_text(json.dumps(spec_obj, indent=2), encoding="utf-8")

        gw.validate(LLMActionRequest(action="VALIDATE_ADMISSION"))
        f2_round1 = verify_spec_and_admission(
            netlist_path=rtl_p,
            scan_spec_path=synth_spec_p,
            vcd_path=vcd_p,
            flog_path=flog_p,
            scandef_path=scandef_p,
            stil_path=stil_p,
        )
        r1_ces = list(f2_round1.payload.get("actionable_counterexamples") or [])
        r1_kinds = {ce.get("kind") for ce in r1_ces}

        # Round 2 (Self-Correction): Agent (or BYOM proposer_fn) reads `r1_ces` and fixes both!
        dialect_p = work_dir / "custom_dialect.json"
        if callable(proposer_fn):
            fixed_spec, dialect_dict = proposer_fn(spec_obj, r1_ces)
            synth_spec_p.write_text(json.dumps(fixed_spec, indent=2), encoding="utf-8")
            dialect_p.write_text(json.dumps(dialect_dict, indent=2), encoding="utf-8")
        else:
            for ce in r1_ces:
                if ce.get("kind") == "OCC_HALLUCINATED_NET":
                    cands = ce.get("nearest_netlist_candidates") or []
                    if cands:
                        spec_obj["clock_controllers"][0][ce["field"]] = cands[0]
                elif ce.get("kind") == "UNMATCHED_FLOG_DIALECT":
                    dialect_payload = {
                        "profiles": [
                            {
                                "profile_id": "cegar_synthesized_wild_cust",
                                "vendor_family": "Custom_Wild_Sim",
                                "record_type": "scan_mismatch",
                                "coordinate_type": "PATTERN_SHIFT",
                                "cycle_index_base": 0,
                                "line_regex": cls.WILD_DIALECT_REGEX,
                            }
                        ]
                    }
                    dialect_p.write_text(json.dumps(dialect_payload, indent=2), encoding="utf-8")
            synth_spec_p.write_text(json.dumps(spec_obj, indent=2), encoding="utf-8")

        gw.validate(LLMActionRequest(action="SAMPLE_DIALECT"))
        f2_round2 = verify_spec_and_admission(
            netlist_path=rtl_p,
            scan_spec_path=synth_spec_p,
            vcd_path=vcd_p,
            flog_path=flog_p,
            scandef_path=scandef_p,
            stil_path=stil_p,
            dialect_profile_path=dialect_p,
        )

        return {
            "wild_flog_lines": wild_count,
            "round1_rejected": (not f2_round1.ok),
            "round1_counterexample_kinds": sorted(str(k) for k in r1_kinds if k),
            "round2_validated": bool(f2_round2.ok),
            "round2_status": f2_round2.status,
            "round2_flog_records_parsed": int(f2_round2.payload.get("flog_records_parsed", 0)),
            "cegar_converged": (
                (not f2_round1.ok)
                and "OCC_HALLUCINATED_NET" in r1_kinds
                and "UNMATCHED_FLOG_DIALECT" in r1_kinds
                and bool(f2_round2.ok)
                and int(f2_round2.payload.get("flog_records_parsed", 0)) == wild_count
            ),
        }
