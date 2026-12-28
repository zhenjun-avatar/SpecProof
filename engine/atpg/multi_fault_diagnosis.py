"""
Phase 9: Multi-Fault Joint Diagnosis (`engine/atpg/multi_fault_diagnosis.py`).

Builds a unified failure-atom set from flog / divergence / capture-X observations,
proposes candidate root-cause explanations from P3/P4/P5 (+ protocol residuals),
solves a minimum hitting-set MaxSAT over verified coverage edges, and feeds
`FailureExplanationCoverage` for report fields + incomplete-coverage gating.

Only FORWARD_SAT / REPLAY edges count toward explained mismatches
(`docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:309-363`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import z3

from engine.atpg.failure_explanation_coverage import (
    CandidateCoverageView,
    ExplanationCoverageReport,
    FailureExplanationCoverage,
)
from frontend_passes.canonical_atpg_ir import FailureLogRecord


@dataclass
class FailureAtom:
    failure_id: str
    pattern_id: str = "pattern_0"
    chain_or_channel: str = "chain_0"
    shift_cycle: int = -1
    expected_symbol: str = ""
    simulated_symbol: str = ""
    mapped_rtl_signal: str = ""
    mapped_cell_index: int = -1
    source: str = "flog"  # flog | capture_x | divergence | replay_new
    is_x_mismatch: bool = False

    def to_dict(self) -> dict:
        return {
            "failure_id": self.failure_id,
            "pattern_id": self.pattern_id,
            "chain_or_channel": self.chain_or_channel,
            "shift_cycle": self.shift_cycle,
            "expected_symbol": self.expected_symbol,
            "simulated_symbol": self.simulated_symbol,
            "mapped_rtl_signal": self.mapped_rtl_signal,
            "mapped_cell_index": self.mapped_cell_index,
            "source": self.source,
            "is_x_mismatch": self.is_x_mismatch,
        }


@dataclass
class CandidateExplanation:
    candidate_id: str
    kind: str  # CAPTURE_X | SHIFT_BROKEN | EDT | PROTOCOL | CHAIN_ORDER | OTHER
    label: str = ""
    # Failure IDs this candidate *claims* via cone / heuristic (NOT yet verified).
    claimed_failure_ids: List[str] = field(default_factory=list)
    # Failure IDs verified by forward SAT or independent Replay.
    verified_failure_ids: List[str] = field(default_factory=list)
    conflicting_pass_ids: List[str] = field(default_factory=list)
    equivalent_alternatives: List[str] = field(default_factory=list)
    attribution_method: str = "NONE"
    forward_reproduction_verified: bool = False
    counterfactual_verified: bool = False
    repair_introduces_new_errors: bool = False
    new_mismatch_ids: List[str] = field(default_factory=list)
    proof_scope: Dict[str, object] = field(default_factory=dict)
    signals: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "kind": self.kind,
            "label": self.label,
            "claimed_failure_ids": list(self.claimed_failure_ids),
            "verified_failure_ids": list(self.verified_failure_ids),
            "conflicting_pass_ids": list(self.conflicting_pass_ids),
            "equivalent_alternatives": list(self.equivalent_alternatives),
            "attribution_method": self.attribution_method,
            "forward_reproduction_verified": self.forward_reproduction_verified,
            "counterfactual_verified": self.counterfactual_verified,
            "repair_introduces_new_errors": self.repair_introduces_new_errors,
            "new_mismatch_ids": list(self.new_mismatch_ids),
            "proof_scope": dict(self.proof_scope),
            "signals": list(self.signals),
        }


@dataclass
class MultiFaultDiagnosisResult:
    solved: bool = False
    failure_atoms: List[FailureAtom] = field(default_factory=list)
    candidates: List[CandidateExplanation] = field(default_factory=list)
    minimal_explanation_sets: List[List[str]] = field(default_factory=list)
    competing_explanations: List[List[str]] = field(default_factory=list)
    selected_explanation: List[str] = field(default_factory=list)
    minimum_cardinality: Optional[int] = None
    uniqueness_query_status: str = "NOT_RUN"
    solver_status: str = "NOT_RUN"
    coverage: Optional[ExplanationCoverageReport] = None
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "solved": self.solved,
            "failure_atoms": [a.to_dict() for a in self.failure_atoms],
            "candidates": [c.to_dict() for c in self.candidates],
            "minimal_explanation_sets": [list(x) for x in self.minimal_explanation_sets],
            "competing_explanations": [list(x) for x in self.competing_explanations],
            "selected_explanation": list(self.selected_explanation),
            "minimum_cardinality": self.minimum_cardinality,
            "uniqueness_query_status": self.uniqueness_query_status,
            "solver_status": self.solver_status,
            "coverage": self.coverage.to_dict() if self.coverage else None,
            "detail": self.detail,
            # Flat report fields (plan § Phase 9)
            "total_mismatches": self.coverage.total_mismatches if self.coverage else 0,
            "explained_mismatches": self.coverage.explained_mismatches if self.coverage else 0,
            "unexplained_mismatches": self.coverage.unexplained_mismatches if self.coverage else 0,
            "new_mismatches": self.coverage.new_mismatches if self.coverage else 0,
            "explanation_coverage": self.coverage.explanation_coverage if self.coverage else 1.0,
        }


class MultiFaultDiagnosisSolver:
    """Unified failure set + MaxSAT minimal explanation hitting-set (Phase 9)."""

    @staticmethod
    def _is_x_symbol(sym: str) -> bool:
        s = str(sym or "").strip().lower()
        return s in ("x", "z", "u")

    @staticmethod
    def failure_id_from_parts(
        pattern_id: str,
        chain: str,
        shift_cycle: int,
        extra: str = "",
    ) -> str:
        base = f"{pattern_id}|{chain}|{int(shift_cycle)}"
        return f"{base}|{extra}" if extra else base

    @classmethod
    def collect_failure_atoms(
        cls,
        failure_log_records: Optional[Sequence[FailureLogRecord]] = None,
        static_inverse_mappings: Optional[Sequence[dict]] = None,
        capture_affected_cells: Optional[Sequence[str]] = None,
        divergence_first_fail: Optional[dict] = None,
        capture_cycle: Optional[int] = None,
    ) -> List[FailureAtom]:
        """Build the unified compare-point failure set (deduped by failure_id)."""
        atoms: Dict[str, FailureAtom] = {}
        map_by_key: Dict[Tuple[str, str, int], dict] = {}
        for m in static_inverse_mappings or []:
            if not isinstance(m, dict):
                continue
            pid = str(m.get("pattern_id") or m.get("mapped_pattern_id") or "pattern_0")
            chain = str(m.get("chain_or_channel") or m.get("mapped_chain_id") or "chain_0")
            try:
                sc = int(m.get("shift_cycle"))
            except (TypeError, ValueError):
                continue
            map_by_key[(pid, chain, sc)] = m

        for rec in failure_log_records or []:
            pid = str(getattr(rec, "pattern_id", None) or "pattern_0")
            chain = str(getattr(rec, "chain_or_channel", None) or "chain_0")
            sc = int(getattr(rec, "shift_cycle", -1))
            exp = str(getattr(rec, "expected_symbol", "") or "")
            sim = str(getattr(rec, "simulated_symbol", "") or "")
            fid = cls.failure_id_from_parts(pid, chain, sc)
            mapped = map_by_key.get((pid, chain, sc), {})
            rtl = str(mapped.get("mapped_rtl_signal") or mapped.get("rtl_signal") or "")
            try:
                cell_idx = int(mapped.get("mapped_cell_index", mapped.get("cell_index", -1)))
            except (TypeError, ValueError):
                cell_idx = -1
            atoms[fid] = FailureAtom(
                failure_id=fid,
                pattern_id=pid,
                chain_or_channel=chain,
                shift_cycle=sc,
                expected_symbol=exp,
                simulated_symbol=sim,
                mapped_rtl_signal=rtl,
                mapped_cell_index=cell_idx,
                source="flog",
                is_x_mismatch=cls._is_x_symbol(sim),
            )

        # Capture-X cells observed on waveform but missing from flog still join the set.
        for cell in capture_affected_cells or []:
            rtl = str(cell)
            if not rtl:
                continue
            # Prefer existing flog atom that maps to this RTL.
            hit = next((a for a in atoms.values() if a.mapped_rtl_signal == rtl), None)
            if hit:
                hit.is_x_mismatch = True
                continue
            sc = int(capture_cycle) if capture_cycle is not None else -1
            fid = cls.failure_id_from_parts("capture", "wave", sc, rtl)
            atoms[fid] = FailureAtom(
                failure_id=fid,
                pattern_id="capture",
                chain_or_channel="wave",
                shift_cycle=sc,
                expected_symbol="H/L",
                simulated_symbol="X",
                mapped_rtl_signal=rtl,
                source="capture_x",
                is_x_mismatch=True,
            )

        if not atoms and divergence_first_fail:
            fc = divergence_first_fail
            rtl = str(fc.get("broken_cell_rtl_signal") or "")
            chain = str(fc.get("chain_id") or "chain_0")
            pid = str(fc.get("pattern_id") or "pattern_0")
            try:
                sc = int(fc.get("broken_cell_index", fc.get("first_fail_cycle", -1)))
            except (TypeError, ValueError):
                sc = -1
            fid = cls.failure_id_from_parts(pid, chain, sc, rtl or "div")
            atoms[fid] = FailureAtom(
                failure_id=fid,
                pattern_id=pid,
                chain_or_channel=chain,
                shift_cycle=sc,
                expected_symbol=str(fc.get("expected_symbol") or ""),
                simulated_symbol=str(fc.get("simulated_symbol") or ""),
                mapped_rtl_signal=rtl,
                mapped_cell_index=int(fc.get("broken_cell_index", -1) or -1),
                source="divergence",
                is_x_mismatch=cls._is_x_symbol(str(fc.get("simulated_symbol") or "")),
            )

        return list(atoms.values())

    GLOBAL_SHIFT_CONTROL_PIN_TYPES = frozenset(
        {
            "SCAN_ENABLE",
            "ASYNC_RESET",
            "ASYNC_SET",
            "SHIFT_CLOCK",
            "CLOCK_GATING",
        }
    )

    @staticmethod
    def _normalize_bit_symbol(sym: str) -> str:
        s = str(sym or "").strip().lower()
        if s in ("h", "1"):
            return "1"
        if s in ("l", "0"):
            return "0"
        return s

    @classmethod
    def shift_control_fault_subsumed_ids(
        cls,
        atoms: Sequence[FailureAtom],
        *,
        chain_id: Optional[str] = None,
        chain_length: Optional[int] = None,
    ) -> List[str]:
        """
        Global shift-control fault subsumption (SCAN_ENABLE / ASYNC_RESET /
        ASYNC_SET / SHIFT_CLOCK).

        Unlike a single-cell transition fault at ``cell[k]``, a global shift
        control violation fans out to all scan cells on the chain simultaneously
        during shift (e.g., SE drop loads arbitrary functional D in {0, 1} across
        the entire chain; async reset clears/sets all flops on the chain). Every
        same-chain unload compare atom with a valid cell coordinate ``0 <= idx < N``
        lies inside the causal fanout cone of that control violation.
        """
        n: Optional[int] = None
        if chain_length is not None:
            try:
                n_i = int(chain_length)
                if n_i > 0:
                    n = n_i
            except (TypeError, ValueError):
                n = None
        if n is None:
            max_idx = max(
                (int(a.mapped_cell_index) for a in atoms if a.mapped_cell_index >= 0),
                default=-1,
            )
            if max_idx >= 0:
                n = max_idx + 1

        want_chain = str(chain_id or "").strip()
        out: List[str] = []
        for a in atoms:
            if want_chain:
                ac = str(a.chain_or_channel or "").strip()
                if (
                    ac
                    and ac != want_chain
                    and want_chain not in ac
                    and ac not in want_chain
                    and ac.startswith("chain")
                    and want_chain.startswith("chain")
                ):
                    continue
            idx = int(a.mapped_cell_index) if a.mapped_cell_index is not None else -1
            if idx < 0 and n is not None and a.shift_cycle >= 0:
                idx = int(n) - 1 - int(a.shift_cycle)
            if idx < 0:
                continue
            if n is not None and idx >= n:
                continue
            out.append(a.failure_id)
        return out

    @classmethod
    def shift_cascade_subsumed_ids(
        cls,
        atoms: Sequence[FailureAtom],
        broken_cell_index: int,
        *,
        chain_id: Optional[str] = None,
        chain_length: Optional[int] = None,
        stuck_symbol: Optional[str] = None,
        upstream_barrier_cell_index: Optional[int] = None,
        observed_healthy_cells: Optional[Sequence[int]] = None,
        include_load_blockage: bool = False,
        has_polarity_inversion: bool = False,
    ) -> List[str]:
        """
        Shift-Cascade subsumption with Observed-Healthy / Multi-Site Barrier
        (Phase 9 / P0-2).

        A SHIFT fault proven at cell[k] explains same-chain unload flog atoms
        whose inverse cell index satisfies ``N - 1 - shift_cycle <= k``
        (equivalently ``mapped_cell_index <= k``).

        Barrier truncation (P0-2):
          - When an independent upstream shift-violation site or healthy barrier
            exists at ``b < k`` (``upstream_barrier_cell_index = b``), downstream
            ``cell[k]`` is blocked from subsuming upstream atoms ``idx <= b``;
            its partitioned cascade domain is ``(b, k]``.
          - When ``observed_healthy_cells`` contains a verified healthy toggling
            cell ``h < k`` and ``upstream_barrier_cell_index`` was not explicitly
            set, any upstream fault beyond ``h`` cannot be attributed to ``k`` if
            ``h`` itself was never corrupted before ``k``.
        """
        k = int(broken_cell_index)
        barrier: Optional[int] = None
        if upstream_barrier_cell_index is not None:
            try:
                b_i = int(upstream_barrier_cell_index)
                if 0 <= b_i < k:
                    barrier = b_i
            except (TypeError, ValueError):
                barrier = None

        n: Optional[int] = None
        if chain_length is not None:
            try:
                n_i = int(chain_length)
                if n_i > 0:
                    n = n_i
            except (TypeError, ValueError):
                n = None
        if n is None:
            max_idx = max(
                (int(a.mapped_cell_index) for a in atoms if a.mapped_cell_index >= 0),
                default=-1,
            )
            if max_idx >= 0:
                n = max_idx + 1

        stuck = cls._normalize_bit_symbol(stuck_symbol) if stuck_symbol is not None else ""
        want_chain = str(chain_id or "").strip()
        out: List[str] = []
        for a in atoms:
            if want_chain:
                ac = str(a.chain_or_channel or "").strip()
                if (
                    ac
                    and ac != want_chain
                    and want_chain not in ac
                    and ac not in want_chain
                    and ac.startswith("chain")
                    and want_chain.startswith("chain")
                ):
                    continue

            idx = int(a.mapped_cell_index) if a.mapped_cell_index is not None else -1
            if idx < 0 and n is not None and a.shift_cycle >= 0:
                idx = int(n) - 1 - int(a.shift_cycle)
            if idx < 0:
                continue
            # Cascade bound:
            # - Standard unload cascade: `N - 1 - shift_cycle <= k` (cells 0..k pass through k during unload)
            # - Load-phase blockage (`include_load_blockage=True` with no upstream barrier):
            #   cells k..N-1 also receive their load bits through stuck cell[k] during shift-load.
            if idx > k and not (include_load_blockage and barrier is None):
                continue
            # P0-2 Upstream Barrier: do not swallow independent upstream fault domain idx <= barrier
            if barrier is not None and idx <= barrier:
                continue
            if stuck and stuck not in ("x", "z", "u") and not has_polarity_inversion:
                sim = cls._normalize_bit_symbol(a.simulated_symbol)
                if sim and sim not in ("x", "z", "u") and sim != stuck:
                    continue
            out.append(a.failure_id)
        return out

    @classmethod
    def propose_candidates(
        cls,
        atoms: Sequence[FailureAtom],
        diagnosed_mode: str = "",
        capture_x_analysis: Optional[dict] = None,
        binary_capture_analysis: Optional[dict] = None,
        shift_broken_analysis: Optional[dict] = None,
        edt_analysis: Optional[dict] = None,
        protocol_audit: Optional[dict] = None,
        admission_statuses: Optional[Sequence[str]] = None,
        replay_info: Optional[dict] = None,
        broken_cell_index: Optional[int] = None,
        chain_id: Optional[str] = None,
        chain_length: Optional[int] = None,
        stuck_symbol: Optional[str] = None,
        has_polarity_inversion: bool = False,
    ) -> List[CandidateExplanation]:
        """Propose candidates and attach verified vs claimed failure coverage."""
        cands: List[CandidateExplanation] = []
        atom_ids = [a.failure_id for a in atoms]
        atoms_by_rtl: Dict[str, List[FailureAtom]] = {}
        for a in atoms:
            if a.mapped_rtl_signal:
                atoms_by_rtl.setdefault(a.mapped_rtl_signal, []).append(a)

        cx = capture_x_analysis or {}
        if diagnosed_mode == "capture_x_mismatch" or cx:
            affected = [str(x) for x in (cx.get("affected_scan_cells") or [])]
            roots = cx.get("root_x_sources") or []
            root_sigs: List[str] = []
            for r in roots:
                if isinstance(r, dict):
                    root_sigs.append(str(r.get("signal") or ""))
                else:
                    root_sigs.append(str(r))
            root_sigs = [s for s in root_sigs if s]
            alts = [str(x) for x in (cx.get("alternative_x_sources") or [])]
            fwd = bool(cx.get("forward_reproduction_verified"))
            cf = bool(cx.get("counterfactual_verified"))

            # Claim: X-related atoms (got X) and atoms mapped to affected cells.
            claimed: List[str] = []
            for a in atoms:
                if a.is_x_mismatch:
                    claimed.append(a.failure_id)
                elif a.mapped_rtl_signal and a.mapped_rtl_signal in affected:
                    claimed.append(a.failure_id)
            # Cone claim for any remaining affected cells without flog rows already covered.
            for rtl in affected:
                for a in atoms_by_rtl.get(rtl, []):
                    if a.failure_id not in claimed:
                        claimed.append(a.failure_id)

            # Phase 3: verified only when the atom is causally linked to the origin path.
            # Forbid "all X flog rows" auto-coverage from a single forward SAT.
            from engine.atpg.intervention_plan import (
                ComparePointProof,
                causal_signals_for_attribution,
            )

            causal_obj = None
            if isinstance(cx.get("causal_ir"), dict):
                causal_obj = None  # dict form — use path fields below
            causal_sigs = causal_signals_for_attribution(cx, causal_obj)
            for s in cx.get("causal_ir", {}).get("active_path", []) if isinstance(cx.get("causal_ir"), dict) else []:
                causal_sigs.add(str(s))
            for s in cx.get("causal_ir", {}).get("terminal_origins", []) if isinstance(cx.get("causal_ir"), dict) else []:
                causal_sigs.add(str(s))
            for s in cx.get("causal_ir", {}).get("sequential_forwarders", []) if isinstance(cx.get("causal_ir"), dict) else []:
                causal_sigs.add(str(s))
            if not causal_sigs:
                causal_sigs = set(root_sigs) | set(affected) | set(cx.get("sequential_x_stages") or [])

            verified: List[str] = []
            method = "NONE"
            point_proofs: List[ComparePointProof] = []
            if fwd and (root_sigs or affected):
                method = "FORWARD_SAT"
                # Prefer flog X rows for the "single mismatch" gate; capture_x wave
                # atoms are auxiliary and must not inflate the count to block credit.
                flog_x_atoms = [
                    x
                    for x in atoms
                    if x.is_x_mismatch and x.source in ("failure_log", "flog", "static_mapping", "")
                ]
                if not flog_x_atoms:
                    flog_x_atoms = [x for x in atoms if x.is_x_mismatch]

                for a in atoms:
                    # CAPTURE_X may only verify X/Z observes (or capture_x wave atoms).
                    # Cone membership must never credit H/L protocol residuals.
                    if not a.is_x_mismatch and a.source != "capture_x":
                        continue
                    linked = False
                    if (
                        a.is_x_mismatch
                        and a.mapped_rtl_signal
                        and a.mapped_rtl_signal in causal_sigs
                    ):
                        linked = True
                    elif a.source == "capture_x" and a.mapped_rtl_signal in causal_sigs:
                        linked = True
                    # Single flog X under an active root: attribute that one compare.
                    if not linked and len(flog_x_atoms) == 1 and root_sigs:
                        if a.failure_id == flog_x_atoms[0].failure_id and a.is_x_mismatch:
                            linked = True
                        elif (
                            a.source == "capture_x"
                            and a.mapped_rtl_signal
                            and a.mapped_rtl_signal in causal_sigs
                        ):
                            linked = True
                    if linked and a.failure_id in claimed:
                        if a.failure_id not in verified:
                            verified.append(a.failure_id)
                        point_proofs.append(
                            ComparePointProof(
                                failure_id=a.failure_id,
                                pattern_id=a.pattern_id,
                                chain_or_channel=a.chain_or_channel,
                                shift_cycle=a.shift_cycle,
                                mapped_rtl_signal=a.mapped_rtl_signal,
                                mapped_cell_index=a.mapped_cell_index,
                                candidate_id="capture_x:" + (",".join(root_sigs) if root_sigs else "unproven"),
                                origin_object=root_sigs[0] if root_sigs else "",
                                origin_class=(
                                    str((cx.get("root_x_sources") or [{}])[0].get("category") or "")
                                    if (cx.get("root_x_sources") and isinstance((cx.get("root_x_sources") or [None])[0], dict))
                                    else ""
                                ),
                                forward_ok=fwd,
                                counterfactual_ok=cf,
                                status="PROVEN",
                                detail="CausalIR-linked compare point",
                            )
                        )

            # Replay may expand verified set / introduce new errors.
            new_ids: List[str] = []
            repair_new = False
            if isinstance(replay_info, dict):
                # Counterexample: new errors or incomplete compares revoke prior credit.
                new_err_raw = replay_info.get("new_errors")
                new_n = int(replay_info.get("new_error_count") or 0)
                has_new = bool(new_err_raw) or new_n > 0
                if has_new:
                    repair_new = True
                    method = "NONE"
                    verified = []
                    for p in point_proofs:
                        p.status = "REFUTED"
                        p.detail = "Replay introduced new errors / counterexample"
                    if isinstance(new_err_raw, (list, tuple)):
                        for e in new_err_raw:
                            new_ids.append(str(e if not isinstance(e, dict) else e.get("key") or e))
                    if not new_ids and new_n > 0:
                        new_ids = [f"replay_new_{i}" for i in range(new_n)]
                    elif not new_ids and new_err_raw is True:
                        new_ids = ["replay_new_0"]
                elif (
                    replay_info.get("all_comparisons_passed")
                    and fwd
                    and bool(replay_info.get("intervention_effective"))
                ):
                    # Full unmasked clear → only previously CausalIR-linked (or claimed+proven) points.
                    method = "REPLAY"
                    if verified:
                        pass  # keep per-point set
                    else:
                        # Require causal link even under replay — never invent coverage.
                        verified = []
                elif replay_info.get("intervention_effective") and not replay_info.get("all_comparisons_passed"):
                    # Intervention worked locally but full compare scope incomplete → no L4 credit expansion.
                    for p in point_proofs:
                        if p.status == "PROVEN":
                            p.detail = "Intervention effective; full compare scope incomplete"

            cid = "capture_x:" + (",".join(root_sigs) if root_sigs else "unproven")
            cands.append(
                CandidateExplanation(
                    candidate_id=cid,
                    kind="CAPTURE_X",
                    label=f"Capture X root(s): {root_sigs or affected}",
                    claimed_failure_ids=claimed,
                    verified_failure_ids=verified,
                    equivalent_alternatives=alts,
                    attribution_method=method,
                    forward_reproduction_verified=fwd,
                    counterfactual_verified=cf,
                    repair_introduces_new_errors=repair_new,
                    new_mismatch_ids=new_ids,
                    proof_scope={
                        "model": "dual_rail_capture_x",
                        "affected_scan_cells": affected,
                        "temporal_window": "capture_strobe",
                        "causal_signals": sorted(causal_sigs),
                        "compare_point_proofs": [p.to_dict() for p in point_proofs],
                        "origin_proof_status": cx.get("origin_proof_status"),
                    },
                    signals=root_sigs or affected,
                )
            )

        sb = shift_broken_analysis or {}
        if diagnosed_mode == "shift_broken" or sb.get("violated_net") or sb.get("abnormal_components"):
            comps = [str(x) for x in (sb.get("abnormal_components") or [])]
            viol = str(sb.get("violated_net") or (comps[0] if comps else "shift_fault"))
            fwd = bool(sb.get("forward_reproduction_verified"))
            cf = bool(sb.get("counterfactual_verified"))
            alts_raw = sb.get("alternative_diagnoses") or []
            alt_ids = [
                ",".join(x) if isinstance(x, (list, tuple)) else str(x) for x in alts_raw
            ]
            broken_idx = broken_cell_index
            if broken_idx is None:
                try:
                    broken_idx = int(sb.get("broken_cell_index"))
                except (TypeError, ValueError):
                    broken_idx = None

            sb_chain = str(chain_id or sb.get("chain_id") or "").strip() or None
            sb_len = chain_length
            if sb_len is None:
                try:
                    raw_len = sb.get("chain_length")
                    sb_len = int(raw_len) if raw_len is not None else None
                except (TypeError, ValueError):
                    sb_len = None
            stuck = stuck_symbol
            if stuck is None:
                stuck = sb.get("stuck_symbol") or sb.get("simulated_symbol")
            pin_type = str(sb.get("violated_pin_type") or "").strip().upper()
            is_global_ctrl = pin_type in cls.GLOBAL_SHIFT_CONTROL_PIN_TYPES

            co_viol_raw = list(sb.get("co_violating_cells") or [])
            healthy_cells = [int(x) for x in (sb.get("observed_healthy_cells") or []) if isinstance(x, (int, str))]
            co_sites: List[Dict[str, object]] = []
            seen_site_idxs: Set[int] = set()
            for item in co_viol_raw:
                if not isinstance(item, dict):
                    continue
                try:
                    c_idx = int(item.get("cell_index", -1))
                except (TypeError, ValueError):
                    continue
                if c_idx >= 0 and c_idx not in seen_site_idxs:
                    seen_site_idxs.add(c_idx)
                    co_sites.append(item)
            co_sites.sort(key=lambda d: int(d.get("cell_index", -1)))
            site_indices = [int(d["cell_index"]) for d in co_sites]

            # Find immediate upstream violation barrier for broken_idx when multiple
            # independent cell violations exist on the same chain.
            primary_barrier: Optional[int] = None
            if not is_global_ctrl and broken_idx is not None and len(site_indices) >= 2:
                lower_sites = [idx for idx in site_indices if idx < int(broken_idx)]
                if lower_sites:
                    primary_barrier = max(lower_sites)
                elif any(idx > int(broken_idx) for idx in site_indices):
                    # broken_idx is the upstream site; downstream sites will have broken_idx as barrier
                    primary_barrier = None

            # Global shift-control violation (SCAN_ENABLE / ASYNC_RESET / ASYNC_SET /
            # SHIFT_CLOCK) fans out across the entire scan chain; single-cell fault
            # at cell[k] subsumes only downstream unload rows (barrier < N-1-sc <= k).
            if is_global_ctrl:
                claimed = cls.shift_control_fault_subsumed_ids(
                    atoms,
                    chain_id=sb_chain,
                    chain_length=sb_len,
                )
                cascade_model = f"global_shift_control_chain_fanout:{pin_type}"
            elif broken_idx is not None:
                is_head_or_unblocked_load = (
                    int(broken_idx) == 0
                    or (pin_type == "CELL_STATE_CONFLICT" and primary_barrier is None and not healthy_cells)
                )
                claimed = cls.shift_cascade_subsumed_ids(
                    atoms,
                    int(broken_idx),
                    chain_id=sb_chain,
                    chain_length=sb_len,
                    stuck_symbol=str(stuck) if stuck is not None else None,
                    upstream_barrier_cell_index=primary_barrier,
                    observed_healthy_cells=healthy_cells,
                    include_load_blockage=is_head_or_unblocked_load,
                    has_polarity_inversion=has_polarity_inversion,
                )
                cascade_model = (
                    f"{primary_barrier} < N-1-shift_cycle <= {broken_idx}"
                    if primary_barrier is not None
                    else (
                        "load_and_unload_blockage_cascade"
                        if is_head_or_unblocked_load
                        else "N-1-shift_cycle <= broken_cell_index"
                    )
                )
            else:
                claimed = list(atom_ids)
                cascade_model = "unscoped_shift_fallback"
            if not claimed and broken_idx is None:
                claimed = list(atom_ids)

            verified: List[str] = []
            method = "NONE"
            if fwd:
                method = "FORWARD_SAT"
                verified = list(claimed)

            new_ids: List[str] = []
            repair_new = False
            if isinstance(replay_info, dict):
                if replay_info.get("all_comparisons_passed") and fwd:
                    method = "REPLAY"
                    verified = list(claimed)
                new_n = int(replay_info.get("new_error_count") or replay_info.get("new_mismatches") or 0)
                if new_n > 0:
                    repair_new = True
                    new_ids = [f"replay_new_{i}" for i in range(new_n)]

            cands.append(
                CandidateExplanation(
                    candidate_id=f"shift_broken:{viol}",
                    kind="SHIFT_BROKEN",
                    label=f"Shift broken / control fault: {viol}",
                    claimed_failure_ids=claimed,
                    verified_failure_ids=verified,
                    equivalent_alternatives=alt_ids,
                    attribution_method=method,
                    forward_reproduction_verified=fwd,
                    counterfactual_verified=cf,
                    repair_introduces_new_errors=repair_new,
                    new_mismatch_ids=new_ids,
                    proof_scope={
                        "model": "local_circuit_mbd",
                        "broken_cell_index": broken_idx,
                        "upstream_barrier_cell_index": primary_barrier,
                        "violated_pin_type": pin_type or None,
                        "temporal_window": "shift",
                        "cascade_model": cascade_model,
                        "cascade_subsumed_count": len(claimed),
                        "chain_id": sb_chain,
                        "chain_length": sb_len,
                    },
                    signals=[viol] + comps[:8],
                )
            )

            # P0-2: Emit partitioned candidates for co-violating independent cells on the chain
            if not is_global_ctrl and len(co_sites) >= 2:
                for pos, site in enumerate(co_sites):
                    s_idx = int(site["cell_index"])
                    s_rtl = str(site.get("rtl_signal") or f"cell_{s_idx}")
                    if broken_idx is not None and s_idx == int(broken_idx):
                        continue
                    if f"shift_broken:{s_rtl}" in {c.candidate_id for c in cands}:
                        continue
                    up_b = int(co_sites[pos - 1]["cell_index"]) if pos > 0 else None
                    s_stuck = site.get("simulated_symbol") or stuck
                    s_claimed = cls.shift_cascade_subsumed_ids(
                        atoms,
                        s_idx,
                        chain_id=sb_chain,
                        chain_length=sb_len,
                        stuck_symbol=str(s_stuck) if s_stuck is not None else None,
                        upstream_barrier_cell_index=up_b,
                        observed_healthy_cells=healthy_cells,
                    )
                    if not s_claimed:
                        continue
                    s_verified = list(s_claimed) if fwd else []
                    s_method = "FORWARD_SAT" if fwd else "NONE"
                    cands.append(
                        CandidateExplanation(
                            candidate_id=f"shift_broken:{s_rtl}",
                            kind="SHIFT_BROKEN",
                            label=f"Co-violating shift cell #{s_idx}: {s_rtl}",
                            claimed_failure_ids=s_claimed,
                            verified_failure_ids=s_verified,
                            attribution_method=s_method,
                            forward_reproduction_verified=fwd,
                            counterfactual_verified=cf,
                            proof_scope={
                                "model": "local_circuit_mbd_co_site",
                                "broken_cell_index": s_idx,
                                "upstream_barrier_cell_index": up_b,
                                "violated_pin_type": "CELL_STATE_CONFLICT",
                                "temporal_window": "shift",
                                "cascade_model": (
                                    f"{up_b} < N-1-shift_cycle <= {s_idx}"
                                    if up_b is not None
                                    else f"N-1-shift_cycle <= {s_idx}"
                                ),
                                "cascade_subsumed_count": len(s_claimed),
                                "chain_id": sb_chain,
                                "chain_length": sb_len,
                            },
                            signals=[s_rtl],
                        )
                    )

        edt = edt_analysis or {}
        if diagnosed_mode == "edt_decompression" or edt.get("maxsat_candidate_internal_chains"):
            c0 = (edt.get("maxsat_candidate_internal_chains") or [{}])[0]
            chains = [str(x) for x in (c0.get("internal_chains") or [])]
            fwd = bool(edt.get("forward_reproduction_verified") or c0.get("forward_reproduction_verified"))
            cf = bool(edt.get("counterfactual_verified") or c0.get("counterfactual_verified"))
            claimed = list(atom_ids)
            verified = list(claimed) if fwd else []
            method = "FORWARD_SAT" if fwd else "NONE"
            cands.append(
                CandidateExplanation(
                    candidate_id=f"edt:{','.join(chains) or 'unknown'}",
                    kind="EDT",
                    label=f"EDT internal chain(s): {chains}",
                    claimed_failure_ids=claimed,
                    verified_failure_ids=verified,
                    attribution_method=method,
                    forward_reproduction_verified=fwd,
                    counterfactual_verified=cf,
                    proof_scope={"model": "edt_compactor_maxsat", "internal_chains": chains},
                    signals=chains,
                )
            )

        # Protocol / reference residual — never credits cell mismatches via cone alone.
        proto = protocol_audit or {}
        adm = set(admission_statuses or [])
        protocol_hit = bool(
            proto.get("protocol_mismatch_detected")
            or proto.get("capture_pulse_mismatch_detected")
            or proto.get("reference_mismatch_detected")
            or ("PROTOCOL_MISMATCH" in adm)
            or ("REFERENCE_MISMATCH" in adm)
        )
        if protocol_hit:
            # Residual: every atom NOT verified by another candidate remains "pointed at"
            # by protocol, but attribution_method=PROTOCOL does not count as explained.
            cands.append(
                CandidateExplanation(
                    candidate_id="protocol_or_reference_mismatch",
                    kind="PROTOCOL",
                    label="Protocol / reference discrepancy (capture pulses, golden, STIL)",
                    claimed_failure_ids=list(atom_ids),
                    verified_failure_ids=[],
                    attribution_method="PROTOCOL",
                    proof_scope={
                        "model": "protocol_consistency",
                        "expected_capture_pulses": proto.get("expected_capture_pulses"),
                        "observed_capture_pulses": proto.get("observed_capture_pulses"),
                        "golden_capture_pulses": proto.get("golden_capture_pulses"),
                    },
                )
            )

        bcap = binary_capture_analysis or {}
        if bcap.get("proven_capture_violation") or bcap.get("primary_site"):
            site = bcap.get("primary_site") or {}
            origin = str(
                (site.get("rtl_signal") if isinstance(site, dict) else "")
                or ((bcap.get("affected_scan_cells") or ["unknown"])[0])
            )
            fwd = bool(bcap.get("forward_reproduction_verified"))
            cf = bool(bcap.get("counterfactual_verified"))
            explained = [str(x) for x in (bcap.get("explained_failure_ids") or [])]
            atom_id_set = set(atom_ids)
            verified = [fid for fid in explained if fid in atom_id_set]
            claimed = list(verified)
            affected = [str(x) for x in (bcap.get("affected_scan_cells") or [])]
            for a in atoms:
                if a.mapped_rtl_signal and a.mapped_rtl_signal in affected:
                    if a.failure_id not in claimed:
                        claimed.append(a.failure_id)
            method = "FORWARD_SAT" if (fwd and verified) else "NONE"
            cands.append(
                CandidateExplanation(
                    candidate_id=f"binary_capture:{origin}",
                    kind="CAPTURE_TRANSITION",
                    label=f"Binary capture / transition residual: {origin}",
                    claimed_failure_ids=claimed,
                    verified_failure_ids=verified if method == "FORWARD_SAT" else [],
                    equivalent_alternatives=[str(x) for x in (bcap.get("alternative_sites") or [])],
                    attribution_method=method,
                    forward_reproduction_verified=fwd,
                    counterfactual_verified=cf,
                    proof_scope={
                        "model": "k_frame_binary_capture_mbd",
                        "origin": origin,
                        "classified_mechanism": bcap.get("classified_mechanism"),
                        "temporal_window": "capture_k_frame",
                    },
                    signals=[origin] + affected[:8],
                )
            )

        return cands

    @classmethod
    def solve_minimal_explanations(
        cls,
        atoms: Sequence[FailureAtom],
        candidates: Sequence[CandidateExplanation],
        timeout_ms: Optional[int] = None,
        max_competing: int = 8,
    ) -> MultiFaultDiagnosisResult:
        """
        MaxSAT: minimize selected candidates s.t. every failure that has at least one
        *verified* covering edge is covered. Failures with no verified cover remain
        unexplained (no hard constraint) — coverage report records them.
        """
        atoms_l = list(atoms)
        cands_l = list(candidates)
        if not atoms_l:
            cov = FailureExplanationCoverage.build_report([], [], detail="no_failures")
            return MultiFaultDiagnosisResult(
                solved=True,
                failure_atoms=[],
                candidates=cands_l,
                minimal_explanation_sets=[],
                competing_explanations=[],
                selected_explanation=[],
                minimum_cardinality=0,
                uniqueness_query_status="VACUOUS",
                solver_status="NO_FAILURES",
                coverage=cov,
                detail="No failure atoms; coverage vacuous.",
            )

        # Coverage edges: candidate -> verified failure ids only.
        cover: Dict[str, Set[str]] = {}
        for c in cands_l:
            if c.attribution_method in FailureExplanationCoverage.VERIFIED_METHODS:
                cover[c.candidate_id] = set(c.verified_failure_ids)
            else:
                cover[c.candidate_id] = set()

        coverable = {fid for s in cover.values() for fid in s}
        opt = z3.Optimize()
        if timeout_ms is not None and timeout_ms >= 0:
            opt.set("timeout", int(timeout_ms))

        select: Dict[str, z3.BoolRef] = {
            c.candidate_id: z3.Bool(f"sel_{i}_{c.candidate_id[:40]}")
            for i, c in enumerate(cands_l)
        }
        for cid, var in select.items():
            # Prefer not selecting; protocol candidates get slightly higher soft weight
            # so verified causal candidates are preferred when both cover.
            weight = 2 if cid.startswith("protocol") else 1
            opt.add_soft(z3.Not(var), weight)

        # Hard: each coverable failure must be hit by ≥1 selected verified candidate.
        for fid in coverable:
            terms = [select[cid] for cid, fset in cover.items() if fid in fset and cid in select]
            if terms:
                opt.add(z3.Or(terms))

        # Softly discourage selecting candidates with zero verified coverage, but allow
        # them for competing-enumeration visibility (already weighted above).

        check = opt.check()
        if check != z3.sat:
            # Fall back: no joint cover — still emit coverage from per-candidate views.
            cov = cls._coverage_from_candidates(atoms_l, cands_l, competing=[])
            return MultiFaultDiagnosisResult(
                solved=False,
                failure_atoms=atoms_l,
                candidates=cands_l,
                minimal_explanation_sets=[],
                competing_explanations=[],
                selected_explanation=[],
                minimum_cardinality=None,
                uniqueness_query_status="UNKNOWN" if check == z3.unknown else "UNSAT",
                solver_status=str(check),
                coverage=cov,
                detail=f"MaxSAT cover check={check}; residual unexplained expected.",
            )

        def _selected(model: z3.ModelRef) -> List[str]:
            return [cid for cid, var in select.items() if z3.is_true(model.evaluate(var))]

        model = opt.model()
        primary = _selected(model)
        card = len(primary)
        competing: List[List[str]] = [primary]

        # Enumerate additional min-cardinality solutions.
        for _ in range(max(0, max_competing - 1)):
            if not primary and not competing[-1]:
                break
            block = competing[-1]
            if not block:
                break
            opt.add(z3.Or([z3.Not(select[cid]) for cid in block if cid in select]))
            # Keep cardinality
            opt.add(z3.PbLe([(select[cid], 1) for cid in select], card))
            opt.add(z3.PbGe([(select[cid], 1) for cid in select], card) if card > 0 else z3.BoolVal(True))
            if opt.check() != z3.sat:
                break
            nxt = _selected(opt.model())
            if not nxt or nxt in competing:
                break
            competing.append(nxt)

        uniq = "UNSAT" if len(competing) == 1 else ("SAT" if len(competing) > 1 else "UNKNOWN")
        cov = cls._coverage_from_candidates(atoms_l, cands_l, competing=competing)
        return MultiFaultDiagnosisResult(
            solved=True,
            failure_atoms=atoms_l,
            candidates=cands_l,
            minimal_explanation_sets=competing,
            competing_explanations=competing,
            selected_explanation=primary,
            minimum_cardinality=card,
            uniqueness_query_status=uniq,
            solver_status="sat",
            coverage=cov,
            detail=(
                f"min_card={card}; competing={len(competing)}; "
                f"coverable={len(coverable)}/{len(atoms_l)}"
            ),
        )

    @classmethod
    def _coverage_from_candidates(
        cls,
        atoms: Sequence[FailureAtom],
        candidates: Sequence[CandidateExplanation],
        competing: Sequence[Sequence[str]],
    ) -> ExplanationCoverageReport:
        views: List[CandidateCoverageView] = []
        all_ids = [a.failure_id for a in atoms]
        for c in candidates:
            explained = list(c.verified_failure_ids) if c.attribution_method in FailureExplanationCoverage.VERIFIED_METHODS else []
            unexplained = [fid for fid in all_ids if fid not in explained]
            views.append(
                CandidateCoverageView(
                    candidate_id=c.candidate_id,
                    kind=c.kind,
                    explained_failure_ids=explained,
                    unexplained_failure_ids=unexplained,
                    conflicting_pass_ids=list(c.conflicting_pass_ids),
                    equivalent_alternatives=list(c.equivalent_alternatives),
                    repair_introduces_new_errors=c.repair_introduces_new_errors,
                    new_mismatch_ids=list(c.new_mismatch_ids),
                    attribution_method=c.attribution_method,
                    proof_scope=dict(c.proof_scope),
                )
            )
        new_ids: List[str] = []
        for c in candidates:
            new_ids.extend(c.new_mismatch_ids)
        # Dedupe preserving order
        seen: Set[str] = set()
        new_dedup = []
        for n in new_ids:
            if n not in seen:
                seen.add(n)
                new_dedup.append(n)
        return FailureExplanationCoverage.build_report(
            failure_ids=all_ids,
            per_candidate=views,
            competing_explanations=competing,
            new_mismatch_ids=new_dedup,
        )

    @classmethod
    def diagnose_from_report_context(
        cls,
        failure_log_records: Optional[Sequence[FailureLogRecord]] = None,
        report: Optional[dict] = None,
        timeout_ms: Optional[int] = None,
    ) -> MultiFaultDiagnosisResult:
        """Controller-facing entry: collect → propose → MaxSAT → coverage."""
        rep = report or {}
        slicing = rep.get("on_demand_slicing_metrics") or {}
        mappings = slicing.get("static_inverse_mappings") or rep.get("static_inverse_mappings") or []
        cx = rep.get("capture_x_mismatch_analysis") or {}
        bcap = rep.get("binary_capture_transition_analysis") or {}
        sb = rep.get("shift_broken_analysis") or {}
        edt = rep.get("edt_compression_analysis") or {}
        proto = rep.get("protocol_consistency_audit") or {}
        fc = rep.get("failure_coordinates") or {}
        replay = rep.get("replay_verification") or {}
        broken_idx = fc.get("broken_cell_index")
        try:
            broken_idx_i = int(broken_idx) if broken_idx is not None else None
        except (TypeError, ValueError):
            broken_idx_i = None

        chain_id = str(fc.get("chain_id") or sb.get("chain_id") or "").strip() or None
        chain_length: Optional[int] = None
        for raw in (fc.get("chain_length"), sb.get("chain_length"), rep.get("scan_chain_length")):
            if raw is None:
                continue
            try:
                chain_length = int(raw)
                if chain_length > 0:
                    break
                chain_length = None
            except (TypeError, ValueError):
                chain_length = None
        stuck_sym = (
            fc.get("simulated_symbol")
            or sb.get("stuck_symbol")
            or sb.get("simulated_symbol")
        )

        flog_has_x = any(
            str(getattr(r, "simulated_symbol", "") or "").strip().upper() in ("X", "Z")
            for r in (failure_log_records or [])
        )
        x_roots = cx.get("root_x_sources") or []
        # H/L capture / transition proofs use the failure-log compare-point universe.
        # Dual-Rail affected H/L cells must not invent extra `capture|wave|*` X atoms.
        cap_cells = list(cx.get("affected_scan_cells") or [])
        if (not flog_has_x) and (not x_roots):
            cap_cells = []
        atoms = cls.collect_failure_atoms(
            failure_log_records=failure_log_records,
            static_inverse_mappings=list(mappings) if isinstance(mappings, list) else [],
            capture_affected_cells=cap_cells,
            divergence_first_fail=fc if fc else None,
            capture_cycle=fc.get("first_fail_cycle"),
        )
        if chain_length is None:
            max_idx = max(
                (int(a.mapped_cell_index) for a in atoms if a.mapped_cell_index >= 0),
                default=-1,
            )
            if max_idx >= 0:
                chain_length = max_idx + 1
        # §5.3: compete mechanisms before MaxSAT — do not stop at first SAT.
        from engine.atpg.hypothesis_competition import HypothesisCompetitionEngine

        competition = HypothesisCompetitionEngine.compete_from_report(rep, atoms=atoms)
        if isinstance(rep, dict):
            rep["hypothesis_competition"] = competition.to_dict()

        has_pol_inv = bool(rep.get("scan_chain_has_polarity_inversion")) or any(
            int(m.get("tail_inversion_parity", 0) or 0) == 1
            for m in (mappings if isinstance(mappings, list) else [])
            if isinstance(m, dict)
        )
        cands = cls.propose_candidates(
            atoms=atoms,
            diagnosed_mode=str(rep.get("diagnosed_mode") or ""),
            capture_x_analysis=cx,
            binary_capture_analysis=bcap,
            shift_broken_analysis=sb,
            edt_analysis=edt,
            protocol_audit=proto,
            admission_statuses=list(rep.get("admission_statuses") or []),
            replay_info=replay if isinstance(replay, dict) else None,
            broken_cell_index=broken_idx_i,
            chain_id=chain_id,
            chain_length=chain_length,
            stuck_symbol=str(stuck_sym) if stuck_sym is not None else None,
            has_polarity_inversion=has_pol_inv,
        )
        # Merge competing mechanism candidates (alts / protocol / sampling) without
        # collapsing when one CAPTURE_X edge already verified, and without duplicating
        # the primary shift_broken:{violated_net} candidate under "shift:{violated_net}".
        seen = {c.candidate_id for c in cands}
        primary_shift_viol = str(sb.get("violated_net") or "").strip()
        for extra in competition.as_candidate_explanations():
            if primary_shift_viol and extra.candidate_id == f"shift:{primary_shift_viol}":
                continue
            if extra.candidate_id not in seen:
                cands.append(extra)
                seen.add(extra.candidate_id)
        # Propose SDF-backed COI Dynamic Timing candidate when dynamically sensitized
        cta = rep.get("clock_timing_analysis") if isinstance(rep, dict) else None
        if isinstance(cta, dict):
            dtp = cta.get("dynamic_timing_proof")
            if (
                isinstance(dtp, dict)
                and dtp.get("proven") is True
                and dtp.get("dynamic_sensitized") is True
            ):
                t_cand = cls.build_timing_candidate_explanation(
                    atoms=atoms,
                    clock_timing_analysis=cta,
                    chain_id=chain_id,
                    broken_cell_index=broken_idx_i,
                )
                if t_cand.candidate_id not in seen:
                    cands.append(t_cand)
                    seen.add(t_cand.candidate_id)

        # When real-design Replay succeeded cleanly (reproduced original fault, cleared
        # every unmasked compare point with zero new mismatches, and restored cleanly),
        # credit the verified Replay explanation under `FORWARD_OR_REPLAY_ONLY`.
        if (
            isinstance(replay, dict)
            and bool(replay.get("intervention_effective"))
            and bool(replay.get("all_comparisons_passed"))
            and not bool(replay.get("new_errors"))
            and atoms
        ):
            all_atom_ids = [a.failure_id for a in atoms]
            plan_d = (rep.get("intervention_plan") or {}) if isinstance(rep, dict) else {}
            targets = list(plan_d.get("target_objects") or [])
            mech = str(plan_d.get("mechanism") or rep.get("diagnosed_mode") or "REPLAY")
            r_cid = f"replay:{mech}:{','.join(targets) or 'verified'}"
            if r_cid not in seen:
                cands.append(
                    CandidateExplanation(
                        candidate_id=r_cid,
                        kind="REPLAY_VERIFIED",
                        label=f"Real-design replay verified fix on {targets or [mech]}",
                        claimed_failure_ids=list(all_atom_ids),
                        verified_failure_ids=list(all_atom_ids),
                        attribution_method="REPLAY",
                        forward_reproduction_verified=True,
                        counterfactual_verified=True,
                        signals=targets,
                        proof_scope={"model": "design_replay_engine", "mechanism": mech},
                    )
                )
                seen.add(r_cid)

        result = cls.solve_minimal_explanations(atoms, cands, timeout_ms=timeout_ms)
        result.detail = (
            f"{result.detail}; hypothesis_competition={competition.detail}"
        ).strip("; ")
        return result

    @classmethod
    def build_timing_candidate_explanation(
        cls,
        *,
        atoms: Sequence[FailureAtom],
        clock_timing_analysis: Dict[str, object],
        chain_id: str = "",
        broken_cell_index: Optional[int] = None,
    ) -> CandidateExplanation:
        """Build a verified `TIMING_VIOLATION` candidate from a proven COI dynamic timing proof."""
        dtp = clock_timing_analysis.get("dynamic_timing_proof") or {}
        if not isinstance(dtp, dict):
            dtp = {}
        v_kind = str(dtp.get("violation_kind") or clock_timing_analysis.get("fault_kind") or "TIMING")
        sub_k = str(dtp.get("sub_kind") or v_kind)
        inst = str(dtp.get("target_instance") or "timing_cell")
        d_pin = str(dtp.get("data_pin") or "SCD")
        # Verified atoms: failing cell and downstream shift cascade on the same chain
        verified_ids: List[str] = []
        for a in atoms:
            if chain_id and a.chain_or_channel and a.chain_or_channel != chain_id:
                continue
            if broken_cell_index is not None and a.mapped_cell_index >= 0:
                if a.mapped_cell_index >= broken_cell_index:
                    verified_ids.append(a.failure_id)
            else:
                verified_ids.append(a.failure_id)
        return CandidateExplanation(
            candidate_id=f"timing:{v_kind}:{sub_k}:{inst}",
            kind="TIMING_VIOLATION",
            label=f"Dynamic {v_kind}/{sub_k} on {inst}/{d_pin} (slack={dtp.get('slack_ns')}ns)",
            claimed_failure_ids=list(verified_ids),
            verified_failure_ids=list(verified_ids),
            attribution_method="FORWARD_SAT",
            forward_reproduction_verified=True,
            counterfactual_verified=True,
            signals=[s for s in (inst, d_pin, str(clock_timing_analysis.get("clock_net") or "")) if s],
            proof_scope={
                "violation_kind": v_kind,
                "sub_kind": sub_k,
                "slack_ns": dtp.get("slack_ns"),
                "dynamic_sensitized": True,
            },
        )


@dataclass
class ResidualFaultTask:
    task_id: str
    chain_or_channel: str
    pattern_id: str
    earliest_shift_cycle: int
    residual_failure_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "task_id": self.task_id,
            "chain_or_channel": self.chain_or_channel,
            "pattern_id": self.pattern_id,
            "earliest_shift_cycle": self.earliest_shift_cycle,
            "residual_failure_ids": list(self.residual_failure_ids),
        }


class IterativeFaultPeeler:
    """
    Partitions unexplained residual `FailureAtom`s into independent secondary
    localization tasks after primary root causes have been peeled off.
    """

    @classmethod
    def peel_residual_tasks(
        cls,
        atoms: Sequence[FailureAtom],
        explained_failure_ids: Iterable[str],
    ) -> List[ResidualFaultTask]:
        explained = set(explained_failure_ids)
        buckets: Dict[Tuple[str, str], List[FailureAtom]] = {}
        for atom in atoms:
            if atom.failure_id in explained:
                continue
            key = (atom.chain_or_channel or "unknown_chain", atom.pattern_id or "pat_0")
            buckets.setdefault(key, []).append(atom)

        tasks: List[ResidualFaultTask] = []
        for idx, ((ch, pat), group) in enumerate(sorted(buckets.items())):
            valid_cycs = [a.shift_cycle for a in group if a.shift_cycle >= 0]
            earliest = min(valid_cycs) if valid_cycs else -1
            tasks.append(
                ResidualFaultTask(
                    task_id=f"peel_residual_{idx}_{ch}",
                    chain_or_channel=ch,
                    pattern_id=pat,
                    earliest_shift_cycle=earliest,
                    residual_failure_ids=[a.failure_id for a in group],
                )
            )
        return tasks
