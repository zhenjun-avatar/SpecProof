"""
Phase 3: InterventionPlan — verified causal experiment contract for Replay.

Replay must consume this plan, not a bare signal list
(`docs/ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION.md` §5.5).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from frontend_passes.atpg_format_adapters import CanonicalScanIR


@dataclass
class ComparePointProof:
    """Per-mismatch causal proof record (Phase 3 §5.4)."""

    failure_id: str
    pattern_id: str = ""
    chain_or_channel: str = ""
    shift_cycle: int = -1
    mapped_rtl_signal: str = ""
    mapped_cell_index: int = -1
    time_frame: int = -1
    candidate_id: str = ""
    origin_object: str = ""
    origin_class: str = ""
    forward_ok: bool = False
    counterfactual_ok: bool = False
    pollutes_pass_points: bool = False
    status: str = "UNPROVEN"  # UNPROVEN | CLAIMED | PROVEN | REFUTED
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "failure_id": self.failure_id,
            "pattern_id": self.pattern_id,
            "chain_or_channel": self.chain_or_channel,
            "shift_cycle": self.shift_cycle,
            "mapped_rtl_signal": self.mapped_rtl_signal,
            "mapped_cell_index": self.mapped_cell_index,
            "time_frame": self.time_frame,
            "candidate_id": self.candidate_id,
            "origin_object": self.origin_object,
            "origin_class": self.origin_class,
            "forward_ok": self.forward_ok,
            "counterfactual_ok": self.counterfactual_ok,
            "pollutes_pass_points": self.pollutes_pass_points,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class InterventionPlan:
    """
    Closed-loop Replay experiment contract.

    full_unmasked_compare_scope is the TB unload compare budget (N_cells × NPAT),
    NOT the flog failure count.
    """

    plan_id: str
    diagnosed_mode: str
    target_type: str  # PRIMARY_INPUT | SCAN_CELL_Q | CLOCK | RESET | EDT_MASK | OTHER
    target_objects: List[str] = field(default_factory=list)
    mechanism: str = ""
    event_window_start: int = -1
    event_window_end: int = -1
    healthy_values: Dict[str, int] = field(default_factory=dict)
    healthy_value_sources: Dict[str, str] = field(default_factory=dict)
    invariants: List[str] = field(default_factory=list)
    must_clear_failure_ids: List[str] = field(default_factory=list)
    must_not_introduce_failure_ids: List[str] = field(default_factory=list)
    full_unmasked_compare_scope: int = 0
    expected_pattern_count: int = 1
    masked_compare_keys: List[Tuple[str, str, int, int]] = field(default_factory=list)
    compare_point_proofs: List[ComparePointProof] = field(default_factory=list)
    causal_path: List[str] = field(default_factory=list)
    dft_boundary_violation: Optional[Dict[str, object]] = None
    status: str = "DRAFT"  # DRAFT | READY | EXECUTED | REFUTED | INSUFFICIENT
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "plan_id": self.plan_id,
            "diagnosed_mode": self.diagnosed_mode,
            "target_type": self.target_type,
            "target_objects": list(self.target_objects),
            "mechanism": self.mechanism,
            "event_window_start": self.event_window_start,
            "event_window_end": self.event_window_end,
            "healthy_values": dict(self.healthy_values),
            "healthy_value_sources": dict(self.healthy_value_sources),
            "invariants": list(self.invariants),
            "must_clear_failure_ids": list(self.must_clear_failure_ids),
            "must_not_introduce_failure_ids": list(self.must_not_introduce_failure_ids),
            "full_unmasked_compare_scope": self.full_unmasked_compare_scope,
            "expected_pattern_count": self.expected_pattern_count,
            "masked_compare_keys": [list(k) for k in self.masked_compare_keys],
            "compare_point_proofs": [p.to_dict() for p in self.compare_point_proofs],
            "causal_path": list(self.causal_path),
            "dft_boundary_violation": dict(self.dft_boundary_violation) if self.dft_boundary_violation else None,
            "status": self.status,
            "detail": self.detail,
        }

    @property
    def is_replay_ready(self) -> bool:
        return (
            self.status in ("READY", "EXECUTED")
            and bool(self.target_objects)
            and self.full_unmasked_compare_scope > 0
        )


def scan_unload_compare_scope(
    scan_ir: Optional[CanonicalScanIR],
    *,
    pattern_count: int = 1,
    tb_shift_length: Optional[int] = None,
) -> int:
    """
    Full unmasked unload compare budget.

    Prefer TB `N` (shift length) when present; else max non-compressed chain length.
    """
    n_pat = max(1, int(pattern_count or 1))
    if tb_shift_length is not None and int(tb_shift_length) > 0:
        return int(tb_shift_length) * n_pat
    if scan_ir is None:
        return 0
    lengths = [
        len(ch.cells)
        for ch in (scan_ir.scan_chains or {}).values()
        if not getattr(ch, "is_internal_compressed_chain", False)
    ]
    if not lengths:
        lengths = [len(ch.cells) for ch in (scan_ir.scan_chains or {}).values()]
    if not lengths:
        return 0
    return max(lengths) * n_pat


def build_intervention_plan_from_diagnosis(
    *,
    diagnosed_mode: str,
    scan_ir: Optional[CanonicalScanIR] = None,
    root_x_signals: Optional[Sequence[str]] = None,
    violated_net: str = "",
    causal_ir: Optional[object] = None,
    capture_x_analysis: Optional[dict] = None,
    failure_ids_to_clear: Optional[Sequence[str]] = None,
    compare_point_proofs: Optional[Sequence[ComparePointProof]] = None,
    pattern_count: int = 1,
    tb_shift_length: Optional[int] = None,
    event_window: Tuple[int, int] = (-1, -1),
    dft_boundary_violation: Optional[Dict[str, object]] = None,
) -> InterventionPlan:
    """Construct a READY plan when exogenous targets exist; else INSUFFICIENT."""
    cx = capture_x_analysis or {}
    roots = [str(s) for s in (root_x_signals or []) if s]
    if not roots:
        for r in cx.get("root_x_sources") or []:
            if isinstance(r, dict) and r.get("signal"):
                roots.append(str(r["signal"]))
            elif r:
                roots.append(str(r))

    causal_path: List[str] = []
    origin_class = ""
    if causal_ir is not None:
        causal_path = list(getattr(causal_ir, "active_path", None) or [])
        terms = list(getattr(causal_ir, "terminal_origins", None) or [])
        if terms and not roots:
            roots = [str(t) for t in terms]
        for h in getattr(causal_ir, "hypotheses", None) or []:
            if getattr(h, "status", "") == "ACTIVE":
                origin_class = str(getattr(h, "origin_class", "") or "")
                break

    if dft_boundary_violation and dft_boundary_violation.get("violated_net"):
        target_type = "DFT_BOUNDARY"
        targets = [str(dft_boundary_violation.get("violated_net"))]
        mechanism = str(dft_boundary_violation.get("kind") or "DFT_BOUNDARY")
    elif diagnosed_mode == "capture_x_mismatch":
        target_type = "PRIMARY_INPUT"
        targets = list(roots)
        mechanism = origin_class or "PRIMARY_INPUT_X"
    elif diagnosed_mode == "shift_broken":
        target_type = "OTHER"
        targets = [violated_net] if violated_net else []
        mechanism = "SHIFT_CONTROL"
    else:
        target_type = "EDT_MASK"
        targets = list(roots) or ([violated_net] if violated_net else [])
        mechanism = "EDT"

    scope = scan_unload_compare_scope(
        scan_ir, pattern_count=pattern_count, tb_shift_length=tb_shift_length
    )
    proofs = list(compare_point_proofs or [])
    proven_ids = [p.failure_id for p in proofs if p.status == "PROVEN"]
    clear_ids = list(failure_ids_to_clear or proven_ids)

    status = "READY" if targets and scope > 0 else "INSUFFICIENT"
    detail = ""
    if not targets:
        detail = "No exogenous intervention targets."
    elif scope <= 0:
        detail = "full_unmasked_compare_scope unresolved (no chain length / TB N)."

    return InterventionPlan(
        plan_id=f"intervene:{diagnosed_mode}:{','.join(targets) or 'none'}",
        diagnosed_mode=diagnosed_mode,
        target_type=target_type,
        target_objects=targets,
        mechanism=mechanism,
        event_window_start=int(event_window[0]),
        event_window_end=int(event_window[1]),
        invariants=["do_not_edit_expected_vectors", "do_not_widen_mask", "do_not_delete_injection"],
        must_clear_failure_ids=clear_ids,
        full_unmasked_compare_scope=scope,
        expected_pattern_count=max(1, int(pattern_count or 1)),
        compare_point_proofs=proofs,
        causal_path=causal_path,
        dft_boundary_violation=dict(dft_boundary_violation) if dft_boundary_violation else None,
        status=status,
        detail=detail,
    )


def causal_signals_for_attribution(capture_x_analysis: Optional[dict], causal_ir: Optional[object] = None) -> set:
    """Signals that may legitimately explain a compare point under CausalIR."""
    sigs: set = set()
    cx = capture_x_analysis or {}
    for r in cx.get("root_x_sources") or []:
        if isinstance(r, dict) and r.get("signal"):
            sigs.add(str(r["signal"]))
        elif r:
            sigs.add(str(r))
    for s in cx.get("affected_scan_cells") or []:
        sigs.add(str(s))
    for s in cx.get("sequential_x_stages") or []:
        sigs.add(str(s))
    if causal_ir is not None:
        for s in getattr(causal_ir, "active_path", None) or []:
            sigs.add(str(s))
        for s in getattr(causal_ir, "sequential_forwarders", None) or []:
            sigs.add(str(s))
        for s in getattr(causal_ir, "terminal_origins", None) or []:
            sigs.add(str(s))
        for h in getattr(causal_ir, "hypotheses", None) or []:
            if getattr(h, "status", "") == "ACTIVE" and getattr(h, "origin_object", ""):
                sigs.add(str(h.origin_object))
            for p in getattr(h, "path", None) or []:
                sigs.add(str(p))
    return {s for s in sigs if s}
