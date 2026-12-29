"""
Core Data Contracts for Engine 3: `bug_arena` (`bug_arena/models.py`).

Defines the three-dimensional compositional scenario model (`D x F x P`),
the sealed `GroundTruthContract` stored under `case_<id>/truth/ground_truth.json`,
and the 6-dimensional `OracleVerdict` produced by `OracleComparator`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple


@dataclass
class GroundTruthContract:
    """
    Sealed ground-truth specification written ONLY to `case_<id>/truth/ground_truth.json`.
    Never exposed to `SpecProof` during diagnosis.
    """

    scenario_id: str
    description: str
    topology_preset: str
    fault_injector_id: str
    perturbation_id: str
    expect_zero_failure: bool = False
    expected_admission_passed: bool = True
    # Inclusive `(min_grade_level, max_grade_level)` in 0..5
    expected_grade_range: Tuple[int, int] = (1, 5)
    expected_diagnosed_modes: List[str] = field(default_factory=list)
    true_root_cause_signals: List[str] = field(default_factory=list)
    true_fault_chains: List[str] = field(default_factory=list)
    true_boundary_violation_kind: str = ""
    true_boundary_violated_net: str = ""
    required_recapture_signals: List[str] = field(default_factory=list)
    supports_pass2_recapture: bool = False
    pass2_expected_grade_range: Tuple[int, int] = (2, 5)
    require_all_fault_chains: bool = False
    require_all_root_cause_signals: bool = False
    expect_replay_verified: bool = False

    def to_dict(self) -> Dict[str, object]:
        return {
            "scenario_id": self.scenario_id,
            "description": self.description,
            "topology_preset": self.topology_preset,
            "fault_injector_id": self.fault_injector_id,
            "perturbation_id": self.perturbation_id,
            "expect_zero_failure": self.expect_zero_failure,
            "expected_admission_passed": self.expected_admission_passed,
            "expected_grade_range": list(self.expected_grade_range),
            "expected_diagnosed_modes": list(self.expected_diagnosed_modes),
            "true_root_cause_signals": list(self.true_root_cause_signals),
            "true_fault_chains": list(self.true_fault_chains),
            "true_boundary_violation_kind": self.true_boundary_violation_kind,
            "true_boundary_violated_net": self.true_boundary_violated_net,
            "required_recapture_signals": list(self.required_recapture_signals),
            "supports_pass2_recapture": self.supports_pass2_recapture,
            "pass2_expected_grade_range": list(self.pass2_expected_grade_range),
            "require_all_fault_chains": self.require_all_fault_chains,
            "require_all_root_cause_signals": self.require_all_root_cause_signals,
            "expect_replay_verified": self.expect_replay_verified,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "GroundTruthContract":
        gr = list(data.get("expected_grade_range") or [1, 5])  # type: ignore[arg-type]
        p2_gr = list(data.get("pass2_expected_grade_range") or [2, 5])  # type: ignore[arg-type]
        return cls(
            scenario_id=str(data["scenario_id"]),
            description=str(data.get("description", "")),
            topology_preset=str(data.get("topology_preset", "")),
            fault_injector_id=str(data.get("fault_injector_id", "")),
            perturbation_id=str(data.get("perturbation_id", "")),
            expect_zero_failure=bool(data.get("expect_zero_failure", False)),
            expected_admission_passed=bool(data.get("expected_admission_passed", True)),
            expected_grade_range=(int(gr[0]), int(gr[1])),
            expected_diagnosed_modes=[str(x) for x in (data.get("expected_diagnosed_modes") or [])],  # type: ignore[union-attr]
            true_root_cause_signals=[str(x) for x in (data.get("true_root_cause_signals") or [])],  # type: ignore[union-attr]
            true_fault_chains=[str(x) for x in (data.get("true_fault_chains") or [])],  # type: ignore[union-attr]
            true_boundary_violation_kind=str(data.get("true_boundary_violation_kind", "")),
            true_boundary_violated_net=str(data.get("true_boundary_violated_net", "")),
            required_recapture_signals=[str(x) for x in (data.get("required_recapture_signals") or [])],  # type: ignore[union-attr]
            supports_pass2_recapture=bool(data.get("supports_pass2_recapture", False)),
            pass2_expected_grade_range=(int(p2_gr[0]), int(p2_gr[1])),
            require_all_fault_chains=bool(data.get("require_all_fault_chains", False)),
            require_all_root_cause_signals=bool(data.get("require_all_root_cause_signals", False)),
            expect_replay_verified=bool(data.get("expect_replay_verified", False)),
        )


@dataclass
class ArenaScenarioSpec:
    """Declarative `D x F x P` recipe for a reusable Bug Arena scenario."""

    scenario_id: str
    description: str
    topology_preset: str
    fault_injector_id: str
    perturbation_id: str = "CLEAN_FULL"
    tags: List[str] = field(default_factory=list)
    injector_params: Dict[str, object] = field(default_factory=dict)
    perturbation_params: Dict[str, object] = field(default_factory=dict)
    time_frames: int = 1
    verify_replay: bool = False


@dataclass
class MaterializedArenaCase:
    """Physical directory layout for a materialized Bug Arena case (`dump/ ⊥ truth/`)."""

    scenario_id: str
    case_root: Path
    dump_dir: Path
    truth_dir: Path
    bundle_json_path: Path
    ground_truth_path: Path
    ground_truth: GroundTruthContract
    pass2_dump_dir: Optional[Path] = None
    pass2_bundle_json_path: Optional[Path] = None


@dataclass
class OracleDimensionCheck:
    dimension_id: str
    passed: bool
    expected: str
    observed: str
    failure_tag: str = ""  # e.g. "OVER_CLAIMED_GRADE", "ROOT_CAUSE_MISS", "RECAPTURE_SIGNAL_MISSING"
    detail: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "dimension_id": self.dimension_id,
            "passed": self.passed,
            "expected": self.expected,
            "observed": self.observed,
            "failure_tag": self.failure_tag,
            "detail": self.detail,
        }


@dataclass
class OracleVerdict:
    """6-dimensional audit result comparing SpecProof diagnosis output against `GroundTruthContract`."""

    scenario_id: str
    passed: bool
    observed_status: str
    observed_grade: str
    observed_grade_level: int
    observed_mode: str
    checks: List[OracleDimensionCheck] = field(default_factory=list)
    failure_tags: List[str] = field(default_factory=list)
    pass2_verdict: Optional["OracleVerdict"] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "scenario_id": self.scenario_id,
            "passed": self.passed,
            "observed_status": self.observed_status,
            "observed_grade": self.observed_grade,
            "observed_grade_level": self.observed_grade_level,
            "observed_mode": self.observed_mode,
            "failure_tags": list(self.failure_tags),
            "checks": [c.to_dict() for c in self.checks],
            "pass2_verdict": self.pass2_verdict.to_dict() if self.pass2_verdict else None,
        }


@dataclass
class ArenaSuiteReport:
    total_scenarios: int
    passed_scenarios: int
    failed_scenarios: int
    verdicts: List[OracleVerdict] = field(default_factory=list)
    caught_engine_bugs: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "total_scenarios": self.total_scenarios,
            "passed_scenarios": self.passed_scenarios,
            "failed_scenarios": self.failed_scenarios,
            "all_passed": self.failed_scenarios == 0,
            "caught_engine_bugs": list(self.caught_engine_bugs),
            "verdicts": [v.to_dict() for v in self.verdicts],
        }
