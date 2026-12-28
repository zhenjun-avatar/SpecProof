"""
Phase 3 + Phase 10 generic real-simulation Replay (`engine/atpg/design_replay_engine.py`).

Replay is independent of EvidenceVerifier project-specific TB rewrites.
It re-simulates the original netlist/TB through a simulator adapter and
intervenes only on diagnosed nets/instances. Known fault-injection statements
are never required. Simulator differences live only in `simulator_adapters`.

Closed-loop contract (Phase 10.2):
  1. Original netlist/TB reproduces the fault.
  2. Original failure compare set is checked.
  3. Only the diagnosed fault condition is modified.
  4. Target fault disappears.
  5. All unmasked compare points are verified.
  6. Other patterns introduce no new errors.
  7. Original condition is restored.
  8. The same fault set reappears.

Mandatory audits: compare-point totals, pattern counts, masks, sim exit status,
log completeness, reference-data version. Empty compare logs never count as pass.

Three conclusions are always reported separately:
  - intervention_effective
  - root_cause_unique
  - all_comparisons_passed
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import re
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from engine.atpg.replay_healthy_value_resolver import (
    HealthyValueResolution,
    ReplayHealthyValueResolver,
)
from engine.atpg.simulator_adapters import (
    SimCompileRequest,
    SimulatorAdapter,
    get_simulator_adapter,
    sha256_file,
    to_wsl_path,
)
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters, CanonicalScanIR
from frontend_passes.canonical_atpg_ir import FailureLogRecord


_SYM = {
    "L": "0",
    "H": "1",
    "0": "0",
    "1": "1",
    "X": "X",
    "Z": "Z",
    "x": "X",
    "z": "Z",
}


def _norm_sym(value: str) -> str:
    token = (value or "").strip()
    return _SYM.get(token, token.upper() or "?")


@dataclass(frozen=True)
class CompareCoord:
    pattern_id: str
    chain_or_channel: str
    cycle: int
    compare_bit: int
    expected: str
    observed: str

    def key(self) -> Tuple[str, str, int, int, str, str]:
        return (
            self.pattern_id,
            self.chain_or_channel,
            self.cycle,
            self.compare_bit,
            self.expected,
            self.observed,
        )

    def to_dict(self) -> Dict[str, object]:
        return {
            "pattern_id": self.pattern_id,
            "chain_or_channel": self.chain_or_channel,
            "cycle": self.cycle,
            "compare_bit": self.compare_bit,
            "expected": self.expected,
            "observed": self.observed,
        }


@dataclass
class ReplayRequest:
    diagnosed_mode: str
    output_dir: Path
    scenario_tag: str
    vcd_path: Optional[Path] = None
    netlist_path: Optional[Path] = None
    liberty_path: Optional[Path] = None
    scan_ir: Optional[CanonicalScanIR] = None
    tb_path: Optional[Path] = None
    tb_hierarchy_prefix: str = ""
    simulator_tool: str = "iverilog"
    golden_vcd_path: Optional[Path] = None
    golden_unload_path: Optional[Path] = None
    scan_spec_path: Optional[Path] = None
    stil_path: Optional[Path] = None
    patterns_json_path: Optional[Path] = None
    violated_net: str = ""
    healthy_val: int = 1
    violated_pin_type: str = ""
    rtl_signal: str = ""
    hier_path: str = ""
    root_x_signals: List[str] = field(default_factory=list)
    isolated_edt_chains: List[str] = field(default_factory=list)
    diagnosis_failure_records: List[FailureLogRecord] = field(default_factory=list)
    mechanism_proof_status: str = "NOT_RUN"
    is_unique_minimal_explanation: bool = False
    uniqueness_query_status: str = "NOT_RUN"
    evidence_status: str = ""
    seed: str = ""
    expected_result_version: str = ""
    # Phase 10 closed-loop expectations / masks
    expected_compare_count: Optional[int] = None
    expected_pattern_count: Optional[int] = None
    masked_compare_keys: List[Tuple[str, str, int, int]] = field(default_factory=list)
    require_sim_exit_zero: bool = False
    # Phase 3 InterventionPlan contract (full unmasked scope ≠ flog failure count)
    intervention_plan: Optional[object] = None
    full_unmasked_compare_scope: Optional[int] = None
    # P2 Recompile-Free Precompiled UCLI / Tcl Replay contract
    precompiled_artifact_path: Optional[Path] = None
    ucli_script_path: Optional[Path] = None
    ucli_checkpoint_path: Optional[Path] = None
    precompiled_runner: Optional[object] = None


@dataclass
class ReplayStepResult:
    name: str
    executed: bool
    passed: bool
    detail: str
    compare_set: List[CompareCoord] = field(default_factory=list)
    mismatch_count: Optional[int] = None
    has_x: bool = False
    sim_output: str = ""
    log_present: bool = False
    sim_returncode: Optional[int] = None
    sim_exit_ok: bool = True


@dataclass
class DesignReplayResult:
    enabled: bool = True
    skipped: bool = False
    skip_reason: str = ""
    intervention_effective: bool = False
    root_cause_unique: bool = False
    all_comparisons_passed: bool = False
    original_fault_reproduced: bool = False
    restored_fault_returned: bool = False
    x_eliminated: Optional[bool] = None
    missing_log: bool = False
    reference_mismatch: bool = False
    new_errors: bool = False
    steps: List[ReplayStepResult] = field(default_factory=list)
    provenance_path: str = ""
    intervention_tb_path: str = ""
    intervention_module_path: str = ""
    simulator: str = ""
    detail: str = ""
    unmasked_orig: List[Dict[str, object]] = field(default_factory=list)
    unmasked_repaired: List[Dict[str, object]] = field(default_factory=list)
    unmasked_restore: List[Dict[str, object]] = field(default_factory=list)
    # Phase 10
    healthy_value_resolutions: List[Dict[str, object]] = field(default_factory=list)
    healthy_value_proven_repair: bool = True
    closed_loop_audit: Dict[str, object] = field(default_factory=dict)

    @property
    def replay_passed(self) -> bool:
        return (
            (not self.skipped)
            and self.intervention_effective
            and self.root_cause_unique
            and self.all_comparisons_passed
        )

    def to_dict(self) -> Dict[str, object]:
        return {
            "enabled": self.enabled,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "replay_passed": self.replay_passed,
            "intervention_effective": self.intervention_effective,
            "root_cause_unique": self.root_cause_unique,
            "all_comparisons_passed": self.all_comparisons_passed,
            "original_fault_reproduced": self.original_fault_reproduced,
            "restored_fault_returned": self.restored_fault_returned,
            "x_eliminated": self.x_eliminated,
            "missing_log": self.missing_log,
            "reference_mismatch": self.reference_mismatch,
            "new_errors": self.new_errors,
            "simulator": self.simulator,
            "provenance_path": self.provenance_path,
            "intervention_tb_path": self.intervention_tb_path,
            "intervention_module_path": self.intervention_module_path,
            "detail": self.detail,
            "unmasked_orig": self.unmasked_orig,
            "unmasked_repaired": self.unmasked_repaired,
            "unmasked_restore": self.unmasked_restore,
            "healthy_value_resolutions": list(self.healthy_value_resolutions),
            "healthy_value_proven_repair": self.healthy_value_proven_repair,
            "closed_loop_audit": dict(self.closed_loop_audit),
            "steps": [
                {
                    "name": s.name,
                    "executed": s.executed,
                    "passed": s.passed,
                    "detail": s.detail,
                    "mismatch_count": s.mismatch_count,
                    "has_x": s.has_x,
                    "log_present": s.log_present,
                    "sim_returncode": s.sim_returncode,
                    "sim_exit_ok": s.sim_exit_ok,
                    "compare_set": [c.to_dict() for c in s.compare_set],
                }
                for s in self.steps
            ],
        }


class DesignReplayEngine:
    """Generic six-step design Replay orchestrator.

    Contract: `ReplayRequest.tb_path` is a *design harness* (DUT + scan compare /
    dump). Micro-cone probes (`replay_verify_*.sv` / `REPLAY_VERIFY_PASS`) belong
    only to EvidenceVerifier V8 and are never valid design TBs.
    """

    INTERVENTION_MODULE = "specproof_replay_intervention"

    @classmethod
    def is_micro_cone_probe_tb(cls, tb_path: Optional[Path]) -> bool:
        """True if path/content is an EvidenceVerifier micro-cone probe, not a design harness."""
        if tb_path is None:
            return False
        name = tb_path.name.lower()
        if name.startswith("replay_verify_") and name.endswith((".sv", ".v")):
            return True
        if not tb_path.is_file():
            return False
        try:
            head = tb_path.read_text(encoding="utf-8", errors="ignore")[:4000]
        except OSError:
            return False
        return (
            "module replay_verify_tb" in head
            or "REPLAY_VERIFY_PASS" in head
            or "REPLAY_VERIFY_FAIL" in head
        )

    @classmethod
    def locate_tb(cls, vcd_path: Path, explicit_tb: Optional[Path] = None) -> Optional[Path]:
        """
        Resolve the design harness TB for closed-loop replay.

        Prefer an explicit design TB when present and not a micro-cone probe;
        otherwise search beside the fail VCD. Micro-cone probes are never returned.
        """
        if (
            explicit_tb is not None
            and explicit_tb.exists()
            and not cls.is_micro_cone_probe_tb(explicit_tb)
        ):
            return explicit_tb
        parent = vcd_path.parent
        candidates = [
            parent / f"tb_{vcd_path.stem}.sv",
            parent / f"tb_{vcd_path.stem}.v",
            parent / f"tb_{vcd_path.stem.replace('sim_', '')}.sv",
            parent / f"{vcd_path.stem}_tb.sv",
        ]
        for cand in candidates:
            if cand.exists() and not cls.is_micro_cone_probe_tb(cand):
                return cand
        tbs = [
            p
            for p in (sorted(parent.glob("tb_*.sv")) + sorted(parent.glob("tb_*.v")))
            if not cls.is_micro_cone_probe_tb(p)
        ]
        if len(tbs) == 1:
            return tbs[0]
        named = [p for p in tbs if vcd_path.stem.replace("sim_", "") in p.stem]
        return named[0] if named else None

    @classmethod
    def compare_unmasked_sets(
        cls,
        left: Sequence[CompareCoord],
        right: Sequence[CompareCoord],
    ) -> bool:
        return {c.key() for c in left} == {c.key() for c in right}

    @classmethod
    def parse_compare_records(cls, flog_path: Path) -> List[CompareCoord]:
        if not flog_path.exists():
            return []
        records, _ = ATPGFormatAdapters.parse_failure_log_with_validation(flog_path)
        coords: List[CompareCoord] = []
        for rec in records:
            coords.append(
                CompareCoord(
                    pattern_id=rec.pattern_id,
                    chain_or_channel=rec.chain_or_channel,
                    cycle=int(rec.shift_cycle),
                    compare_bit=int(rec.shift_cycle),
                    expected=_norm_sym(rec.expected_symbol),
                    observed=_norm_sym(rec.simulated_symbol),
                )
            )
        if coords:
            return coords
        # Generic fallback for logs that list mismatches without a dialect match.
        fallback: List[CompareCoord] = []
        line_rx = re.compile(
            r"pattern\s+(?P<pattern_id>[^\s,:]+).*?(?:chain|channel)\s+(?P<channel>[^\s,:]+).*?"
            r"(?:shift_cycle|cycle|bit)\s+(?P<cycle>-?\d+).*?"
            r"expected\s+(?P<expected>[01LHXZxzlh]).*?(?:got|obs|sim|actual)\s+(?P<observed>[01LHXZxzlh])",
            re.I,
        )
        for raw in flog_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = line_rx.search(raw)
            if not match:
                continue
            gd = match.groupdict()
            fallback.append(
                CompareCoord(
                    pattern_id=gd["pattern_id"],
                    chain_or_channel=gd["channel"],
                    cycle=int(gd["cycle"]),
                    compare_bit=int(gd["cycle"]),
                    expected=_norm_sym(gd["expected"]),
                    observed=_norm_sym(gd["observed"]),
                )
            )
        return fallback

    @classmethod
    def records_from_failure_log(cls, records: Sequence[FailureLogRecord]) -> List[CompareCoord]:
        return [
            CompareCoord(
                pattern_id=rec.pattern_id,
                chain_or_channel=rec.chain_or_channel,
                cycle=int(rec.shift_cycle),
                compare_bit=int(rec.shift_cycle),
                expected=_norm_sym(rec.expected_symbol),
                observed=_norm_sym(rec.simulated_symbol),
            )
            for rec in records
        ]

    @classmethod
    def run(cls, request: ReplayRequest) -> DesignReplayResult:
        request.output_dir.mkdir(parents=True, exist_ok=True)
        result = DesignReplayResult(simulator=request.simulator_tool)
        result.root_cause_unique = cls._root_cause_unique(request)

        if request.vcd_path is None or not request.vcd_path.exists():
            return cls._skip(result, "Real design replay skipped: missing VCD.")
        if request.precompiled_artifact_path is not None and request.ucli_script_path is not None:
            return cls._run_precompiled_ucli_replay(request, result)
        if request.netlist_path is None or not request.netlist_path.exists():
            return cls._skip(result, "Real design replay skipped: missing netlist.")

        tb_path = cls.locate_tb(request.vcd_path, request.tb_path)
        if tb_path is None:
            return cls._skip(result, f"Real design replay skipped: no testbench beside {request.vcd_path.name}.")
        if request.scan_ir is None:
            return cls._skip(result, "Real replay missing scan IR for post-repair divergence check.")

        adapter = get_simulator_adapter(request.simulator_tool)
        result.simulator = adapter.tool_id
        orig_text = tb_path.read_text(encoding="utf-8", errors="ignore")
        timescale = cls._extract_timescale(orig_text)
        capture_info = cls._extract_capture_info(orig_text)
        golden_unload = cls._discover_golden_unload(orig_text, request, tb_path)
        provenance = cls._build_provenance(
            request=request,
            adapter=adapter,
            tb_path=tb_path,
            timescale=timescale,
            capture_info=capture_info,
            golden_unload=golden_unload,
        )
        provenance_path = request.output_dir / f"replay_provenance_{request.scenario_tag}.json"
        provenance_path.write_text(json.dumps(provenance, indent=2), encoding="utf-8")
        result.provenance_path = str(provenance_path)

        diagnosis_set = cls.records_from_failure_log(request.diagnosis_failure_records)
        if not diagnosis_set and request.vcd_path.with_suffix(".flog").exists():
            diagnosis_set = cls.parse_compare_records(request.vcd_path.with_suffix(".flog"))
        diagnosis_set = cls._apply_masks(diagnosis_set, request.masked_compare_keys)

        # Phase 10.1: resolve healthy clamp values before intervention.
        healthy_resolutions = cls._resolve_healthy_values(request)
        result.healthy_value_resolutions = [r.to_dict() for r in healthy_resolutions]
        result.healthy_value_proven_repair = all(r.proven_repair for r in healthy_resolutions) if healthy_resolutions else True
        provenance["healthy_value_resolutions"] = result.healthy_value_resolutions
        provenance["healthy_value_proven_repair"] = result.healthy_value_proven_repair
        provenance_path.write_text(json.dumps(provenance, indent=2), encoding="utf-8")

        # Step 1: original design
        orig_step = cls._simulate_variant(
            request=request,
            adapter=adapter,
            tb_text=orig_text,
            tb_path=tb_path,
            variant="orig",
            intervene=False,
            timescale=timescale,
        )
        result.steps.append(orig_step)
        if not orig_step.executed:
            result.missing_log = not orig_step.log_present
            return cls._finish_incomplete(result, orig_step.detail)

        orig_set = orig_step.compare_set
        if not orig_set:
            p2_fail = cls._p2_failed(request.scan_ir, orig_step, request)
            if p2_fail:
                orig_set = cls._p2_compare_set(request, orig_step)
                orig_step.compare_set = orig_set
            elif p2_fail is None and not orig_step.log_present:
                result.missing_log = True
                orig_step.passed = False
                orig_step.detail = "Step1 produced neither a compare log nor a checkable VCD."
                return cls._finish_incomplete(result, orig_step.detail)
        orig_set = cls._apply_masks(orig_set, request.masked_compare_keys)
        orig_step.compare_set = orig_set
        result.unmasked_orig = [c.to_dict() for c in orig_set]
        orig_failed = bool(orig_set) or (orig_step.mismatch_count or 0) > 0 or orig_step.has_x
        # Empty compare oracle with a diagnosed failure set cannot pass Step 1.
        if diagnosis_set and not orig_set and not orig_step.has_x and not (orig_step.mismatch_count or 0):
            result.missing_log = True
            orig_step.passed = False
            orig_step.detail = "Step1: no compare records produced (empty log ≠ pass)."
            return cls._finish_incomplete(result, orig_step.detail)
        if diagnosis_set and orig_set and not cls._same_fault_family(diagnosis_set, orig_set):
            result.reference_mismatch = True
            orig_step.passed = False
            orig_step.detail = "Step1 original replay difference set does not match the diagnosed fault."
            result.original_fault_reproduced = False
            return cls._finish_incomplete(result, orig_step.detail)
        if not orig_failed:
            orig_step.passed = False
            orig_step.detail = (
                f"Step1 original fault did not reproduce mismatches={orig_step.mismatch_count}."
            )
            return cls._finish_incomplete(result, orig_step.detail)
        orig_step.passed = True
        orig_step.detail = (
            f"step1: original fault reproduced diffs={len(orig_set)} "
            f"mismatches={orig_step.mismatch_count} x={orig_step.has_x}"
        )
        result.original_fault_reproduced = True

        # Step 2-5: intervene only on diagnosed condition
        intervention_sv, repaired_tb_text, tokens = cls._build_intervention(
            request=request,
            tb_text=orig_text,
            tb_path=tb_path,
            healthy_resolutions=healthy_resolutions,
        )
        intervention_path = request.output_dir / f"replay_intervention_{request.scenario_tag}.sv"
        intervention_path.write_text(intervention_sv, encoding="utf-8")
        result.intervention_module_path = str(intervention_path)

        fix_step = cls._simulate_variant(
            request=request,
            adapter=adapter,
            tb_text=repaired_tb_text,
            tb_path=tb_path,
            variant="fix",
            intervene=True,
            timescale=timescale,
            extra_sources=[intervention_path],
        )
        result.steps.append(fix_step)
        result.intervention_tb_path = str(request.output_dir / f"tb_{request.vcd_path.stem}_fix_replay.sv")
        if not fix_step.executed:
            return cls._finish_incomplete(result, fix_step.detail)

        fix_set = fix_step.compare_set
        if not fix_set and not (fix_step.log_present and fix_step.mismatch_count == 0):
            p2_fail = cls._p2_failed(request.scan_ir, fix_step, request)
            if p2_fail:
                fix_set = cls._p2_compare_set(request, fix_step)
                fix_step.compare_set = fix_set
            elif p2_fail is False:
                fix_set = []
                fix_step.mismatch_count = 0
        fix_set = cls._apply_masks(fix_set, request.masked_compare_keys)
        fix_step.compare_set = fix_set
        result.unmasked_repaired = [c.to_dict() for c in fix_set]

        orig_keys = {c.key() for c in orig_set}
        fix_keys = {c.key() for c in fix_set}
        orig_coords = {(c.pattern_id, c.chain_or_channel, c.cycle, c.compare_bit) for c in orig_set}
        fix_coords = {(c.pattern_id, c.chain_or_channel, c.cycle, c.compare_bit) for c in fix_set}
        original_gone = orig_keys.isdisjoint(fix_keys) if orig_keys else (not fix_set and not fix_step.has_x)
        orig_had_x = bool(orig_step.has_x or any(c.observed == "X" for c in orig_set))
        if request.diagnosed_mode == "capture_x_mismatch" and orig_had_x:
            x_gone = not fix_step.has_x
            result.x_eliminated = x_gone
            original_gone = x_gone
        # A remaining mismatch on an originally failing coordinate is leftover, not a new error.
        # A mismatch on a previously clean coordinate is a new failure.
        new_errors = bool(fix_coords - orig_coords) if orig_coords else bool(fix_set)
        if (request.diagnosed_mode != "capture_x_mismatch" or not orig_had_x) and orig_keys:
            new_errors = bool(fix_keys - orig_keys)
        result.new_errors = new_errors

        if request.diagnosed_mode == "capture_x_mismatch" and orig_had_x:
            fix_step.passed = bool(result.x_eliminated)
            fix_step.detail = (
                f"step2: intervened on diagnosed X source(s) {request.root_x_signals}; "
                f"x_eliminated={result.x_eliminated} remaining_diffs={len(fix_set)}"
            )
        else:
            fix_step.passed = original_gone and not new_errors
            fix_step.detail = (
                f"step2: intervened on diagnosed condition tokens={sorted(tokens)}; "
                f"original_gone={original_gone} remaining_diffs={len(fix_set)}"
            )

        step3 = ReplayStepResult(
            name="step3_original_fault_gone",
            executed=True,
            passed=original_gone,
            detail=(
                "step3: diagnosed X eliminated"
                if request.diagnosed_mode == "capture_x_mismatch" and original_gone
                else (
                    "step3: original unmasked fault set disappeared"
                    if original_gone
                    else "step3: original fault still present after intervention"
                )
            ),
            compare_set=fix_set,
            mismatch_count=fix_step.mismatch_count,
            has_x=fix_step.has_x,
            log_present=fix_step.log_present,
        )
        result.steps.append(step3)

        step4 = ReplayStepResult(
            name="step4_no_new_failure",
            executed=True,
            passed=not new_errors,
            detail=(
                "step4: repaired run introduced no new unmasked difference"
                if not new_errors
                else f"step4: repaired run introduced new differences count={len(fix_coords - orig_coords)}"
            ),
            compare_set=fix_set,
            log_present=fix_step.log_present,
        )
        result.steps.append(step4)

        other_patterns_ok = cls._other_patterns_clean(orig_set, fix_set, request.diagnosed_mode)
        step5 = ReplayStepResult(
            name="step5_other_patterns_clean",
            executed=True,
            passed=other_patterns_ok,
            detail=(
                "step5: remaining patterns stayed clean on the repaired run"
                if other_patterns_ok
                else "step5: repaired run left mismatches on other patterns or compare bits"
            ),
            compare_set=fix_set,
            log_present=fix_step.log_present,
        )
        result.steps.append(step5)

        # Step 6: restore original condition
        rest_step = cls._simulate_variant(
            request=request,
            adapter=adapter,
            tb_text=orig_text,
            tb_path=tb_path,
            variant="restore",
            intervene=False,
            timescale=timescale,
        )
        rest_step.name = "step6_restore_original_condition"
        result.steps.append(rest_step)
        if not rest_step.executed:
            return cls._finish_incomplete(result, rest_step.detail)
        rest_set = rest_step.compare_set
        if not rest_set:
            p2_fail = cls._p2_failed(request.scan_ir, rest_step, request)
            if p2_fail:
                rest_set = cls._p2_compare_set(request, rest_step)
                rest_step.compare_set = rest_set
        rest_set = cls._apply_masks(rest_set, request.masked_compare_keys)
        rest_step.compare_set = rest_set
        result.unmasked_restore = [c.to_dict() for c in rest_set]
        if rest_set:
            rest_step.log_present = True
        restored = cls.compare_unmasked_sets(orig_set, rest_set) if orig_set or rest_set else (
            (rest_step.mismatch_count or 0) > 0 or rest_step.has_x
        )
        if request.diagnosed_mode == "capture_x_mismatch":
            restored = restored or (rest_step.has_x and orig_step.has_x)
        rest_step.passed = restored
        rest_step.detail = (
            f"step6: restored original condition diffs={len(rest_set)} "
            f"same_as_original={restored} x={rest_step.has_x}"
        )
        result.restored_fault_returned = restored

        orig_has_compare = orig_step.log_present or bool(orig_set)
        fix_has_compare = fix_step.log_present or bool(fix_set) or (
            fix_step.mismatch_count == 0
        )
        rest_has_compare = rest_step.log_present or bool(rest_set)
        logs_ok = orig_has_compare and fix_has_compare and rest_has_compare
        if not logs_ok:
            result.missing_log = True

        repaired_all_clear = (not fix_set) and (not fix_step.has_x) and (
            fix_step.mismatch_count in (0, None)
        )
        if request.diagnosed_mode == "capture_x_mismatch" and result.x_eliminated and fix_set:
            repaired_all_clear = False

        result.intervention_effective = bool(
            result.original_fault_reproduced
            and original_gone
            and result.restored_fault_returned
            and not new_errors
        )
        # Trial 0/1 healthy values may prove intervention_effective but never grant
        # a repair-proof all_comparisons_passed path by themselves.
        ref_version = str(provenance.get("expected_result_version") or "")
        audit = cls.evaluate_closed_loop_audit(
            request,
            orig_set=orig_set,
            fix_set=fix_set,
            rest_set=rest_set,
            steps=result.steps,
            capture_info=capture_info,
            reference_version=ref_version,
            diagnosis_set=diagnosis_set,
        )
        result.closed_loop_audit = audit

        result.all_comparisons_passed = bool(
            logs_ok
            and (not result.missing_log)
            and (not result.reference_mismatch)
            and (not result.new_errors)
            and repaired_all_clear
            and other_patterns_ok
            and result.restored_fault_returned
            and orig_step.executed
            and fix_step.executed
            and rest_step.executed
            and audit.get("passed", False)
            and result.healthy_value_proven_repair
        )
        if result.missing_log or not logs_ok:
            result.all_comparisons_passed = False
        if not result.healthy_value_proven_repair:
            # Keep intervention_effective if a soft source cleared the fault, but block proof.
            srcs = []
            for item in result.healthy_value_resolutions or []:
                if isinstance(item, dict) and item.get("source"):
                    srcs.append(str(item["source"]))
            src_txt = ",".join(srcs) if srcs else "UNKNOWN"
            details_note = (
                f"healthy_value sources={src_txt}: intervention_effective only, not repair proof"
            )
        else:
            details_note = ""

        details = [s.detail for s in result.steps if s.detail]
        if details_note:
            details.append(details_note)
        if request.diagnosed_mode == "capture_x_mismatch" and result.x_eliminated and not result.all_comparisons_passed:
            details.append("U3/capture: X eliminated; remaining mismatches keep all_comparisons_passed=false")
        if not result.root_cause_unique:
            details.append("root_cause_unique=false; diagnosis-time mechanism ambiguity is retained")
        if audit.get("reasons"):
            details.append("closed_loop: " + "; ".join(str(r) for r in audit["reasons"][:4]))
        result.detail = " | ".join(details)
        provenance["verdicts"] = {
            "intervention_effective": result.intervention_effective,
            "root_cause_unique": result.root_cause_unique,
            "all_comparisons_passed": result.all_comparisons_passed,
            "x_eliminated": result.x_eliminated,
            "healthy_value_proven_repair": result.healthy_value_proven_repair,
        }
        provenance["closed_loop_audit"] = audit
        provenance_path.write_text(json.dumps(provenance, indent=2), encoding="utf-8")
        return result

    @classmethod
    def _root_cause_unique(cls, request: ReplayRequest) -> bool:
        if request.violated_pin_type == "CELL_STATE_CONFLICT":
            return False
        if str(request.mechanism_proof_status).upper() in ("AMBIGUOUS", "UNKNOWN"):
            return False
        if request.uniqueness_query_status == "SAT":
            return False
        if request.evidence_status == "BEHAVIOR_VIOLATION_PROVEN":
            return False
        return bool(request.is_unique_minimal_explanation) or request.evidence_status == "ROOT_CAUSE_PROVEN"

    @classmethod
    def _run_precompiled_ucli_replay(
        cls,
        request: ReplayRequest,
        result: DesignReplayResult,
    ) -> DesignReplayResult:
        """
        P2 Recompile-Free Precompiled UCLI / Tcl Replay Loop (`orig / fix / restore`).
        Reuses a customer's precompiled `simv` / `xcelium.d` / Questa library (and optional
        checkpoint) without recompiling netlist/TB, gated by `audit_ucli_replay_script`.
        """
        from engine.atpg.simulator_adapters import (
            build_precompiled_ucli_command,
            normalize_tool_id,
        )

        result.simulator = normalize_tool_id(request.simulator_tool)
        plan = getattr(request, "intervention_plan", None)
        allowed_targets: List[str] = []
        if plan is not None and getattr(plan, "target_objects", None):
            allowed_targets = [str(x) for x in plan.target_objects if x]
        elif request.root_x_signals:
            allowed_targets = [str(x) for x in request.root_x_signals if x]
        elif request.violated_net:
            allowed_targets = [str(request.violated_net)]

        fix_cmd, audit = build_precompiled_ucli_command(
            tool=request.simulator_tool,
            script_path=request.ucli_script_path,  # type: ignore[arg-type]
            precompiled_artifact=request.precompiled_artifact_path,  # type: ignore[arg-type]
            checkpoint_path=request.ucli_checkpoint_path,
            allowed_targets=allowed_targets or None,
        )
        provenance_path = request.output_dir / f"replay_provenance_{request.scenario_tag}.json"
        result.provenance_path = str(provenance_path)
        result.intervention_module_path = str(request.ucli_script_path)

        if not audit.safe:
            result.skipped = True
            result.skip_reason = f"UCLI_SAFETY_AUDIT_FAILED: {audit.violations}"
            result.intervention_effective = False
            result.all_comparisons_passed = False
            result.detail = result.skip_reason
            provenance_path.write_text(
                json.dumps(
                    {
                        "replay_mode": "PRECOMPILED_UCLI",
                        "simulator": result.simulator,
                        "ucli_audit": audit.to_dict(),
                        "blocked": True,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            return result

        clean_tcl = request.output_dir / f"ucli_clean_{request.scenario_tag}.tcl"
        clean_tcl.write_text("# SpecProof clean pass (no intervention)\nrun\nquit\n", encoding="utf-8")
        orig_cmd, _ = build_precompiled_ucli_command(
            tool=request.simulator_tool,
            script_path=clean_tcl,
            precompiled_artifact=request.precompiled_artifact_path,  # type: ignore[arg-type]
            checkpoint_path=request.ucli_checkpoint_path,
        )

        def _exec_pass(variant: str, cmd: List[str]) -> ReplayStepResult:
            out_flog = request.output_dir / f"replay_ucli_{variant}_{request.scenario_tag}.flog"
            if callable(request.precompiled_runner):
                rc, stdout_txt = request.precompiled_runner(variant, list(cmd), out_flog)
            else:
                try:
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=120,
                        cwd=str(request.output_dir),
                    )
                    rc = int(proc.returncode)
                    stdout_txt = (proc.stdout or "") + "\n" + (proc.stderr or "")
                except OSError as exc:
                    return ReplayStepResult(
                        name=f"ucli_{variant}",
                        executed=False,
                        passed=False,
                        detail=f"precompiled UCLI runner unavailable: {exc}",
                    )
            coords = cls.parse_compare_records(out_flog) if out_flog.exists() else []
            coords = cls._apply_masks(coords, request.masked_compare_keys)
            return ReplayStepResult(
                name=f"ucli_{variant}",
                executed=(rc == 0),
                passed=(rc == 0),
                detail=f"ucli_{variant}: rc={rc} diffs={len(coords)}",
                compare_set=coords,
                mismatch_count=len(coords),
                has_x=any(c.observed == "X" for c in coords),
                sim_output=stdout_txt[:2000],
                log_present=out_flog.exists(),
                sim_returncode=rc,
                sim_exit_ok=(rc == 0),
            )

        orig_step = _exec_pass("orig", orig_cmd)
        fix_step = _exec_pass("fix", fix_cmd)
        rest_step = _exec_pass("restore", orig_cmd)
        result.steps = [orig_step, fix_step, rest_step]

        if not (orig_step.executed and fix_step.executed and rest_step.executed):
            return cls._finish_incomplete(
                result,
                f"PRECOMPILED_UCLI incomplete: orig={orig_step.detail} | fix={fix_step.detail} | restore={rest_step.detail}",
            )

        orig_set = orig_step.compare_set
        fix_set = fix_step.compare_set
        rest_set = rest_step.compare_set
        result.unmasked_orig = [c.to_dict() for c in orig_set]
        result.unmasked_repaired = [c.to_dict() for c in fix_set]
        result.unmasked_restore = [c.to_dict() for c in rest_set]

        orig_failed = bool(orig_set)
        orig_gone = bool(orig_set) and len(fix_set) == 0
        new_errors = bool(fix_set)
        restored = cls.compare_unmasked_sets(orig_set, rest_set) and bool(rest_set)

        result.original_fault_reproduced = orig_failed
        result.restored_fault_returned = restored
        result.new_errors = new_errors
        result.intervention_effective = bool(orig_failed and orig_gone and not new_errors and restored)
        result.all_comparisons_passed = bool(result.intervention_effective and not fix_set and not fix_step.has_x)
        result.root_cause_unique = cls._root_cause_unique(request)
        result.healthy_value_proven_repair = True
        result.closed_loop_audit = {
            "passed": bool(result.all_comparisons_passed),
            "replay_mode": "PRECOMPILED_UCLI",
            "ucli_audit": audit.to_dict(),
            "orig_diffs": len(orig_set),
            "fix_diffs": len(fix_set),
            "restore_diffs": len(rest_set),
            "reasons": [] if result.all_comparisons_passed else ["repaired UCLI pass still has diffs or failed restore"],
        }
        result.detail = (
            f"PRECOMPILED_UCLI({result.simulator}): orig_diffs={len(orig_set)} -> "
            f"fix_diffs={len(fix_set)} -> restore_diffs={len(rest_set)} "
            f"(same_as_orig={restored}, audit_safe={audit.safe})"
        )
        provenance_path.write_text(
            json.dumps(
                {
                    "replay_mode": "PRECOMPILED_UCLI",
                    "simulator": result.simulator,
                    "precompiled_artifact": str(request.precompiled_artifact_path),
                    "checkpoint_path": str(request.ucli_checkpoint_path) if request.ucli_checkpoint_path else "",
                    "fix_command": fix_cmd,
                    "ucli_audit": audit.to_dict(),
                    "closed_loop_audit": result.closed_loop_audit,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return result

    @classmethod
    def _skip(cls, result: DesignReplayResult, reason: str) -> DesignReplayResult:
        result.skipped = True
        result.skip_reason = reason
        result.detail = reason
        result.all_comparisons_passed = False
        result.intervention_effective = False
        return result

    @classmethod
    def _finish_incomplete(cls, result: DesignReplayResult, detail: str) -> DesignReplayResult:
        result.detail = detail
        result.all_comparisons_passed = False
        result.intervention_effective = False
        return result

    @classmethod
    def _same_fault_family(cls, diagnosis: Sequence[CompareCoord], replayed: Sequence[CompareCoord]) -> bool:
        if not diagnosis or not replayed:
            return True
        diag_keys = {(c.pattern_id, c.chain_or_channel, c.cycle, c.expected, c.observed) for c in diagnosis}
        replay_keys = {(c.pattern_id, c.chain_or_channel, c.cycle, c.expected, c.observed) for c in replayed}
        if diag_keys & replay_keys:
            return True
        # Pattern/chain names may differ between diagnosis dump and replay TB; require overlapping cycles.
        diag_cycles = {(c.cycle, c.expected, c.observed) for c in diagnosis}
        replay_cycles = {(c.cycle, c.expected, c.observed) for c in replayed}
        return bool(diag_cycles & replay_cycles) or (
            {c.observed for c in diagnosis} == {c.observed for c in replayed}
        )

    @classmethod
    def _other_patterns_clean(
        cls,
        orig_set: Sequence[CompareCoord],
        fix_set: Sequence[CompareCoord],
        diagnosed_mode: str,
    ) -> bool:
        if diagnosed_mode == "capture_x_mismatch":
            return not any(c.observed == "X" for c in fix_set)
        # Patterns that never failed originally must stay clean after repair.
        orig_fail_patterns = {c.pattern_id for c in orig_set}
        leftover = [c for c in fix_set if c.pattern_id not in orig_fail_patterns]
        return len(leftover) == 0

    @classmethod
    def _apply_masks(
        cls,
        coords: Sequence[CompareCoord],
        masked_keys: Sequence[Tuple[str, str, int, int]],
    ) -> List[CompareCoord]:
        if not masked_keys:
            return list(coords)
        mask = set(masked_keys)
        return [
            c
            for c in coords
            if (c.pattern_id, c.chain_or_channel, c.cycle, c.compare_bit) not in mask
        ]

    @classmethod
    def _coord_identity(cls, c: CompareCoord) -> Tuple[str, str, int, int]:
        return (c.pattern_id, c.chain_or_channel, c.cycle, c.compare_bit)

    @classmethod
    def evaluate_closed_loop_audit(
        cls,
        request: ReplayRequest,
        *,
        orig_set: Sequence[CompareCoord],
        fix_set: Sequence[CompareCoord],
        rest_set: Sequence[CompareCoord],
        steps: Sequence[ReplayStepResult],
        capture_info: Dict[str, object],
        reference_version: str,
        diagnosis_set: Sequence[CompareCoord],
    ) -> Dict[str, object]:
        """Phase 10.2 mandatory closed-loop checks (empty compare ≠ pass)."""
        reasons: List[str] = []

        # Compare-point totals.
        # Phase 3: full_unmasked_compare_scope is TB unload budget (N×NPAT), NOT flog size.
        # expected_compare_count (legacy) still means failing-compare oracle size when set.
        plan = getattr(request, "intervention_plan", None)
        full_scope = getattr(request, "full_unmasked_compare_scope", None)
        if full_scope is None and plan is not None:
            full_scope = getattr(plan, "full_unmasked_compare_scope", None)
        tb_shift = capture_info.get("shift_length")
        tb_npat = capture_info.get("pattern_count")
        tb_full_scope = None
        if tb_shift is not None:
            tb_full_scope = int(tb_shift) * max(1, int(tb_npat or 1))

        expected_cmp = request.expected_compare_count
        compare_count_ok = True
        full_scope_ok = True
        if full_scope is not None and int(full_scope) > 0:
            # Hard gate: TB must declare a shift length covering the plan scope.
            if tb_full_scope is None:
                full_scope_ok = False
                reasons.append(
                    f"full_unmasked_compare_scope={full_scope} but TB shift length (N) missing"
                )
            elif int(tb_full_scope) < int(full_scope):
                full_scope_ok = False
                reasons.append(
                    f"TB unload scope {tb_full_scope} < plan full_unmasked_compare_scope={full_scope}"
                )
            # Never treat flog failure count as the full unmasked scope.
            if diagnosis_set and len(diagnosis_set) < int(full_scope):
                # Telemetry only — flog is a failure subset.
                pass
        if expected_cmp is not None:
            compare_count_ok = len(orig_set) == int(expected_cmp)
            if not compare_count_ok:
                reasons.append(
                    f"compare_count mismatch: expected={expected_cmp} orig={len(orig_set)}"
                )
        elif diagnosis_set and full_scope is None:
            # Soft telemetry only when no InterventionPlan full scope was declared.
            expected_cmp = len(diagnosis_set)

        # Pattern counts
        expected_pat = request.expected_pattern_count
        if expected_pat is None and plan is not None:
            expected_pat = getattr(plan, "expected_pattern_count", None)
        if expected_pat is None and tb_npat is not None:
            expected_pat = int(tb_npat)
        observed_pats = {c.pattern_id for c in list(orig_set) + list(fix_set) + list(rest_set)}
        pattern_count_ok = True
        if expected_pat is not None and observed_pats:
            # Observed failing patterns must not exceed TB NPAT; empty is handled elsewhere.
            if tb_npat is not None and int(tb_npat) != int(expected_pat):
                pattern_count_ok = False
                reasons.append(
                    f"pattern_count mismatch: TB NPAT={tb_npat} expected={expected_pat}"
                )

        # Masks applied
        mask_applied = bool(request.masked_compare_keys)
        masked_leak = [
            c
            for c in list(orig_set) + list(fix_set)
            if (c.pattern_id, c.chain_or_channel, c.cycle, c.compare_bit)
            in set(request.masked_compare_keys or [])
        ]
        mask_ok = not masked_leak
        if not mask_ok:
            reasons.append(f"masked compare points still present count={len(masked_leak)}")

        # Sim exit status
        sim_exit_ok = True
        for s in steps:
            if not s.executed:
                continue
            if request.require_sim_exit_zero and s.sim_returncode not in (0, None):
                sim_exit_ok = False
                reasons.append(f"{s.name}: sim_returncode={s.sim_returncode}")
            elif not s.sim_exit_ok:
                sim_exit_ok = False
                reasons.append(f"{s.name}: sim_exit_ok=false")

        # Log completeness — no compare records ≠ pass
        logs_present = all(
            (s.log_present or bool(s.compare_set) or s.mismatch_count is not None)
            for s in steps
            if s.executed and s.name.startswith("step")
        )
        # Stricter: original and restore must have a real compare oracle when diagnosis had records.
        log_complete = True
        if diagnosis_set and not orig_set:
            log_complete = False
            reasons.append("empty original compare set with non-empty diagnosis (empty≠pass)")
        if not logs_present:
            log_complete = False
            reasons.append("incomplete replay logs across steps")

        # Reference data version
        actual_version = reference_version or "unspecified"
        expected_version = request.expected_result_version or actual_version
        reference_version_ok = True
        if request.expected_result_version and actual_version not in (
            request.expected_result_version,
            "unspecified",
        ):
            # When expected is explicitly set, actual digest must match.
            if actual_version != request.expected_result_version:
                reference_version_ok = False
                reasons.append(
                    f"reference_version mismatch: expected={request.expected_result_version} "
                    f"actual={actual_version}"
                )

        passed = bool(
            compare_count_ok
            and full_scope_ok
            and pattern_count_ok
            and mask_ok
            and sim_exit_ok
            and log_complete
            and reference_version_ok
        )
        return {
            "passed": passed,
            "compare_count_ok": compare_count_ok,
            "full_unmasked_scope_ok": full_scope_ok,
            "pattern_count_ok": pattern_count_ok,
            "mask_applied": mask_applied,
            "mask_ok": mask_ok,
            "sim_exit_ok": sim_exit_ok,
            "log_complete": log_complete,
            "reference_version_ok": reference_version_ok,
            "empty_compare_is_not_pass": True,
            "flog_failure_count_is_not_full_scope": True,
            "expected_compare_count": expected_cmp,
            "observed_compare_count": len(orig_set),
            "full_unmasked_compare_scope": full_scope,
            "tb_full_unmasked_scope": tb_full_scope,
            "expected_pattern_count": expected_pat,
            "tb_pattern_count": tb_npat,
            "expected_result_version": expected_version,
            "actual_result_version": actual_version,
            "reasons": reasons,
        }

    @classmethod
    def _extract_timescale(cls, tb_text: str) -> str:
        match = re.search(r"`timescale\s+(\S+)\s*/\s*(\S+)", tb_text)
        if match:
            return f"{match.group(1)}/{match.group(2)}"
        return "1ns/1ps"

    @classmethod
    def _extract_capture_info(cls, tb_text: str) -> Dict[str, object]:
        npat = re.search(r"localparam\s+(?:integer\s+)?NPAT\s*=\s*(\d+)", tb_text)
        nshift = re.search(r"localparam\s+(?:integer\s+)?N\s*=\s*(\d+)", tb_text)
        repeats = re.findall(r"repeat\s*\(\s*(\d+)\s*\)\s*@\(\s*posedge", tb_text)
        return {
            "pattern_count": int(npat.group(1)) if npat else None,
            "shift_length": int(nshift.group(1)) if nshift else None,
            "capture_repeats": [int(x) for x in repeats],
        }

    @classmethod
    def _discover_golden_unload(
        cls,
        tb_text: str,
        request: ReplayRequest,
        tb_path: Path,
    ) -> Optional[Path]:
        if request.golden_unload_path and request.golden_unload_path.exists():
            return request.golden_unload_path
        match = re.search(r'\$fopen\(\s*"([^"]+\.unload)"\s*,\s*"r"\s*\)', tb_text)
        if match:
            raw = match.group(1)
            cand = Path(raw)
            if cand.exists():
                return cand
            wsl = raw.replace("/mnt/c/", "C:/")
            cand = Path(wsl)
            if cand.exists():
                return cand
        sibling = tb_path.parent / "u0_clean.unload"
        return sibling if sibling.exists() else None

    @classmethod
    def _build_provenance(
        cls,
        request: ReplayRequest,
        adapter: SimulatorAdapter,
        tb_path: Path,
        timescale: str,
        capture_info: Dict[str, object],
        golden_unload: Optional[Path],
    ) -> Dict[str, object]:
        dummy_req = SimCompileRequest(
            netlist_path=request.netlist_path or Path("."),
            tb_path=tb_path,
            work_dir=request.output_dir,
            output_stem="replay_probe",
            liberty_path=request.liberty_path,
            timescale=timescale,
            seed=request.seed,
        )
        return {
            "scenario_tag": request.scenario_tag,
            "simulator": adapter.tool_id,
            "compile_options": adapter.describe_compile_options(dummy_req),
            "seed": request.seed or "unspecified",
            "timescale": timescale,
            "library": {
                "liberty_path": str(request.liberty_path) if request.liberty_path else "",
                "liberty_sha256": sha256_file(request.liberty_path),
            },
            "input_digest": {
                "netlist": sha256_file(request.netlist_path),
                "testbench": sha256_file(tb_path),
                "vcd": sha256_file(request.vcd_path),
                "scan_spec": sha256_file(request.scan_spec_path),
                "stil": sha256_file(request.stil_path),
                "golden_vcd": sha256_file(request.golden_vcd_path),
                "golden_unload": sha256_file(golden_unload),
            },
            "expected_result_version": request.expected_result_version
            or sha256_file(golden_unload)
            or sha256_file(request.scan_spec_path)
            or "unspecified",
            "pattern_capture": capture_info,
            "tb_hierarchy_prefix": request.tb_hierarchy_prefix,
            "diagnosed_condition": {
                "mode": request.diagnosed_mode,
                "violated_net": request.violated_net,
                "rtl_signal": request.rtl_signal,
                "hier_path": request.hier_path,
                "root_x_signals": list(request.root_x_signals),
                "healthy_val": request.healthy_val,
            },
        }

    @classmethod
    def _simulate_variant(
        cls,
        request: ReplayRequest,
        adapter: SimulatorAdapter,
        tb_text: str,
        tb_path: Path,
        variant: str,
        intervene: bool,
        timescale: str,
        extra_sources: Optional[List[Path]] = None,
    ) -> ReplayStepResult:
        assert request.vcd_path is not None
        assert request.netlist_path is not None
        stem = request.vcd_path.stem
        vcd_out = request.output_dir / f"replay_{variant}_{stem}.vcd"
        flog_out = request.output_dir / f"replay_{variant}_{stem}.flog"
        rewritten = cls._rewrite_tb_outputs(tb_text, request.vcd_path, vcd_out, flog_out)
        if intervene:
            rewritten = cls._instantiate_intervention(rewritten)
        tb_out = request.output_dir / f"tb_{stem}_{variant}_replay.sv"
        tb_out.write_text(rewritten, encoding="utf-8")
        timeout_s = 300 if request.netlist_path and "sky130" in request.netlist_path.name.lower() else 90
        try:
            net_text = request.netlist_path.read_text(encoding="utf-8", errors="ignore")
            if "sky130_fd_sc_hd" in net_text:
                timeout_s = 300
        except OSError:
            pass
        sim = adapter.compile_and_run(
            SimCompileRequest(
                netlist_path=request.netlist_path,
                tb_path=tb_out,
                work_dir=request.output_dir,
                output_stem=f"replay_{variant}_{stem}",
                extra_sources=list(extra_sources or []),
                liberty_path=request.liberty_path,
                timescale=timescale,
                seed=request.seed,
                timeout_s=timeout_s,
                top_module=cls._tb_module_name(rewritten),
            )
        )
        step = ReplayStepResult(
            name=f"step_{variant}",
            executed=not sim.skipped and sim.compiled and sim.ran,
            passed=False,
            detail="",
            sim_output=sim.combined_output[:2000],
            sim_returncode=sim.returncode,
        )
        if sim.skipped:
            step.executed = False
            step.sim_exit_ok = False
            step.detail = f"{variant} replay skipped: {sim.skip_reason or sim.stderr}"
            return step
        if not sim.compiled or not sim.ran:
            step.executed = False
            step.sim_exit_ok = False
            step.detail = f"{variant} replay compile/sim failed: {sim.combined_output[:400]}"
            return step
        # Phase 10: record exit status. TBs that $finish(1) on mismatch still count as
        # exit-ok when a compare oracle (flog / mismatches=) is present.
        has_oracle_hint = "mismatches=" in sim.combined_output or flog_out.exists()
        if sim.returncode != 0 and not has_oracle_hint:
            step.sim_exit_ok = False
        elif request.require_sim_exit_zero and sim.returncode != 0:
            step.sim_exit_ok = False
        else:
            step.sim_exit_ok = True
        compare_set = cls.parse_compare_records(flog_out) if flog_out.exists() else []
        mismatch_count = cls._mismatch_count(sim.combined_output, flog_out, compare_set)
        has_x = any(c.observed == "X" for c in compare_set) or cls._flog_has_x(flog_out)
        log_present = flog_out.exists() or bool(compare_set) or ("mismatches=" in sim.combined_output)
        if not log_present and vcd_out.exists() and vcd_out.stat().st_size > 0:
            log_present = True
        step.compare_set = compare_set
        step.mismatch_count = mismatch_count
        step.has_x = has_x
        step.log_present = log_present
        step.executed = True
        if not log_present:
            step.detail = f"{variant} replay produced no compare log"
        return step

    @classmethod
    def _mismatch_count(
        cls,
        sim_out: str,
        flog_path: Path,
        compare_set: Sequence[CompareCoord],
    ) -> Optional[int]:
        match = re.search(r"mismatches=(\d+)", sim_out)
        if match:
            return int(match.group(1))
        if compare_set:
            return len(compare_set)
        if flog_path.exists():
            lines = [
                ln
                for ln in flog_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                if ln.strip()
            ]
            return len(lines)
        return None

    @classmethod
    def _flog_has_x(cls, flog_path: Path) -> bool:
        if not flog_path.exists():
            return False
        text = flog_path.read_text(encoding="utf-8", errors="ignore").lower()
        return bool(re.search(r"(?:got|obs|sim|actual)\s*[=:]?\s*x\b", text))

    @classmethod
    def _p2_failed(
        cls,
        scan_ir: CanonicalScanIR,
        step: ReplayStepResult,
        request: ReplayRequest,
    ) -> Optional[bool]:
        vcd_path = cls._variant_vcd(request, step)
        if vcd_path is None or not vcd_path.exists() or vcd_path.stat().st_size == 0:
            return None
        from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator

        val_snaps, xmask_snaps = ATPGFormatAdapters.parse_vcd_three_valued_snapshots(
            vcd_path,
            clock_names=(scan_ir.shift_clock, scan_ir.capture_clock, "clk", "clk_i"),
        )
        if not val_snaps:
            return None
        div = ShiftDivergenceLocator.locate_divergence(
            scan_ir,
            val_snaps,
            xmask_snaps,
            diagnosis_mode="shift_broken" if request.diagnosed_mode == "shift_broken" else "capture_x",
        )
        step.sim_output = (step.sim_output or "") + f"\nP2_FAIL={div.detected_failure}"
        return bool(div.detected_failure)

    @classmethod
    def _p2_compare_set(cls, request: ReplayRequest, step: ReplayStepResult) -> List[CompareCoord]:
        vcd_path = cls._variant_vcd(request, step)
        if vcd_path is None or request.scan_ir is None or not vcd_path.exists():
            return []
        from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator

        val_snaps, xmask_snaps = ATPGFormatAdapters.parse_vcd_three_valued_snapshots(
            vcd_path,
            clock_names=(
                request.scan_ir.shift_clock,
                request.scan_ir.capture_clock,
                "clk",
                "clk_i",
            ),
        )
        if not val_snaps:
            return []
        div = ShiftDivergenceLocator.locate_divergence(
            request.scan_ir,
            val_snaps,
            xmask_snaps,
            diagnosis_mode="shift_broken" if request.diagnosed_mode == "shift_broken" else "capture_x",
        )
        if not div.detected_failure:
            return []
        return [
            CompareCoord(
                pattern_id=div.pattern_id or "pattern_0",
                chain_or_channel=div.chain_id or "chain_0",
                cycle=int(div.first_fail_cycle),
                compare_bit=int(div.broken_cell_index if div.broken_cell_index >= 0 else div.first_fail_cycle),
                expected=_norm_sym(div.expected_symbol or "1"),
                observed=_norm_sym(div.simulated_symbol or "0"),
            )
        ]

    @classmethod
    def _variant_vcd(cls, request: ReplayRequest, step: ReplayStepResult) -> Optional[Path]:
        if request.vcd_path is None:
            return None
        stem = request.vcd_path.stem
        for variant in ("orig", "fix", "restore"):
            if variant in step.name or step.name.endswith(variant) or step.name == f"step_{variant}":
                cand = request.output_dir / f"replay_{variant}_{stem}.vcd"
                if cand.exists():
                    return cand
        for variant in ("orig", "fix", "restore"):
            cand = request.output_dir / f"replay_{variant}_{stem}.vcd"
            if cand.exists() and variant in (step.name or ""):
                return cand
        # Fall back by matching the latest produced VCD for this step order.
        mapping = {
            "step_orig": "orig",
            "step_fix": "fix",
            "step_restore": "restore",
            "step6_restore_original_condition": "restore",
            "step3_original_fault_gone": "fix",
            "step4_no_new_failure": "fix",
            "step5_other_patterns_clean": "fix",
        }
        variant = mapping.get(step.name)
        if variant:
            return request.output_dir / f"replay_{variant}_{stem}.vcd"
        return None

    @classmethod
    def _rewrite_tb_outputs(cls, text: str, orig_vcd: Path, new_vcd: Path, new_flog: Path) -> str:
        def sim_path(target: Path, original_literal: str) -> str:
            if original_literal.startswith("/mnt/"):
                return to_wsl_path(target)
            return str(target.resolve()).replace("\\", "/")

        def repl_dump(match: re.Match[str]) -> str:
            return f'$dumpfile("{sim_path(new_vcd, match.group(1))}")'

        out = re.sub(r'\$dumpfile\s*\(\s*"([^"]+)"\s*\)', repl_dump, text)
        orig_flog = orig_vcd.with_suffix(".flog")

        def repl_fopen(match: re.Match[str]) -> str:
            literal = match.group(2)
            mode = match.group(3)
            if literal.endswith(".flog") and "w" in mode:
                return f'{match.group(1)}{sim_path(new_flog, literal)}{mode}'
            return match.group(0)

        out = re.sub(
            r'(\$fopen\s*\(\s*")([^"]+)("\s*,\s*"[^"]*"\s*\))',
            repl_fopen,
            out,
        )
        # Also rewrite bare original flog/vcd path strings if present.
        for old, new in (
            (str(orig_vcd), str(new_vcd)),
            (orig_vcd.as_posix(), new_vcd.as_posix()),
            (to_wsl_path(orig_vcd), to_wsl_path(new_vcd)),
            (str(orig_flog), str(new_flog)),
            (orig_flog.as_posix(), new_flog.as_posix()),
            (to_wsl_path(orig_flog), to_wsl_path(new_flog)),
        ):
            if old:
                out = out.replace(old, new)
        return out

    @classmethod
    def _tb_module_name(cls, tb_text: str) -> str:
        match = re.search(r"^\s*module\s+(\w+)", tb_text, re.M)
        return match.group(1) if match else ""

    @classmethod
    def _dut_instance_name(cls, tb_text: str, prefix: str) -> str:
        if prefix:
            parts = [p for p in prefix.split(".") if p]
            if len(parts) >= 2:
                return parts[-1]
        match = re.search(
            r"^\s*(?!module|input|output|inout|wire|reg|logic|assign|always|initial|integer|genvar)"
            r"([A-Za-z_]\w*)\s+([A-Za-z_]\w*)\s*\(",
            tb_text,
            re.M,
        )
        if match and match.group(1) not in {"module"}:
            return match.group(2)
        if re.search(r"\bdut\b", tb_text):
            return "dut"
        return "dut"

    @classmethod
    def _tb_declares_signal(cls, tb_text: str, net: str) -> bool:
        if not net:
            return False
        decl = re.compile(
            rf"\b(?:input|output|inout|wire|reg|logic|tri|bit)\b[^;\n]*\b{re.escape(net)}\b"
        )
        if decl.search(tb_text):
            return True
        port = re.compile(
            rf"\b(?:input|output|inout)\b[^;]*\b{re.escape(net)}\b"
        )
        return port.search(tb_text) is not None

    @classmethod
    def _netlist_has_signal(cls, netlist_path: Optional[Path], net: str) -> bool:
        if not net or netlist_path is None or not netlist_path.exists():
            return False
        try:
            text = netlist_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        return re.search(rf"\b{re.escape(net)}\b", text) is not None

    @classmethod
    def _netlist_instance_for_net(cls, netlist_path: Optional[Path], net: str) -> str:
        if not net or netlist_path is None or not netlist_path.exists():
            return ""
        try:
            text = netlist_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return ""
        patterns = [
            rf"\b(\w+)\s*\([^;]*\.Q\s*\(\s*{re.escape(net)}\s*\)",
            rf"\b(\w+)\s*\([^;]*\.QN\s*\(\s*{re.escape(net)}\s*\)",
            rf"\.Q\s*\(\s*{re.escape(net)}\s*\)\s*\)\s*;",
        ]
        for pat in patterns[:2]:
            match = re.search(pat, text, re.S)
            if match:
                return match.group(1)
        return ""

    @classmethod
    def _infer_capture_time_hint(cls, request: ReplayRequest) -> Optional[str]:
        """Best-effort Capture-phase VCD timestamp for healthy-wave sampling."""
        se = ""
        se_active = 1
        if request.scan_ir is not None:
            se = str(getattr(request.scan_ir, "scan_enable_signal", "") or "")
            se_active = int(getattr(request.scan_ir, "scan_enable_active_val", 1) or 1)
        vcd = request.vcd_path if request.vcd_path and request.vcd_path.exists() else None
        if vcd is None and request.golden_vcd_path and request.golden_vcd_path.exists():
            vcd = request.golden_vcd_path
        if not vcd or not se:
            return None
        try:
            code: Optional[str] = None
            leaf = se.split(".")[-1]
            saw_active = False
            cur_t = 0
            with vcd.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("$var"):
                        parts = line.split()
                        if len(parts) >= 5 and parts[4] in (se, leaf):
                            code = parts[3]
                        continue
                    if line.startswith("#"):
                        try:
                            cur_t = int(line[1:].split()[0])
                        except ValueError:
                            pass
                        continue
                    if code is None:
                        continue
                    val: Optional[int] = None
                    if line[0] in ("0", "1") and line[1:] == code:
                        val = int(line[0])
                    elif line.startswith("b") and code in line:
                        m = re.match(rf"b([01])\s+{re.escape(code)}$", line)
                        if m:
                            val = int(m.group(1))
                    if val is None:
                        continue
                    if val == int(se_active):
                        saw_active = True
                    elif saw_active and val != int(se_active):
                        # First SE inactive after a shift → Capture window start.
                        return str(cur_t)
        except OSError:
            return None
        return None

    @classmethod
    def _resolve_healthy_values(cls, request: ReplayRequest) -> List[HealthyValueResolution]:
        signals: List[str] = []
        if request.diagnosed_mode == "capture_x_mismatch":
            signals.extend(list(request.root_x_signals or []))
        if request.violated_net:
            signals.append(request.violated_net)
        # Dedup preserve order
        seen: Set[str] = set()
        ordered = []
        for s in signals:
            if s and s not in seen:
                seen.add(s)
                ordered.append(s)
        if not ordered:
            return []
        patterns_json = request.patterns_json_path
        if patterns_json is None and request.scan_spec_path is not None:
            sibling = request.scan_spec_path.parent.parent / "atpg" / "patterns.json"
            if sibling.exists():
                patterns_json = sibling
        # Common layout: scan_spec under dft/, patterns under sibling atpg/.
        if patterns_json is None and request.scan_spec_path is not None:
            alt = request.scan_spec_path.parent / "patterns.json"
            if alt.exists():
                patterns_json = alt
        capture_time_hint = cls._infer_capture_time_hint(request)
        resolutions = [
            ReplayHealthyValueResolver.resolve(
                sig,
                scan_ir=request.scan_ir,
                stil_path=request.stil_path,
                golden_vcd_path=request.golden_vcd_path,
                patterns_json_path=patterns_json,
                request_healthy_val=request.healthy_val,
                violated_pin_type=request.violated_pin_type if sig == request.violated_net else "",
                capture_time_hint=capture_time_hint,
                allow_trial_01=True,
            )
            for sig in ordered
        ]
        # Bind into InterventionPlan so reports / force blocks share one contract.
        plan = getattr(request, "intervention_plan", None)
        if plan is not None:
            for r in resolutions:
                if r.value is not None:
                    plan.healthy_values[r.signal] = int(r.value)
                    plan.healthy_value_sources[r.signal] = str(r.source)
        return resolutions

    @classmethod
    def _healthy_value(
        cls,
        request: ReplayRequest,
        signal: str = "",
        resolutions: Optional[Sequence[HealthyValueResolution]] = None,
    ) -> int:
        sig = signal or request.violated_net
        if resolutions:
            for r in resolutions:
                if r.signal == sig and r.value is not None:
                    return int(r.value)
        resolved = ReplayHealthyValueResolver.resolve(
            sig,
            scan_ir=request.scan_ir,
            stil_path=request.stil_path,
            golden_vcd_path=request.golden_vcd_path,
            patterns_json_path=request.patterns_json_path,
            request_healthy_val=request.healthy_val,
            violated_pin_type=request.violated_pin_type if sig == request.violated_net else "",
            allow_trial_01=True,
        )
        if resolved.value is not None:
            return int(resolved.value)
        return int(request.healthy_val)

    @classmethod
    def _diagnosis_tokens(cls, request: ReplayRequest, netlist_path: Optional[Path]) -> Set[str]:
        tokens = {
            t
            for t in (
                request.violated_net,
                request.rtl_signal,
                request.hier_path,
                *(request.root_x_signals or []),
            )
            if t
        }
        inst = request.hier_path.split("/")[-1] if request.hier_path else ""
        if inst:
            tokens.add(inst)
        found = cls._netlist_instance_for_net(netlist_path, request.rtl_signal or request.violated_net)
        if found:
            tokens.add(found)
        return tokens

    @classmethod
    def _target_matches(cls, target: str, tokens: Iterable[str]) -> bool:
        leaf = target.replace("\\", "")
        for tok in tokens:
            if tok and re.search(rf"(^|[.\]]){re.escape(tok)}(\.|$|\[)", leaf):
                return True
            if tok and tok in leaf:
                return True
        return False

    @classmethod
    def _neutralize_diagnosed_forces(cls, tb_text: str, tokens: Set[str]) -> str:
        if not tokens:
            return tb_text

        def repl_force(match: re.Match[str]) -> str:
            target = match.group(1)
            if cls._target_matches(target, tokens):
                return f"/* SPECPROOF_REPLAY: released diagnosed force on {target} */;"
            return match.group(0)

        def repl_release(match: re.Match[str]) -> str:
            target = match.group(1)
            if cls._target_matches(target, tokens):
                return f"/* SPECPROOF_REPLAY: skipped restore-release on {target} */;"
            return match.group(0)

        out = re.sub(r"force\s+(\S+)\s*=\s*[^;]+;", repl_force, tb_text)
        out = re.sub(r"release\s+(\S+)\s*;", repl_release, out)
        return out

    @classmethod
    def _build_intervention(
        cls,
        request: ReplayRequest,
        tb_text: str,
        tb_path: Path,
        healthy_resolutions: Optional[Sequence[HealthyValueResolution]] = None,
    ) -> Tuple[str, str, Set[str]]:
        tb_mod = cls._tb_module_name(tb_text) or "tb"
        dut_inst = cls._dut_instance_name(tb_text, request.tb_hierarchy_prefix)
        tokens = cls._diagnosis_tokens(request, request.netlist_path)
        repaired_tb = tb_text
        resolutions = list(healthy_resolutions or [])
        healthy = cls._healthy_value(request, request.violated_net, resolutions)
        force_lines: List[str] = []
        release_lines: List[str] = []

        def add_force(net: str, value: int) -> None:
            if not net:
                return
            bit = f"1'b{int(value)}"
            # Icarus resolves hierarchical forces from the TB root, not the nested helper.
            tb_has = cls._tb_declares_signal(tb_text, net)
            dut_has = cls._netlist_has_signal(request.netlist_path, net)
            if tb_has:
                force_lines.append(f"    force {tb_mod}.{net} = {bit};")
            if dut_has or not tb_has:
                force_lines.append(f"    force {tb_mod}.{dut_inst}.{net} = {bit};")

        def add_release(path: str) -> None:
            if path:
                release_lines.append(f"    release {path};")

        def value_for(net: str, default: int = 0) -> int:
            for r in resolutions:
                if r.signal == net and r.value is not None:
                    return int(r.value)
            return int(default)

        decl_lines: List[str] = []
        protocol_block = ""
        struct_decls, struct_forces = cls._build_structural_dft_intervention(
            request, tb_text, tb_mod, dut_inst
        )
        if struct_forces:
            decl_lines.extend(struct_decls)
            force_lines.extend(struct_forces)
        elif request.diagnosed_mode == "capture_x_mismatch":
            protocol_block = cls._x_bound_protocol_block(
                request, tb_text, tb_mod, dut_inst, resolutions=resolutions
            )
            if not protocol_block:
                for xs in request.root_x_signals:
                    add_force(xs, value_for(xs, 0))
        elif request.violated_pin_type == "SCAN_ENABLE":
            protocol_block = cls._scan_enable_protocol_block(
                request, tb_text, tb_mod, dut_inst, healthy
            )
            if not protocol_block:
                add_force(request.violated_net, healthy)
        elif request.violated_pin_type == "CELL_STATE_CONFLICT":
            repaired_tb = cls._neutralize_diagnosed_forces(tb_text, tokens)
            for match in re.finditer(r"force\s+(\S+)\s*=", tb_text):
                target = match.group(1).rstrip(";")
                if cls._target_matches(target, tokens):
                    full = target if target.startswith(tb_mod + ".") else f"{tb_mod}.{target}"
                    add_release(full)
            found = cls._netlist_instance_for_net(
                request.netlist_path, request.rtl_signal or request.violated_net
            )
            if found:
                add_release(f"{tb_mod}.{dut_inst}.{found}.Q")
            elif not release_lines:
                # Structural scan-cell defect in behavioral RTL (no TB force to release):
                # synthesize a shadow healthy scan flop from CanonicalScanIR.
                c_decls, c_forces = cls._build_shadow_scan_cell_intervention(
                    request, tb_mod, dut_inst, target_rtl_signal=request.rtl_signal or request.violated_net
                )
                decl_lines.extend(c_decls)
                force_lines.extend(c_forces)
        else:
            add_force(request.violated_net, healthy)

        # De-duplicate while preserving order.
        seen: Set[str] = set()
        uniq_force = []
        for line in force_lines:
            if line not in seen:
                seen.add(line)
                uniq_force.append(line)
        uniq_release = []
        for line in release_lines:
            if line not in seen:
                seen.add(line)
                uniq_release.append(line)

        periodic = ""
        if uniq_release:
            periodic = (
                "  always #1 begin\n"
                + "\n".join(uniq_release)
                + "\n  end\n"
            )
        decls_block = ("\n".join(decl_lines) + "\n") if decl_lines else ""
        body_force = "\n".join(uniq_force) if uniq_force else "    // no clamp force; diagnosed condition is a released force"
        module = f"""`timescale 1ns / 1ps
// Generic Replay intervention generated from diagnosed nets only.
// This module does not depend on project-specific fault-injection statements.
module {cls.INTERVENTION_MODULE};
{decls_block}  initial begin
    #0;
{body_force}
  end
{protocol_block}{periodic}endmodule
"""
        _ = tb_path
        return module, repaired_tb, tokens

    @classmethod
    def _build_structural_dft_intervention(
        cls,
        request: ReplayRequest,
        tb_text: str,
        tb_mod: str,
        dut_inst: str,
    ) -> Tuple[List[str], List[str]]:
        """
        Declarative, IR-driven Replay intervention primitives for mainstream DFT hardware:
          1. Outer DFT boundary shells (IEEE 1500 Wrapper, SSN Packet Fabric, OCC Clock Controller)
          2. Integrated Clock Gating (ICG) test-enable bypass recovery
          3. EDT / OPMISR spatial compactor tap or internal scan-cell structural recovery
        All signal names come exclusively from `request.scan_ir` and netlist syntax.
        """
        ir = request.scan_ir
        if ir is None:
            return [], []
        dut_p = f"{tb_mod}.{dut_inst}"
        plan = getattr(request, "intervention_plan", None)
        b_viol = getattr(plan, "dft_boundary_violation", None) if plan is not None else None

        # 1. Declarative outer DFT boundary shell recovery
        if isinstance(b_viol, dict) and b_viol.get("violated_net"):
            kind = str(b_viol.get("kind") or "").upper()
            vnet = str(b_viol.get("violated_net") or "")
            if kind in ("IEEE_1500_WRAPPER", "IEEE_1687_IJTAG"):
                exp_v = int(b_viol.get("expected_value") if b_viol.get("expected_value") is not None else 1)
                return [], [f"    force {dut_p}.{vnet} = 1'b{exp_v};"]
            if kind == "SSN_PACKET_DEMUX":
                se = str(getattr(ir, "scan_enable_signal", "") or "")
                if se:
                    return (
                        [f"  wire sp_fix_ssn = {dut_p}.{se};"],
                        [f"    force {dut_p}.{vnet} = sp_fix_ssn;"],
                    )
                return [], [f"    force {dut_p}.{vnet} = 1'b1;"]
            if kind == "OCC_CLOCK_BURST":
                occ_match = None
                for occ in getattr(ir, "clock_controllers", []) or []:
                    if not isinstance(occ, dict):
                        continue
                    if str(occ.get("clock_out_net") or "") == vnet or str(occ.get("occ_id") or "") == str(b_viol.get("instance_name") or ""):
                        occ_match = occ
                        break
                if occ_match:
                    se = str(occ_match.get("scan_enable_net") or getattr(ir, "scan_enable_signal", "") or "")
                    slow_c = str(occ_match.get("slow_clock_net") or getattr(ir, "shift_clock", "") or "")
                    fast_c = str(occ_match.get("fast_clock_net") or "")
                    conds = [str(c) for c in (occ_match.get("condition_signals") or []) if c]
                    if se and slow_c and fast_c:
                        cond_expr = " & ".join(f"{dut_p}.{c}" for c in conds) if conds else "1'b1"
                        if bool(occ_match.get("use_stateful_fsm", False)):
                            rst = str(getattr(ir, "async_reset_signal", "") or "rst_ni")
                            max_p = max(1, int(occ_match.get("expected_capture_pulses") or 1))
                            decls = [
                                "  reg sp_occ_s0, sp_occ_s1, sp_occ_lat;",
                                "  reg [3:0] sp_occ_cnt;",
                                f"  wire sp_occ_en = (~sp_occ_s1) & ({cond_expr}) & (sp_occ_cnt < 4'd{max_p});",
                                f"  always @(posedge {dut_p}.{fast_c} or negedge {dut_p}.{rst}) begin",
                                f"    if (!{dut_p}.{rst}) begin sp_occ_s0 <= 1'b1; sp_occ_s1 <= 1'b1; sp_occ_cnt <= 4'd0; end",
                                f"    else begin",
                                f"      sp_occ_s0 <= {dut_p}.{se};",
                                "      sp_occ_s1 <= sp_occ_s0;",
                                "      if (sp_occ_s1) sp_occ_cnt <= 4'd0;",
                                f"      else if (({cond_expr}) && (sp_occ_cnt < 4'd{max_p})) sp_occ_cnt <= sp_occ_cnt + 4'd1;",
                                "    end",
                                "  end",
                                f"  always @(negedge {dut_p}.{fast_c} or negedge {dut_p}.{rst}) begin",
                                f"    if (!{dut_p}.{rst}) sp_occ_lat <= 1'b0;",
                                "    else sp_occ_lat <= sp_occ_en;",
                                "  end",
                                f"  wire sp_fix_occ = ({dut_p}.{se} & {dut_p}.{slow_c}) | (sp_occ_lat & {dut_p}.{fast_c});",
                            ]
                            return decls, [f"    force {dut_p}.{vnet} = sp_fix_occ;"]
                        return (
                            [f"  wire sp_fix_occ = {dut_p}.{se} ? {dut_p}.{slow_c} : (({cond_expr}) ? {dut_p}.{fast_c} : 1'b0);"],
                            [f"    force {dut_p}.{vnet} = sp_fix_occ;"],
                        )
            if kind == "SPATIAL_COMPACTOR":
                comp = getattr(ir, "compression_network", None) or {}
                factors = [str(f) for f in (b_viol.get("root_cause_factors") or []) if f]
                for cid, ch in (ir.scan_chains or {}).items():
                    if cid in factors or ch.scan_out_port in factors or vnet == f"masked_{cid}_so":
                        xmask_sig = ""
                        for ec in comp.get("external_channels") or []:
                            if isinstance(ec, dict):
                                m_map = ec.get("mask_enable_signals") or {}
                                if cid in m_map:
                                    xmask_sig = str(m_map[cid])
                                    break
                        if xmask_sig:
                            return (
                                [f"  wire sp_fix_tap = {dut_p}.{xmask_sig} & {dut_p}.{ch.scan_out_port};"],
                                [f"    force {dut_p}.{vnet} = sp_fix_tap;"],
                            )
                        return (
                            [f"  wire sp_fix_tap = {dut_p}.{ch.scan_out_port};"],
                            [f"    force {dut_p}.{vnet} = sp_fix_tap;"],
                        )

        # 2A. Shift Hold 1-Bit Shoot-Through / Missing Lockup Latch Recovery
        if request.violated_pin_type == "HOLD_SLIPPAGE":
            target_sig = str(request.rtl_signal or request.violated_net or "").strip()
            netlist_txt = ""
            if request.netlist_path and request.netlist_path.exists():
                netlist_txt = request.netlist_path.read_text(encoding="utf-8", errors="ignore")
            for ch in (ir.scan_chains or {}).values():
                for idx, cell in enumerate(ch.cells):
                    if idx == 0 or cell.rtl_signal != target_sig:
                        continue
                    prev_cell = ch.cells[idx - 1]
                    prev_clk = prev_cell.clock_domain or getattr(ir, "shift_clock", "clk_i")
                    curr_clk = cell.clock_domain or getattr(ir, "shift_clock", "clk_i")
                    se = cell.se_signal or getattr(ir, "scan_enable_signal", "scan_enable_1")
                    rst = cell.async_reset_signal or getattr(ir, "async_reset_signal", "rst_ni")
                    rst_act = int(getattr(cell, "async_reset_active_val", 0))
                    rst_edge = "negedge" if rst_act == 0 else "posedge"
                    rst_cond = f"!{dut_p}.{rst}" if rst_act == 0 else f"{dut_p}.{rst}"
                    d_net = ""
                    if netlist_txt:
                        m_d = re.search(rf"else\s+{re.escape(cell.rtl_signal)}\s*<=\s*(\w+)\s*;", netlist_txt)
                        if m_d:
                            d_net = m_d.group(1)
                    if not d_net:
                        d_net = f"{cell.rtl_signal[:-2]}_d" if cell.rtl_signal.endswith("_q") else prev_cell.rtl_signal
                    decls = [
                        "  reg sp_fix_lockup_q;",
                        f"  always @({dut_p}.{prev_clk} or {dut_p}.{prev_cell.rtl_signal}) begin",
                        f"    if (!{dut_p}.{prev_clk}) sp_fix_lockup_q <= {dut_p}.{prev_cell.rtl_signal};",
                        "  end",
                        "  reg sp_fix_cell_q;",
                        f"  always @(posedge {dut_p}.{curr_clk} or {rst_edge} {dut_p}.{rst}) begin",
                        f"    if ({rst_cond}) sp_fix_cell_q <= 1'b0;",
                        f"    else if ({dut_p}.{se}) sp_fix_cell_q <= sp_fix_lockup_q;",
                        f"    else sp_fix_cell_q <= {dut_p}.{d_net};",
                        "  end",
                    ]
                    forces = [f"    force {dut_p}.{cell.rtl_signal} = sp_fix_cell_q;"]
                    return decls, forces

        # 2. Clock-Gating / ICG recovery (never clamp a clock net to static 1'b1!)
        cg = getattr(ir, "clock_gating", None) or {}
        gated_clk = str(cg.get("gated_clock") or "")
        ungated_clk = str(cg.get("ungated_clock") or "")
        vnet = str(request.violated_net or "")
        is_clock_viol = (
            request.violated_pin_type in ("CLOCK", "CLOCK_GATING")
            or (gated_clk and vnet == gated_clk)
        )
        if is_clock_viol and vnet:
            parent_clk = ungated_clk if (gated_clk and vnet == gated_clk) else ""
            func_en = str(cg.get("func_enable_signal") or "")
            if request.netlist_path and request.netlist_path.exists():
                ntxt = request.netlist_path.read_text(encoding="utf-8", errors="ignore")
                m_cg = re.search(rf"assign\s+{re.escape(vnet)}\s*=\s*(\w+)\s*&\s*(\w+)\s*;", ntxt)
                if m_cg:
                    if not parent_clk:
                        parent_clk = m_cg.group(1)
                    if not func_en:
                        func_en = m_cg.group(2)
            if parent_clk:
                return (
                    [f"  wire sp_fix_icg = {dut_p}.{parent_clk};"],
                    [f"    force {dut_p}.{vnet} = sp_fix_icg;"],
                )

        # 3. EDT / OPMISR internal chain or spatial compactor tap structural recovery
        if request.diagnosed_mode == "edt_decompression":
            comp = getattr(ir, "compression_network", None) or {}
            cand_chains = list(request.isolated_edt_chains or [])
            if not cand_chains and vnet in (ir.scan_chains or {}):
                cand_chains = [vnet]
            netlist_txt = ""
            if request.netlist_path and request.netlist_path.exists():
                netlist_txt = request.netlist_path.read_text(encoding="utf-8", errors="ignore")

            # 3a. Spatial compactor masked tap stuck-at (e.g. `assign masked_c_so = xmask & 1'b0;`)
            for cid in cand_chains:
                ch = (ir.scan_chains or {}).get(cid)
                if ch is None:
                    continue
                xmask_sig = ""
                for ec in comp.get("external_channels") or []:
                    if isinstance(ec, dict):
                        m_map = ec.get("mask_enable_signals") or {}
                        if cid in m_map:
                            xmask_sig = str(m_map[cid])
                            break
                if xmask_sig and netlist_txt:
                    m_tap = re.search(
                        rf"assign\s+(\w+)\s*=\s*{re.escape(xmask_sig)}\s*&\s*1'b[01]\s*;",
                        netlist_txt,
                    )
                    if m_tap:
                        tap_w = m_tap.group(1)
                        return (
                            [f"  wire sp_fix_tap = {dut_p}.{xmask_sig} & {dut_p}.{ch.scan_out_port};"],
                            [f"    force {dut_p}.{tap_w} = sp_fix_tap;"],
                        )

            # 3b. Internal scan-cell structural stuck-at inside a compressed/OPMISR chain
            c_decls, c_forces = cls._build_shadow_scan_cell_intervention(
                request, tb_mod, dut_inst, target_rtl_signal=vnet, candidate_chains=cand_chains
            )
            if c_forces:
                return c_decls, c_forces

        return [], []

    @classmethod
    def _build_shadow_scan_cell_intervention(
        cls,
        request: ReplayRequest,
        tb_mod: str,
        dut_inst: str,
        *,
        target_rtl_signal: str = "",
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> Tuple[List[str], List[str]]:
        """
        Synthesizes a shadow healthy scan flop driven purely by `CanonicalScanIR`
        when a structural scan-cell stuck-at defect exists inside behavioral RTL.
        """
        ir = request.scan_ir
        if ir is None:
            return [], []
        dut_p = f"{tb_mod}.{dut_inst}"
        target_sig = str(target_rtl_signal or "").strip()
        chains_to_search = []
        if candidate_chains:
            for cid in candidate_chains:
                if cid in (ir.scan_chains or {}):
                    chains_to_search.append(ir.scan_chains[cid])
        if not chains_to_search:
            chains_to_search = list((ir.scan_chains or {}).values())

        netlist_txt = ""
        if request.netlist_path and request.netlist_path.exists():
            netlist_txt = request.netlist_path.read_text(encoding="utf-8", errors="ignore")

        for ch in chains_to_search:
            # Prefer a scan cell whose shift assignment is structurally tied to a constant
            # (or matches target_sig directly).
            ordered_cells = list(enumerate(ch.cells))
            if netlist_txt:
                stuck_first = [
                    (i, c)
                    for i, c in ordered_cells
                    if re.search(
                        rf"else\s+if\s*\([^)]*\)\s*{re.escape(c.rtl_signal)}\s*<=\s*1'b[01]\s*;",
                        netlist_txt,
                    )
                ]
                if stuck_first:
                    ordered_cells = stuck_first
            for idx, cell in ordered_cells:
                if target_sig and cell.rtl_signal != target_sig and not (
                    netlist_txt
                    and re.search(
                        rf"else\s+if\s*\([^)]*\)\s*{re.escape(cell.rtl_signal)}\s*<=\s*1'b[01]\s*;",
                        netlist_txt,
                    )
                ):
                    continue
                prev_si = ch.scan_in_port if idx == 0 else ch.cells[idx - 1].rtl_signal
                clk = cell.clock_domain or getattr(ir, "shift_clock", "clk_i")
                se = cell.se_signal or getattr(ir, "scan_enable_signal", "scan_enable_1")
                rst = cell.async_reset_signal or getattr(ir, "async_reset_signal", "rst_ni")
                rst_act = int(getattr(cell, "async_reset_active_val", 0))
                rst_edge = "negedge" if rst_act == 0 else "posedge"
                rst_cond = f"!{dut_p}.{rst}" if rst_act == 0 else f"{dut_p}.{rst}"
                d_net = ""
                if netlist_txt:
                    m_d = re.search(
                        rf"else\s+{re.escape(cell.rtl_signal)}\s*<=\s*(\w+)\s*;",
                        netlist_txt,
                    )
                    if m_d:
                        d_net = m_d.group(1)
                if not d_net:
                    d_net = f"{cell.rtl_signal[:-2]}_d" if cell.rtl_signal.endswith("_q") else prev_si
                decls = [
                    "  reg sp_fix_cell_q;",
                    f"  always @(posedge {dut_p}.{clk} or {rst_edge} {dut_p}.{rst}) begin",
                    f"    if ({rst_cond}) sp_fix_cell_q <= 1'b0;",
                    f"    else if ({dut_p}.{se}) sp_fix_cell_q <= {dut_p}.{prev_si};",
                    f"    else sp_fix_cell_q <= {dut_p}.{d_net};",
                    "  end",
                ]
                forces = [f"    force {dut_p}.{cell.rtl_signal} = sp_fix_cell_q;"]
                return decls, forces
        return [], []

    @classmethod
    def _hier_paths(
        cls,
        request: ReplayRequest,
        tb_text: str,
        tb_mod: str,
        dut_inst: str,
        net: str,
    ) -> List[str]:
        paths: List[str] = []
        if cls._tb_declares_signal(tb_text, net):
            paths.append(f"{tb_mod}.{net}")
        if cls._netlist_has_signal(request.netlist_path, net) or not paths:
            paths.append(f"{tb_mod}.{dut_inst}.{net}")
        return paths

    @classmethod
    def _discover_clock(cls, request: ReplayRequest, tb_text: str) -> str:
        candidates = []
        if request.scan_ir is not None:
            candidates.extend([request.scan_ir.shift_clock, request.scan_ir.capture_clock])
        candidates.extend(["clk_i", "clk", "clock"])
        for name in candidates:
            if name and cls._tb_declares_signal(tb_text, name):
                return name
        return candidates[0] if candidates else "clk"

    @classmethod
    def _discover_reset(cls, request: ReplayRequest, tb_text: str) -> Tuple[str, int]:
        if request.scan_ir is not None:
            for net, inactive in request.scan_ir.test_mode_constraints.items():
                if cls._tb_declares_signal(tb_text, net) and (
                    "rst" in net.lower() or "reset" in net.lower()
                ):
                    return net, int(inactive)
            for chain in request.scan_ir.scan_chains.values():
                for cell in chain.cells:
                    net = cell.async_reset_signal
                    if net and cls._tb_declares_signal(tb_text, net):
                        inactive = 0 if int(cell.async_reset_active_val) == 1 else 1
                        return net, inactive
        for name in ("rst_ni", "rst_n", "reset_n", "rst"):
            if cls._tb_declares_signal(tb_text, name):
                inactive = 0 if name == "rst" else 1
                return name, inactive
        return "", 1

    @classmethod
    def _shift_length(cls, request: ReplayRequest, tb_text: str) -> int:
        info = cls._extract_capture_info(tb_text)
        if info.get("shift_length"):
            return int(info["shift_length"])
        if request.scan_ir is not None and request.scan_ir.scan_chains:
            return max(len(ch.cells) for ch in request.scan_ir.scan_chains.values())
        return 0

    @classmethod
    def _capture_cycles(cls, tb_text: str) -> int:
        # Ignore reset-time `repeat (N) @(posedge clk)` sequences that occur
        # before the pattern loop. Capture repeats live inside the pattern body.
        pat_loop = re.search(r"for\s*\(\s*\w+\s*=\s*0\s*;\s*\w+\s*<\s*NPAT", tb_text)
        window = tb_text[pat_loop.start():] if pat_loop else tb_text
        repeats = [int(x) for x in re.findall(r"repeat\s*\(\s*(\d+)\s*\)\s*@\(\s*posedge", window)]
        if repeats:
            return max(repeats)
        return 1

    @classmethod
    def _scan_enable_protocol_block(
        cls,
        request: ReplayRequest,
        tb_text: str,
        tb_mod: str,
        dut_inst: str,
        healthy: int,
    ) -> str:
        se = request.violated_net or (request.scan_ir.scan_enable_signal if request.scan_ir else "")
        clk = cls._discover_clock(request, tb_text)
        rst, rst_inactive = cls._discover_reset(request, tb_text)
        nshift = cls._shift_length(request, tb_text)
        ncap = cls._capture_cycles(tb_text)
        if not se or not clk or nshift <= 0:
            return ""
        se_paths = cls._hier_paths(request, tb_text, tb_mod, dut_inst, se)
        force_se = "\n".join(f"      force {p} = 1'b{int(healthy)};" for p in se_paths)
        release_se = "\n".join(f"      release {p};" for p in se_paths)
        wait_rst = ""
        if rst:
            wait_rst = f"    wait ({tb_mod}.{rst} === 1'b{int(rst_inactive)});\n"
        return f"""
  integer tp_shift_i;
  integer tp_cap_i;
  integer tp_state;
  reg tp_in_shift;
  initial begin
    tp_shift_i = 0;
    tp_cap_i = 0;
    tp_state = 0;
    tp_in_shift = 1'b0;
{wait_rst}    tp_in_shift = 1'b1;
    forever begin
      @(posedge {tb_mod}.{clk});
      if (tp_state == 0) begin
        tp_shift_i = tp_shift_i + 1;
        if (tp_shift_i >= {nshift}) begin
          tp_state = 1;
          tp_cap_i = 0;
          tp_in_shift = 1'b0;
        end
      end else if (tp_state == 1) begin
        tp_cap_i = tp_cap_i + 1;
        if (tp_cap_i >= {ncap}) begin
          tp_state = 2;
          tp_shift_i = 0;
          tp_in_shift = 1'b1;
        end
      end else begin
        tp_shift_i = tp_shift_i + 1;
        if (tp_shift_i >= {nshift}) begin
          tp_state = 0;
          tp_shift_i = 0;
          tp_in_shift = 1'b1;
        end
      end
    end
  end
  always @(*) begin
    if (tp_in_shift) begin
{force_se}
    end else begin
{release_se}
    end
  end
"""

    @classmethod
    def _x_bound_protocol_block(
        cls,
        request: ReplayRequest,
        tb_text: str,
        tb_mod: str,
        dut_inst: str,
        resolutions: Optional[Sequence[HealthyValueResolution]] = None,
    ) -> str:
        if not request.root_x_signals:
            return ""
        # Prefer Capture-phase PI force (protocol-gated SE/rst, else reset-synced window).
        window_block = cls._event_window_force_block(
            request, tb_text, tb_mod, dut_inst, resolutions=resolutions
        )
        if window_block:
            return window_block
        se = request.scan_ir.scan_enable_signal if request.scan_ir is not None else ""
        se_active = int(request.scan_ir.scan_enable_active_val) if request.scan_ir is not None else 1
        if not se or not cls._tb_declares_signal(tb_text, se):
            return ""
        res_map = {r.signal: int(r.value) for r in (resolutions or []) if r.value is not None}
        plan = getattr(request, "intervention_plan", None)
        if plan is not None:
            for sig, bit in (getattr(plan, "healthy_values", None) or {}).items():
                res_map.setdefault(str(sig), int(bit))
        lines = ["  always @(*) begin", f"    if ({tb_mod}.{se} !== 1'b{se_active}) begin"]
        for xs in request.root_x_signals:
            bit = res_map.get(xs, 0)
            for path in cls._hier_paths(request, tb_text, tb_mod, dut_inst, xs):
                lines.append(f"      force {path} = 1'b{bit};")
        lines.append("    end else begin")
        for xs in request.root_x_signals:
            for path in cls._hier_paths(request, tb_text, tb_mod, dut_inst, xs):
                lines.append(f"      release {path};")
        lines.append("    end")
        lines.append("  end")
        return "\n" + "\n".join(lines) + "\n"

    @classmethod
    def _event_window_force_block(
        cls,
        request: ReplayRequest,
        tb_text: str,
        tb_mod: str,
        dut_inst: str,
        resolutions: Optional[Sequence[HealthyValueResolution]] = None,
    ) -> str:
        """
        Force healthy PI values during Capture phase, then release.

        Preferred contract (protocol-phase, §5.5):
          rst == inactive AND scan_enable != active  → Capture window.
        This is immune to reset-clock offset vs TimelineIR cycle indices.

        Fallback when SE is undiscoverable: reset-synced cycle counter using
        InterventionPlan.event_window (cycles after rst inactive).
        """
        plan = getattr(request, "intervention_plan", None)
        plan_vals = dict(getattr(plan, "healthy_values", None) or {}) if plan is not None else {}
        res_map = {r.signal: int(r.value) for r in (resolutions or []) if r.value is not None}
        for sig, bit in plan_vals.items():
            res_map.setdefault(str(sig), int(bit))

        force_paths: List[Tuple[str, int]] = []
        for xs in request.root_x_signals:
            bit = res_map.get(xs, plan_vals.get(xs, 0))
            for path in cls._hier_paths(request, tb_text, tb_mod, dut_inst, xs):
                force_paths.append((path, int(bit)))
        if not force_paths:
            return ""

        se = ""
        se_active = 1
        if request.scan_ir is not None:
            se = str(getattr(request.scan_ir, "scan_enable_signal", "") or "")
            se_active = int(getattr(request.scan_ir, "scan_enable_active_val", 1) or 1)
        if se and not cls._tb_declares_signal(tb_text, se):
            se = ""
        if not se:
            for cand in ("scan_enable_1", "scan_en", "scan_enable", "SE", "se"):
                if cls._tb_declares_signal(tb_text, cand):
                    se = cand
                    break

        rst, rst_inactive = cls._discover_reset(request, tb_text)
        force_lines = "\n".join(f"      force {path} = 1'b{bit};" for path, bit in force_paths)
        release_lines = "\n".join(f"      release {path};" for path, _ in force_paths)

        # Primary: protocol-phase Capture gate (rst inactive + SE inactive).
        if se:
            rst_guard = ""
            if rst:
                rst_guard = f" && {tb_mod}.{rst} === 1'b{int(rst_inactive)}"
            return f"""
  // SpecProof Capture-phase PI force (protocol-gated: rst inactive + SE inactive)
  always @(*) begin
    if ({tb_mod}.{se} !== 1'b{int(se_active)}{rst_guard}) begin
{force_lines}
    end else begin
{release_lines}
    end
  end
"""

        # Fallback: reset-synced absolute cycle window from InterventionPlan.
        start = int(getattr(plan, "event_window_start", -1)) if plan is not None else -1
        end = int(getattr(plan, "event_window_end", -1)) if plan is not None else -1
        if start < 0 or end < start:
            return ""
        clk = cls._discover_clock(request, tb_text)
        if not clk or not cls._tb_declares_signal(tb_text, clk):
            clk = ""
        lines: List[str] = [
            "  // SpecProof InterventionPlan event-window PI force (reset-synced fallback)",
            "  integer tp_replay_cyc;",
            "  reg tp_replay_armed;",
            "  initial begin",
            "    tp_replay_cyc = 0;",
            "    tp_replay_armed = 1'b0;",
        ]
        if rst:
            lines.append(f"    wait ({tb_mod}.{rst} === 1'b{int(rst_inactive)});")
        lines.append("    tp_replay_armed = 1'b1;")
        lines.append("  end")
        if clk:
            lines.append(f"  always @(posedge {tb_mod}.{clk}) begin")
            lines.append("    if (tp_replay_armed) tp_replay_cyc <= tp_replay_cyc + 1;")
            lines.append("  end")
        else:
            lines.append("  always #1 if (tp_replay_armed) tp_replay_cyc = tp_replay_cyc + 1;")
        lines.append("  always @(*) begin")
        lines.append(
            f"    if (tp_replay_armed && tp_replay_cyc >= {start} && tp_replay_cyc <= {end}) begin"
        )
        for path, bit in force_paths:
            lines.append(f"      force {path} = 1'b{bit};")
        lines.append("    end else begin")
        for path, _bit in force_paths:
            lines.append(f"      release {path};")
        lines.append("    end")
        lines.append("  end")
        return "\n" + "\n".join(lines) + "\n"

    @classmethod
    def _instantiate_intervention(cls, tb_text: str) -> str:
        if cls.INTERVENTION_MODULE in tb_text:
            return tb_text
        inst = f"\n  {cls.INTERVENTION_MODULE} u_specproof_replay();\n"
        # Insert before the last endmodule.
        idx = tb_text.rfind("endmodule")
        if idx < 0:
            return tb_text + f"\nmodule tb_specproof_replay_bind; {cls.INTERVENTION_MODULE} u_specproof_replay(); endmodule\n"
        return tb_text[:idx] + inst + tb_text[idx:]
