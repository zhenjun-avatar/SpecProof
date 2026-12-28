"""
Phase 7: Unified ATPG Protocol Timeline Compiler (`engine/atpg/protocol_timeline_compiler.py`).

Compiles a deterministic, unified spatio-temporal protocol schedule across:
  1. Single-capture and Multi-capture (`capture_pulse_count >= 1`, `capture_clock_sequence`,
     `capture_pulse_index = 0..K-1`).
  2. Launch-on-Shift (`LOS`) and Launch-on-Capture (`LOC` / broadside) transition ATPG modes,
     as well as standard Stuck-At (`STUCK_AT`).
  3. Pre-edge (`PRE_EDGE`) vs Post-edge (`POST_EDGE`) compare strobe timing.
  4. Multi-clock domain independent active edges (`posedge` / `negedge` per domain).
  5. EDT configuration cycles (`edt_configuration_cycles`) and output pipeline latency
     (`edt_pipeline_latency`).
  6. Overlapped Load/Unload across consecutive patterns (`overlapped_load_unload = True`,
     where `Call "load_unload"` simultaneously unloads Pattern `p-1` and loads Pattern `p`)
     as well as non-overlapped (`LOAD -> CAPTURE -> UNLOAD`) dumps.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple

from engine.atpg.sampling_semantics import SamplingPolicy


@dataclass
class UnifiedTimelinePoint:
    global_cycle: int
    pattern_id: str
    pattern_index: int
    unload_pattern_id: str
    phase: str  # "SHIFT_LOAD_UNLOAD" | "CAPTURE_STROBE" | "EDT_COMPRESSED_UNLOAD"
    phase_kind: str  # "EDT_CONFIG" | "LOAD" | "CAPTURE" | "UNLOAD" | "LOAD_UNLOAD_OVERLAP"
    transition_mode: str = "STUCK_AT"  # "STUCK_AT" | "LOC" | "LOS"
    capture_pulse_index: int = -1  # -1 during shift; 0..K-1 during capture
    capture_role: str = "NONE"  # "NONE" | "SINGLE_CAPTURE" | "LAUNCH_ON_CAPTURE" | "CAPTURE_AFTER_LAUNCH" | "LAUNCH_ON_SHIFT"
    shift_cycle: int = -1  # -1 during capture/config; 0..N-1 during active scan shift
    edt_config_cycle: int = -1  # 0..C_edt-1 during EDT configuration
    clock_domain: str = "UNKNOWN"
    active_clocks: List[str] = field(default_factory=list)
    physical_timestamp: int = 0
    compare_strobe: bool = False
    edge_relation: str = "PRE_EDGE"  # "PRE_EDGE" | "POST_EDGE"

    def to_dict(self) -> dict:
        return {
            "global_cycle": self.global_cycle,
            "pattern_id": self.pattern_id,
            "pattern_index": self.pattern_index,
            "unload_pattern_id": self.unload_pattern_id,
            "phase": self.phase,
            "phase_kind": self.phase_kind,
            "transition_mode": self.transition_mode,
            "capture_pulse_index": self.capture_pulse_index,
            "capture_role": self.capture_role,
            "shift_cycle": self.shift_cycle,
            "edt_config_cycle": self.edt_config_cycle,
            "clock_domain": self.clock_domain,
            "active_clocks": list(self.active_clocks),
            "physical_timestamp": self.physical_timestamp,
            "compare_strobe": self.compare_strobe,
            "edge_relation": self.edge_relation,
        }


@dataclass
class CompiledProtocolTimeline:
    timeline_source: str = "UNBUILT"
    n_shift_cells: int = 0
    edt_configuration_cycles: int = 0
    edt_pipeline_latency: int = 0
    capture_pulse_count: int = 1
    capture_clock_sequence: List[str] = field(default_factory=list)
    transition_mode: str = "STUCK_AT"
    overlapped_load_unload: bool = False
    edge_relation: str = "PRE_EDGE"
    sampling_policy: Optional[SamplingPolicy] = field(default=None, repr=False)
    default_clock_period_ps: int = 10000
    per_domain_active_edges: Dict[str, str] = field(default_factory=dict)
    points: List[UnifiedTimelinePoint] = field(default_factory=list)
    _by_global_cycle: Dict[int, UnifiedTimelinePoint] = field(default_factory=dict, repr=False)
    _unload_index: Dict[Tuple[str, int], UnifiedTimelinePoint] = field(default_factory=dict, repr=False)
    _capture_index: Dict[str, List[UnifiedTimelinePoint]] = field(default_factory=dict, repr=False)

    def rebuild_indices(self) -> None:
        self._by_global_cycle.clear()
        self._unload_index.clear()
        self._capture_index.clear()
        for pt in self.points:
            self._by_global_cycle[pt.global_cycle] = pt
            if pt.phase_kind in ("UNLOAD", "LOAD_UNLOAD_OVERLAP") and pt.shift_cycle >= 0 and pt.unload_pattern_id:
                self._unload_index[(pt.unload_pattern_id, pt.shift_cycle)] = pt
                base_p = pt.unload_pattern_id.split("_call")[0]
                self._unload_index.setdefault((base_p, pt.shift_cycle), pt)
            elif pt.phase_kind == "LOAD" and pt.shift_cycle >= 0 and pt.pattern_id:
                # Fallback for short-dump shift windows where unload occurs in the primary shift window
                self._unload_index.setdefault((pt.pattern_id, pt.shift_cycle), pt)
            if pt.phase == "CAPTURE_STROBE":
                self._capture_index.setdefault(pt.pattern_id, []).append(pt)
                base_p = pt.pattern_id.split("_call")[0]
                if base_p != pt.pattern_id:
                    self._capture_index.setdefault(base_p, []).append(pt)

    def point_at(self, global_cycle: int) -> Optional[UnifiedTimelinePoint]:
        return self._by_global_cycle.get(global_cycle)

    def find_unload_point(self, pattern_id: str, shift_cycle: int) -> Optional[UnifiedTimelinePoint]:
        pt = self._unload_index.get((pattern_id, shift_cycle))
        if pt is not None:
            return pt
        base_p = (pattern_id or "").split("_call")[0]
        return self._unload_index.get((base_p, shift_cycle))

    def find_capture_points(self, pattern_id: str) -> List[UnifiedTimelinePoint]:
        pts = self._capture_index.get(pattern_id)
        if pts:
            return pts
        base_p = (pattern_id or "").split("_call")[0]
        return self._capture_index.get(base_p, [])

    def to_dict(self) -> dict:
        capture_pts = [p.to_dict() for p in self.points if p.phase == "CAPTURE_STROBE"]
        return {
            "timeline_source": self.timeline_source,
            "n_shift_cells": self.n_shift_cells,
            "edt_configuration_cycles": self.edt_configuration_cycles,
            "edt_pipeline_latency": self.edt_pipeline_latency,
            "capture_pulse_count": self.capture_pulse_count,
            "capture_clock_sequence": list(self.capture_clock_sequence),
            "transition_mode": self.transition_mode,
            "overlapped_load_unload": self.overlapped_load_unload,
            "edge_relation": self.edge_relation,
            "sampling_policy": self.sampling_policy.to_dict() if self.sampling_policy is not None else None,
            "total_compiled_cycles": len(self.points),
            "per_domain_active_edges": dict(self.per_domain_active_edges),
            "capture_points": capture_pts,
        }


class ProtocolTimelineCompiler:
    """Deterministic Phase 7 Protocol Timeline Compiler."""

    @classmethod
    def compile(
        cls,
        chain_lengths: List[int],
        shift_clock: str = "UNKNOWN",
        capture_clock: str = "UNKNOWN",
        edt_configuration_cycles: int = 0,
        edt_pipeline_latency: int = 0,
        capture_pulse_count: int = 1,
        capture_clock_sequence: Optional[List[str]] = None,
        test_procedure: Optional[Dict[str, object]] = None,
        pattern_ids: Optional[List[str]] = None,
        total_cycles: Optional[int] = None,
        diagnosis_mode: str = "auto",
        per_domain_active_edges: Optional[Dict[str, str]] = None,
        cycle_timestamps: Optional[List[int]] = None,
        default_clock_period_ps: int = 10000,
    ) -> CompiledProtocolTimeline:
        proc = dict(test_procedure or {})
        n_cells = max(chain_lengths) if chain_lengths else 0
        c_edt = int(edt_configuration_cycles or proc.get("edt_configuration_cycles", 0) or 0)
        p_lat = int(edt_pipeline_latency or proc.get("edt_pipeline_latency", 0) or 0)
        n_shift_total = n_cells + c_edt + p_lat

        # Transition ATPG mode: STUCK_AT | LOC | LOS
        trans_mode = str(proc.get("transition_mode", "") or "").upper()
        if trans_mode not in ("STUCK_AT", "LOC", "LOS"):
            if bool(proc.get("launch_on_shift", False)):
                trans_mode = "LOS"
            elif bool(proc.get("launch_on_capture", False)):
                trans_mode = "LOC"
            else:
                trans_mode = "STUCK_AT"

        cap_count = int(
            proc.get("capture_cycle_count")
            or proc.get("capture_pulse_count")
            or capture_pulse_count
            or (2 if trans_mode == "LOC" else 1)
        )
        cap_seq = list(capture_clock_sequence or proc.get("capture_clock_sequence") or [])
        eff_shift_clk = shift_clock if shift_clock and shift_clock != "UNKNOWN" else "clk"
        eff_cap_clk = (
            capture_clock
            if capture_clock and capture_clock != "UNKNOWN"
            else eff_shift_clk
        )

        sampling = SamplingPolicy.from_test_procedure(proc)
        edge_rel = sampling.strobe_edge_relation

        overlapped = bool(proc.get("overlapped_load_unload", False))
        pats = [p for p in (pattern_ids or []) if p] or ["pattern_0"]
        domain_edges = dict(per_domain_active_edges or {eff_shift_clk: "posedge"})
        if eff_cap_clk not in domain_edges:
            domain_edges[eff_cap_clk] = domain_edges.get(eff_shift_clk, "posedge")
        for c_dom in cap_seq:
            if c_dom and c_dom not in domain_edges:
                domain_edges[c_dom] = "posedge"

        compiled = CompiledProtocolTimeline(
            n_shift_cells=n_cells,
            edt_configuration_cycles=c_edt,
            edt_pipeline_latency=p_lat,
            capture_pulse_count=cap_count,
            capture_clock_sequence=cap_seq,
            transition_mode=trans_mode,
            overlapped_load_unload=overlapped,
            edge_relation=edge_rel,
            sampling_policy=sampling,
            default_clock_period_ps=default_clock_period_ps,
            per_domain_active_edges=domain_edges,
        )

        def _ts(g_idx: int) -> int:
            if cycle_timestamps and 0 <= g_idx < len(cycle_timestamps):
                return int(cycle_timestamps[g_idx])
            return g_idx * default_clock_period_ps

        def _cap_clk_for_pulse(pulse_idx: int) -> str:
            if cap_seq and 0 <= pulse_idx < len(cap_seq):
                return cap_seq[pulse_idx]
            return eff_cap_clk

        def _cap_role(pulse_idx: int, total_pulses: int) -> str:
            if trans_mode == "LOC" and total_pulses >= 2:
                if pulse_idx == 0:
                    return "LAUNCH_ON_CAPTURE"
                if pulse_idx == total_pulses - 1:
                    return "CAPTURE_AFTER_LAUNCH"
                return f"INTERMEDIATE_CAPTURE_{pulse_idx}"
            if trans_mode == "LOS":
                return "CAPTURE_AFTER_LAUNCH"
            if total_pulses == 1:
                return "SINGLE_CAPTURE"
            return f"MULTI_CAPTURE_{pulse_idx}"

        phase_by_cycle = proc.get("phase_by_cycle")
        phase_schedule = proc.get("phase_schedule")
        horizon = int(total_cycles) if total_cycles and total_cycles > 0 else 0

        # Mode 1: Explicit `phase_by_cycle` or `phase_schedule`
        if (isinstance(phase_by_cycle, dict) and phase_by_cycle) or (
            isinstance(phase_schedule, list) and phase_schedule
        ):
            assigned: Dict[int, str] = {}
            if isinstance(phase_by_cycle, dict) and phase_by_cycle:
                compiled.timeline_source = "TEST_PROCEDURE_PHASE_BY_CYCLE"
                for k, v in phase_by_cycle.items():
                    assigned[int(k)] = str(v)
            else:
                compiled.timeline_source = "TEST_PROCEDURE_PHASE_SCHEDULE"
                cur = 0
                for step in phase_schedule:  # type: ignore[union-attr]
                    if not isinstance(step, dict):
                        continue
                    ph = str(step.get("phase", "SHIFT_LOAD_UNLOAD"))
                    cycs = int(step.get("cycles", 0) or 0)
                    for _ in range(max(0, cycs)):
                        assigned[cur] = ph
                        cur += 1
            eff_h = max(horizon, (max(assigned.keys()) + 1) if assigned else 0)
            pat_idx = 0
            cap_pulse = 0
            shift_cursor = 0
            seen_capture = False
            for g in range(eff_h):
                ph = assigned.get(g, "SHIFT_LOAD_UNLOAD")
                p_id = pats[min(pat_idx, len(pats) - 1)]
                if ph == "CAPTURE_STROBE":
                    c_clk = _cap_clk_for_pulse(cap_pulse)
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=pat_idx,
                            unload_pattern_id="",
                            phase="CAPTURE_STROBE",
                            phase_kind="CAPTURE",
                            transition_mode=trans_mode,
                            capture_pulse_index=cap_pulse,
                            capture_role=_cap_role(cap_pulse, cap_count),
                            shift_cycle=-1,
                            edt_config_cycle=-1,
                            clock_domain=c_clk,
                            active_clocks=[c_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=False,
                            edge_relation=edge_rel,
                        )
                    )
                    cap_pulse += 1
                    seen_capture = True
                    shift_cursor = 0
                else:
                    if cap_pulse > 0:
                        cap_pulse = 0
                    is_edt_cfg = shift_cursor < c_edt
                    s_cyc = -1 if is_edt_cfg else (shift_cursor - c_edt)
                    p_kind = "EDT_CONFIG" if is_edt_cfg else ("UNLOAD" if seen_capture else "LOAD")
                    c_role = (
                        "LAUNCH_ON_SHIFT"
                        if (trans_mode == "LOS" and p_kind == "LOAD" and s_cyc == n_cells - 1)
                        else "NONE"
                    )
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=pat_idx,
                            unload_pattern_id=p_id if p_kind == "UNLOAD" else "",
                            phase=ph,
                            phase_kind=p_kind,
                            transition_mode=trans_mode,
                            capture_pulse_index=-1,
                            capture_role=c_role,
                            shift_cycle=s_cyc,
                            edt_config_cycle=shift_cursor if is_edt_cfg else -1,
                            clock_domain=eff_shift_clk,
                            active_clocks=[eff_shift_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=(p_kind == "UNLOAD" and s_cyc >= p_lat),
                            edge_relation=edge_rel,
                        )
                    )
                    shift_cursor += 1
            compiled.rebuild_indices()
            return compiled

        # Mode 2: Overlapped multi-pattern Load/Unload schedule
        # Total cycles for P patterns = (P + 1) * n_shift_total + P * cap_count
        if overlapped and n_shift_total > 0:
            compiled.timeline_source = "OVERLAPPED_MULTI_PATTERN_SCHEDULE"
            g = 0
            num_pats = len(pats)
            for p_idx in range(num_pats + 1):
                is_first_load_only = p_idx == 0
                is_last_unload_only = p_idx == num_pats
                load_pat = pats[p_idx] if p_idx < num_pats else ""
                unload_pat = pats[p_idx - 1] if p_idx > 0 else ""
                active_pat = load_pat or unload_pat

                if is_first_load_only:
                    base_kind = "LOAD"
                elif is_last_unload_only:
                    base_kind = "UNLOAD"
                else:
                    base_kind = "LOAD_UNLOAD_OVERLAP"

                # Shift block (`c_edt` config cycles + `n_cells + p_lat` shift cycles)
                for s_raw in range(n_shift_total):
                    if horizon > 0 and g >= horizon:
                        break
                    is_cfg = s_raw < c_edt
                    s_cyc = -1 if is_cfg else (s_raw - c_edt)
                    p_kind = "EDT_CONFIG" if is_cfg else base_kind
                    has_strobe = (
                        not is_cfg
                        and base_kind in ("UNLOAD", "LOAD_UNLOAD_OVERLAP")
                        and p_lat <= s_cyc < (n_cells + p_lat)
                    )
                    c_role = (
                        "LAUNCH_ON_SHIFT"
                        if (
                            trans_mode == "LOS"
                            and not is_last_unload_only
                            and s_cyc == n_cells - 1
                        )
                        else "NONE"
                    )
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=active_pat,
                            pattern_index=min(p_idx, num_pats - 1),
                            unload_pattern_id=unload_pat if not is_cfg else "",
                            phase="SHIFT_LOAD_UNLOAD",
                            phase_kind=p_kind,
                            transition_mode=trans_mode,
                            capture_pulse_index=-1,
                            capture_role=c_role,
                            shift_cycle=s_cyc,
                            edt_config_cycle=s_raw if is_cfg else -1,
                            clock_domain=eff_shift_clk,
                            active_clocks=[eff_shift_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=has_strobe,
                            edge_relation=edge_rel,
                        )
                    )
                    g += 1

                # Capture block for Pattern `p_idx` (except after final tail unload)
                if not is_last_unload_only:
                    for c_idx in range(cap_count):
                        if horizon > 0 and g >= horizon:
                            break
                        c_clk = _cap_clk_for_pulse(c_idx)
                        compiled.points.append(
                            UnifiedTimelinePoint(
                                global_cycle=g,
                                pattern_id=load_pat,
                                pattern_index=p_idx,
                                unload_pattern_id="",
                                phase="CAPTURE_STROBE",
                                phase_kind="CAPTURE",
                                transition_mode=trans_mode,
                                capture_pulse_index=c_idx,
                                capture_role=_cap_role(c_idx, cap_count),
                                shift_cycle=-1,
                                edt_config_cycle=-1,
                                clock_domain=c_clk,
                                active_clocks=[c_clk],
                                physical_timestamp=_ts(g),
                                compare_strobe=False,
                                edge_relation=edge_rel,
                            )
                        )
                        g += 1
            compiled.rebuild_indices()
            return compiled

        # Mode 2b: Non-overlapped multi-pattern dump (`P * (LOAD N + CAPTURE K + UNLOAD N)`)
        n_pats = len(pats)
        k_cap = max(1, cap_count)
        non_ov_span = n_pats * (2 * n_shift_total + k_cap) if n_shift_total > 0 else 0
        if n_pats > 1 and not overlapped and n_shift_total > 0 and horizon >= non_ov_span:
            compiled.timeline_source = "NON_OVERLAPPED_MULTI_PATTERN_SCHEDULE"
            compiled.capture_pulse_count = k_cap
            g = 0
            for p_idx, p_id in enumerate(pats):
                for s_raw in range(n_shift_total):
                    if horizon > 0 and g >= horizon:
                        break
                    is_cfg = s_raw < c_edt
                    s_cyc = -1 if is_cfg else (s_raw - c_edt)
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=p_idx,
                            unload_pattern_id="",
                            phase="SHIFT_LOAD_UNLOAD",
                            phase_kind="EDT_CONFIG" if is_cfg else "LOAD",
                            transition_mode=trans_mode,
                            capture_pulse_index=-1,
                            capture_role=(
                                "LAUNCH_ON_SHIFT"
                                if (trans_mode == "LOS" and s_cyc == n_cells - 1)
                                else "NONE"
                            ),
                            shift_cycle=s_cyc,
                            edt_config_cycle=s_raw if is_cfg else -1,
                            clock_domain=eff_shift_clk,
                            active_clocks=[eff_shift_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=False,
                            edge_relation=edge_rel,
                        )
                    )
                    g += 1
                for c_idx in range(k_cap):
                    if horizon > 0 and g >= horizon:
                        break
                    c_clk = _cap_clk_for_pulse(c_idx)
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=p_idx,
                            unload_pattern_id="",
                            phase="CAPTURE_STROBE",
                            phase_kind="CAPTURE",
                            transition_mode=trans_mode,
                            capture_pulse_index=c_idx,
                            capture_role=_cap_role(c_idx, k_cap),
                            shift_cycle=-1,
                            edt_config_cycle=-1,
                            clock_domain=c_clk,
                            active_clocks=[c_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=False,
                            edge_relation=edge_rel,
                        )
                    )
                    g += 1
                for u_raw in range(n_shift_total):
                    if horizon > 0 and g >= horizon:
                        break
                    is_cfg = u_raw < c_edt
                    s_cyc = -1 if is_cfg else (u_raw - c_edt)
                    has_strobe = (not is_cfg) and (p_lat <= s_cyc < (n_cells + p_lat))
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=p_idx,
                            unload_pattern_id=p_id if not is_cfg else "",
                            phase="SHIFT_LOAD_UNLOAD",
                            phase_kind="EDT_CONFIG" if is_cfg else "UNLOAD",
                            transition_mode=trans_mode,
                            capture_pulse_index=-1,
                            capture_role="NONE",
                            shift_cycle=s_cyc,
                            edt_config_cycle=u_raw if is_cfg else -1,
                            clock_domain=eff_shift_clk,
                            active_clocks=[eff_shift_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=has_strobe,
                            edge_relation=edge_rel,
                        )
                    )
                    g += 1
            compiled.rebuild_indices()
            return compiled

        # Mode 3: Full-scan non-overlapped dump (`LOAD (N) -> CAPTURE (K) -> UNLOAD (N)`)
        full_scan = n_shift_total > 0 and horizon >= (2 * n_shift_total + 1)
        if full_scan:
            extra = horizon - (2 * n_shift_total)
            # Note: expected protocol timeline uses `cap_count` unless `extra` is within
            # standard single-pattern capture bounds and no explicit override was set.
            if "capture_cycle_count" not in proc and 1 <= extra <= 8:
                eff_cap_count = extra
            else:
                eff_cap_count = max(1, cap_count)
            compiled.capture_pulse_count = eff_cap_count
            compiled.timeline_source = "FULL_SCAN_CHAIN_LENGTH_DUMP_ALIGNMENT"
            p_id = pats[0]
            for g in range(horizon):
                if g < n_shift_total:
                    is_cfg = g < c_edt
                    s_cyc = -1 if is_cfg else (g - c_edt)
                    c_role = (
                        "LAUNCH_ON_SHIFT"
                        if (trans_mode == "LOS" and s_cyc == n_cells - 1)
                        else "NONE"
                    )
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=0,
                            unload_pattern_id="",
                            phase="SHIFT_LOAD_UNLOAD",
                            phase_kind="EDT_CONFIG" if is_cfg else "LOAD",
                            transition_mode=trans_mode,
                            capture_pulse_index=-1,
                            capture_role=c_role,
                            shift_cycle=s_cyc,
                            edt_config_cycle=g if is_cfg else -1,
                            clock_domain=eff_shift_clk,
                            active_clocks=[eff_shift_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=False,
                            edge_relation=edge_rel,
                        )
                    )
                elif g < n_shift_total + eff_cap_count:
                    c_idx = g - n_shift_total
                    c_clk = _cap_clk_for_pulse(c_idx)
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=0,
                            unload_pattern_id="",
                            phase="CAPTURE_STROBE",
                            phase_kind="CAPTURE",
                            transition_mode=trans_mode,
                            capture_pulse_index=c_idx,
                            capture_role=_cap_role(c_idx, eff_cap_count),
                            shift_cycle=-1,
                            edt_config_cycle=-1,
                            clock_domain=c_clk,
                            active_clocks=[c_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=False,
                            edge_relation=edge_rel,
                        )
                    )
                else:
                    u_raw = g - (n_shift_total + eff_cap_count)
                    is_cfg = u_raw < c_edt
                    s_cyc = -1 if is_cfg else (u_raw - c_edt)
                    has_strobe = (not is_cfg) and (p_lat <= s_cyc < (n_cells + p_lat))
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=0,
                            unload_pattern_id=p_id if not is_cfg else "",
                            phase="SHIFT_LOAD_UNLOAD",
                            phase_kind="EDT_CONFIG" if is_cfg else "UNLOAD",
                            transition_mode=trans_mode,
                            capture_pulse_index=-1,
                            capture_role="NONE",
                            shift_cycle=s_cyc,
                            edt_config_cycle=u_raw if is_cfg else -1,
                            clock_domain=eff_shift_clk,
                            active_clocks=[eff_shift_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=has_strobe,
                            edge_relation=edge_rel,
                        )
                    )
            compiled.rebuild_indices()
            return compiled

        # Mode 4: Short-dump capture procedure or short-dump shift window
        eff_h = horizon if horizon > 0 else max(1, n_shift_total)
        p_id = pats[0]
        if diagnosis_mode == "capture_x" or str(proc.get("dump_kind", "")) == "load_then_capture":
            compiled.timeline_source = "SHORT_DUMP_CAPTURE_PROCEDURE"
            cap_start = max(0, eff_h - max(1, cap_count))
            for g in range(eff_h):
                if g < cap_start:
                    is_cfg = g < c_edt
                    s_cyc = -1 if is_cfg else (g - c_edt)
                    c_role = (
                        "LAUNCH_ON_SHIFT"
                        if (trans_mode == "LOS" and g == cap_start - 1)
                        else "NONE"
                    )
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=0,
                            unload_pattern_id="",
                            phase="SHIFT_LOAD_UNLOAD",
                            phase_kind="EDT_CONFIG" if is_cfg else "LOAD",
                            transition_mode=trans_mode,
                            capture_pulse_index=-1,
                            capture_role=c_role,
                            shift_cycle=s_cyc,
                            edt_config_cycle=g if is_cfg else -1,
                            clock_domain=eff_shift_clk,
                            active_clocks=[eff_shift_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=False,
                            edge_relation=edge_rel,
                        )
                    )
                else:
                    c_idx = g - cap_start
                    c_clk = _cap_clk_for_pulse(c_idx)
                    compiled.points.append(
                        UnifiedTimelinePoint(
                            global_cycle=g,
                            pattern_id=p_id,
                            pattern_index=0,
                            unload_pattern_id="",
                            phase="CAPTURE_STROBE",
                            phase_kind="CAPTURE",
                            transition_mode=trans_mode,
                            capture_pulse_index=c_idx,
                            capture_role=_cap_role(c_idx, max(1, eff_h - cap_start)),
                            shift_cycle=-1,
                            edt_config_cycle=-1,
                            clock_domain=c_clk,
                            active_clocks=[c_clk],
                            physical_timestamp=_ts(g),
                            compare_strobe=False,
                            edge_relation=edge_rel,
                        )
                    )
        else:
            compiled.timeline_source = "SHORT_DUMP_SHIFT_WINDOW"
            for g in range(eff_h):
                is_cfg = g < c_edt
                s_cyc = -1 if is_cfg else (g - c_edt)
                compiled.points.append(
                    UnifiedTimelinePoint(
                        global_cycle=g,
                        pattern_id=p_id,
                        pattern_index=0,
                        unload_pattern_id=p_id if not is_cfg else "",
                        phase="SHIFT_LOAD_UNLOAD",
                        phase_kind="EDT_CONFIG" if is_cfg else "LOAD",
                        transition_mode=trans_mode,
                        capture_pulse_index=-1,
                        capture_role="NONE",
                        shift_cycle=s_cyc,
                        edt_config_cycle=g if is_cfg else -1,
                        clock_domain=eff_shift_clk,
                        active_clocks=[eff_shift_clk],
                        physical_timestamp=_ts(g),
                        compare_strobe=(not is_cfg and s_cyc >= p_lat),
                        edge_relation=edge_rel,
                    )
                )

        compiled.rebuild_indices()
        return compiled

    @classmethod
    def extract_vcd_cycle_timestamps(
        cls,
        vcd_path: Optional[Path],
        clock_names: Tuple[str, ...] = ("clk", "clk_i", "scan_clk", "clock"),
        clock_edge: str = "posedge",
    ) -> List[int]:
        """Extracts physical VCD `#timestamp` values at each active clock edge."""
        if not vcd_path or not vcd_path.exists():
            return []
        var_re = re.compile(
            r"^\$var\s+\S+\s+\d+\s+(\S+)\s+([^\s\$]+)(?:\s+\[\d+:\d+\])?\s+\$end"
        )
        clk_ids: set = set()
        in_header = True
        in_dumpoff = False
        prev_clk = 0 if clock_edge != "negedge" else 1
        pending_clk: Optional[int] = None
        current_ts = 0
        timestamps: List[int] = []

        with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                if in_header:
                    if line.startswith("$var"):
                        m = var_re.match(line)
                        if m:
                            vid, raw_name = m.groups()
                            leaf = re.sub(r"\[\d+:\d+\]$", "", raw_name).lstrip("\\")
                            if leaf in clock_names:
                                clk_ids.add(vid)
                    elif line.startswith("$enddefinitions"):
                        in_header = False
                        if not clk_ids:
                            return []
                    continue
                if line.startswith("$dumpoff"):
                    in_dumpoff = True
                    pending_clk = None
                    continue
                if line.startswith("$dumpon"):
                    in_dumpoff = False
                    pending_clk = None
                    continue
                if line.startswith("$") or in_dumpoff:
                    continue
                if line.startswith("#"):
                    if pending_clk is not None:
                        if clock_edge == "posedge" and prev_clk == 0 and pending_clk == 1:
                            timestamps.append(current_ts)
                        elif clock_edge == "negedge" and prev_clk == 1 and pending_clk == 0:
                            timestamps.append(current_ts)
                        prev_clk = pending_clk
                        pending_clk = None
                    try:
                        current_ts = int(line[1:].strip())
                    except ValueError:
                        pass
                    continue
                if line[0] in ("0", "1", "x", "X", "z", "Z"):
                    vid = line[1:].strip()
                    if vid in clk_ids:
                        pending_clk = 1 if line[0] == "1" else 0

        if pending_clk is not None:
            if clock_edge == "posedge" and prev_clk == 0 and pending_clk == 1:
                timestamps.append(current_ts)
            elif clock_edge == "negedge" and prev_clk == 1 and pending_clk == 0:
                timestamps.append(current_ts)
        return timestamps
