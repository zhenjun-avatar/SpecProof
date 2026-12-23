"""
Phase 3 §5.3 / post-Phase-5 deferred: unified multi-hypothesis competition.

Do **not** stop at the first Dual-Rail SAT. Emit every mechanism that can
explain the failure set, mark ACTIVE / CANDIDATE / REFUTED / UNVERIFIED, and
feed MaxSAT with per-hypothesis verified compare IDs only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

from frontend_passes.canonical_atpg_ir import CausalHypothesis, CausalIR
from engine.atpg.multi_fault_diagnosis import CandidateExplanation, FailureAtom


@dataclass
class MechanismHypothesis:
    """One competing mechanism explanation (may map 1:1 to CausalHypothesis)."""

    hypothesis_id: str
    kind: str  # CAPTURE_X | PROTOCOL | SAMPLING | SHIFT_BROKEN | EDT | GOLDEN | OTHER
    origin_object: str = ""
    origin_class: str = ""
    status: str = "CANDIDATE"  # ACTIVE | CANDIDATE | REFUTED | UNVERIFIED | MASKED
    explained_compare_ids: List[str] = field(default_factory=list)
    verified: bool = False
    rank: int = 100
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "hypothesis_id": self.hypothesis_id,
            "kind": self.kind,
            "origin_object": self.origin_object,
            "origin_class": self.origin_class,
            "status": self.status,
            "explained_compare_ids": list(self.explained_compare_ids),
            "verified": self.verified,
            "rank": self.rank,
            "detail": self.detail,
        }


@dataclass
class CompetitionResult:
    hypotheses: List[MechanismHypothesis] = field(default_factory=list)
    competing_active_ids: List[str] = field(default_factory=list)
    selected_primary_id: str = ""
    inseparable: bool = False
    suggested_recapture: List[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "hypotheses": [h.to_dict() for h in self.hypotheses],
            "competing_active_ids": list(self.competing_active_ids),
            "selected_primary_id": self.selected_primary_id,
            "inseparable": self.inseparable,
            "suggested_recapture": list(self.suggested_recapture),
            "detail": self.detail,
        }

    def as_candidate_explanations(self) -> List[CandidateExplanation]:
        """Extra MaxSAT candidates beyond the primary CAPTURE_X aggregate."""
        out: List[CandidateExplanation] = []
        for h in self.hypotheses:
            if h.kind == "CAPTURE_X" and h.status == "ACTIVE" and h.verified:
                # Primary CAPTURE_X aggregate already emitted by propose_candidates;
                # emit per-origin edges only for competing ACTIVE alts that also verified.
                continue
            method = "NONE"
            verified_ids: List[str] = []
            if h.verified and h.explained_compare_ids:
                method = "FORWARD_SAT"
                verified_ids = list(h.explained_compare_ids)
            out.append(
                CandidateExplanation(
                    candidate_id=h.hypothesis_id,
                    kind=h.kind if h.kind in (
                        "CAPTURE_X", "SHIFT_BROKEN", "EDT", "PROTOCOL", "OTHER"
                    ) else "OTHER",
                    label=f"{h.kind}:{h.origin_object or h.origin_class}",
                    claimed_failure_ids=list(h.explained_compare_ids),
                    verified_failure_ids=verified_ids,
                    attribution_method=method,
                    forward_reproduction_verified=h.verified and h.kind == "CAPTURE_X",
                    signals=[h.origin_object] if h.origin_object else [],
                    proof_scope={
                        "mechanism_competition": True,
                        "status": h.status,
                        "origin_class": h.origin_class,
                    },
                )
            )
        return out


class HypothesisCompetitionEngine:
    """Accumulate mechanism hypotheses; never exit on first SAT."""

    @classmethod
    def compete(
        cls,
        *,
        atoms: Sequence[FailureAtom] = (),
        sampling_policy: Optional[dict] = None,
        protocol_audit: Optional[dict] = None,
        capture_x_analysis: Optional[dict] = None,
        shift_broken_analysis: Optional[dict] = None,
        edt_analysis: Optional[dict] = None,
        admission_statuses: Optional[Sequence[str]] = None,
        causal_ir: Optional[CausalIR] = None,
    ) -> CompetitionResult:
        hyps: List[MechanismHypothesis] = []
        x_atoms = [a.failure_id for a in atoms if a.is_x_mismatch]
        all_ids = [a.failure_id for a in atoms]
        cx = capture_x_analysis or {}
        sp = sampling_policy or {}
        proto = protocol_audit or {}
        admissions = [str(a) for a in (admission_statuses or [])]

        # --- CAPTURE_X: each active root + each alternative (do not drop alts) ---
        fwd = bool(cx.get("forward_reproduction_verified"))
        cf = bool(cx.get("counterfactual_verified"))
        roots = cx.get("root_x_sources") or []
        root_entries: List[Dict[str, str]] = []
        for r in roots:
            if isinstance(r, dict) and r.get("signal"):
                root_entries.append(
                    {
                        "signal": str(r["signal"]),
                        "category": str(r.get("category") or "PRIMARY_INPUT_X"),
                    }
                )
            elif r:
                root_entries.append({"signal": str(r), "category": "PRIMARY_INPUT_X"})

        for i, ent in enumerate(root_entries):
            hid = f"capture_x:{ent['signal']}"
            status = "ACTIVE" if fwd else "CANDIDATE"
            hyps.append(
                MechanismHypothesis(
                    hypothesis_id=hid,
                    kind="CAPTURE_X",
                    origin_object=ent["signal"],
                    origin_class=ent["category"],
                    status=status,
                    explained_compare_ids=list(x_atoms) if (fwd and len(root_entries) == 1) else (
                        list(x_atoms) if fwd else []
                    ),
                    verified=bool(fwd and (cf or len(root_entries) == 1)),
                    rank=10 + i,
                    detail="Dual-Rail active root; competition keeps alternatives open",
                )
            )

        for alt in cx.get("alternative_x_sources") or []:
            sig = str(alt)
            if not sig or any(h.origin_object == sig and h.kind == "CAPTURE_X" for h in hyps):
                continue
            hyps.append(
                MechanismHypothesis(
                    hypothesis_id=f"capture_x_alt:{sig}",
                    kind="CAPTURE_X",
                    origin_object=sig,
                    origin_class="UNKNOWN_ORIGIN",
                    status="CANDIDATE",
                    explained_compare_ids=[],
                    verified=False,
                    rank=40,
                    detail="Unchosen alternative X source — kept for competition",
                )
            )

        # Masked innocents → REFUTED for root-cause but retained for audit
        for m in cx.get("masked_innocent_x_sources") or []:
            sig = str(m)
            if not sig:
                continue
            hyps.append(
                MechanismHypothesis(
                    hypothesis_id=f"capture_x_masked:{sig}",
                    kind="CAPTURE_X",
                    origin_object=sig,
                    origin_class="MASKED",
                    status="MASKED",
                    verified=False,
                    rank=90,
                    detail="Provably masked innocent under same controls",
                )
            )

        # --- PROTOCOL / REFERENCE (never auto-verified) ---
        proto_issues = []
        if isinstance(proto, dict):
            if proto.get("protocol_mismatch") or "PROTOCOL_MISMATCH" in admissions:
                proto_issues.append("PROTOCOL_MISMATCH")
            if proto.get("reference_mismatch") or "REFERENCE_MISMATCH" in admissions:
                proto_issues.append("REFERENCE_MISMATCH")
            for k in ("issues", "mismatches", "findings"):
                for item in proto.get(k) or []:
                    proto_issues.append(str(item if not isinstance(item, dict) else item.get("code") or item))
        for code in dict.fromkeys(proto_issues):
            hyps.append(
                MechanismHypothesis(
                    hypothesis_id=f"protocol:{code}",
                    kind="PROTOCOL",
                    origin_object=code,
                    origin_class="PROTOCOL_SAMPLE",
                    status="UNVERIFIED",
                    explained_compare_ids=list(all_ids),
                    verified=False,
                    rank=20,
                    detail="Protocol/reference residual — not a verified root",
                )
            )

        # --- SAMPLING ambiguity ---
        calib = str(sp.get("calibration_status") or "")
        for cand in sp.get("candidate_hypotheses") or []:
            hyps.append(
                MechanismHypothesis(
                    hypothesis_id=f"sampling:{cand}",
                    kind="SAMPLING",
                    origin_object=str(cand),
                    origin_class="PROTOCOL_SAMPLE",
                    status="UNVERIFIED" if calib in ("AMBIGUOUS", "UNCALIBRATED", "") else "CANDIDATE",
                    verified=False,
                    rank=30,
                    detail=f"Sampling hypothesis under calib={calib or 'UNKNOWN'}",
                )
            )
        if calib in ("AMBIGUOUS", "UNCALIBRATED") and not sp.get("candidate_hypotheses"):
            hyps.append(
                MechanismHypothesis(
                    hypothesis_id="sampling:uncalibrated",
                    kind="SAMPLING",
                    origin_class="PROTOCOL_SAMPLE",
                    status="UNVERIFIED",
                    verified=False,
                    rank=30,
                    detail="Sampling not proof-safe",
                )
            )

        # --- SHIFT_BROKEN alternatives ---
        sb = shift_broken_analysis or {}
        if sb.get("violated_net"):
            hyps.append(
                MechanismHypothesis(
                    hypothesis_id=f"shift:{sb.get('violated_net')}",
                    kind="SHIFT_BROKEN",
                    origin_object=str(sb.get("violated_net")),
                    origin_class=str(sb.get("violated_pin_type") or "SHIFT_CONTROL"),
                    status="ACTIVE" if sb.get("cone_sat_verified") or sb.get("solver_status") == "sat" else "CANDIDATE",
                    explained_compare_ids=list(all_ids) if sb.get("cone_sat_verified") else [],
                    verified=bool(sb.get("cone_sat_verified")),
                    rank=15,
                    detail="Primary shift-broken diagnosis",
                )
            )
        for item in sb.get("competing_diagnoses") or []:
            if isinstance(item, dict) and item.get("violated_net"):
                net = str(item["violated_net"])
                hyps.append(
                    MechanismHypothesis(
                        hypothesis_id=f"shift_alt:{net}",
                        kind="SHIFT_BROKEN",
                        origin_object=net,
                        origin_class=str(item.get("violated_pin_type") or "SHIFT_CONTROL"),
                        status="CANDIDATE",
                        verified=False,
                        rank=45,
                        detail="Competing shift diagnosis",
                    )
                )
        for alt in sb.get("alternative_diagnoses") or []:
            if isinstance(alt, (list, tuple)):
                net = ",".join(str(x) for x in alt)
            else:
                net = str(alt)
            if net:
                hyps.append(
                    MechanismHypothesis(
                        hypothesis_id=f"shift_alt:{net}",
                        kind="SHIFT_BROKEN",
                        origin_object=net,
                        status="CANDIDATE",
                        verified=False,
                        rank=46,
                    )
                )

        # --- EDT multi-minima ---
        edt = edt_analysis or {}
        cands = edt.get("maxsat_candidate_internal_chains") or []
        if cands:
            min_card = cands[0].get("cardinality")
            for i, c in enumerate(cands):
                if min_card is not None and c.get("cardinality") != min_card:
                    continue
                chains = list(c.get("internal_chains") or [])
                hyps.append(
                    MechanismHypothesis(
                        hypothesis_id=f"edt:{','.join(chains) or i}",
                        kind="EDT",
                        origin_object=",".join(chains),
                        origin_class="EDT_COMPRESSOR",
                        status="ACTIVE" if i == 0 else "CANDIDATE",
                        verified=i == 0,
                        rank=25 + i,
                        detail="EDT MaxSAT minimum-cardinality competitor",
                    )
                )

        # Merge CausalIR hypotheses that are not already present
        if causal_ir is not None:
            for ch in causal_ir.hypotheses or []:
                hid = str(ch.hypothesis_id or f"causal:{ch.origin_object}")
                if any(h.hypothesis_id == hid for h in hyps):
                    continue
                hyps.append(
                    MechanismHypothesis(
                        hypothesis_id=hid,
                        kind="CAPTURE_X" if "origin" in hid or "alt" in hid else "OTHER",
                        origin_object=str(ch.origin_object or ""),
                        origin_class=str(ch.origin_class or ""),
                        status=str(ch.status or "CANDIDATE"),
                        explained_compare_ids=list(ch.explained_compare_ids or []),
                        verified=str(ch.status) == "ACTIVE",
                        rank=50,
                        detail=str(ch.detail or "from CausalIR"),
                    )
                )

        # Deduplicate by hypothesis_id (keep best rank)
        by_id: Dict[str, MechanismHypothesis] = {}
        for h in sorted(hyps, key=lambda x: x.rank):
            if h.hypothesis_id not in by_id:
                by_id[h.hypothesis_id] = h
        hyps = sorted(by_id.values(), key=lambda x: x.rank)

        active = [h for h in hyps if h.status == "ACTIVE" and h.kind == "CAPTURE_X"]
        competing_ids = [h.hypothesis_id for h in active]
        # Also treat multiple min-card EDT / shift alts as inseparable
        edt_active = [h for h in hyps if h.kind == "EDT" and h.status in ("ACTIVE", "CANDIDATE")]
        if len(edt_active) > 1:
            competing_ids.extend(h.hypothesis_id for h in edt_active)

        inseparable = len([h for h in hyps if h.status == "ACTIVE"]) > 1 or (
            len(active) >= 1 and any(h.status == "CANDIDATE" and h.kind == "CAPTURE_X" for h in hyps)
            and not cf
        )

        primary = ""
        verified_active = [h for h in hyps if h.status == "ACTIVE" and h.verified]
        if len(verified_active) == 1:
            primary = verified_active[0].hypothesis_id
        elif active:
            primary = active[0].hypothesis_id

        recapture: List[str] = []
        if inseparable:
            for h in hyps:
                if h.status in ("CANDIDATE", "UNVERIFIED") and h.origin_object:
                    if h.origin_object not in recapture:
                        recapture.append(h.origin_object)

        # Sync back onto CausalIR when provided
        if causal_ir is not None:
            cls.apply_to_causal_ir(causal_ir, hyps)

        detail = (
            f"mechanisms={len(hyps)} active={len([h for h in hyps if h.status=='ACTIVE'])} "
            f"inseparable={inseparable}"
        )
        return CompetitionResult(
            hypotheses=hyps,
            competing_active_ids=competing_ids,
            selected_primary_id=primary,
            inseparable=bool(inseparable),
            suggested_recapture=recapture[:8],
            detail=detail,
        )

    @classmethod
    def apply_to_causal_ir(
        cls,
        causal_ir: CausalIR,
        hyps: Sequence[MechanismHypothesis],
    ) -> None:
        """Update / append CausalHypothesis entries from competition outcomes."""
        existing = {h.hypothesis_id: h for h in causal_ir.hypotheses}
        for mh in hyps:
            if mh.kind not in ("CAPTURE_X", "OTHER"):
                # Protocol/sampling stay on competition report; mark CausalIR if present
                if mh.hypothesis_id in existing:
                    existing[mh.hypothesis_id].status = mh.status
                continue
            if mh.hypothesis_id in existing:
                ch = existing[mh.hypothesis_id]
                ch.status = mh.status if mh.status != "UNVERIFIED" else ch.status
                if mh.explained_compare_ids:
                    ch.explained_compare_ids = list(mh.explained_compare_ids)
                if mh.detail:
                    ch.detail = mh.detail
            else:
                causal_ir.hypotheses.append(
                    CausalHypothesis(
                        hypothesis_id=mh.hypothesis_id,
                        origin_class=mh.origin_class or "UNKNOWN_ORIGIN",
                        origin_object=mh.origin_object,
                        mechanism=mh.kind,
                        explained_compare_ids=list(mh.explained_compare_ids),
                        status=(
                            "ACTIVE"
                            if mh.status == "ACTIVE"
                            else (
                                "MASKED"
                                if mh.status == "MASKED"
                                else ("REFUTED" if mh.status == "REFUTED" else "CANDIDATE")
                            )
                        ),
                        detail=mh.detail,
                    )
                )
        # If multiple ACTIVE CAPTURE_X without uniqueness, mark CausalIR AMBIGUOUS
        act = [
            h
            for h in causal_ir.hypotheses
            if h.status == "ACTIVE"
            and h.origin_class not in ("SEQUENTIAL_FORWARDER", "PROTOCOL_SAMPLE")
        ]
        if len(act) > 1 and causal_ir.status == "PROVEN_TO_ORIGIN":
            causal_ir.status = "AMBIGUOUS"

    @classmethod
    def compete_from_report(
        cls,
        report: dict,
        *,
        atoms: Optional[Sequence[FailureAtom]] = None,
        causal_ir: Optional[CausalIR] = None,
    ) -> CompetitionResult:
        cir = causal_ir
        if cir is None and isinstance((report.get("causal_ir")), dict):
            # Lightweight: leave CausalIR object update to caller with real object
            cir = None
        cx = report.get("capture_x_mismatch_analysis") or {}
        if cir is None and getattr(cx.get("causal_ir"), "hypotheses", None) is not None:
            cir = cx.get("causal_ir")  # type: ignore[assignment]
        return cls.compete(
            atoms=list(atoms or []),
            sampling_policy=report.get("sampling_policy") or {},
            protocol_audit=report.get("protocol_consistency_audit") or {},
            capture_x_analysis=cx if isinstance(cx, dict) else {},
            shift_broken_analysis=report.get("shift_broken_analysis") or {},
            edt_analysis=report.get("edt_compression_analysis") or {},
            admission_statuses=list(report.get("admission_statuses") or []),
            causal_ir=cir if isinstance(cir, CausalIR) else None,
        )
