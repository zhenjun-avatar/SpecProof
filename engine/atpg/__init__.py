"""
SpecProof™ Deterministic ATPG Scan Simulation Diagnosis Engine (`engine/atpg/`).

Exposes 5 composable, vendor-neutral deterministic primitives orchestrated by `ATPGController`
and the `specproof-atpg-debug` Agent Skill:
  - Primitive P1 (`ScanTopologyExtractor`): Automatic scan chain `SI -> Q` tracing & rule matching
  - Primitive P2 (`ShiftDivergenceLocator`): Spatio-temporal VCD vs. STIL shift/capture matrix diff
  - Primitive P3 (`ShiftPinConeSATSolver`): Control-cone proof after MBD localization
  - Primitive P3A-P3D/P8 (`LocalCircuitMBDSolver`): Complete cell check, multi-timeframe local model, MaxSAT abnormal-component localization, classification, alternative enumeration
  - Primitive P4 (`DualRailCaptureXTracer`): Dual-Rail `{0, 1, X}` SAT X-propagation & mismatch hunter
  - Primitive P5 (`EDTCompactorMaxSATSolver`): Minimum-cardinality MaxSAT EDT/XOR de-aliasing
"""

from engine.atpg.alternative_evidence_advisor import AlternativeEvidenceAdvisor
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.clock_timing_diag import ClockTimingDiagnoser
from engine.atpg.design_replay_engine import DesignReplayEngine
from engine.atpg.dual_rail_capture_x_tracer import DualRailCaptureXTracer
from engine.atpg.edt_compactor_maxsat import EDTCompactorMaxSATSolver
from engine.atpg.local_circuit_mbd import LocalCircuitMBDSolver
from engine.atpg.coverage_admission import CoverageAdmission
from engine.atpg.multi_pattern_joint_solver import MultiPatternJointSolver
from engine.atpg.partitioned_sat import PartitionedSatEngine
from engine.atpg.resource_budget import ResourceBudget, ResourceBudgetMonitor
from engine.atpg.sat_model_cache import IncrementalSatSession, SatModelCache
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator
from engine.atpg.shift_pin_cone_sat import ShiftPinConeSATSolver
from engine.atpg.simulator_adapters import get_simulator_adapter, list_simulator_status

__all__ = [
    "ATPGController",
    "ScanTopologyExtractor",
    "ShiftDivergenceLocator",
    "ShiftPinConeSATSolver",
    "LocalCircuitMBDSolver",
    "ClockTimingDiagnoser",
    "DualRailCaptureXTracer",
    "EDTCompactorMaxSATSolver",
    "MultiPatternJointSolver",
    "AlternativeEvidenceAdvisor",
    "DesignReplayEngine",
    "CoverageAdmission",
    "PartitionedSatEngine",
    "ResourceBudget",
    "ResourceBudgetMonitor",
    "SatModelCache",
    "IncrementalSatSession",
    "get_simulator_adapter",
    "list_simulator_status",
]
