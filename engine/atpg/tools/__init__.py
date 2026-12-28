"""
Plane 2: Stateless Deterministic Proof Kernel Tools (`engine/atpg/tools/`).

Exposes 8 pure, JSON-in / JSON-out deterministic functions (`F1..F8`) that an
Agent/LLM can invoke independently or compose dynamically while preserving
SpecProof's strict Zero-Hallucination & Evidence-Grade invariants.
"""

from engine.atpg.tools.kernel_tools import (
    ToolResponse,
    evaluate_dft_shell_stack,
    get_agent_tool_schemas,
    inspect_raw_artifacts,
    locate_first_divergence,
    plan_minimal_recapture_signals,
    prove_local_coi_sat,
    seal_evidence_grade_certificate,
    solve_joint_coverage_maxsat,
    verify_spec_and_admission,
)

__all__ = [
    "ToolResponse",
    "evaluate_dft_shell_stack",
    "get_agent_tool_schemas",
    "inspect_raw_artifacts",
    "locate_first_divergence",
    "plan_minimal_recapture_signals",
    "prove_local_coi_sat",
    "seal_evidence_grade_certificate",
    "solve_joint_coverage_maxsat",
    "verify_spec_and_admission",
]
