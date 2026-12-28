"""
Phase-1 unified ATPG sampling / compare-coordinate semantics.

Single source of truth for:
  - unload compare strobe vs clock edge (PRE_EDGE / POST_EDGE)
  - whether a post-edge strobe advances the observed cell by one shift
  - how Capture-Q is read from edge-sampled VCD snapshots

Mapper, locator, and timeline compiler MUST consume this module instead of
private `+1` / default-PRE_EDGE offsets.

Calibration statuses:
  - DECLARED: Spec/test_procedure explicitly set sampling fields
  - CALIBRATED: derived from TB / golden cross-check
  - UNCALIBRATED: defaults only — proof promotion must stay fail-closed
  - AMBIGUOUS: conflicting evidence — fail-closed
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple


# Capture-Q relative to the protocol CAPTURE_STROBE edge index in edge-sampled VCD.
CAPTURE_Q_SAME_EDGE = "SAME_EDGE"
CAPTURE_Q_NEXT_EDGE_SETTLED = "NEXT_EDGE_SETTLED"

CALIB_DECLARED = "DECLARED"
CALIB_CALIBRATED = "CALIBRATED"
CALIB_UNCALIBRATED = "UNCALIBRATED"
CALIB_AMBIGUOUS = "AMBIGUOUS"


@dataclass
class SamplingPolicy:
    """Unified sampling contract attached to TimelineIR / ProtocolIR."""

    strobe_edge_relation: str = "PRE_EDGE"  # PRE_EDGE | POST_EDGE
    post_edge_advances_cell: bool = False
    capture_q_sample: str = CAPTURE_Q_SAME_EDGE
    calibration_status: str = CALIB_UNCALIBRATED
    calibration_source: str = "DEFAULT"
    calibration_notes: List[str] = field(default_factory=list)
    candidate_hypotheses: List[str] = field(default_factory=list)

    @property
    def is_proof_safe(self) -> bool:
        """True only when sampling is explicit enough to allow L4/L5 promotion."""
        return self.calibration_status in (CALIB_DECLARED, CALIB_CALIBRATED)

    def unload_post_offset(self) -> int:
        if self.strobe_edge_relation == "POST_EDGE" and self.post_edge_advances_cell:
            return 1
        return 0

    def capture_state_snapshot_index(self, capture_edge_index: int, n_snaps: int) -> int:
        """
        Index into edge-sampled val_snaps/xmask_snaps for post-capture Q.

        NEXT_EDGE_SETTLED: mid-cycle Q updates after the capture edge become visible
        in the snapshot taken at the next clock edge *before* that edge's sequential
        Q updates appear in VCD (typical iverilog + `#1` dump ordering).
        This is declared sampling semantics — not an ad-hoc locator private offset.
        """
        if n_snaps <= 0:
            return 0
        cap = max(0, min(int(capture_edge_index), n_snaps - 1))
        if self.capture_q_sample == CAPTURE_Q_NEXT_EDGE_SETTLED:
            nxt = cap + 1
            return nxt if nxt < n_snaps else cap
        return cap

    def map_unload_shift_to_cell_index(
        self,
        *,
        n_cells: int,
        shift_cycle: int,
        chain_direction: str = "SI_TO_SO",
        edt_configuration_cycles: int = 0,
        edt_pipeline_latency: int = 0,
    ) -> Tuple[int, int, str]:
        """
        Returns `(cell_index, effective_unload_idx, status)`.
        status is MAPPED_OK or an out-of-range / warmup tag.
        """
        if n_cells <= 0:
            return -1, -1, "OUT_OF_RANGE_SHIFT_CYCLE"
        after_edt = int(shift_cycle) - int(edt_configuration_cycles or 0)
        if after_edt < 0:
            return -1, after_edt, "EDT_CONFIG"
        after_pipe = after_edt - int(edt_pipeline_latency or 0)
        if after_pipe < 0:
            return -1, after_pipe, "EDT_PIPELINE_WARMUP"
        eff = after_pipe + self.unload_post_offset()
        if eff < 0 or eff >= n_cells:
            return -1, eff, "OUT_OF_RANGE_SHIFT_CYCLE"
        if str(chain_direction).upper() == "SO_TO_SI":
            return int(eff), int(eff), "MAPPED_OK"
        return int((n_cells - 1) - eff), int(eff), "MAPPED_OK"

    def to_dict(self) -> Dict[str, object]:
        return {
            "strobe_edge_relation": self.strobe_edge_relation,
            "post_edge_advances_cell": self.post_edge_advances_cell,
            "capture_q_sample": self.capture_q_sample,
            "calibration_status": self.calibration_status,
            "calibration_source": self.calibration_source,
            "calibration_notes": list(self.calibration_notes),
            "candidate_hypotheses": list(self.candidate_hypotheses),
            "is_proof_safe": self.is_proof_safe,
            "unload_post_offset": self.unload_post_offset(),
        }

    @classmethod
    def from_test_procedure(
        cls,
        test_procedure: Optional[Dict[str, object]] = None,
        *,
        default_if_missing: str = CALIB_UNCALIBRATED,
    ) -> "SamplingPolicy":
        proc = dict(test_procedure or {})
        edge = str(proc.get("strobe_edge_relation", "") or "").upper()
        has_edge = edge in ("PRE_EDGE", "POST_EDGE")
        if not has_edge:
            edge = "PRE_EDGE"

        if "post_edge_advances_cell" in proc:
            adv = bool(proc.get("post_edge_advances_cell"))
            has_adv = True
        else:
            adv = edge == "POST_EDGE"
            has_adv = False

        cap_q = str(proc.get("capture_q_sample", "") or "").upper()
        has_cap_q = cap_q in (CAPTURE_Q_SAME_EDGE, CAPTURE_Q_NEXT_EDGE_SETTLED)
        if not has_cap_q:
            # Edge-sampled industrial dumps typically settle Q mid-cycle after capture.
            cap_q = CAPTURE_Q_NEXT_EDGE_SETTLED if edge == "POST_EDGE" else CAPTURE_Q_SAME_EDGE

        declared = bool(proc.get("sampling_declared")) or (
            has_edge and ("strobe_edge_relation" in proc)
        )
        status = str(proc.get("sampling_calibration_status", "") or "").upper()
        if status not in (CALIB_DECLARED, CALIB_CALIBRATED, CALIB_UNCALIBRATED, CALIB_AMBIGUOUS):
            if declared and has_edge:
                status = CALIB_DECLARED
            else:
                status = default_if_missing

        source = str(proc.get("sampling_calibration_source", "") or "")
        if not source:
            source = "TEST_PROCEDURE" if declared else "DEFAULT"

        notes: List[str] = []
        if isinstance(proc.get("sampling_calibration_notes"), list):
            notes = [str(x) for x in proc["sampling_calibration_notes"]]
        elif not declared:
            notes.append(
                "strobe_edge_relation not declared; using defaults "
                f"(edge={edge}, capture_q={cap_q}). Proof promotion fail-closed."
            )

        hyps: List[str] = []
        if isinstance(proc.get("sampling_candidate_hypotheses"), list):
            hyps = [str(x) for x in proc["sampling_candidate_hypotheses"]]
        elif status == CALIB_UNCALIBRATED:
            hyps = ["PRE_EDGE+SAME_EDGE", "POST_EDGE+NEXT_EDGE_SETTLED"]

        return cls(
            strobe_edge_relation=edge,
            post_edge_advances_cell=bool(adv) if has_adv or edge == "POST_EDGE" else False,
            capture_q_sample=cap_q,
            calibration_status=status,
            calibration_source=source,
            calibration_notes=notes,
            candidate_hypotheses=hyps,
        )

    @classmethod
    def merge_into_procedure(
        cls,
        test_procedure: Optional[Dict[str, object]],
        policy: "SamplingPolicy",
    ) -> Dict[str, object]:
        proc = dict(test_procedure or {})
        proc["strobe_edge_relation"] = policy.strobe_edge_relation
        proc["post_edge_advances_cell"] = policy.post_edge_advances_cell
        proc["capture_q_sample"] = policy.capture_q_sample
        proc["sampling_calibration_status"] = policy.calibration_status
        proc["sampling_calibration_source"] = policy.calibration_source
        if policy.calibration_notes:
            proc["sampling_calibration_notes"] = list(policy.calibration_notes)
        if policy.candidate_hypotheses:
            proc["sampling_candidate_hypotheses"] = list(policy.candidate_hypotheses)
        if policy.calibration_status in (CALIB_DECLARED, CALIB_CALIBRATED):
            proc["sampling_declared"] = True
        return proc


@dataclass
class UnloadCalibrationObservation:
    """One observed (shift_cycle -> expected cell_index) pair from walking-one / golden."""

    shift_cycle: int
    expected_cell_index: int
    n_cells: int
    chain_direction: str = "SI_TO_SO"


def calibrate_unload_strobe(
    observations: Sequence[UnloadCalibrationObservation],
    *,
    edt_configuration_cycles: int = 0,
    edt_pipeline_latency: int = 0,
) -> SamplingPolicy:
    """
    Choose PRE_EDGE vs POST_EDGE from known unload→cell pairs.

    For SI_TO_SO: cell = (N-1) - (shift_cycle + post_offset) after EDT/pipe adjustment.
    """
    if not observations:
        return SamplingPolicy(
            calibration_status=CALIB_UNCALIBRATED,
            calibration_source="NO_OBSERVATIONS",
            calibration_notes=["No unload calibration observations supplied."],
            candidate_hypotheses=["PRE_EDGE+SAME_EDGE", "POST_EDGE+NEXT_EDGE_SETTLED"],
        )

    scores = {"PRE_EDGE": 0, "POST_EDGE": 0}
    for obs in observations:
        for edge, adv in (("PRE_EDGE", False), ("POST_EDGE", True)):
            pol = SamplingPolicy(
                strobe_edge_relation=edge,
                post_edge_advances_cell=adv,
                capture_q_sample=(
                    CAPTURE_Q_NEXT_EDGE_SETTLED if edge == "POST_EDGE" else CAPTURE_Q_SAME_EDGE
                ),
                calibration_status=CALIB_CALIBRATED,
            )
            cell, _eff, st = pol.map_unload_shift_to_cell_index(
                n_cells=obs.n_cells,
                shift_cycle=obs.shift_cycle,
                chain_direction=obs.chain_direction,
                edt_configuration_cycles=edt_configuration_cycles,
                edt_pipeline_latency=edt_pipeline_latency,
            )
            if st == "MAPPED_OK" and cell == int(obs.expected_cell_index):
                scores[edge] += 1

    n = len(observations)
    if scores["PRE_EDGE"] == n and scores["POST_EDGE"] < n:
        return SamplingPolicy(
            strobe_edge_relation="PRE_EDGE",
            post_edge_advances_cell=False,
            capture_q_sample=CAPTURE_Q_SAME_EDGE,
            calibration_status=CALIB_CALIBRATED,
            calibration_source="UNLOAD_WALKING_OR_GOLDEN",
            calibration_notes=[f"Matched PRE_EDGE on {n}/{n} observations."],
        )
    if scores["POST_EDGE"] == n and scores["PRE_EDGE"] < n:
        return SamplingPolicy(
            strobe_edge_relation="POST_EDGE",
            post_edge_advances_cell=True,
            capture_q_sample=CAPTURE_Q_NEXT_EDGE_SETTLED,
            calibration_status=CALIB_CALIBRATED,
            calibration_source="UNLOAD_WALKING_OR_GOLDEN",
            calibration_notes=[f"Matched POST_EDGE on {n}/{n} observations."],
        )
    if scores["PRE_EDGE"] == n and scores["POST_EDGE"] == n:
        return SamplingPolicy(
            strobe_edge_relation="PRE_EDGE",
            post_edge_advances_cell=False,
            capture_q_sample=CAPTURE_Q_SAME_EDGE,
            calibration_status=CALIB_AMBIGUOUS,
            calibration_source="UNLOAD_WALKING_OR_GOLDEN",
            calibration_notes=["Both PRE_EDGE and POST_EDGE matched all observations."],
            candidate_hypotheses=["PRE_EDGE+SAME_EDGE", "POST_EDGE+NEXT_EDGE_SETTLED"],
        )
    return SamplingPolicy(
        strobe_edge_relation="PRE_EDGE",
        post_edge_advances_cell=False,
        capture_q_sample=CAPTURE_Q_SAME_EDGE,
        calibration_status=CALIB_AMBIGUOUS,
        calibration_source="UNLOAD_WALKING_OR_GOLDEN",
        calibration_notes=[
            f"Inconclusive calibration scores PRE={scores['PRE_EDGE']} POST={scores['POST_EDGE']} / {n}."
        ],
        candidate_hypotheses=["PRE_EDGE+SAME_EDGE", "POST_EDGE+NEXT_EDGE_SETTLED"],
    )


def case16_u3b_physical_calibration_observations(n_cells: int = 1087) -> List[UnloadCalibrationObservation]:
    """
    Physical event truth from Case16 u3b VCD (see ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION):
      shift_cycle 886 observes Capture-settled state of cell 199 (uart_core_sync_rx_intq),
      not cell 200. TB samples ScanOut with `#1` after posedge → POST_EDGE.
    """
    return [
        UnloadCalibrationObservation(
            shift_cycle=886,
            expected_cell_index=199,
            n_cells=int(n_cells),
            chain_direction="SI_TO_SO",
        )
    ]


def auto_calibrate_sampling_from_vcd_and_flog(
    ir: object,
    val_snaps: Sequence[Dict[str, int]],
    xmask_snaps: Sequence[Dict[str, int]],
) -> Optional[SamplingPolicy]:
    """
    Automatically calibrate ``SamplingPolicy`` (PRE_EDGE vs POST_EDGE) from
    physical VCD waveform anchors + failure-log unload coordinates when the
    input Spec did not explicitly declare ``strobe_edge_relation``.

    Physical anchors (independent of SamplingPolicy):
      1. Capture-X anchor: at the capture strobe snapshot (or next settled edge),
         compare whether the PRE_EDGE candidate cell ``(N-1)-eff`` or the
         POST_EDGE candidate cell ``(N-1)-(eff+1)`` physically holds X in
         ``xmask_snaps`` for an X/Z failure-log record.
      2. Shift-transition violation anchor: during active shift cycles
         (``SE == se_active`` and async reset inactive), identify scan cells
         whose VCD transition violates ``Q_k(t) == Q_{k-1}(t-1)``. For the
         earliest unload failure record, check whether ``c_pre`` or ``c_post``
         uniquely matches the physical violating cell in VCD.
    """
    tl = getattr(ir, "timeline_ir", None)
    cur_pol = getattr(tl, "sampling_policy", None) if tl is not None else None
    if isinstance(cur_pol, SamplingPolicy) and cur_pol.calibration_status in (
        CALIB_DECLARED,
        CALIB_CALIBRATED,
    ):
        return cur_pol

    proc = dict(getattr(ir, "test_procedure", None) or {})
    existing = SamplingPolicy.from_test_procedure(proc)
    if existing.calibration_status in (CALIB_DECLARED, CALIB_CALIBRATED):
        if tl is not None:
            tl.sampling_policy = existing
        return existing

    flog_recs = list(getattr(ir, "failure_log_records", None) or [])
    scan_chains = getattr(ir, "scan_chains", None) or {}
    if not flog_recs or not val_snaps or not scan_chains:
        return existing

    edt_cfg = int(
        getattr(ir, "edt_configuration_cycles", 0)
        or proc.get("edt_configuration_cycles", 0)
        or 0
    )
    edt_pipe = int(proc.get("edt_pipeline_latency", 0) or 0)
    chain_dir = str(proc.get("chain_direction", "SI_TO_SO") or "SI_TO_SO")
    se_sig = str(getattr(ir, "scan_enable_signal", "") or "")
    se_act = int(getattr(ir, "scan_enable_active_val", 1))

    pre_pol = SamplingPolicy(strobe_edge_relation="PRE_EDGE", post_edge_advances_cell=False)
    post_pol = SamplingPolicy(strobe_edge_relation="POST_EDGE", post_edge_advances_cell=True)

    observations: List[UnloadCalibrationObservation] = []
    detected_capture_q_sample: Optional[str] = None

    for ch in scan_chains.values():
        cells = list(getattr(ch, "cells", None) or [])
        n_cells = len(cells)
        if n_cells <= 1:
            continue
        cell_by_idx = {int(c.cell_index): c for c in cells}
        ch_id = str(getattr(ch, "chain_id", "") or "")
        so_port = str(getattr(ch, "scan_out_port", "") or "")

        ch_recs = [
            r
            for r in flog_recs
            if len(scan_chains) == 1
            or str(getattr(r, "chain_or_channel", "")) in (ch_id, so_port)
        ]
        if not ch_recs:
            continue

        # --- Boundary Range Guard: if all records map cleanly under PRE_EDGE
        #     (including shift_cycle == n_cells - 1) while POST_EDGE pushes at least
        #     one record out of bounds, the coordinate system is strictly PRE_EDGE. ---
        all_pre_ok = True
        any_post_oob = False
        for r in ch_recs:
            sc = int(getattr(r, "shift_cycle", -1))
            c_pre, _, st_pre = pre_pol.map_unload_shift_to_cell_index(
                n_cells=n_cells,
                shift_cycle=sc,
                chain_direction=chain_dir,
                edt_configuration_cycles=edt_cfg,
                edt_pipeline_latency=edt_pipe,
            )
            _, _, st_post = post_pol.map_unload_shift_to_cell_index(
                n_cells=n_cells,
                shift_cycle=sc,
                chain_direction=chain_dir,
                edt_configuration_cycles=edt_cfg,
                edt_pipeline_latency=edt_pipe,
            )
            if st_pre != "MAPPED_OK":
                all_pre_ok = False
            elif st_post != "MAPPED_OK":
                any_post_oob = True
                observations.append(
                    UnloadCalibrationObservation(
                        shift_cycle=sc,
                        expected_cell_index=c_pre,
                        n_cells=n_cells,
                        chain_direction=chain_dir,
                    )
                )
        if all_pre_ok and any_post_oob:
            continue

        # --- Anchor 1: Capture-X physical cell in xmask_snaps ---
        detected_capture_q_sample: Optional[str] = None
        x_recs = [
            r
            for r in ch_recs
            if str(getattr(r, "simulated_symbol", "") or "").strip().upper() in ("X", "Z")
        ]
        if x_recs and xmask_snaps:
            # Locate capture cycle(s) where SE != se_act after shift activity
            cap_only_snaps: List[int] = []
            seen_shift = False
            for t_i, vs in enumerate(val_snaps):
                se_v = vs.get(se_sig) if se_sig else None
                if se_v == se_act:
                    seen_shift = True
                elif seen_shift and se_v is not None and se_v != se_act:
                    cap_only_snaps.append(t_i)

            x_cells_vcd = set()
            if cap_only_snaps:
                t_last_cap = cap_only_snaps[-1]
                if 0 <= t_last_cap < len(xmask_snaps):
                    xm = xmask_snaps[t_last_cap]
                    for idx, c_obj in cell_by_idx.items():
                        if xm.get(c_obj.rtl_signal, 0) == 1:
                            x_cells_vcd.add(idx)
                if x_cells_vcd:
                    detected_capture_q_sample = CAPTURE_Q_SAME_EDGE
                elif t_last_cap + 1 < len(xmask_snaps):
                    xm_next = xmask_snaps[t_last_cap + 1]
                    for idx, c_obj in cell_by_idx.items():
                        if xm_next.get(c_obj.rtl_signal, 0) == 1:
                            x_cells_vcd.add(idx)
                    if x_cells_vcd:
                        detected_capture_q_sample = CAPTURE_Q_NEXT_EDGE_SETTLED
            else:
                for t_i in range(len(xmask_snaps)):
                    xm = xmask_snaps[t_i]
                    for idx, c_obj in cell_by_idx.items():
                        if xm.get(c_obj.rtl_signal, 0) == 1:
                            x_cells_vcd.add(idx)
                    if x_cells_vcd:
                        break

            for r in x_recs:
                sc = int(getattr(r, "shift_cycle", -1))
                c_pre, _, st_pre = pre_pol.map_unload_shift_to_cell_index(
                    n_cells=n_cells,
                    shift_cycle=sc,
                    chain_direction=chain_dir,
                    edt_configuration_cycles=edt_cfg,
                    edt_pipeline_latency=edt_pipe,
                )
                c_post, _, st_post = post_pol.map_unload_shift_to_cell_index(
                    n_cells=n_cells,
                    shift_cycle=sc,
                    chain_direction=chain_dir,
                    edt_configuration_cycles=edt_cfg,
                    edt_pipeline_latency=edt_pipe,
                )
                hit_pre = st_pre == "MAPPED_OK" and (c_pre in x_cells_vcd)
                hit_post = st_post == "MAPPED_OK" and (c_post in x_cells_vcd)
                if hit_pre ^ hit_post:
                    observations.append(
                        UnloadCalibrationObservation(
                            shift_cycle=sc,
                            expected_cell_index=c_pre if hit_pre else c_post,
                            n_cells=n_cells,
                            chain_direction=chain_dir,
                        )
                    )

        # --- Anchor 2: Local shift transition violation Q_k(t) != Q_{k-1}(t-1) ---
        if not observations and len(val_snaps) >= 2:
            shift_viol_cells = set()
            for t_i in range(1, len(val_snaps)):
                prev_v = val_snaps[t_i - 1]
                curr_v = val_snaps[t_i]
                prev_x = xmask_snaps[t_i - 1] if t_i - 1 < len(xmask_snaps) else {}
                curr_x = xmask_snaps[t_i] if t_i < len(xmask_snaps) else {}
                se_eff = se_sig
                if se_eff and curr_v.get(se_eff, se_act) != se_act:
                    continue
                if se_eff and prev_v.get(se_eff, se_act) != se_act:
                    continue
                for idx, curr_cell in cell_by_idx.items():
                    if idx <= 0:
                        continue
                    prev_cell = cell_by_idx.get(idx - 1)
                    if prev_cell is None:
                        continue
                    rst_sig = getattr(curr_cell, "async_reset_signal", "") or ""
                    if rst_sig and rst_sig in curr_v:
                        rst_act = int(getattr(curr_cell, "async_reset_active_val", 0))
                        if curr_v.get(rst_sig) == rst_act or prev_v.get(rst_sig) == rst_act:
                            continue
                    set_sig = getattr(curr_cell, "async_set_signal", "") or ""
                    if set_sig and set_sig in curr_v:
                        set_act = int(getattr(curr_cell, "async_set_active_val", 0))
                        if curr_v.get(set_sig) == set_act or prev_v.get(set_sig) == set_act:
                            continue
                    q_sig = curr_cell.rtl_signal
                    pq_sig = prev_cell.rtl_signal
                    if q_sig not in curr_v or pq_sig not in prev_v:
                        continue
                    if curr_x.get(q_sig, 0) == 1 or prev_x.get(pq_sig, 0) == 1:
                        continue
                    exp_bit = int(prev_v[pq_sig])
                    if getattr(curr_cell, "polarity", "+") != getattr(prev_cell, "polarity", "+"):
                        exp_bit = 1 - exp_bit
                    if int(curr_v[q_sig]) != exp_bit:
                        shift_viol_cells.add(idx)

            if shift_viol_cells:
                sorted_recs = sorted(ch_recs, key=lambda r: int(getattr(r, "shift_cycle", 0)))
                for r in sorted_recs[:4]:
                    sc = int(getattr(r, "shift_cycle", -1))
                    c_pre, _, st_pre = pre_pol.map_unload_shift_to_cell_index(
                        n_cells=n_cells,
                        shift_cycle=sc,
                        chain_direction=chain_dir,
                        edt_configuration_cycles=edt_cfg,
                        edt_pipeline_latency=edt_pipe,
                    )
                    c_post, _, st_post = post_pol.map_unload_shift_to_cell_index(
                        n_cells=n_cells,
                        shift_cycle=sc,
                        chain_direction=chain_dir,
                        edt_configuration_cycles=edt_cfg,
                        edt_pipeline_latency=edt_pipe,
                    )
                    hit_pre = st_pre == "MAPPED_OK" and (c_pre in shift_viol_cells)
                    hit_post = st_post == "MAPPED_OK" and (c_post in shift_viol_cells)
                    if hit_pre ^ hit_post:
                        observations.append(
                            UnloadCalibrationObservation(
                                shift_cycle=sc,
                                expected_cell_index=c_pre if hit_pre else c_post,
                                n_cells=n_cells,
                                chain_direction=chain_dir,
                            )
                        )
                        break

        # --- Anchor 2b: Binary capture mismatch against STIL expected_capture_by_pattern ---
        if not observations and tl is not None:
            exp_by_pat = dict(getattr(tl, "expected_capture_by_pattern", None) or {})
            if not exp_by_pat and hasattr(tl, "build_pattern_expectations"):
                try:
                    tl.patterns = list(getattr(ir, "patterns", None) or [])
                    tl.build_pattern_expectations(scan_chains)
                    exp_by_pat = dict(getattr(tl, "expected_capture_by_pattern", None) or {})
                except Exception:
                    exp_by_pat = {}
            if exp_by_pat:
                cap_groups: List[List[int]] = []
                for t_i, vs in enumerate(val_snaps):
                    se_v = vs.get(se_sig) if se_sig else None
                    if se_v is not None and se_v != se_act:
                        if cap_groups and t_i == cap_groups[-1][-1] + 1:
                            cap_groups[-1].append(t_i)
                        else:
                            cap_groups.append([t_i])
                pat_list = [p.pattern_id for p in (getattr(ir, "patterns", None) or []) if getattr(p, "expected_unload_vectors", None)]
                cap_snaps_by_pat: Dict[str, int] = {}
                for g_idx, grp in enumerate(cap_groups):
                    if g_idx < len(pat_list):
                        cap_snaps_by_pat[pat_list[g_idx]] = grp[-1]
                for r in ch_recs[:6]:
                    pid = str(getattr(r, "pattern_id", "") or "")
                    t_cap = cap_snaps_by_pat.get(pid)
                    if t_cap is None or not (0 <= t_cap < len(val_snaps)):
                        continue
                    v_cap = val_snaps[t_cap]
                    sc = int(getattr(r, "shift_cycle", -1))
                    c_pre, _, st_pre = pre_pol.map_unload_shift_to_cell_index(
                        n_cells=n_cells,
                        shift_cycle=sc,
                        chain_direction=chain_dir,
                        edt_configuration_cycles=edt_cfg,
                        edt_pipeline_latency=edt_pipe,
                    )
                    c_post, _, st_post = post_pol.map_unload_shift_to_cell_index(
                        n_cells=n_cells,
                        shift_cycle=sc,
                        chain_direction=chain_dir,
                        edt_configuration_cycles=edt_cfg,
                        edt_pipeline_latency=edt_pipe,
                    )
                    mis_pre = False
                    mis_post = False
                    if st_pre == "MAPPED_OK" and c_pre in cell_by_idx:
                        sig_pre = cell_by_idx[c_pre].rtl_signal
                        exp_pre = exp_by_pat.get((pid, ch_id, c_pre))
                        if sig_pre in v_cap and exp_pre is not None:
                            mis_pre = (int(v_cap[sig_pre]) & 1) != int(exp_pre)
                    if st_post == "MAPPED_OK" and c_post in cell_by_idx:
                        sig_post = cell_by_idx[c_post].rtl_signal
                        exp_post = exp_by_pat.get((pid, ch_id, c_post))
                        if sig_post in v_cap and exp_post is not None:
                            mis_post = (int(v_cap[sig_post]) & 1) != int(exp_post)
                    if mis_pre ^ mis_post:
                        observations.append(
                            UnloadCalibrationObservation(
                                shift_cycle=sc,
                                expected_cell_index=c_pre if mis_pre else c_post,
                                n_cells=n_cells,
                                chain_direction=chain_dir,
                            )
                        )
                        break

        # --- Anchor 3: Unload baseline expected-value alignment at t_u0 = n_cells - 1 ---
        if not observations and len(val_snaps) >= n_cells:
            t_u0 = n_cells - 1
            snap_u0 = val_snaps[t_u0]
            x_u0 = xmask_snaps[t_u0] if t_u0 < len(xmask_snaps) else {}
            sorted_recs = sorted(ch_recs, key=lambda r: int(getattr(r, "shift_cycle", 0)))
            for r in sorted_recs[:8]:
                exp_sym = str(getattr(r, "expected_symbol", "") or "").strip().upper()
                if exp_sym not in ("0", "1", "L", "H"):
                    continue
                exp_bit = 1 if exp_sym in ("1", "H") else 0
                sc = int(getattr(r, "shift_cycle", -1))
                c_pre, _, st_pre = pre_pol.map_unload_shift_to_cell_index(
                    n_cells=n_cells,
                    shift_cycle=sc,
                    chain_direction=chain_dir,
                    edt_configuration_cycles=edt_cfg,
                    edt_pipeline_latency=edt_pipe,
                )
                c_post, _, st_post = post_pol.map_unload_shift_to_cell_index(
                    n_cells=n_cells,
                    shift_cycle=sc,
                    chain_direction=chain_dir,
                    edt_configuration_cycles=edt_cfg,
                    edt_pipeline_latency=edt_pipe,
                )
                cell_pre = cell_by_idx.get(c_pre) if st_pre == "MAPPED_OK" else None
                cell_post = cell_by_idx.get(c_post) if st_post == "MAPPED_OK" else None
                if cell_pre is None or cell_post is None:
                    continue
                sig_pre = cell_pre.rtl_signal
                sig_post = cell_post.rtl_signal
                if sig_pre not in snap_u0 or sig_post not in snap_u0:
                    continue
                if x_u0.get(sig_pre, 0) == 1 or x_u0.get(sig_post, 0) == 1:
                    continue
                match_pre = int(snap_u0[sig_pre]) == exp_bit
                match_post = int(snap_u0[sig_post]) == exp_bit
                if match_pre ^ match_post:
                    observations.append(
                        UnloadCalibrationObservation(
                            shift_cycle=sc,
                            expected_cell_index=c_pre if match_pre else c_post,
                            n_cells=n_cells,
                            chain_direction=chain_dir,
                        )
                    )

    if not observations:
        return existing

    calibrated = calibrate_unload_strobe(
        observations,
        edt_configuration_cycles=edt_cfg,
        edt_pipeline_latency=edt_pipe,
    )
    if calibrated.calibration_status == CALIB_CALIBRATED:
        if detected_capture_q_sample in (CAPTURE_Q_SAME_EDGE, CAPTURE_Q_NEXT_EDGE_SETTLED):
            calibrated.capture_q_sample = detected_capture_q_sample
        calibrated.calibration_source = "AUTO_VCD_FLOG_CALIBRATION"
        if tl is not None:
            tl.sampling_policy = calibrated
        merged_proc = SamplingPolicy.merge_into_procedure(proc, calibrated)
        ir.test_procedure = merged_proc  # type: ignore[attr-defined]
        proto_ir = getattr(ir, "protocol_ir", None)
        if proto_ir is not None:
            proto_ir.test_procedure = dict(merged_proc)
        return calibrated
    return existing
