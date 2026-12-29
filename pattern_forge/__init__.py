"""
Engine 2: `pattern_forge` — Standalone Pattern Generation, Protocol Lifting & Multi-Format Compiler.

Decoupled from `dft_weaver` (Engine 1) and `engine.atpg` (SpecProof Diagnosis).
Consumes any compliant DFT netlist + `atpg_scan_spec.json` handoff bundle, solves K-Frame
test cubes, lifts them through the outer DFT shell hierarchy via GF(2) state-space algebra,
emits synchronized STIL/WGL/TB artifacts, and verifies algebraic round-trip & U0 simulation.
"""

from pattern_forge.emitters import MultiFormatPatternEmitter
from pattern_forge.combinational_model import CombinationalCaptureModel, CombinationalExprParser
from pattern_forge.fault_model import enumerate_faults_for_frames
from pattern_forge.generators import CoreCubeGeneratorEngine, KleeneCoreSimulator
from pattern_forge.gf2_solver import GF2StateSpaceSolver
from pattern_forge.ir import (
    ATPGCoverageSummary,
    ATPGFaultSite,
    CoreTestCube,
    DynamicFaultStimulusSpec,
    LiftedPatternWave,
    PatternForgeArtifacts,
    WaveTableIR,
)
from pattern_forge.miter_atpg import Z3MiterSATATPG
from pattern_forge.lifters import ProtocolLifterPipeline
from pattern_forge.verifier import AlgebraicRoundtripReport, PatternForgeEngine

__all__ = [
    "ATPGCoverageSummary",
    "ATPGFaultSite",
    "AlgebraicRoundtripReport",
    "CombinationalCaptureModel",
    "CombinationalExprParser",
    "CoreCubeGeneratorEngine",
    "CoreTestCube",
    "DynamicFaultStimulusSpec",
    "GF2StateSpaceSolver",
    "KleeneCoreSimulator",
    "LiftedPatternWave",
    "MultiFormatPatternEmitter",
    "PatternForgeArtifacts",
    "PatternForgeEngine",
    "ProtocolLifterPipeline",
    "WaveTableIR",
    "Z3MiterSATATPG",
    "enumerate_faults_for_frames",
]
