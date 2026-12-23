"""
Primitive P7: Cross-Pattern Joint Diagnosis Solver.

Each ATPG pattern keeps an independent initial state and observation set.
Persistent faults share one Boolean variable across every pattern.
Transient faults are modeled as per-pattern, per-cycle time events.
Both failing and passing patterns constrain the joint model so a single-pattern
ambiguous explanation can become unique, and mutually exclusive explanations
across patterns are reported as incompatible rather than forced unique.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import z3

from frontend_passes.atpg_format_adapters import CanonicalScanCell, CanonicalScanIR


@dataclass
class PatternObservationSlice:
    """Independent per-pattern initial state, observations, and candidate faults."""

    pattern_id: str
    failed: bool
    initial_state: Dict[str, int] = field(default_factory=dict)
    observations: Dict[str, int] = field(default_factory=dict)
    candidate_persistent_faults: List[str] = field(default_factory=list)
    transient_events: List[Dict[str, object]] = field(default_factory=list)
    excluded_persistent_faults: List[str] = field(default_factory=list)
    failing_coordinates: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "pattern_id": self.pattern_id,
            "failed": self.failed,
            "initial_state": self.initial_state,
            "observations": self.observations,
            "candidate_persistent_faults": list(self.candidate_persistent_faults),
            "transient_events": list(self.transient_events),
            "excluded_persistent_faults": list(self.excluded_persistent_faults),
            "failing_coordinates": list(self.failing_coordinates),
        }


@dataclass
class MultiPatternJointResult:
    solved: bool
    joint_diagnosis: bool
    status: str = "NOT_RUN"
    pattern_ids: List[str] = field(default_factory=list)
    slices: List[PatternObservationSlice] = field(default_factory=list)
    persistent_faults: List[str] = field(default_factory=list)
    transient_events: List[Dict[str, object]] = field(default_factory=list)
    single_pattern_solutions: Dict[str, List[List[str]]] = field(default_factory=dict)
    unique_after_joint: bool = False
    cross_pattern_incompatible: bool = False
    minimum_cardinality: Optional[int] = None
    uniqueness_query_status: str = "NOT_RUN"
    solver_status: str = "NOT_RUN"
    passing_patterns_used: List[str] = field(default_factory=list)
    failing_patterns_used: List[str] = field(default_factory=list)
    detail: str = ""
    unmodeled_boundaries: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "solved": self.solved,
            "joint_diagnosis": self.joint_diagnosis,
            "status": self.status,
            "pattern_ids": self.pattern_ids,
            "slices": [s.to_dict() for s in self.slices],
            "persistent_faults": self.persistent_faults,
            "transient_events": self.transient_events,
            "single_pattern_solutions": self.single_pattern_solutions,
            "unique_after_joint": self.unique_after_joint,
            "cross_pattern_incompatible": self.cross_pattern_incompatible,
            "minimum_cardinality": self.minimum_cardinality,
            "uniqueness_query_status": self.uniqueness_query_status,
            "solver_status": self.solver_status,
            "passing_patterns_used": self.passing_patterns_used,
            "failing_patterns_used": self.failing_patterns_used,
            "detail": self.detail,
            "unmodeled_boundaries": self.unmodeled_boundaries,
        }


class MultiPatternJointSolver:
    """Deterministic Primitive P7 (`solve-multi-pattern-joint`)."""

    @classmethod
    def build_slices_from_evidence(
        cls,
        ir: CanonicalScanIR,
        val_snaps: Optional[List[Dict[str, int]]] = None,
        per_pattern_candidates: Optional[Dict[str, Sequence[str]]] = None,
        per_pattern_observations: Optional[Dict[str, Dict[str, int]]] = None,
        per_pattern_initial_state: Optional[Dict[str, Dict[str, int]]] = None,
        passing_pattern_ids: Optional[Sequence[str]] = None,
    ) -> List[PatternObservationSlice]:
        """
        Builds independent per-pattern slices from failure-log records, STIL patterns,
        and optional waveform observations. Passing patterns are retained so they can
        exclude persistent explanations that contradict a clean unload.
        """
        snaps = val_snaps or []
        fail_by_pat: Dict[str, List] = {}
        for rec in ir.failure_log_records:
            pid = rec.pattern_id or "pattern_0"
            fail_by_pat.setdefault(pid, []).append(rec)

        pattern_ids: List[str] = []
        for pat in ir.patterns:
            if pat.pattern_id not in pattern_ids:
                pattern_ids.append(pat.pattern_id)
        for pid in fail_by_pat:
            if pid not in pattern_ids:
                pattern_ids.append(pid)
        for pid in passing_pattern_ids or []:
            if pid not in pattern_ids:
                pattern_ids.append(pid)
        if not pattern_ids:
            pattern_ids = ["pattern_0"]

        control_nets = cls._collect_control_nets(ir)
        slices: List[PatternObservationSlice] = []
        for pid in pattern_ids:
            recs = fail_by_pat.get(pid, [])
            failed = bool(recs) or (
                per_pattern_candidates is not None and pid in per_pattern_candidates and bool(per_pattern_candidates[pid])
            )
            if passing_pattern_ids and pid in passing_pattern_ids:
                failed = False
            obs = dict((per_pattern_observations or {}).get(pid, {}))
            if not obs and snaps:
                obs = dict(snaps[-1])
            init_state = dict((per_pattern_initial_state or {}).get(pid, {}))
            if not init_state and snaps:
                init_state = {
                    cell.rtl_signal: int(snaps[0].get(cell.rtl_signal, 0))
                    for ch in ir.scan_chains.values()
                    for cell in ch.cells
                    if cell.rtl_signal in snaps[0]
                }

            candidates = list((per_pattern_candidates or {}).get(pid, []))
            excluded: List[str] = []
            transients: List[Dict[str, object]] = []
            coords: List[Dict[str, object]] = []
            if failed and not candidates:
                candidates = cls._infer_persistent_candidates(ir, recs, obs, control_nets)
            if failed:
                for rec in recs:
                    coords.append(
                        {
                            "chain_or_channel": rec.chain_or_channel,
                            "shift_cycle": rec.shift_cycle,
                            "expected_symbol": rec.expected_symbol,
                            "simulated_symbol": rec.simulated_symbol,
                        }
                    )
                    for fid in candidates:
                        transients.append(
                            {
                                "fault_id": fid,
                                "cycle": rec.shift_cycle,
                                "pattern_id": pid,
                            }
                        )
            else:
                # Passing patterns exclude a persistent stuck-at when the net is
                # observed healthy on that pattern.
                for net, active in control_nets.items():
                    if net in obs and int(obs[net]) != int(active):
                        excluded.append(net)
            slices.append(
                PatternObservationSlice(
                    pattern_id=pid,
                    failed=failed,
                    initial_state=init_state,
                    observations=obs,
                    candidate_persistent_faults=sorted(set(candidates)),
                    transient_events=transients,
                    excluded_persistent_faults=sorted(set(excluded)),
                    failing_coordinates=coords,
                )
            )
        return slices

    @classmethod
    def solve_joint(
        cls,
        slices: Sequence[PatternObservationSlice],
        fault_k: int = 1,
        timeout_ms: Optional[int] = None,
        allow_transients: bool = True,
    ) -> MultiPatternJointResult:
        pattern_ids = [s.pattern_id for s in slices]
        failing = [s for s in slices if s.failed]
        passing = [s for s in slices if not s.failed]
        joint = len(pattern_ids) > 1
        if timeout_ms is not None and timeout_ms <= 0:
            return MultiPatternJointResult(
                solved=False,
                joint_diagnosis=joint,
                status="INCONCLUSIVE",
                pattern_ids=pattern_ids,
                slices=list(slices),
                solver_status="TIMEOUT",
                uniqueness_query_status="UNKNOWN",
                unmodeled_boundaries=["SOLVER_TIMEOUT"],
            )
        if not slices:
            return MultiPatternJointResult(
                solved=False,
                joint_diagnosis=False,
                status="NOT_RUN",
                detail="No pattern slices were provided.",
            )
        if not failing:
            return MultiPatternJointResult(
                solved=True,
                joint_diagnosis=joint,
                status="NO_FAILURE_DETECTED",
                pattern_ids=pattern_ids,
                slices=list(slices),
                passing_patterns_used=[s.pattern_id for s in passing],
                solver_status="UNSAT",
                uniqueness_query_status="NOT_RUN",
                detail="All provided patterns passed; no joint fault model is required.",
            )

        single_solutions: Dict[str, List[List[str]]] = {}
        for sl in failing:
            single_solutions[sl.pattern_id] = cls._single_pattern_min_solutions(sl)

        persist_ids = sorted(
            {
                fid
                for sl in slices
                for fid in list(sl.candidate_persistent_faults) + list(sl.excluded_persistent_faults)
            }
        )
        persist_vars = {fid: z3.Bool(f"persist_{cls._safe(fid)}") for fid in persist_ids}

        def apply_base(solver: z3.Solver | z3.Optimize, include_transients: bool) -> Dict[str, z3.BoolRef]:
            trans_vars: Dict[str, z3.BoolRef] = {}
            for sl in slices:
                for fid in sl.excluded_persistent_faults:
                    if fid in persist_vars:
                        solver.add(z3.Not(persist_vars[fid]))
            for sl in failing:
                lits: List[z3.BoolRef] = []
                for fid in sl.candidate_persistent_faults:
                    if fid in persist_vars:
                        lits.append(persist_vars[fid])
                if include_transients:
                    for ev in sl.transient_events:
                        fid = str(ev.get("fault_id", ""))
                        cyc = int(ev.get("cycle", -1))
                        key = f"{sl.pattern_id}:{fid}:{cyc}"
                        if key not in trans_vars:
                            trans_vars[key] = z3.Bool(f"trans_{cls._safe(key)}")
                        lits.append(trans_vars[key])
                if not lits:
                    solver.add(z3.BoolVal(False))
                else:
                    solver.add(z3.Or(*lits))
            return trans_vars

        # Persistent-only joint model at cardinality k. This is the model that
        # distinguishes shared stuck-at explanations from coincidental transients.
        opt = z3.Optimize()
        if timeout_ms is not None and timeout_ms > 0:
            opt.set("timeout", int(timeout_ms))
        apply_base(opt, include_transients=False)
        for fid, var in persist_vars.items():
            opt.add_soft(z3.Not(var), weight=100)
        chk = opt.check()
        if chk == z3.unknown:
            return MultiPatternJointResult(
                solved=False,
                joint_diagnosis=joint,
                status="INCONCLUSIVE",
                pattern_ids=pattern_ids,
                slices=list(slices),
                single_pattern_solutions=single_solutions,
                solver_status="TIMEOUT" if timeout_ms is not None else "UNKNOWN",
                uniqueness_query_status="UNKNOWN",
                passing_patterns_used=[s.pattern_id for s in passing],
                failing_patterns_used=[s.pattern_id for s in failing],
                unmodeled_boundaries=["P7_JOINT_SOLVER_UNKNOWN"],
            )

        if chk != z3.sat:
            # Persistent k-fault model cannot cover every failing pattern.
            transient_cover = cls._transient_cover(failing, timeout_ms) if allow_transients else None
            detail = (
                "Persistent fault variables cannot jointly explain every failing pattern; "
                "the per-pattern explanations are cross-pattern incompatible."
            )
            return MultiPatternJointResult(
                solved=False,
                joint_diagnosis=joint,
                status="CROSS_PATTERN_INCOMPATIBLE",
                pattern_ids=pattern_ids,
                slices=list(slices),
                single_pattern_solutions=single_solutions,
                persistent_faults=[],
                transient_events=transient_cover or [],
                unique_after_joint=False,
                cross_pattern_incompatible=True,
                minimum_cardinality=None,
                uniqueness_query_status="UNSAT",
                solver_status="UNSAT",
                passing_patterns_used=[s.pattern_id for s in passing],
                failing_patterns_used=[s.pattern_id for s in failing],
                detail=detail,
                unmodeled_boundaries=["CROSS_PATTERN_PERSISTENT_MODEL_UNSAT"],
            )

        model = opt.model()
        chosen = [fid for fid, var in persist_vars.items() if z3.is_true(model.eval(var, model_completion=True))]
        min_card = len(chosen)
        if fault_k >= 0 and min_card > max(1, int(fault_k)) and min_card > 1:
            # Keep the minimum diagnosis even if it exceeds the declared k; Layer 6
            # grades the cardinality separately.
            pass

        uniq = z3.Solver()
        if timeout_ms is not None and timeout_ms > 0:
            uniq.set("timeout", int(timeout_ms))
        apply_base(uniq, include_transients=False)
        if persist_vars:
            uniq.add(z3.PbLe([(persist_vars[fid], 1) for fid in persist_ids], min_card))
            uniq.add(z3.PbGe([(persist_vars[fid], 1) for fid in persist_ids], min_card))
            if chosen:
                uniq.add(z3.Or([z3.Not(persist_vars[fid]) for fid in chosen if fid in persist_vars]))
            u_chk = uniq.check()
            if u_chk == z3.unsat:
                uniq_status = "UNSAT"
            elif u_chk == z3.unknown:
                uniq_status = "UNKNOWN"
            else:
                uniq_status = "SAT"
        else:
            uniq_status = "NOT_RUN"

        unique = uniq_status == "UNSAT" and min_card >= 1
        any_single_multi = any(len(sols) > 1 for sols in single_solutions.values())
        status = "JOINT_UNIQUE" if unique else ("JOINT_AMBIGUOUS" if uniq_status == "SAT" else "INCONCLUSIVE")
        detail = (
            f"Joint persistent model isolated {chosen} at cardinality {min_card}."
            + (" Single-pattern ambiguity collapsed after joint constraints." if unique and any_single_multi else "")
        )
        return MultiPatternJointResult(
            solved=True,
            joint_diagnosis=joint,
            status=status,
            pattern_ids=pattern_ids,
            slices=list(slices),
            persistent_faults=chosen,
            transient_events=[],
            single_pattern_solutions=single_solutions,
            unique_after_joint=bool(unique and (any_single_multi or joint)),
            cross_pattern_incompatible=False,
            minimum_cardinality=min_card,
            uniqueness_query_status=uniq_status,
            solver_status="SAT",
            passing_patterns_used=[s.pattern_id for s in passing],
            failing_patterns_used=[s.pattern_id for s in failing],
            detail=detail,
        )

    @classmethod
    def _single_pattern_min_solutions(cls, sl: PatternObservationSlice) -> List[List[str]]:
        cands = sorted(set(sl.candidate_persistent_faults))
        if not sl.failed:
            return []
        if not cands:
            return []
        # Minimum cardinality on one pattern is 1 if any candidate exists, unless
        # exclusions already removed every candidate.
        viable = [c for c in cands if c not in sl.excluded_persistent_faults]
        if not viable:
            return []
        return [[c] for c in viable]

    @classmethod
    def _transient_cover(
        cls,
        failing: Sequence[PatternObservationSlice],
        timeout_ms: Optional[int],
    ) -> List[Dict[str, object]]:
        opt = z3.Optimize()
        if timeout_ms is not None and timeout_ms > 0:
            opt.set("timeout", int(timeout_ms))
        chosen_events: List[Tuple[str, Dict[str, object], z3.BoolRef]] = []
        for sl in failing:
            lits: List[z3.BoolRef] = []
            events = sl.transient_events or [
                {"fault_id": fid, "cycle": -1, "pattern_id": sl.pattern_id}
                for fid in sl.candidate_persistent_faults
            ]
            for ev in events:
                var = z3.Bool(f"tcov_{cls._safe(sl.pattern_id)}_{cls._safe(str(ev.get('fault_id')))}_{ev.get('cycle', -1)}")
                opt.add_soft(z3.Not(var), weight=10)
                lits.append(var)
                chosen_events.append((sl.pattern_id, ev, var))
            if lits:
                opt.add(z3.Or(*lits))
            else:
                opt.add(z3.BoolVal(False))
        if opt.check() != z3.sat:
            return []
        model = opt.model()
        out: List[Dict[str, object]] = []
        for pid, ev, var in chosen_events:
            if z3.is_true(model.eval(var, model_completion=True)):
                rec = dict(ev)
                rec["pattern_id"] = pid
                out.append(rec)
        return out

    @classmethod
    def _collect_control_nets(cls, ir: CanonicalScanIR) -> Dict[str, int]:
        nets: Dict[str, int] = {}
        for ch in ir.scan_chains.values():
            for cell in ch.cells:
                if cell.async_reset_signal:
                    nets[cell.async_reset_signal] = int(cell.async_reset_active_val)
                if cell.async_set_signal:
                    nets[cell.async_set_signal] = int(cell.async_set_active_val)
                if cell.se_signal:
                    nets[cell.se_signal] = int(cell.se_active_val)
        return nets

    @classmethod
    def _infer_persistent_candidates(
        cls,
        ir: CanonicalScanIR,
        recs: Sequence,
        observations: Dict[str, int],
        control_nets: Dict[str, int],
    ) -> List[str]:
        cells = cls._cells_for_records(ir, recs)
        cands: Set[str] = set()
        target_cells = cells or [c for ch in ir.scan_chains.values() for c in ch.cells]
        for cell in target_cells:
            for net, active in (
                (cell.async_reset_signal, cell.async_reset_active_val),
                (cell.async_set_signal, cell.async_set_active_val),
            ):
                if not net:
                    continue
                if net in observations and int(observations[net]) == int(active):
                    cands.add(net)
            if cell.se_signal and cell.se_signal in observations:
                if int(observations[cell.se_signal]) != int(cell.se_active_val):
                    cands.add(cell.se_signal)
        if not cands:
            for net, active in control_nets.items():
                if net in observations and int(observations[net]) == int(active):
                    cands.add(net)
        return sorted(cands)

    @classmethod
    def _cells_for_records(cls, ir: CanonicalScanIR, recs: Sequence) -> List[CanonicalScanCell]:
        cells: List[CanonicalScanCell] = []
        for rec in recs:
            chain = ir.scan_chains.get(rec.chain_or_channel)
            if chain is None:
                for ch in ir.scan_chains.values():
                    if ch.scan_out_port == rec.chain_or_channel:
                        chain = ch
                        break
            if chain is None or not chain.cells:
                continue
            n = len(chain.cells)
            idx = rec.shift_cycle if 0 <= rec.shift_cycle < n else min(max(rec.shift_cycle, 0), n - 1)
            cells.append(chain.cells[idx])
        return cells

    @staticmethod
    def _safe(text: str) -> str:
        return "".join(ch if ch.isalnum() else "_" for ch in text) or "id"
