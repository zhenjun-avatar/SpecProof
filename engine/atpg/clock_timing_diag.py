"""
Primitive P6: Clock / Timing Simulation Diagnosis.

Uses each clock domain's real edges, VCD timescale, sampling window, and local
clocks. Setup/hold/recovery/skew proofs require SDF annotation correlated by
instance, check type, and violation time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple

from engine.atpg.local_circuit_mbd import load_layer2_profiles
from frontend_passes.atpg_format_adapters import CanonicalScanIR


@dataclass
class ClockTimingResult:
    detected: bool
    fault_kind: str = ""
    clock_net: str = ""
    fail_cycle: int = -1
    requires_sdf: bool = False
    status: str = "NO_FAILURE_DETECTED"
    detail: str = ""
    events: List[Dict[str, object]] = field(default_factory=list)
    timescale: str = ""
    local_clock: str = ""
    sampling_window: Dict[str, object] = field(default_factory=dict)
    sdf_correlation: Dict[str, object] = field(default_factory=dict)
    dynamic_timing_proof: Dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "detected": self.detected,
            "fault_kind": self.fault_kind,
            "clock_net": self.clock_net,
            "fail_cycle": self.fail_cycle,
            "requires_sdf": self.requires_sdf,
            "status": self.status,
            "detail": self.detail,
            "events": self.events,
            "timescale": self.timescale,
            "local_clock": self.local_clock,
            "sampling_window": self.sampling_window,
            "sdf_correlation": self.sdf_correlation,
            "dynamic_timing_proof": self.dynamic_timing_proof,
        }


class ClockTimingDiagnoser:
    """P6 clock-event and timing-evidence checker."""

    @classmethod
    def extract_vcd_clock_trace(
        cls,
        vcd_path: Path,
        clock_nets: List[str],
        primary_clock: str = "",
    ) -> Dict[str, object]:
        """Parse timescale plus per-clock real edge timestamps from a VCD dump."""
        wanted = {c for c in clock_nets if c}
        id_to_names: Dict[str, List[str]] = {}
        scope_stack: List[str] = []
        timescale = ""
        in_header = True
        cur_time = 0
        last_val: Dict[str, int] = {c: 0 for c in wanted}
        edges: Dict[str, List[Dict[str, object]]] = {c: [] for c in wanted}
        sample_times: List[int] = []

        var_re = re.compile(r"^\$var\s+\S+\s+\d+\s+(\S+)\s+([^\s\$]+)")
        scope_re = re.compile(r"^\$scope\s+\S+\s+(\S+)\s+\$end")
        ts_re = re.compile(r"\$timescale\s+(.+?)\s+\$end", re.I)

        if not vcd_path.exists():
            return {"timescale": "", "edges": {}, "sample_times": []}

        text_head = vcd_path.read_text(encoding="utf-8", errors="ignore")
        m_ts = ts_re.search(text_head[:2000])
        if m_ts:
            timescale = m_ts.group(1).strip()

        with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
            pending: List[Tuple[str, int]] = []
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                if in_header:
                    if line.startswith("$timescale"):
                        m = ts_re.search(line)
                        if m:
                            timescale = m.group(1).strip()
                    if line.startswith("$scope"):
                        sm = scope_re.match(line)
                        if sm:
                            scope_stack.append(sm.group(1))
                        continue
                    if line.startswith("$upscope"):
                        if scope_stack:
                            scope_stack.pop()
                        continue
                    if line.startswith("$var"):
                        vm = var_re.match(line)
                        if vm:
                            vid, raw_name = vm.groups()
                            leaf = re.sub(r"\[\d+:\d+\]$", "", raw_name)
                            names = [leaf]
                            for s_idx in range(1, len(scope_stack)):
                                rel = scope_stack[s_idx:]
                                names.append("/".join(rel + [leaf]))
                            id_to_names[vid] = names
                        continue
                    if line.startswith("$enddefinitions"):
                        in_header = False
                    continue
                if line.startswith("#"):
                    cls._commit_clock_pending(pending, id_to_names, wanted, last_val, edges, cur_time)
                    pending.clear()
                    try:
                        cur_time = int(line[1:])
                    except ValueError:
                        cur_time = cur_time
                    continue
                if line[0] in ("0", "1"):
                    vid = line[1:].strip()
                    pending.append((vid, 1 if line[0] == "1" else 0))
            cls._commit_clock_pending(pending, id_to_names, wanted, last_val, edges, cur_time)

        # Sampling window is the interval between consecutive primary posedges.
        # Prefer the caller-declared local/shift clock; never pick an arbitrary set item.
        ordered = [c for c in clock_nets if c]
        primary = primary_clock if primary_clock in wanted else (ordered[0] if ordered else "")
        pos = [e["time"] for e in edges.get(primary, []) if e.get("edge") == "posedge"]
        if not pos:
            for cand in ordered:
                pos = [e["time"] for e in edges.get(cand, []) if e.get("edge") == "posedge"]
                if pos:
                    break
        for i, t in enumerate(pos):
            sample_times.append(int(t))
        return {
            "timescale": timescale,
            "edges": edges,
            "sample_times": sample_times,
        }

    @classmethod
    def diagnose(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        fail_cycle: int,
        clock_net: str,
        sdf_present: bool = False,
        timing_violations: Optional[List[Dict[str, object]]] = None,
        vcd_path: Optional[Path] = None,
        sdf_checks: Optional[List[Dict[str, object]]] = None,
        broken_cell_path: str = "",
        clock_domains: Optional[List[str]] = None,
        sdf_path: Optional[Path] = None,
        data_signals: Optional[List[str]] = None,
        reset_signal: str = "",
        prev_clock_net: str = "",
        prev_cell_path: str = "",
    ) -> ClockTimingResult:
        profiles = load_layer2_profiles()
        timing = profiles.get("timing_models.json", {})
        sdf_faults = set(timing.get("sdf_required_faults", []))
        events: List[Dict[str, object]] = []
        violations = list(timing_violations or [])
        local_clock = clock_net or ir.shift_clock
        domains = list(clock_domains or [])
        if local_clock and local_clock not in domains:
            domains.append(local_clock)
        for occ in getattr(ir, "clock_controllers", []) or []:
            if isinstance(occ, dict) and occ.get("clock_out_net"):
                c_out = str(occ["clock_out_net"])
                if c_out not in domains:
                    domains.append(c_out)

        trace = {"timescale": "", "edges": {}, "sample_times": []}
        if vcd_path is not None:
            trace = cls.extract_vcd_clock_trace(
                vcd_path,
                domains or [local_clock, ir.shift_clock],
                primary_clock=ir.shift_clock or local_clock,
            )
        timescale = str(trace.get("timescale") or "")
        sample_times = list(trace.get("sample_times") or [])
        sampling_window: Dict[str, object] = {}
        if 0 <= fail_cycle < len(sample_times):
            t_sample = sample_times[fail_cycle]
            prev_t = sample_times[fail_cycle - 1] if fail_cycle > 0 else 0
            sampling_window = {
                "fail_cycle": fail_cycle,
                "sample_time": t_sample,
                "window_start": prev_t,
                "window_end": t_sample,
                "timescale": timescale,
            }

        sdf_corr = cls._correlate_sdf(
            sdf_checks=list(sdf_checks or []),
            violations=violations,
            broken_cell_path=broken_cell_path,
            sampling_window=sampling_window,
        )

        # Check On-Chip Clock Controller (OCC) burst boundary health if OCC controllers are configured
        if getattr(ir, "clock_controllers", None) and val_snaps:
            from engine.atpg.dft_transform_pipeline import ClockBurstTransform

            occ_op = ClockBurstTransform(
                transform_id="p6_occ_clock_burst",
                params={"clock_controllers": list(ir.clock_controllers)},
            )
            occ_chk = occ_op.verify_boundary_health(ir, val_snaps, vcd_clock_trace=trace)
            if not occ_chk.healthy and occ_chk.fault_signature == "OCC_CAPTURE_PULSE_MISMATCH":
                return ClockTimingResult(
                    detected=True,
                    fault_kind="OCC_CAPTURE_PULSE_MISMATCH",
                    clock_net=occ_chk.violated_net or local_clock,
                    fail_cycle=fail_cycle,
                    requires_sdf=False,
                    status="ROOT_CAUSE_CANDIDATE",
                    detail=occ_chk.detail,
                    events=[occ_chk.to_dict()],
                    timescale=timescale,
                    local_clock=occ_chk.violated_net or local_clock,
                    sampling_window=sampling_window,
                    sdf_correlation=sdf_corr,
                )

        if violations and not sdf_present:
            return ClockTimingResult(
                detected=True,
                fault_kind="TIMING_VIOLATION_REQUIRES_SDF",
                clock_net=local_clock,
                fail_cycle=fail_cycle,
                requires_sdf=True,
                status="UNSUPPORTED_FEATURE",
                detail="Timing violations were reported, but SDF/STA evidence is required before a timing proof.",
                events=violations,
                timescale=timescale,
                local_clock=local_clock,
                sampling_window=sampling_window,
                sdf_correlation=sdf_corr,
            )

        # Self-developed COI Dynamic Timing Proof (zero external EDA dependency):
        # Correlates IEEE 1497 SDF delays/checks with observed VCD pin toggles in sampling_window.
        dyn_proof_dict: Dict[str, object] = {}
        if sdf_present and sdf_path is not None and Path(sdf_path).exists():
            from engine.atpg.coi_dynamic_timing import COIDynamicTimingEngine

            dyn_proof = COIDynamicTimingEngine.analyze(
                sdf_path=Path(sdf_path),
                vcd_path=vcd_path,
                broken_cell_path=broken_cell_path,
                clock_net=local_clock,
                data_signals=list(data_signals or []),
                reset_signal=reset_signal,
                prev_clock_net=prev_clock_net,
                prev_cell_path=prev_cell_path,
                sampling_window=sampling_window,
                static_sta_violations=violations,
            )
            dyn_proof_dict = dyn_proof.to_dict()
            if dyn_proof.proven:
                return ClockTimingResult(
                    detected=True,
                    fault_kind=dyn_proof.violation_kind,
                    clock_net=local_clock,
                    fail_cycle=fail_cycle,
                    requires_sdf=True,
                    status="LOCAL_CAUSE_PROVEN",
                    detail=dyn_proof.evidence_summary,
                    events=violations or dyn_proof.evaluated_checks,
                    timescale=timescale,
                    local_clock=local_clock,
                    sampling_window=sampling_window,
                    sdf_correlation=sdf_corr,
                    dynamic_timing_proof=dyn_proof_dict,
                )
            if dyn_proof.rejected_static_false_alarms:
                return ClockTimingResult(
                    detected=False,
                    fault_kind="",
                    clock_net=local_clock,
                    fail_cycle=fail_cycle,
                    requires_sdf=False,
                    status="NO_FAILURE_DETECTED",
                    detail=dyn_proof.evidence_summary,
                    events=events,
                    timescale=timescale,
                    local_clock=local_clock,
                    sampling_window=sampling_window,
                    sdf_correlation=sdf_corr,
                    dynamic_timing_proof=dyn_proof_dict,
                )

        if fail_cycle < 0 or fail_cycle >= len(val_snaps) or not local_clock:
            return ClockTimingResult(
                detected=False,
                detail="No clock event window is available.",
                timescale=timescale,
                local_clock=local_clock,
            )

        expected_events = getattr(ir.timeline_ir, "expected_clock_event_by_cycle", {})
        observed_events = getattr(ir.timeline_ir, "observed_clock_event_by_cycle", {})
        g = ir.timeline_ir.cycle_offset + fail_cycle
        snap = val_snaps[fail_cycle]
        observed_clk = snap.get(local_clock)
        if (
            observed_clk is not None
            and int(observed_clk) == 0
            and local_clock == ir.shift_clock
            and fail_cycle == len(val_snaps) - 1
            and fail_cycle > 0
            and int(val_snaps[fail_cycle - 1].get(local_clock, 0)) == 1
        ):
            observed_clk = 1
        expected_event = bool(expected_events.get(g, True))

        real_edges = list((trace.get("edges") or {}).get(local_clock, []))
        window_edges = []
        if sampling_window:
            w0 = int(sampling_window.get("window_start", 0) or 0)
            w1 = int(sampling_window.get("window_end", 0) or 0)
            window_edges = [e for e in real_edges if w0 < int(e.get("time", -1)) <= w1 or int(e.get("time", -1)) == w1]
        events.append(
            {
                "cycle": fail_cycle,
                "clock_net": local_clock,
                "expected_event": expected_event,
                "observed_clk": observed_clk,
                "observed_event": observed_events.get(g),
                "real_edges_in_window": window_edges,
                "timescale": timescale,
            }
        )

        if observed_clk is None and not real_edges:
            return ClockTimingResult(
                detected=False,
                clock_net=local_clock,
                fail_cycle=fail_cycle,
                detail="Local clock is not dumped; clock-event proof stays UNKNOWN.",
                events=events,
                status="INSUFFICIENT_EVIDENCE",
                timescale=timescale,
                local_clock=local_clock,
                sampling_window=sampling_window,
                sdf_correlation=sdf_corr,
            )

        has_real_posedge = any(e.get("edge") == "posedge" for e in window_edges) if window_edges else None
        if expected_event and (
            (observed_clk is not None and int(observed_clk) == 0)
            or (has_real_posedge is False and bool(real_edges))
        ):
            return ClockTimingResult(
                detected=True,
                fault_kind="MISSING_CLOCK_PULSE",
                clock_net=local_clock,
                fail_cycle=fail_cycle,
                status="ROOT_CAUSE_CANDIDATE",
                detail=f"Protocol expected a clock event on local clock '{local_clock}' at T={fail_cycle}, but no active edge was observed.",
                events=events,
                timescale=timescale,
                local_clock=local_clock,
                sampling_window=sampling_window,
                sdf_correlation=sdf_corr,
            )

        if (not expected_event) and (
            (observed_clk is not None and int(observed_clk) == 1)
            or (has_real_posedge is True)
        ):
            return ClockTimingResult(
                detected=True,
                fault_kind="EXTRA_CLOCK_PULSE",
                clock_net=local_clock,
                fail_cycle=fail_cycle,
                status="ROOT_CAUSE_CANDIDATE",
                detail=f"Protocol expected no clock event on '{local_clock}' at T={fail_cycle}, but a clock event was observed.",
                events=events,
                timescale=timescale,
                local_clock=local_clock,
                sampling_window=sampling_window,
                sdf_correlation=sdf_corr,
            )

        if (violations or sdf_corr.get("matched_checks")) and sdf_present:
            kinds = {str(v.get("kind", "")).upper() for v in violations}
            check_kinds = {str(c.get("check_type", "")).upper() for c in (sdf_corr.get("matched_checks") or [])}
            if kinds & sdf_faults or check_kinds or any("SETUP" in k or "HOLD" in k for k in kinds | check_kinds):
                return ClockTimingResult(
                    detected=True,
                    fault_kind="TIMING_VIOLATION_REQUIRES_SDF",
                    clock_net=local_clock,
                    fail_cycle=fail_cycle,
                    requires_sdf=True,
                    status="ROOT_CAUSE_CANDIDATE",
                    detail="SDF/STA timing checks correlate with the failing instance, check type, and sampling window.",
                    events=violations or list(sdf_corr.get("matched_checks") or []),
                    timescale=timescale,
                    local_clock=local_clock,
                    sampling_window=sampling_window,
                    sdf_correlation=sdf_corr,
                )

        return ClockTimingResult(
            detected=False,
            clock_net=local_clock,
            fail_cycle=fail_cycle,
            detail="Clock events match the expected timeline.",
            events=events,
            timescale=timescale,
            local_clock=local_clock,
            sampling_window=sampling_window,
            sdf_correlation=sdf_corr,
        )

    @classmethod
    def _commit_clock_pending(
        cls,
        pending: List[Tuple[str, int]],
        id_to_names: Dict[str, List[str]],
        wanted: set,
        last_val: Dict[str, int],
        edges: Dict[str, List[Dict[str, object]]],
        cur_time: int,
    ) -> None:
        for vid, val in pending:
            for name in id_to_names.get(vid, ()):
                leaf = name.split("/")[-1]
                target = name if name in wanted else (leaf if leaf in wanted else "")
                if not target:
                    continue
                prev = last_val.get(target, 0)
                if prev == 0 and val == 1:
                    edges.setdefault(target, []).append({"time": cur_time, "edge": "posedge", "value": 1})
                elif prev == 1 and val == 0:
                    edges.setdefault(target, []).append({"time": cur_time, "edge": "negedge", "value": 0})
                last_val[target] = val

    @classmethod
    def _correlate_sdf(
        cls,
        sdf_checks: List[Dict[str, object]],
        violations: List[Dict[str, object]],
        broken_cell_path: str,
        sampling_window: Dict[str, object],
    ) -> Dict[str, object]:
        leaf = (broken_cell_path or "").split("/")[-1]
        matched = []
        for chk in sdf_checks:
            inst = str(chk.get("instance", ""))
            if broken_cell_path and (broken_cell_path in inst or inst.endswith(leaf) or leaf and leaf in inst):
                matched.append(chk)
            elif not broken_cell_path:
                matched.append(chk)
        timed = []
        w0 = sampling_window.get("window_start")
        w1 = sampling_window.get("window_end")
        for v in violations:
            t = v.get("time")
            if t is None or w0 is None or w1 is None:
                timed.append(v)
                continue
            try:
                tv = float(t)
            except (TypeError, ValueError):
                timed.append(v)
                continue
            if float(w0) <= tv <= float(w1) + 1e-9:
                timed.append(v)
        return {
            "broken_cell_path": broken_cell_path,
            "matched_checks": matched,
            "timed_violations": timed,
            "sampling_window": sampling_window,
        }
