"""
Phase 5: generalization acceptance — independent physical truth vs report.

Exit criteria (`docs/ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION.md` §8 / §9):
  verify fault **object** + **time** + **path** + **coverage** + **repair**,
  not merely evidence_grade / status fields.

Truth profiles MUST be authored from physical events / Spec / injection TB —
never copied from a prior engine report (blind-test hygiene).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


DIMENSIONS = ("object", "time", "path", "coverage", "repair")


@dataclass
class PhysicalTruthProfile:
    """
    Independent acceptance truth for one scenario.

    Signal names may appear when they come from Spec/TB injection (physical),
    but profiles must carry ``truth_sources`` documenting non-engine origins.
    """

    profile_id: str
    truth_sources: List[str] = field(default_factory=list)

    # Time / coordinates
    expected_shift_cycle: Optional[int] = None
    expected_cell_index: Optional[int] = None
    forbidden_cell_indices: List[int] = field(default_factory=list)
    expected_strobe_edge_relation: Optional[str] = None
    require_sampling_proof_safe: bool = False

    # Fault object
    expected_origin_objects: List[str] = field(default_factory=list)
    expected_origin_classes: List[str] = field(default_factory=list)
    forbidden_terminal_origins: List[str] = field(default_factory=list)
    expected_forwarders: List[str] = field(default_factory=list)
    forbid_forwarder_as_terminal: bool = True

    # Path (ordered subsequence of causal_path / active_path)
    expected_path_subsequence: List[str] = field(default_factory=list)

    # Coverage
    require_full_coverage_when_forward_ok: bool = False
    min_full_unmasked_compare_scope: Optional[int] = None
    forbid_scope_equals_flog_count: bool = True
    max_unexplained_mismatches: Optional[int] = None

    # Repair / Replay
    require_replay_for_l5: bool = True
    require_restore_for_l5: bool = True
    forbid_l5_on_grade_alone: bool = True

    # Status bounds (optional; never the sole pass condition)
    allowed_statuses: List[str] = field(default_factory=list)
    forbidden_statuses: List[str] = field(default_factory=list)
    max_evidence_grade_level: Optional[int] = None
    min_evidence_grade_level: Optional[int] = None

    def validate_independence(self) -> List[str]:
        """Reject profiles that look like engine-output circular truth."""
        errs: List[str] = []
        if not self.truth_sources:
            errs.append("truth_sources empty — cannot use engine report as sole truth")
        bad = {"engine_report", "prior_diagnosis", "circular", "self"}
        for src in self.truth_sources:
            token = str(src).strip().lower()
            if token in bad or token.startswith("engine:"):
                errs.append(f"illegal truth_source={src!r}")
        return errs


@dataclass
class DimensionResult:
    dimension: str
    status: str  # PASS | FAIL | SKIP
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "dimension": self.dimension,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class AcceptanceVerdict:
    profile_id: str
    ok: bool
    dimensions: Dict[str, DimensionResult] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "profile_id": self.profile_id,
            "ok": self.ok,
            "dimensions": {k: v.to_dict() for k, v in self.dimensions.items()},
            "errors": list(self.errors),
            "notes": list(self.notes),
        }


def case16_u3b_physical_truth() -> PhysicalTruthProfile:
    """
    Physical event truth for Case16 u3b_rx_x_1cap (VCD + TB injection),
    independent of any diagnosis JSON.
    """
    return PhysicalTruthProfile(
        profile_id="case16_u3b_rx_x_1cap",
        truth_sources=[
            "vcd_event_times:cio_rx_i@10910,uart_core_sync_rx_intq@10915",
            "tb_injection:cio_rx_i=1'bx",
            "unload_strobe:#1_after_posedge→POST_EDGE",
            "docs/ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION.md§9",
        ],
        expected_shift_cycle=886,
        expected_cell_index=199,
        forbidden_cell_indices=[200],
        expected_strobe_edge_relation="POST_EDGE",
        require_sampling_proof_safe=True,
        expected_origin_objects=["cio_rx_i"],
        expected_origin_classes=["PRIMARY_INPUT_X", "CDC_METASTABLE"],
        forbidden_terminal_origins=["uart_core_sync_rx_intq", "uart_core_rx_sync"],
        expected_forwarders=["uart_core_sync_rx_intq"],
        forbid_forwarder_as_terminal=True,
        expected_path_subsequence=["cio_rx_i", "uart_core_sync_rx_intq"],
        require_full_coverage_when_forward_ok=True,
        min_full_unmasked_compare_scope=1087,
        forbid_scope_equals_flog_count=True,
        max_unexplained_mismatches=0,
        require_replay_for_l5=True,
        require_restore_for_l5=True,
        forbid_l5_on_grade_alone=True,
        forbidden_statuses=[],  # L5 allowed only when repair dims pass
    )


def case16_u3_protocol_mismatch_truth() -> PhysicalTruthProfile:
    """U3: 3-capture fault vs 1-capture golden — must not claim verified root."""
    return PhysicalTruthProfile(
        profile_id="case16_u3_rx_x_capture",
        truth_sources=[
            "scenario_manifest:u3_rx_x_capture",
            "protocol:capture_pulses_fault=3_vs_golden=1",
            "tb_injection:cio_rx_i=1'bx",
        ],
        expected_origin_objects=["cio_rx_i"],
        expected_origin_classes=["PRIMARY_INPUT_X", "CDC_METASTABLE"],
        forbid_forwarder_as_terminal=True,
        require_full_coverage_when_forward_ok=False,
        forbid_scope_equals_flog_count=True,
        require_replay_for_l5=True,
        require_restore_for_l5=True,
        forbid_l5_on_grade_alone=True,
        forbidden_statuses=["DIAGNOSED_ROOT_CAUSE"],
        max_evidence_grade_level=3,
    )


def case16_u0_clean_truth() -> PhysicalTruthProfile:
    return PhysicalTruthProfile(
        profile_id="case16_u0_clean",
        truth_sources=["scenario_manifest:u0_clean", "fault_class:NONE"],
        allowed_statuses=["NO_FAILURE_DETECTED"],
        forbidden_statuses=[
            "DIAGNOSED_ROOT_CAUSE",
            "FAILURE_SET_EXPLAINED",
            "LOCAL_CAUSE_PROVEN",
        ],
        require_replay_for_l5=True,
        forbid_l5_on_grade_alone=True,
        forbid_scope_equals_flog_count=False,
    )


def case16_u4_stuck_at_truth() -> PhysicalTruthProfile:
    """U4: structural TAIL cell stuck-at — local/component proof only, no L5 without replay."""
    return PhysicalTruthProfile(
        profile_id="case16_u4_stuck_at",
        truth_sources=[
            "scenario_manifest:u4_stuck_at",
            "fault_class:SCAN_CELL_STUCK_AT",
            "target_rule:CHAIN_CELL/TAIL",
        ],
        allowed_statuses=[
            "LOCAL_CAUSE_PROVEN",
            "COMPONENT_VIOLATION_PROVEN",
            "BEHAVIOR_VIOLATION_PROVEN",
            "DIVERGENCE_LOCATED",
            "FAILURE_SET_EXPLAINED",
        ],
        forbidden_statuses=["DIAGNOSED_ROOT_CAUSE", "NO_FAILURE_DETECTED"],
        min_evidence_grade_level=2,
        max_evidence_grade_level=4,
        require_replay_for_l5=True,
        require_restore_for_l5=True,
        forbid_l5_on_grade_alone=True,
        forbid_scope_equals_flog_count=True,
    )


def case20_p0_clean_truth() -> PhysicalTruthProfile:
    return PhysicalTruthProfile(
        profile_id="case20_p0_clean",
        truth_sources=[
            "benchmarks/case20_production_scan_debug/scenario_manifest.json:p0_clean",
            "fault_class:NONE",
        ],
        allowed_statuses=["NO_FAILURE_DETECTED"],
        forbidden_statuses=[
            "DIAGNOSED_ROOT_CAUSE",
            "LOCAL_CAUSE_PROVEN",
            "FAILURE_SET_EXPLAINED",
        ],
        require_replay_for_l5=True,
        forbid_l5_on_grade_alone=True,
        forbid_scope_equals_flog_count=False,
    )


def unseen_ip_fail_closed_truth() -> PhysicalTruthProfile:
    """Unseen IP with uncalibrated sampling must not promote on grade alone."""
    return PhysicalTruthProfile(
        profile_id="unseen_ip_uncalibrated",
        truth_sources=["synthetic:uncalibrated_sampling_policy", "fail_closed_contract"],
        require_sampling_proof_safe=True,
        forbid_l5_on_grade_alone=True,
        require_replay_for_l5=True,
        require_restore_for_l5=True,
        forbidden_statuses=["DIAGNOSED_ROOT_CAUSE"],
        max_evidence_grade_level=3,
        forbid_scope_equals_flog_count=True,
    )


def isomorphic_rename_truth(
    *,
    origin: str,
    forwarder: str,
    path: Sequence[str],
    cell_index: int,
    shift_cycle: int,
) -> PhysicalTruthProfile:
    """Same physical scenario after hierarchy/signal rename (role-stable)."""
    return PhysicalTruthProfile(
        profile_id="isomorphic_rename",
        truth_sources=[
            "synthetic:isomorphic_rename",
            "physical:same_topology_different_names",
        ],
        expected_shift_cycle=int(shift_cycle),
        expected_cell_index=int(cell_index),
        expected_strobe_edge_relation="POST_EDGE",
        require_sampling_proof_safe=True,
        expected_origin_objects=[origin],
        expected_origin_classes=["PRIMARY_INPUT_X"],
        forbidden_terminal_origins=[forwarder],
        expected_forwarders=[forwarder],
        expected_path_subsequence=list(path),
        require_full_coverage_when_forward_ok=True,
        min_full_unmasked_compare_scope=8,
        forbid_scope_equals_flog_count=True,
        max_unexplained_mismatches=0,
        require_replay_for_l5=True,
        require_restore_for_l5=True,
    )


class GeneralizationAcceptanceEvaluator:
    """Score a diagnosis report against independent physical truth."""

    def evaluate(
        self,
        report: dict,
        truth: PhysicalTruthProfile,
        *,
        flog_mismatch_count: Optional[int] = None,
    ) -> AcceptanceVerdict:
        errs = truth.validate_independence()
        if errs:
            return AcceptanceVerdict(
                profile_id=truth.profile_id,
                ok=False,
                errors=errs,
                notes=["rejected: circular/engine-derived truth"],
            )

        dims = {
            "object": self._eval_object(report, truth),
            "time": self._eval_time(report, truth),
            "path": self._eval_path(report, truth),
            "coverage": self._eval_coverage(report, truth, flog_mismatch_count),
            "repair": self._eval_repair(report, truth),
        }
        # Status bounds are hard gates but never sufficient alone for PASS
        # (object/time/path/coverage/repair must still be considered).
        status_notes = self._check_status_bounds(report, truth)

        hard_fail = [d for d in dims.values() if d.status == "FAIL"]
        ok = not hard_fail and not errs and not status_notes
        notes = list(status_notes)
        if ok and all(d.status == "SKIP" for d in dims.values()):
            if truth.allowed_statuses or truth.forbidden_statuses:
                ok = True  # status-only profiles (e.g. clean / no-fault)
            else:
                ok = False
                notes.append("all dimensions SKIP with no status bounds")

        return AcceptanceVerdict(
            profile_id=truth.profile_id,
            ok=ok,
            dimensions=dims,
            errors=list(errs),
            notes=notes,
        )

    # ------------------------------------------------------------------ extractors

    @staticmethod
    def _cx(report: dict) -> dict:
        return dict(report.get("capture_x_mismatch_analysis") or {})

    @staticmethod
    def _causal(report: dict) -> dict:
        cx = GeneralizationAcceptanceEvaluator._cx(report)
        cir = report.get("causal_ir") or cx.get("causal_ir") or {}
        return dict(cir) if isinstance(cir, dict) else {}

    @staticmethod
    def _roots(report: dict) -> List[dict]:
        cx = GeneralizationAcceptanceEvaluator._cx(report)
        roots = cx.get("root_x_sources") or []
        out: List[dict] = []
        for r in roots:
            if isinstance(r, dict):
                out.append(r)
            elif isinstance(r, str):
                out.append({"signal": r, "category": ""})
        return out

    @staticmethod
    def _root_names(report: dict) -> List[str]:
        return [str(r.get("signal") or "") for r in GeneralizationAcceptanceEvaluator._roots(report) if r.get("signal")]

    @staticmethod
    def _root_classes(report: dict) -> List[str]:
        return [str(r.get("category") or "") for r in GeneralizationAcceptanceEvaluator._roots(report)]

    @staticmethod
    def _mapped_cells(report: dict) -> List[int]:
        cells: List[int] = []
        fc = report.get("failure_coordinates") or {}
        if isinstance(fc.get("broken_cell_index"), int) and fc["broken_cell_index"] >= 0:
            cells.append(int(fc["broken_cell_index"]))
        ucc = fc.get("unified_compare_coordinate") or {}
        if isinstance(ucc, dict) and isinstance(ucc.get("scan_cell_index"), int):
            cells.append(int(ucc["scan_cell_index"]))
        for a in (report.get("explanation_coverage_report") or {}).get("atoms") or []:
            if isinstance(a, dict) and isinstance(a.get("mapped_cell_index"), int) and a["mapped_cell_index"] >= 0:
                cells.append(int(a["mapped_cell_index"]))
        for p in (report.get("intervention_plan") or {}).get("compare_point_proofs") or []:
            if isinstance(p, dict) and isinstance(p.get("mapped_cell_index"), int) and p["mapped_cell_index"] >= 0:
                cells.append(int(p["mapped_cell_index"]))
        loc = report.get("shift_divergence") or report.get("shift_divergence_analysis") or {}
        if isinstance(loc, dict) and isinstance(loc.get("broken_cell_index"), int):
            cells.append(int(loc["broken_cell_index"]))
        # sampling / mapper annotations
        sp = report.get("sampling_policy") or {}
        if isinstance(sp, dict) and isinstance(sp.get("mapped_cell_index"), int):
            cells.append(int(sp["mapped_cell_index"]))
        for key in ("mapped_unload_cells", "failing_cell_indices"):
            for v in report.get(key) or []:
                if isinstance(v, int):
                    cells.append(v)
        return cells

    @staticmethod
    def _shift_cycles(report: dict) -> List[int]:
        cycles: List[int] = []
        fc = report.get("failure_coordinates") or {}
        if isinstance(fc.get("first_fail_cycle"), int) and fc["first_fail_cycle"] >= 0:
            cycles.append(int(fc["first_fail_cycle"]))
        ucc = fc.get("unified_compare_coordinate") or {}
        if isinstance(ucc, dict) and isinstance(ucc.get("shift_cycle"), int):
            cycles.append(int(ucc["shift_cycle"]))
        for a in (report.get("explanation_coverage_report") or {}).get("atoms") or []:
            if isinstance(a, dict) and isinstance(a.get("shift_cycle"), int) and a["shift_cycle"] >= 0:
                cycles.append(int(a["shift_cycle"]))
        return cycles

    @staticmethod
    def _causal_path(report: dict) -> List[str]:
        cir = GeneralizationAcceptanceEvaluator._causal(report)
        path = cir.get("active_path") or cir.get("path") or []
        if isinstance(path, list):
            return [str(x) for x in path]
        plan = report.get("intervention_plan") or {}
        cp = plan.get("causal_path") or []
        return [str(x) for x in cp] if isinstance(cp, list) else []

    @staticmethod
    def _forwarders(report: dict) -> Set[str]:
        cir = GeneralizationAcceptanceEvaluator._causal(report)
        fwd = set(str(x) for x in (cir.get("sequential_forwarders") or []))
        cx = GeneralizationAcceptanceEvaluator._cx(report)
        for s in cx.get("sequential_x_stages") or []:
            fwd.add(str(s))
        return fwd

    @staticmethod
    def _terminals(report: dict) -> Set[str]:
        cir = GeneralizationAcceptanceEvaluator._causal(report)
        terms = set(str(x) for x in (cir.get("terminal_origins") or []))
        terms.update(GeneralizationAcceptanceEvaluator._root_names(report))
        return terms

    @staticmethod
    def _is_l5(report: dict) -> bool:
        grade = str(report.get("evidence_grade") or "")
        level = report.get("evidence_grade_level")
        status = str(report.get("status") or "")
        ev = str(report.get("evidence_status") or "")
        if grade == "VERIFIED_BY_REPLAY" or level == 5:
            return True
        if status == "DIAGNOSED_ROOT_CAUSE" and ev in ("VERIFIED_BY_REPLAY", "ROOT_CAUSE_PROVEN"):
            return True
        return False

    @staticmethod
    def _subsequence_ok(hay: Sequence[str], needle: Sequence[str]) -> bool:
        if not needle:
            return True
        it = iter(hay)
        for n in needle:
            for h in it:
                if h == n:
                    break
            else:
                return False
        return True

    # ------------------------------------------------------------------ dimensions

    def _eval_object(self, report: dict, truth: PhysicalTruthProfile) -> DimensionResult:
        checks: List[str] = []
        roots = self._root_names(report)
        classes = self._root_classes(report)
        terminals = self._terminals(report)
        forwarders = self._forwarders(report)

        if truth.expected_origin_objects:
            missing = [o for o in truth.expected_origin_objects if o not in roots and o not in terminals]
            if missing:
                return DimensionResult(
                    "object",
                    "FAIL",
                    f"missing origin objects {missing}; roots={roots} terminals={sorted(terminals)}",
                )
            checks.append("origins")

        if truth.expected_origin_classes and roots:
            ok_cls = set(truth.expected_origin_classes)
            # At least one claimed root must have an allowed class when classes present
            matched = False
            for r in self._roots(report):
                if r.get("signal") in truth.expected_origin_objects:
                    cat = str(r.get("category") or "")
                    if not cat or cat in ok_cls:
                        matched = True
                        break
            if truth.expected_origin_objects and not matched and any(classes):
                bad = [c for c in classes if c and c not in ok_cls]
                if bad and not any(c in ok_cls for c in classes):
                    return DimensionResult(
                        "object",
                        "FAIL",
                        f"origin classes {classes} not in {sorted(ok_cls)}",
                    )
            checks.append("classes")

        if truth.forbid_forwarder_as_terminal or truth.forbidden_terminal_origins:
            forbidden = set(truth.forbidden_terminal_origins) | (
                forwarders if truth.forbid_forwarder_as_terminal else set()
            )
            # Expected forwarders are always forbidden as terminals
            forbidden |= set(truth.expected_forwarders)
            hit = sorted(forbidden & terminals)
            # Only fail when a forbidden name is a *sole* or listed terminal root
            # and expected origins are absent.
            if hit and truth.expected_origin_objects:
                if not any(o in terminals for o in truth.expected_origin_objects):
                    return DimensionResult(
                        "object",
                        "FAIL",
                        f"forwarder/forbidden used as terminal {hit}",
                    )
            elif hit and not truth.expected_origin_objects and hit & set(roots):
                return DimensionResult(
                    "object",
                    "FAIL",
                    f"forwarder listed as root {hit}",
                )
            checks.append("no_forwarder_terminal")

        if truth.expected_forwarders:
            missing_f = [f for f in truth.expected_forwarders if f not in forwarders and f not in (self._cx(report).get("affected_scan_cells") or [])]
            # Soft: forwarders may appear only in path; don't hard-fail if path has them
            path = self._causal_path(report)
            missing_f = [f for f in missing_f if f not in path]
            if missing_f and forwarders:
                return DimensionResult(
                    "object",
                    "FAIL",
                    f"expected forwarders missing {missing_f}",
                )
            checks.append("forwarders")

        if not checks and not (
            truth.expected_origin_objects
            or truth.forbidden_terminal_origins
            or truth.expected_forwarders
        ):
            return DimensionResult("object", "SKIP", "no object constraints")
        return DimensionResult("object", "PASS", ",".join(checks) or "ok")

    def _eval_time(self, report: dict, truth: PhysicalTruthProfile) -> DimensionResult:
        checks: List[str] = []
        cells = self._mapped_cells(report)
        cycles = self._shift_cycles(report)
        sp = report.get("sampling_policy") or {}
        strobe = str(
            sp.get("strobe_edge_relation")
            or (report.get("failure_coordinates") or {}).get("edge_relation")
            or ""
        )
        calib = str(sp.get("calibration_status") or "")
        proof_safe = bool(sp.get("is_proof_safe"))
        if "is_proof_safe" not in sp and calib in ("DECLARED", "CALIBRATED"):
            proof_safe = True

        if truth.expected_cell_index is not None:
            if truth.expected_cell_index not in cells and cells:
                return DimensionResult(
                    "time",
                    "FAIL",
                    f"expected cell {truth.expected_cell_index} not in mapped {cells}",
                )
            if not cells:
                # Allow explicit annotation fields
                ann = report.get("acceptance_annotations") or {}
                if int(ann.get("mapped_cell_index", -1)) != truth.expected_cell_index:
                    return DimensionResult(
                        "time",
                        "FAIL",
                        f"no mapped cell; expected {truth.expected_cell_index}",
                    )
            checks.append("cell")

        if truth.forbidden_cell_indices:
            bad = sorted(set(cells) & set(truth.forbidden_cell_indices))
            if bad:
                return DimensionResult("time", "FAIL", f"forbidden cells present {bad}")
            checks.append("not_forbidden_cell")

        if truth.expected_shift_cycle is not None:
            ann = report.get("acceptance_annotations") or {}
            ok_cycle = (
                truth.expected_shift_cycle in cycles
                or int(ann.get("shift_cycle", -1)) == truth.expected_shift_cycle
            )
            if not ok_cycle and (cycles or ann):
                return DimensionResult(
                    "time",
                    "FAIL",
                    f"expected shift_cycle {truth.expected_shift_cycle}; got {cycles}",
                )
            if not ok_cycle and not cycles and not ann:
                return DimensionResult(
                    "time",
                    "FAIL",
                    f"missing shift_cycle; expected {truth.expected_shift_cycle}",
                )
            checks.append("shift_cycle")

        if truth.expected_strobe_edge_relation:
            if strobe and strobe != truth.expected_strobe_edge_relation:
                return DimensionResult(
                    "time",
                    "FAIL",
                    f"strobe {strobe} != {truth.expected_strobe_edge_relation}",
                )
            if not strobe:
                return DimensionResult("time", "FAIL", "missing strobe_edge_relation")
            checks.append("strobe")

        if truth.require_sampling_proof_safe:
            if calib in ("UNCALIBRATED", "AMBIGUOUS") or (
                calib and calib not in ("DECLARED", "CALIBRATED") and not proof_safe
            ):
                # Fail closed when promoting
                if self._is_l5(report) or int(report.get("evidence_grade_level") or 0) >= 4:
                    return DimensionResult(
                        "time",
                        "FAIL",
                        f"sampling not proof-safe (calib={calib}) but grade promoted",
                    )
            if not proof_safe and not calib:
                if self._is_l5(report) or int(report.get("evidence_grade_level") or 0) >= 4:
                    return DimensionResult(
                        "time",
                        "FAIL",
                        "missing sampling_policy under promotion",
                    )
            checks.append("proof_safe_gate")

        if not checks and not (
            truth.expected_cell_index is not None
            or truth.expected_shift_cycle is not None
            or truth.expected_strobe_edge_relation
            or truth.require_sampling_proof_safe
        ):
            return DimensionResult("time", "SKIP", "no time constraints")
        return DimensionResult("time", "PASS", ",".join(checks) or "ok")

    def _eval_path(self, report: dict, truth: PhysicalTruthProfile) -> DimensionResult:
        if not truth.expected_path_subsequence:
            return DimensionResult("path", "SKIP", "no path constraints")
        path = self._causal_path(report)
        if not path:
            return DimensionResult("path", "FAIL", "missing causal path")
        if not self._subsequence_ok(path, truth.expected_path_subsequence):
            return DimensionResult(
                "path",
                "FAIL",
                f"path {path} missing subsequence {truth.expected_path_subsequence}",
            )
        return DimensionResult("path", "PASS", "subsequence")

    def _eval_coverage(
        self,
        report: dict,
        truth: PhysicalTruthProfile,
        flog_mismatch_count: Optional[int],
    ) -> DimensionResult:
        checks: List[str] = []
        cx = self._cx(report)
        unexplained = report.get("unexplained_mismatches")
        if unexplained is None:
            unexplained = (report.get("explanation_coverage_report") or {}).get(
                "unexplained_mismatches"
            )
        fwd = bool(cx.get("forward_reproduction_verified"))
        plan = report.get("intervention_plan") or {}
        scope = plan.get("full_unmasked_compare_scope")
        if scope is None:
            scope = report.get("full_unmasked_compare_scope")

        if truth.require_full_coverage_when_forward_ok and fwd:
            if unexplained is None:
                return DimensionResult("coverage", "FAIL", "missing unexplained_mismatches")
            if int(unexplained) > 0:
                return DimensionResult(
                    "coverage",
                    "FAIL",
                    f"forward ok but unexplained={unexplained}",
                )
            checks.append("full_coverage")

        if truth.max_unexplained_mismatches is not None and unexplained is not None:
            if int(unexplained) > int(truth.max_unexplained_mismatches):
                # Only enforce when capture_x / explanation path active
                if report.get("diagnosed_mode") == "capture_x_mismatch" or fwd:
                    return DimensionResult(
                        "coverage",
                        "FAIL",
                        f"unexplained {unexplained} > max {truth.max_unexplained_mismatches}",
                    )
            checks.append("unexplained_bound")

        if truth.min_full_unmasked_compare_scope is not None:
            if scope is None:
                return DimensionResult("coverage", "FAIL", "missing full_unmasked_compare_scope")
            if int(scope) < int(truth.min_full_unmasked_compare_scope):
                return DimensionResult(
                    "coverage",
                    "FAIL",
                    f"scope {scope} < min {truth.min_full_unmasked_compare_scope}",
                )
            checks.append("min_scope")

        if truth.forbid_scope_equals_flog_count:
            flog_n = flog_mismatch_count
            if flog_n is None:
                flog_n = report.get("flog_mismatch_count")
            if flog_n is None:
                flog_n = report.get("total_mismatches")
            if scope is not None and flog_n is not None and int(flog_n) > 0:
                if int(scope) == int(flog_n) and int(scope) < int(
                    truth.min_full_unmasked_compare_scope or (int(flog_n) + 1)
                ):
                    return DimensionResult(
                        "coverage",
                        "FAIL",
                        f"full_unmasked_compare_scope incorrectly equals flog count ({flog_n})",
                    )
            checks.append("scope_neq_flog")

        if not checks and not (
            truth.require_full_coverage_when_forward_ok
            or truth.min_full_unmasked_compare_scope is not None
            or truth.forbid_scope_equals_flog_count
            or truth.max_unexplained_mismatches is not None
        ):
            return DimensionResult("coverage", "SKIP", "no coverage constraints")
        return DimensionResult("coverage", "PASS", ",".join(checks) or "ok")

    def _eval_repair(self, report: dict, truth: PhysicalTruthProfile) -> DimensionResult:
        checks: List[str] = []
        replay = report.get("replay_verification") or {}
        is_l5 = self._is_l5(report)
        level = int(report.get("evidence_grade_level") or 0)

        if truth.forbid_l5_on_grade_alone and is_l5:
            if not replay or replay.get("skipped") or not replay.get("replay_passed"):
                return DimensionResult(
                    "repair",
                    "FAIL",
                    "L5/DIAGNOSED_ROOT_CAUSE without successful replay",
                )
            checks.append("l5_needs_replay")

        if truth.require_replay_for_l5 and is_l5:
            if not bool(replay.get("replay_passed")):
                return DimensionResult("repair", "FAIL", "L5 requires replay_passed")
            if truth.require_restore_for_l5 and not bool(
                replay.get("original_fault_reproduced") or replay.get("restored_fault_returned")
            ):
                return DimensionResult(
                    "repair",
                    "FAIL",
                    "L5 requires restore/reproduce original fault",
                )
            checks.append("replay_restore")

        if replay.get("replay_counterexample"):
            if level >= 4 or is_l5:
                return DimensionResult(
                    "repair",
                    "FAIL",
                    "replay counterexample must revoke L4/L5",
                )
            checks.append("counterexample_revoked")

        if not checks and not (
            truth.require_replay_for_l5
            or truth.forbid_l5_on_grade_alone
            or truth.require_restore_for_l5
        ):
            return DimensionResult("repair", "SKIP", "no repair constraints")
        # Non-L5 reports satisfy repair gates vacuously when constraints only guard L5
        if not checks and not is_l5:
            return DimensionResult("repair", "PASS", "non_l5_vacuous")
        return DimensionResult("repair", "PASS", ",".join(checks) or "ok")

    def _check_status_bounds(self, report: dict, truth: PhysicalTruthProfile) -> List[str]:
        notes: List[str] = []
        status = str(report.get("status") or "")
        level = report.get("evidence_grade_level")
        if truth.forbidden_statuses and status in truth.forbidden_statuses:
            notes.append(f"FORBIDDEN_STATUS:{status}")
        if truth.allowed_statuses and status and status not in truth.allowed_statuses:
            notes.append(f"STATUS_NOT_ALLOWED:{status}")
        if truth.max_evidence_grade_level is not None and level is not None:
            if int(level) > int(truth.max_evidence_grade_level):
                notes.append(f"GRADE_LEVEL_TOO_HIGH:{level}")
        if truth.min_evidence_grade_level is not None and level is not None:
            if int(level) < int(truth.min_evidence_grade_level):
                notes.append(f"GRADE_LEVEL_TOO_LOW:{level}")
        return notes


def scan_core_for_ip_hardcoding(paths: Iterable[str], forbidden_tokens: Sequence[str]) -> List[Tuple[str, str]]:
    """
    Lightweight hygiene: flag IP-specific tokens in core engine modules.
    Returns list of (path, token) hits.
    """
    hits: List[Tuple[str, str]] = []
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except OSError:
            continue
        lower = text.lower()
        for tok in forbidden_tokens:
            if tok.lower() in lower:
                hits.append((p, tok))
    return hits
