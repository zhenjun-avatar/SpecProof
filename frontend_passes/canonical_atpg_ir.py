"""
Layer 4: Six-Model Canonical ATPG Semantic IR (`frontend_passes/canonical_atpg_ir.py`).

Splits the monolithic ATPG representation into composable semantic models
(see `docs/ATPG_UNIVERSAL_SIM_DEBUG_ROOT_SOLUTION.md`):
  1. `DesignIR`: Structural & RTL netlist semantics, pin-role tainting, lockup latches, unresolved cells.
  2. `ScanIR`: Scan chains, scan cells, lockup latch boundaries, and compression networks.
  3. `ProtocolIR`: Shift/capture clocks, scan enable polarity, STIL `SignalGroups`, macro protocols, EDT config cycles.
  4. `TimelineIR`: Independent protocol-expected vs waveform-observed phase schedules; expected phase is never inferred from measured SE.
  5. `ObservationIR`: Epistemic values and dialect-parsed failure log records.
  5b. `CausalIR`: Cross-frame origin / path / competing hypotheses (Phase 2).
  6. `EvidenceIR`: Diagnosis maturity, counterfactual SAT proof, minimal prime implicant, verification checklist.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple


# ============================================================================
# 0. Phase 6 Admission & Input/Protocol Consistency Statuses
# ============================================================================

PHASE6_ADMISSION_STATUSES = (
    "INPUT_VALIDATED",
    "INPUT_INCONSISTENT",
    "PROTOCOL_MISMATCH",
    "REFERENCE_MISMATCH",
    "UNSUPPORTED_SEMANTICS",
)


# ============================================================================
# 1. DesignIR — Structural & RTL Netlist Semantic Model
# ============================================================================

@dataclass
class TaintedPinRole:
    net_name: str
    role: str  # "SCAN_ENABLE" | "ASYNC_RESET" | "ASYNC_SET" | "TEST_MODE" | "SHIFT_CLOCK" | "CAPTURE_CLOCK"
    root_port: str
    inversion_parity: int = 0  # 0 = same polarity as root_port, 1 = inverted through INV tree
    active_val: int = 1

    def to_dict(self) -> dict:
        return {
            "net_name": self.net_name,
            "role": self.role,
            "root_port": self.root_port,
            "inversion_parity": self.inversion_parity,
            "active_val": self.active_val,
        }


@dataclass
class LockupLatchDescriptor:
    inst_name: str
    cell_type: str
    d_net: str
    q_net: str
    clock_net: str = "UNKNOWN"
    active_level: int = 0  # 0 = negative-level transparent latch (standard DFT lockup latch)

    def to_dict(self) -> dict:
        return {
            "inst_name": self.inst_name,
            "cell_type": self.cell_type,
            "d_net": self.d_net,
            "q_net": self.q_net,
            "clock_net": self.clock_net,
            "active_level": self.active_level,
        }


@dataclass
class UnresolvedCellRecord:
    inst_name: str
    cell_type: str
    connected_pins: Dict[str, str] = field(default_factory=dict)
    output_nets: List[str] = field(default_factory=list)
    input_nets: List[str] = field(default_factory=list)
    line: int = 0

    def to_dict(self) -> dict:
        return {
            "inst_name": self.inst_name,
            "cell_type": self.cell_type,
            "connected_pins": self.connected_pins,
            "output_nets": self.output_nets,
            "input_nets": self.input_nets,
            "line": self.line,
        }


@dataclass
class DesignIR:
    module_name: str
    tainted_pin_roles: Dict[str, TaintedPinRole] = field(default_factory=dict)
    lockup_latches: Dict[str, LockupLatchDescriptor] = field(default_factory=dict)
    unresolved_cells: List[UnresolvedCellRecord] = field(default_factory=list)
    identifier_norm_map: Dict[str, str] = field(default_factory=dict)
    active_foundry_profile: str = "generic_foundry_v1"
    semantic_audit: Dict[str, object] = field(default_factory=dict)

    @staticmethod
    def normalize_identifier(raw_id: str) -> str:
        """
        Normalizes escaped Verilog identifiers (`\\u_core/reg[0] `), hierarchical slashes,
        and bracket indices into canonical lookup keys while preserving original names.
        """
        s = raw_id.strip()
        if s.startswith("\\"):
            s = s[1:].strip()
        return s

    def to_dict(self) -> dict:
        return {
            "module_name": self.module_name,
            "active_foundry_profile": self.active_foundry_profile,
            "tainted_pin_roles": {k: v.to_dict() for k, v in self.tainted_pin_roles.items()},
            "lockup_latches": {k: v.to_dict() for k, v in self.lockup_latches.items()},
            "unresolved_cells": [u.to_dict() for u in self.unresolved_cells],
            "semantic_audit": dict(self.semantic_audit) if self.semantic_audit else {},
        }


# ============================================================================
# 2. ScanIR — Scan Chain, Cell & Compactor Model
# ============================================================================

@dataclass
class CanonicalScanCell:
    chain_id: str
    cell_index: int
    cell_path: str
    rtl_signal: str
    reg_bit: int = 0
    polarity: str = "+"  # "+" (non-inverting) or "!" (inverting)
    clock_domain: str = "UNKNOWN"
    clock_active_edge: str = "posedge"  # "posedge" | "negedge"
    se_signal: str = "UNKNOWN"
    se_active_val: int = 1
    async_reset_signal: str = ""
    async_reset_active_val: int = 0
    async_set_signal: str = ""
    async_set_active_val: int = 0
    data_enable_signal: str = ""
    data_enable_active_val: int = 1
    retention_signal: str = ""
    retention_active_val: int = 1
    isolation_signal: str = ""
    isolation_active_val: int = 1
    isolation_clamp_val: int = 0
    cell_semantics_profile: str = "generic_foundry_v1"
    next_state_priority: List[str] = field(default_factory=list)
    has_preceding_lockup_latch: bool = False
    preceding_lockup_inst: str = ""
    d_expr_override: str = ""
    mbff_group_id: str = ""
    mbff_bit_index: int = 0
    mbff_width: int = 1

    def to_dict(self) -> dict:
        d: Dict[str, object] = {
            "cell_index": self.cell_index,
            "cell_path": self.cell_path,
            "rtl_signal": self.rtl_signal,
            "reg_bit": self.reg_bit,
            "polarity": self.polarity,
            "clock_domain": self.clock_domain,
            "clock_active_edge": self.clock_active_edge,
            "se_signal": self.se_signal,
            "se_active_val": self.se_active_val,
            "async_reset_signal": self.async_reset_signal,
            "async_reset_active_val": self.async_reset_active_val,
            "cell_semantics_profile": self.cell_semantics_profile,
            "has_preceding_lockup_latch": self.has_preceding_lockup_latch,
        }
        if self.preceding_lockup_inst:
            d["preceding_lockup_inst"] = self.preceding_lockup_inst
        if self.async_set_signal:
            d["async_set_signal"] = self.async_set_signal
            d["async_set_active_val"] = self.async_set_active_val
        if self.data_enable_signal:
            d["data_enable_signal"] = self.data_enable_signal
            d["data_enable_active_val"] = self.data_enable_active_val
        if self.retention_signal:
            d["retention_signal"] = self.retention_signal
            d["retention_active_val"] = self.retention_active_val
        if self.isolation_signal:
            d["isolation_signal"] = self.isolation_signal
            d["isolation_active_val"] = self.isolation_active_val
            d["isolation_clamp_val"] = self.isolation_clamp_val
        if self.next_state_priority:
            d["next_state_priority"] = list(self.next_state_priority)
        if self.mbff_group_id:
            d["mbff_group_id"] = self.mbff_group_id
            d["mbff_bit_index"] = int(self.mbff_bit_index)
            d["mbff_width"] = int(self.mbff_width)
        return d


@dataclass
class CanonicalScanChain:
    chain_id: str
    scan_in_port: str
    scan_out_port: str
    cells: List[CanonicalScanCell] = field(default_factory=list)
    is_internal_compressed_chain: bool = False

    def to_dict(self) -> dict:
        return {
            "chain_id": self.chain_id,
            "scan_in_port": self.scan_in_port,
            "scan_out_port": self.scan_out_port,
            "is_internal_compressed_chain": self.is_internal_compressed_chain,
            "cells": [c.to_dict() for c in self.cells],
        }


@dataclass
class ScanIR:
    scan_chains: Dict[str, CanonicalScanChain] = field(default_factory=dict)
    compression_network: Dict[str, object] = field(default_factory=lambda: {"enabled": False})
    fabric_network: Dict[str, object] = field(default_factory=lambda: {"enabled": False})
    dft_transform_stack: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict:
        out: Dict[str, object] = {
            "scan_chains": [ch.to_dict() for ch in self.scan_chains.values()],
            "compression_network": self.compression_network or {"enabled": False},
        }
        if self.fabric_network and self.fabric_network.get("enabled"):
            out["fabric_network"] = dict(self.fabric_network)
        if self.dft_transform_stack:
            out["dft_transform_stack"] = list(self.dft_transform_stack)
        return out


# ============================================================================
# 3. ProtocolIR — Test Protocol, STIL SignalGroups & Timing Rules
# ============================================================================

@dataclass
class ProtocolIR:
    vendor_tool: str = "Generic_IEEE1450"
    shift_clock: str = "UNKNOWN"
    capture_clock: str = "UNKNOWN"
    scan_enable_signal: str = "UNKNOWN"
    scan_enable_active_val: int = 1
    test_mode_constraints: Dict[str, int] = field(default_factory=dict)
    edt_configuration_cycles: int = 0
    signal_groups: Dict[str, List[str]] = field(default_factory=dict)
    macro_names: List[str] = field(default_factory=list)
    test_procedure: Dict[str, object] = field(default_factory=dict)
    stil_signals: Dict[str, str] = field(default_factory=dict)
    capture_pulse_count: int = 1
    capture_clock_sequence: List[str] = field(default_factory=list)
    clock_controllers: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict:
        out: Dict[str, object] = {
            "shift_clock": self.shift_clock,
            "capture_clock": self.capture_clock,
            "scan_enable_signal": self.scan_enable_signal,
            "scan_enable_active_val": self.scan_enable_active_val,
            "test_mode_constraints": self.test_mode_constraints,
            "edt_configuration_cycles": self.edt_configuration_cycles,
            "signal_groups": self.signal_groups,
            "test_procedure": self.test_procedure,
            "stil_signals": dict(self.stil_signals),
            "capture_pulse_count": self.capture_pulse_count,
            "capture_clock_sequence": list(self.capture_clock_sequence),
        }
        if self.clock_controllers:
            out["clock_controllers"] = list(self.clock_controllers)
        return out


# ============================================================================
# 4. TimelineIR — Multi-Pattern Spatio-Temporal Coordinate Model
# ============================================================================

@dataclass
class CanonicalPatternVector:
    pattern_id: str
    phase: str  # "SHIFT_LOAD_UNLOAD" | "CAPTURE_STROBE" | "EDT_COMPRESSED_UNLOAD"
    call_index: int = 0
    shift_in_vectors: Dict[str, str] = field(default_factory=dict)
    expected_unload_vectors: Dict[str, str] = field(default_factory=dict)
    capture_pi_forces: Dict[str, int] = field(default_factory=dict)
    edt_mask_controls: Dict[str, int] = field(default_factory=dict)


@dataclass
class TimelineIR:
    patterns: List[CanonicalPatternVector] = field(default_factory=list)
    # Keyed by `(pattern_id, chain_id, cell_index) -> expected_bit (0 or 1)`
    # Prevents Pattern N+1 from overwriting Pattern N's expected values!
    expected_capture_by_pattern: Dict[Tuple[str, str, int], int] = field(default_factory=dict)
    # Separated Expected vs Observed timeline schedules
    expected_phase_by_cycle: Dict[int, str] = field(default_factory=dict)
    observed_phase_by_cycle: Dict[int, str] = field(default_factory=dict)
    expected_se_by_cycle: Dict[int, int] = field(default_factory=dict)
    observed_se_by_cycle: Dict[int, int] = field(default_factory=dict)
    expected_reset_inactive_by_cycle: Dict[int, bool] = field(default_factory=dict)
    observed_reset_by_cycle: Dict[int, int] = field(default_factory=dict)
    expected_clock_event_by_cycle: Dict[int, bool] = field(default_factory=dict)
    observed_clock_event_by_cycle: Dict[int, bool] = field(default_factory=dict)
    expected_test_mode_by_cycle: Dict[int, Dict[str, int]] = field(default_factory=dict)
    fault_hypotheses: List[Dict[str, object]] = field(default_factory=list)
    timeline_source: str = "UNBUILT"
    cycle_offset: int = 0
    total_cycles: int = 0
    protocol_violations: List[Dict[str, object]] = field(default_factory=list)
    compiled_protocol_timeline: Dict[str, object] = field(default_factory=dict)
    unified_compare_coordinates: List[Dict[str, object]] = field(default_factory=list)
    sampling_policy: Optional[object] = field(default=None, repr=False)
    _compiled_timeline_obj: Optional[object] = field(default=None, repr=False)

    def build_pattern_expectations(self, scan_chains: Dict[str, CanonicalScanChain]) -> None:
        self.expected_capture_by_pattern.clear()
        port_to_chain = {
            ch.scan_out_port: cid
            for cid, ch in scan_chains.items()
            if ch.scan_out_port and ch.scan_out_port != "UNKNOWN"
        }
        for pat in self.patterns:
            for key, vec in pat.expected_unload_vectors.items():
                cid = key if key in scan_chains else port_to_chain.get(key, "")
                if cid not in scan_chains:
                    continue
                chain = scan_chains[cid]
                n_cells = len(chain.cells)
                for shift_cyc, chv in enumerate(vec):
                    if chv not in ("L", "H", "0", "1"):
                        continue
                    # STIL unload streams are shift-cycle ordered: cycle 0 is the
                    # first bit leaving ScanOut, which is cell index `n-1`.
                    cell_idx = n_cells - 1 - shift_cyc
                    if not (0 <= cell_idx < n_cells):
                        continue
                    raw_b = 1 if chv in ("H", "1") else 0
                    if chain.cells[cell_idx].polarity == "!":
                        raw_b ^= 1
                    self.expected_capture_by_pattern[(pat.pattern_id, cid, cell_idx)] = raw_b
                    # Also index under base pattern name without `_call<N>` suffix
                    base_pat = pat.pattern_id.split("_call")[0]
                    self.expected_capture_by_pattern[(base_pat, cid, cell_idx)] = raw_b

    def expected_phase_at(self, local_t: int) -> str:
        return self.expected_phase_by_cycle.get(self.cycle_offset + local_t, "SHIFT_LOAD_UNLOAD")

    def observed_phase_at(self, local_t: int) -> str:
        return self.observed_phase_by_cycle.get(self.cycle_offset + local_t, "SHIFT_LOAD_UNLOAD")

    def build_observed_timeline(
        self,
        val_snaps: List[Dict[str, int]],
        se_signal: str,
        se_active_val: int,
        cycle_offset: int = 0,
        clock_signal: str = "",
        reset_signal: str = "",
    ) -> None:
        """Observed phase comes only from the measured scan-enable waveform."""
        self.observed_phase_by_cycle.clear()
        self.observed_se_by_cycle.clear()
        self.observed_reset_by_cycle.clear()
        self.observed_clock_event_by_cycle.clear()
        for t, snap in enumerate(val_snaps):
            g = cycle_offset + t
            se_v = int(snap.get(se_signal, se_active_val))
            self.observed_se_by_cycle[g] = se_v
            if se_v == se_active_val:
                self.observed_phase_by_cycle[g] = "SHIFT_LOAD_UNLOAD"
            else:
                self.observed_phase_by_cycle[g] = "CAPTURE_STROBE"
            if clock_signal and clock_signal in snap:
                self.observed_clock_event_by_cycle[g] = int(snap[clock_signal]) == 1
            if reset_signal and reset_signal in snap:
                self.observed_reset_by_cycle[g] = int(snap[reset_signal])

    def build_expected_timeline(
        self,
        n_snaps: int,
        chain_lengths: List[int],
        se_active_val: int,
        edt_configuration_cycles: int = 0,
        test_procedure: Optional[Dict[str, object]] = None,
        patterns: Optional[List[CanonicalPatternVector]] = None,
        cycle_offset: int = 0,
        total_cycles: Optional[int] = None,
        diagnosis_mode: str = "auto",
    ) -> None:
        """
        Builds the protocol-expected phase schedule without reading measured SE.

        Sources, in order:
          1. Explicit `test_procedure.phase_by_cycle` / `phase_schedule`
          2. Full-scan alignment from ScanLength / chain length and dump horizon
          3. Short-dump shift window, with capture strobes only when the procedure
             or `diagnosis_mode==capture_x` declares a capture window
        """
        self.expected_phase_by_cycle.clear()
        self.expected_se_by_cycle.clear()
        self.expected_reset_inactive_by_cycle.clear()
        self.expected_clock_event_by_cycle.clear()
        self.expected_test_mode_by_cycle.clear()
        self.cycle_offset = cycle_offset
        procedure = dict(test_procedure or {})
        horizon = int(total_cycles) if total_cycles and total_cycles > 0 else (cycle_offset + n_snaps)
        self.total_cycles = horizon
        n_shift = max(chain_lengths) if chain_lengths else 0
        n_shift += int(edt_configuration_cycles or 0)
        se_inactive = 1 - int(se_active_val)

        phase_by_cycle = procedure.get("phase_by_cycle")
        phase_schedule = procedure.get("phase_schedule")
        capture_count = int(
            procedure.get("capture_cycle_count")
            or procedure.get("capture_pulse_count")
            or 1
        )
        source = "CHAIN_LENGTH_ALIGNMENT"

        assigned: Dict[int, str] = {}
        if isinstance(phase_by_cycle, dict) and phase_by_cycle:
            source = "TEST_PROCEDURE_PHASE_BY_CYCLE"
            for k, v in phase_by_cycle.items():
                assigned[int(k)] = str(v)
        elif isinstance(phase_schedule, list) and phase_schedule:
            source = "TEST_PROCEDURE_PHASE_SCHEDULE"
            cursor = 0
            for step in phase_schedule:
                if not isinstance(step, dict):
                    continue
                phase = str(step.get("phase", "SHIFT_LOAD_UNLOAD"))
                cycles = int(step.get("cycles", 0) or 0)
                for _ in range(max(0, cycles)):
                    assigned[cursor] = phase
                    cursor += 1
        else:
            stil_has_capture = any(
                getattr(p, "phase", "") == "CAPTURE_STROBE" for p in (patterns or [])
            )
            pipe_lat = int(procedure.get("edt_pipeline_latency", 0) or 0)
            n_shift_eff = n_shift + pipe_lat
            pat_list = [p for p in (patterns or []) if getattr(p, "pattern_id", "")]
            overlapped = bool(procedure.get("overlapped_load_unload", False))
            k_cap = max(1, capture_count)
            non_ov_span = (
                len(pat_list) * (2 * n_shift_eff + k_cap) if n_shift_eff > 0 else 0
            )
            full_scan = n_shift > 0 and horizon >= (2 * n_shift + 1)
            if (
                len(pat_list) > 1
                and not overlapped
                and n_shift_eff > 0
                and horizon >= non_ov_span
            ):
                # PatternForge / production TBs emit LOAD -> CAPTURE(K) -> UNLOAD per pattern.
                # Treating the whole dump as one LOAD/CAPTURE/UNLOAD window mislabels later
                # capture pulses as shift cycles and fabricates shift-invariant failures.
                source = "NON_OVERLAPPED_MULTI_PATTERN_SCHEDULE"
                cursor = 0
                for _pat in pat_list:
                    for _ in range(n_shift_eff):
                        if cursor < horizon:
                            assigned[cursor] = "SHIFT_LOAD_UNLOAD"
                            cursor += 1
                    for _ in range(k_cap):
                        if cursor < horizon:
                            assigned[cursor] = "CAPTURE_STROBE"
                            cursor += 1
                    for _ in range(n_shift_eff):
                        if cursor < horizon:
                            assigned[cursor] = "SHIFT_LOAD_UNLOAD"
                            cursor += 1
            elif full_scan:
                extra = horizon - (2 * n_shift)
                if 1 <= extra <= 8:
                    capture_count = extra
                elif stil_has_capture:
                    capture_count = max(1, capture_count)
                source = "FULL_SCAN_CHAIN_LENGTH_DUMP_ALIGNMENT"
                for g in range(horizon):
                    if g < n_shift:
                        assigned[g] = "SHIFT_LOAD_UNLOAD"
                    elif g < n_shift + capture_count:
                        assigned[g] = "CAPTURE_STROBE"
                    else:
                        assigned[g] = "SHIFT_LOAD_UNLOAD"
            elif diagnosis_mode == "capture_x" or str(procedure.get("dump_kind", "")) == "load_then_capture":
                source = "SHORT_DUMP_CAPTURE_PROCEDURE"
                cap_start = max(0, horizon - max(1, capture_count))
                for g in range(horizon):
                    assigned[g] = "CAPTURE_STROBE" if g >= cap_start else "SHIFT_LOAD_UNLOAD"
            else:
                source = "SHORT_DUMP_SHIFT_WINDOW"
                for g in range(horizon):
                    assigned[g] = "SHIFT_LOAD_UNLOAD"

        self.timeline_source = source
        for g in range(horizon):
            phase = assigned.get(g, "SHIFT_LOAD_UNLOAD")
            self.expected_phase_by_cycle[g] = phase
            if phase == "CAPTURE_STROBE":
                self.expected_se_by_cycle[g] = se_inactive
                self.expected_reset_inactive_by_cycle[g] = False
            else:
                self.expected_se_by_cycle[g] = int(se_active_val)
                self.expected_reset_inactive_by_cycle[g] = True
            # Snapshots are posedge-sampled, so a legal cycle expects a local clock event.
            self.expected_clock_event_by_cycle[g] = True
            tm = procedure.get("test_mode_constraints")
            if isinstance(tm, dict):
                self.expected_test_mode_by_cycle[g] = {str(k): int(v) for k, v in tm.items()}

        # Phase 7: Also compile unified protocol timeline (`ProtocolTimelineCompiler`)
        from engine.atpg.protocol_timeline_compiler import ProtocolTimelineCompiler
        from engine.atpg.sampling_semantics import SamplingPolicy

        # Single sampling contract for mapper / locator / evidence promotion.
        self.sampling_policy = SamplingPolicy.from_test_procedure(procedure)

        pat_ids = [p.pattern_id for p in (patterns or self.patterns or []) if getattr(p, "pattern_id", "")]
        compiled_tl = ProtocolTimelineCompiler.compile(
            chain_lengths=chain_lengths,
            shift_clock=str(procedure.get("shift_clock", "clk") or "clk"),
            capture_clock=str(procedure.get("capture_clock", "clk") or "clk"),
            edt_configuration_cycles=edt_configuration_cycles,
            edt_pipeline_latency=int(procedure.get("edt_pipeline_latency", 0) or 0),
            capture_pulse_count=capture_count,
            capture_clock_sequence=list(procedure.get("capture_clock_sequence") or []),
            test_procedure=procedure,
            pattern_ids=pat_ids,
            total_cycles=horizon,
            diagnosis_mode=diagnosis_mode,
        )
        self._compiled_timeline_obj = compiled_tl
        self.compiled_protocol_timeline = compiled_tl.to_dict()

    def compare_expected_vs_observed(self) -> None:
        self.protocol_violations.clear()
        for g, exp_phase in self.expected_phase_by_cycle.items():
            obs_phase = self.observed_phase_by_cycle.get(g)
            if obs_phase is None:
                continue
            if exp_phase != obs_phase:
                self.protocol_violations.append(
                    {
                        "cycle": g,
                        "expected_phase": exp_phase,
                        "observed_phase": obs_phase,
                        "expected_se": self.expected_se_by_cycle.get(g),
                        "observed_se": self.observed_se_by_cycle.get(g),
                    }
                )
        for g, exp_event in self.expected_clock_event_by_cycle.items():
            obs_event = self.observed_clock_event_by_cycle.get(g)
            if obs_event is None:
                continue
            if bool(exp_event) != bool(obs_event):
                self.protocol_violations.append(
                    {
                        "cycle": g,
                        "kind": "CLOCK_EVENT",
                        "expected_clock_event": exp_event,
                        "observed_clock_event": obs_event,
                    }
                )
        for g, exp_inactive in self.expected_reset_inactive_by_cycle.items():
            obs_rst = self.observed_reset_by_cycle.get(g)
            if obs_rst is None or not exp_inactive:
                continue
            if int(obs_rst) == 0:
                self.protocol_violations.append(
                    {
                        "cycle": g,
                        "kind": "RESET_DURING_SHIFT",
                        "expected_reset_inactive": True,
                        "observed_reset": obs_rst,
                    }
                )

    def build_expected_vs_observed_timeline(
        self,
        val_snaps: List[Dict[str, int]],
        se_signal: str,
        se_active_val: int,
        chain_lengths: List[int],
        edt_configuration_cycles: int = 0,
        test_procedure: Optional[Dict[str, object]] = None,
        patterns: Optional[List[CanonicalPatternVector]] = None,
        cycle_offset: int = 0,
        total_cycles: Optional[int] = None,
        diagnosis_mode: str = "auto",
        clock_signal: str = "",
        reset_signal: str = "",
    ) -> None:
        """
        Builds Expected Timeline from protocol sources and Observed Timeline from SE.
        Measured SE never decides the expected protocol phase.
        """
        self.build_expected_timeline(
            n_snaps=len(val_snaps),
            chain_lengths=chain_lengths,
            se_active_val=se_active_val,
            edt_configuration_cycles=edt_configuration_cycles,
            test_procedure=test_procedure,
            patterns=patterns,
            cycle_offset=cycle_offset,
            total_cycles=total_cycles,
            diagnosis_mode=diagnosis_mode,
        )
        self.build_observed_timeline(
            val_snaps=val_snaps,
            se_signal=se_signal,
            se_active_val=se_active_val,
            cycle_offset=cycle_offset,
            clock_signal=clock_signal,
            reset_signal=reset_signal,
        )
        self.compare_expected_vs_observed()

    def to_dict(self) -> dict:
        return {
            "timeline_source": self.timeline_source,
            "cycle_offset": self.cycle_offset,
            "total_cycles": self.total_cycles,
            "expected_phase_by_cycle": {str(k): v for k, v in self.expected_phase_by_cycle.items()},
            "observed_phase_by_cycle": {str(k): v for k, v in self.observed_phase_by_cycle.items()},
            "expected_se_by_cycle": {str(k): v for k, v in self.expected_se_by_cycle.items()},
            "observed_se_by_cycle": {str(k): v for k, v in self.observed_se_by_cycle.items()},
            "expected_reset_inactive_by_cycle": {str(k): v for k, v in self.expected_reset_inactive_by_cycle.items()},
            "observed_reset_by_cycle": {str(k): v for k, v in self.observed_reset_by_cycle.items()},
            "expected_clock_event_by_cycle": {str(k): v for k, v in self.expected_clock_event_by_cycle.items()},
            "observed_clock_event_by_cycle": {str(k): v for k, v in self.observed_clock_event_by_cycle.items()},
            "fault_hypotheses": self.fault_hypotheses,
            "protocol_violations": self.protocol_violations,
            "compiled_protocol_timeline": dict(self.compiled_protocol_timeline),
            "unified_compare_coordinates": list(self.unified_compare_coordinates),
            "sampling_policy": (
                self.sampling_policy.to_dict()
                if self.sampling_policy is not None and hasattr(self.sampling_policy, "to_dict")
                else None
            ),
        }


# ============================================================================
# 5. ObservationIR — Failure Logs, Waveform Observations & Epistemic States
# ============================================================================

@dataclass
class FailureLogRecord:
    pattern_id: str
    chain_or_channel: str
    shift_cycle: int
    expected_symbol: str  # "L", "H", "0", "1"
    simulated_symbol: str  # "L", "H", "X", "Z", "0", "1"
    sim_time_ns: Optional[int] = None
    dialect_profile_id: str = "builtin_default"
    coordinate_type: str = "PATTERN_SHIFT"
    cycle_index_base: int = 0


@dataclass
class DialectValidationReport:
    profile_id: str
    matched_records: int = 0
    unmatched_suspicious_lines: List[str] = field(default_factory=list)
    out_of_range_records: List[Dict[str, object]] = field(default_factory=list)
    unmapped_channels: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "profile_id": self.profile_id,
            "matched_records": self.matched_records,
            "unmatched_suspicious_lines": self.unmatched_suspicious_lines,
            "out_of_range_records": self.out_of_range_records,
            "unmapped_channels": self.unmapped_channels,
        }


@dataclass
class ObservationIR:
    failure_log_records: List[FailureLogRecord] = field(default_factory=list)
    dialect_validation: Optional[DialectValidationReport] = None
    missing_waveform_signals: List[str] = field(default_factory=list)
    unreported_channel_policy: str = "ASSUME_PASS_WITH_WARNING"

    def to_dict(self) -> dict:
        return {
            "failure_log_records_count": len(self.failure_log_records),
            "dialect_validation": self.dialect_validation.to_dict() if self.dialect_validation else None,
            "missing_waveform_signals": self.missing_waveform_signals,
            "unreported_channel_policy": self.unreported_channel_policy,
        }


# ============================================================================
# 5b. CausalIR — Cross-frame origin / path / competing hypotheses
# ============================================================================

FACT_LABELS = (
    "OBSERVED",
    "DECLARED",
    "DERIVED",
    "INFERRED",
    "UNKNOWN",
)

EPISTEMIC_VALUES = (
    "LOGIC_0",
    "LOGIC_1",
    "UNKNOWN_X",
    "HIGHZ_Z",
    "MASKED",
    "UNOBSERVED_MISSING",
    "OUT_OF_RANGE",
)

# Terminal / intermediate origin taxonomy (Phase 2). Modeled scan/seq Q is never a
# BLACKBOX_OUTPUT terminal root — at most SEQUENTIAL_FORWARDER.
ORIGIN_CLASSES = (
    "PRIMARY_INPUT_X",
    "UNINIT_STATE",
    "UNRESOLVED_BLACKBOX",
    "ASYNC_CDC_BOUNDARY",
    "CLOCK_CONTROL",
    "RESET_SET",
    "MEMORY_UNINIT",
    "SEQUENTIAL_FORWARDER",
    "PROTOCOL_SAMPLE",
    "UNKNOWN_ORIGIN",
)


@dataclass
class CausalEvent:
    """One node on a causal chain: object @ time_frame with epistemic/fact labels."""

    object_id: str
    mechanism: str = ""
    time_frame: int = -1
    origin_class: str = "UNKNOWN_ORIGIN"
    fact_label: str = "UNKNOWN"
    epistemic_value: str = "UNKNOWN_X"
    conditions: Dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "object_id": self.object_id,
            "mechanism": self.mechanism,
            "time_frame": self.time_frame,
            "origin_class": self.origin_class,
            "fact_label": self.fact_label,
            "epistemic_value": self.epistemic_value,
            "conditions": dict(self.conditions),
        }


@dataclass
class CausalHypothesis:
    """One competing explanation for a failure set."""

    hypothesis_id: str
    origin_class: str
    origin_object: str
    mechanism: str = ""
    time_frame: int = -1
    path: List[str] = field(default_factory=list)
    explained_compare_ids: List[str] = field(default_factory=list)
    fact_label: str = "INFERRED"
    status: str = "CANDIDATE"  # CANDIDATE | ACTIVE | MASKED | REFUTED | INSUFFICIENT
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "hypothesis_id": self.hypothesis_id,
            "origin_class": self.origin_class,
            "origin_object": self.origin_object,
            "mechanism": self.mechanism,
            "time_frame": self.time_frame,
            "path": list(self.path),
            "explained_compare_ids": list(self.explained_compare_ids),
            "fact_label": self.fact_label,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class CausalIR:
    """
    Cross-frame causal model shared by Dual-Rail / MBD / EvidenceVerifier.

    Hard rule: unobserved ≠ 0 ≠ X ≠ Blackbox. Modeled sequential Q is a stage
    (`SEQUENTIAL_FORWARDER`), not a terminal blackbox origin.
    """

    events: List[CausalEvent] = field(default_factory=list)
    hypotheses: List[CausalHypothesis] = field(default_factory=list)
    active_path: List[str] = field(default_factory=list)
    sequential_forwarders: List[str] = field(default_factory=list)
    terminal_origins: List[str] = field(default_factory=list)
    unexplained_compare_ids: List[str] = field(default_factory=list)
    status: str = "UNBUILT"  # UNBUILT | PARTIAL | PROVEN_TO_ORIGIN | INSUFFICIENT | AMBIGUOUS

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "events": [e.to_dict() for e in self.events],
            "hypotheses": [h.to_dict() for h in self.hypotheses],
            "active_path": list(self.active_path),
            "sequential_forwarders": list(self.sequential_forwarders),
            "terminal_origins": list(self.terminal_origins),
            "unexplained_compare_ids": list(self.unexplained_compare_ids),
        }

    @property
    def has_exogenous_terminal(self) -> bool:
        return any(
            h.origin_class not in ("SEQUENTIAL_FORWARDER", "UNKNOWN_ORIGIN", "PROTOCOL_SAMPLE")
            and h.status == "ACTIVE"
            for h in self.hypotheses
        )


# ============================================================================
# 6. EvidenceIR — Trustworthy Proof & Verification Model (Layer 6)
# ============================================================================

DIAGNOSIS_EVIDENCE_LEVELS = (
    "NO_FAILURE_DETECTED",
    "FAILURE_OBSERVED",
    "DIVERGENCE_LOCATED",
    "BEHAVIOR_VIOLATION_PROVEN",
    "ROOT_CAUSE_CANDIDATE",
    "ROOT_CAUSE_PROVEN",
    "VERIFIED_BY_REPLAY",
    "AMBIGUOUS",
    "MODEL_INCONSISTENT",
    "INPUT_INCONSISTENT",
    "PROTOCOL_MISMATCH",
    "REFERENCE_MISMATCH",
    "UNSUPPORTED_SEMANTICS",
    "INSUFFICIENT_EVIDENCE",
    "UNSUPPORTED_FEATURE",
    "INCONCLUSIVE",
)


@dataclass
class VerificationCheckItem:
    step_id: str
    description: str
    passed: bool
    detail: str

    def to_dict(self) -> dict:
        return {
            "step_id": self.step_id,
            "description": self.description,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass
class EvidenceIR:
    evidence_status: str = "INCONCLUSIVE"
    counterfactual_verified: bool = False
    is_unique_minimal_explanation: bool = False
    observation_provenance: str = "UNKNOWN"  # "OBSERVED" | "DEDUCED" | "POSSIBLE" | "UNKNOWN" | "ASSUMED"
    forward_reproduction_verified: bool = False
    model_completeness: str = "COMPLETE"  # "COMPLETE" | "PARTIAL_BLACKBOX" | "MISSING_SEQ_MODEL"
    minimized_prime_implicant: Dict[str, int] = field(default_factory=dict)
    competing_candidates: List[Dict[str, object]] = field(default_factory=list)
    assumptions_and_boundaries: List[str] = field(default_factory=list)
    verification_checklist: List[VerificationCheckItem] = field(default_factory=list)
    # Phase 1 separated stage records & explicit proof scope
    divergence_status: str = "NOT_RUN"
    component_localization_status: str = "NOT_RUN"
    mechanism_proof_status: str = "NOT_RUN"
    replay_verification_status: str = "NOT_RUN"
    solver_status: str = "NOT_RUN"
    uniqueness_query_status: str = "NOT_RUN"  # "UNSAT" | "SAT" | "UNKNOWN" | "NOT_RUN"
    enumeration_truncated: bool = False
    fault_cardinality_bound_k: int = 1
    minimum_diagnosis_cardinality: Optional[int] = None
    temporal_window_frames: List[int] = field(default_factory=list)
    cone_depth: int = 0
    model_version: Dict[str, str] = field(default_factory=dict)
    unmodeled_boundaries: List[str] = field(default_factory=list)
    diagnosis_grade: str = "NONE"  # "STRUCTURAL_RISK" | "CHAIN_LOCALIZED" | "CAUSAL_PROOF" | "NONE"
    admission_status: str = "INPUT_VALIDATED"
    admission_statuses: List[str] = field(default_factory=lambda: ["INPUT_VALIDATED"])

    def to_dict(self) -> dict:
        return {
            "evidence_status": self.evidence_status,
            "diagnosis_grade": self.diagnosis_grade,
            "admission_status": self.admission_status,
            "admission_statuses": list(self.admission_statuses),
            "counterfactual_verified": self.counterfactual_verified,
            "is_unique_minimal_explanation": self.is_unique_minimal_explanation,
            "observation_provenance": self.observation_provenance,
            "forward_reproduction_verified": self.forward_reproduction_verified,
            "model_completeness": self.model_completeness,
            "minimized_prime_implicant": self.minimized_prime_implicant,
            "competing_candidates": self.competing_candidates,
            "assumptions_and_boundaries": self.assumptions_and_boundaries,
            "verification_checklist": [c.to_dict() for c in self.verification_checklist],
            "separated_stage_status": {
                "divergence_status": self.divergence_status,
                "component_localization_status": self.component_localization_status,
                "mechanism_proof_status": self.mechanism_proof_status,
                "replay_verification_status": self.replay_verification_status,
            },
            "proof_scope": {
                "solver_status": self.solver_status,
                "uniqueness_query_status": self.uniqueness_query_status,
                "enumeration_truncated": self.enumeration_truncated,
                "fault_cardinality_bound_k": self.fault_cardinality_bound_k,
                "minimum_diagnosis_cardinality": self.minimum_diagnosis_cardinality,
                "temporal_window_frames": self.temporal_window_frames,
                "cone_depth": self.cone_depth,
                "model_version": self.model_version,
                "unmodeled_boundaries": self.unmodeled_boundaries,
            },
        }
