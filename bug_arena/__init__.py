"""
Engine 3: `bug_arena` — Reusable Production Bug Arena & Differential Oracle Judge.

Built on top of `dft_weaver` (Engine 1) and `pattern_forge` (Engine 2) to synthesize
realistic production-grade DFT failure dumps (`dump/ ⊥ truth/`) and audit `SpecProof`
(`engine.atpg`) across 6 orthogonal oracle dimensions.
"""

from bug_arena.blind_agent_arena import (
    AgentTrajectoryResult,
    AgenticToolLoopHarness,
    BlindRawDumpBundle,
    BlindRawDumpExporter,
    HeterogeneousArchetypeIPFactory,
    VerifierMutationGate,
)
from bug_arena.catalog import (
    BUILTIN_ARENA_SCENARIOS,
    PROD_ARENA_SCENARIOS,
    REAL_GATE_REPLAY_SCENARIOS,
    SEED_ARENA_SCENARIOS,
    SMOKE_ARENA_SCENARIOS,
    STRESS_ARENA_SCENARIOS,
    TIMING_ARENA_SCENARIOS,
    build_topology_preset,
    filter_scenarios,
    get_scenario_by_id,
    scenarios_for_tier,
)
from bug_arena.data_factory import (
    DifferentialCalibrationGate,
    FAULT_OP_REGISTRY,
    FaultOp,
    FaultOpPlugin,
    IsomorphicDataFactory,
    PERTURB_OP_REGISTRY,
    PerturbOp,
    PerturbOpPlugin,
    ProofLadderGenerator,
    ProofLadderResult,
    TargetSelector,
    UnifiedTargetResolver,
    register_fault_op,
    register_perturb_op,
)
from bug_arena.proof_scorecard import (
    ProofInvariantCheck,
    ProofOracleSuite,
    SpecProofScorecardGenerator,
)
from bug_arena.generator import ArenaCaseMaterializer
from bug_arena.metamorphic import MetamorphicOracle, MetamorphicVerdict
from bug_arena.scale_envelope import HybridScaleEnvelopeGenerator, ScaleEnvelopeArtifacts
from bug_arena.models import (
    ArenaScenarioSpec,
    ArenaSuiteReport,
    GroundTruthContract,
    MaterializedArenaCase,
    OracleDimensionCheck,
    OracleVerdict,
)
from bug_arena.oracle import OracleComparator
from bug_arena.pure_python_sim import PurePythonScanSimulator
from bug_arena.recursive_explorer import (
    ArenaRecursiveExplorer,
    ArenaShrinker,
    ExplorerSpecimen,
    SpecimenEvalResult,
)
from bug_arena.runner import ArenaSuiteRunner

__all__ = [
    "AgentTrajectoryResult",
    "AgenticToolLoopHarness",
    "ArenaCaseMaterializer",
    "ArenaRecursiveExplorer",
    "ArenaScenarioSpec",
    "ArenaShrinker",
    "ArenaSuiteReport",
    "ArenaSuiteRunner",
    "BUILTIN_ARENA_SCENARIOS",
    "BlindRawDumpBundle",
    "BlindRawDumpExporter",
    "DifferentialCalibrationGate",
    "ExplorerSpecimen",
    "FAULT_OP_REGISTRY",
    "FaultOp",
    "FaultOpPlugin",
    "HeterogeneousArchetypeIPFactory",
    "HybridScaleEnvelopeGenerator",
    "IsomorphicDataFactory",
    "PERTURB_OP_REGISTRY",
    "PerturbOp",
    "PerturbOpPlugin",
    "ProofInvariantCheck",
    "ProofLadderGenerator",
    "ProofLadderResult",
    "ProofOracleSuite",
    "ScaleEnvelopeArtifacts",
    "SpecProofScorecardGenerator",
    "TargetSelector",
    "UnifiedTargetResolver",
    "VerifierMutationGate",
    "register_fault_op",
    "register_perturb_op",
    "PROD_ARENA_SCENARIOS",
    "PurePythonScanSimulator",
    "REAL_GATE_REPLAY_SCENARIOS",
    "SEED_ARENA_SCENARIOS",
    "SMOKE_ARENA_SCENARIOS",
    "STRESS_ARENA_SCENARIOS",
    "SpecimenEvalResult",
    "TIMING_ARENA_SCENARIOS",
    "scenarios_for_tier",
    "GroundTruthContract",
    "MaterializedArenaCase",
    "MetamorphicOracle",
    "MetamorphicVerdict",
    "OracleComparator",
    "OracleDimensionCheck",
    "OracleVerdict",
    "build_topology_preset",
    "filter_scenarios",
    "get_scenario_by_id",
]
