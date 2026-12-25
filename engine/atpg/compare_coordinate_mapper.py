"""
Phase 7: Unified ATPG Compare Coordinate Mapper (`engine/atpg/compare_coordinate_mapper.py`).

Provides bidirectional, bit-exact coordinate transformations between external ATE / STIL /
Testbench compare points and internal `CanonicalScanCell` state coordinates.

Unifies all 11 Phase 7 coordinates (`docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:229-242`):
  - `pattern_id`: Pattern ID (resolving overlapped Load/Unload attribution)
  - `phase_kind`: `"LOAD"` | `"CAPTURE"` | `"UNLOAD"` | `"LOAD_UNLOAD_OVERLAP"` | `"EDT_CONFIG"`
  - `capture_pulse_index`: Capture pulse index (`0..K-1`, or `-1` during pure shift)
  - `shift_cycle`: Raw unload/load shift cycle index (`0..N + C_edt + L_pipe - 1`)
  - `clock_domain`: Controlling clock domain of the mapped scan cell
  - `physical_timestamp`: Simulation timestamp (ps / VCD time units) at compare strobe
  - `compare_strobe`: Boolean indicating whether compare strobe is active
  - `edge_relation`: `"PRE_EDGE"` | `"POST_EDGE"`
  - `chain_or_channel`: External scan chain ID, `ScanOut` port name, or EDT channel
  - `scan_cell_index`: Resolved 0-based index within the scan chain (`-1` if out of range)
  - `expected`, `observed`, `mask`: External pin symbols (`"0"`/`"1"`/`"L"`/`"H"`/`"X"`)
    and mask flag, plus de-inverted internal flip-flop state (`cell_level_expected`,
    `cell_level_observed`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from engine.atpg.protocol_timeline_compiler import (
    CompiledProtocolTimeline,
    ProtocolTimelineCompiler,
)
from engine.atpg.sampling_semantics import SamplingPolicy
from frontend_passes.atpg_format_adapters import (
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
    FailureLogRecord,
)


@dataclass
class UnifiedCompareCoordinate:
    # --- 11 Core Phase 7 Coordinates ---
    pattern_id: str
    phase_kind: str  # "LOAD" | "CAPTURE" | "UNLOAD" | "LOAD_UNLOAD_OVERLAP" | "EDT_CONFIG"
    capture_pulse_index: int
    shift_cycle: int
    clock_domain: str
    physical_timestamp: int
    compare_strobe: bool
    edge_relation: str  # "PRE_EDGE" | "POST_EDGE"
    chain_or_channel: str
    scan_cell_index: int
    expected: str
    observed: str
    mask: bool = False

    # --- Structural & Temporal Resolution Metadata ---
    mapped_chain_id: str = ""
    mapped_rtl_signal: str = ""
    mapped_cell_path: str = ""
    chain_direction: str = "SI_TO_SO"  # "SI_TO_SO" | "SO_TO_SI"
    tail_inversion_parity: int = 0
    cell_level_expected: str = ""
    cell_level_simulated: str = ""
    cell_expected_bit: Optional[int] = None
    cell_observed_bit: Optional[int] = None
    capture_sample_global_cycle: int = -1
    unload_sample_global_cycle: int = -1
    effective_unload_shift_index: int = -1
    mapping_status: str = "MAPPED_OK"
    diagnostic_reason: str = ""
    candidate_internal_cells: List[Dict[str, object]] = field(default_factory=list)
    core_instance: str = ""
    ssh_id: str = ""
    applied_transforms: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        out = {
            "pattern_id": self.pattern_id,
            "phase_kind": self.phase_kind,
            "capture_pulse_index": self.capture_pulse_index,
            "shift_cycle": self.shift_cycle,
            "clock_domain": self.clock_domain,
            "physical_timestamp": self.physical_timestamp,
            "compare_strobe": self.compare_strobe,
            "edge_relation": self.edge_relation,
            "chain_or_channel": self.chain_or_channel,
            "scan_cell_index": self.scan_cell_index,
            "expected": self.expected,
            "observed": self.observed,
            "mask": self.mask,
            # Backward-compatible keys for `StaticInverseMappingEntry` consumers
            "mapped_chain_id": self.mapped_chain_id,
            "mapped_cell_index": self.scan_cell_index,
            "mapped_rtl_signal": self.mapped_rtl_signal,
            "mapped_cell_path": self.mapped_cell_path,
            "chain_direction": self.chain_direction,
            "tail_inversion_parity": self.tail_inversion_parity,
            "cell_level_expected": self.cell_level_expected,
            "cell_level_simulated": self.cell_level_simulated,
            "cell_expected_bit": self.cell_expected_bit,
            "cell_observed_bit": self.cell_observed_bit,
            "capture_sample_global_cycle": self.capture_sample_global_cycle,
            "unload_sample_global_cycle": self.unload_sample_global_cycle,
            "effective_unload_shift_index": self.effective_unload_shift_index,
            "mapping_status": self.mapping_status,
            "diagnostic_reason": self.diagnostic_reason,
            "candidate_internal_cells": list(self.candidate_internal_cells),
        }
        if self.core_instance:
            out["core_instance"] = self.core_instance
        if self.ssh_id:
            out["ssh_id"] = self.ssh_id
        if self.applied_transforms:
            out["applied_transforms"] = list(self.applied_transforms)
        return out


class CompareCoordinateMapper:
    """Deterministic Phase 7 Compare Coordinate Mapper (Inverse & Forward)."""

    @staticmethod
    def invert_symbol(sym: str, parity: int) -> str:
        if parity == 0:
            return sym
        if sym == "H":
            return "L"
        if sym == "L":
            return "H"
        if sym == "1":
            return "0"
        if sym == "0":
            return "1"
        return sym

    @staticmethod
    def symbol_to_bit(sym: str) -> Optional[int]:
        if sym in ("H", "1"):
            return 1
        if sym in ("L", "0"):
            return 0
        return None

    @classmethod
    def compute_tail_inversion_parity(
        cls,
        chain: CanonicalScanChain,
        cell_index: int,
        chain_direction: str = "SI_TO_SO",
    ) -> int:
        """
        Computes cumulative inversion parity from `cell_index` to `ScanOut`.
        Since `cell.polarity == "!"` models the inversion on the shift transition
        into `cell[k]` (`Q_k(t) = ~Q_{k-1}(t-1)`), a bit already captured in
        `Q_{cell_index}` traverses transitions `cell_index + 1 .. N - 1` (for `SI_TO_SO`)
        or `cell_index - 1 .. 0` (for `SO_TO_SI`) on its way to the tail cell.
        """
        n = len(chain.cells)
        if cell_index < 0 or cell_index >= n:
            return 0
        parity = 0
        if chain_direction == "SO_TO_SI":
            for k in range(0, cell_index):
                if chain.cells[k].polarity == "!":
                    parity ^= 1
        else:
            for k in range(cell_index + 1, n):
                if chain.cells[k].polarity == "!":
                    parity ^= 1
        return parity

    @classmethod
    def compute_head_inversion_parity(
        cls,
        chain: CanonicalScanChain,
        cell_index: int,
        chain_direction: str = "SI_TO_SO",
    ) -> int:
        """
        Computes cumulative inversion parity from `ScanIn` into `cell_index` during `LOAD`.
        """
        n = len(chain.cells)
        if cell_index < 0 or cell_index >= n:
            return 0
        parity = 0
        if chain_direction == "SO_TO_SI":
            for k in range(cell_index, n):
                if chain.cells[k].polarity == "!":
                    parity ^= 1
        else:
            for k in range(0, cell_index + 1):
                if chain.cells[k].polarity == "!":
                    parity ^= 1
        return parity

    @classmethod
    def resolve_chains_for_channel(
        cls,
        ir: CanonicalScanIR,
        chain_or_channel: str,
    ) -> Tuple[List[CanonicalScanChain], bool]:
        """
        Returns `(matching_chains, is_compressed_channel)`.
        Matches by `chain_id`, `scan_out_port`, or `compression_network.external_channels`.
        """
        if chain_or_channel in ir.scan_chains:
            ch = ir.scan_chains[chain_or_channel]
            return [ch], bool(ch.is_internal_compressed_chain)

        for sc in ir.scan_chains.values():
            if sc.scan_out_port == chain_or_channel:
                return [sc], False

        if ir.compression_network.get("enabled"):
            ext_map: Dict[str, List[str]] = {}
            for ext_ch in ir.compression_network.get("external_channels", []):
                taps = list(ext_ch.get("internal_chain_taps", []))
                ext_map[ext_ch["ext_channel_id"]] = taps
                ext_map[ext_ch["scan_out_signal"]] = taps
            if chain_or_channel in ext_map:
                matched: List[CanonicalScanChain] = []
                for tap in ext_map[chain_or_channel]:
                    if tap in ir.scan_chains:
                        matched.append(ir.scan_chains[tap])
                    else:
                        for sc in ir.scan_chains.values():
                            if sc.scan_out_port == tap:
                                matched.append(sc)
                return matched, True

        return [], False

    @classmethod
    def map_compare_point_to_cell(
        cls,
        ir: CanonicalScanIR,
        pattern_id: str,
        chain_or_channel: str,
        shift_cycle: int,
        expected: str = "L",
        observed: str = "L",
        compiled_timeline: Optional[CompiledProtocolTimeline] = None,
        edt_configuration_cycles: Optional[int] = None,
        edt_pipeline_latency: Optional[int] = None,
        edge_relation: Optional[str] = None,
        chain_direction: Optional[str] = None,
        post_edge_advances_cell: Optional[bool] = None,
    ) -> List[UnifiedCompareCoordinate]:
        """
        Maps a single compare point `(pattern_id, chain_or_channel, shift_cycle)` back to
        one or more `UnifiedCompareCoordinate` records (multiple only when `chain_or_channel`
        is an EDT XOR compactor channel tapping multiple internal scan chains).
        """
        proc = dict(getattr(ir, "test_procedure", {}) or ir.protocol_ir.test_procedure or {})
        attached = getattr(getattr(ir, "timeline_ir", None), "sampling_policy", None)
        policy = attached if isinstance(attached, SamplingPolicy) else SamplingPolicy.from_test_procedure(proc)
        if edge_relation is not None:
            er = str(edge_relation).upper()
            if er in ("PRE_EDGE", "POST_EDGE"):
                policy.strobe_edge_relation = er
                if post_edge_advances_cell is None:
                    # Explicit edge override implies the matching unload advance default.
                    policy.post_edge_advances_cell = er == "POST_EDGE"
        if post_edge_advances_cell is not None:
            policy.post_edge_advances_cell = bool(post_edge_advances_cell)
        c_edt = (
            int(edt_configuration_cycles)
            if edt_configuration_cycles is not None
            else int(getattr(ir, "edt_configuration_cycles", 0) or proc.get("edt_configuration_cycles", 0) or 0)
        )
        comp_net = ir.compression_network or {}
        from engine.atpg.dft_transform_pipeline import DFTTransformPipeline, ProjectedCoordinate

        dft_pipe = DFTTransformPipeline.from_ir(ir)
        proj_list = dft_pipe.project_coordinates(
            [
                ProjectedCoordinate(
                    pattern_id=pattern_id or "pattern_0",
                    channel_or_chain=chain_or_channel,
                    shift_cycle=shift_cycle,
                    expected=expected,
                    observed=observed,
                )
            ],
            ir,
        )
        proj = proj_list[0] if proj_list else None
        if proj is not None:
            chain_or_channel = proj.channel_or_chain
            shift_cycle = proj.shift_cycle + proj.pipeline_offset_applied

        p_lat = (
            int(edt_pipeline_latency)
            if edt_pipeline_latency is not None
            else int(
                proc.get("edt_pipeline_latency", 0)
                or comp_net.get("pipeline_stages", 0)
                or (proj.pipeline_offset_applied if proj is not None else 0)
                or comp_net.get("tail_pipeline_stages", 0)
                or 0
            )
        )
        e_rel = policy.strobe_edge_relation
        c_dir = (
            str(chain_direction or proc.get("chain_direction", "SI_TO_SO") or "SI_TO_SO").upper()
        )
        if c_dir not in ("SI_TO_SO", "SO_TO_SI"):
            c_dir = "SI_TO_SO"
        adv_post = bool(policy.post_edge_advances_cell)

        # Look up timeline metadata if `compiled_timeline` is provided
        unload_global_cyc = -1
        cap_global_cyc = -1
        cap_pulse_idx = -1
        phys_ts = 0
        ph_kind = "UNLOAD"
        resolved_pat_id = pattern_id or "pattern_0"

        if compiled_timeline is not None:
            cap_pts = compiled_timeline.find_capture_points(resolved_pat_id)
            if cap_pts:
                cap_global_cyc = cap_pts[-1].global_cycle
                cap_pulse_idx = cap_pts[-1].capture_pulse_index
            u_pt = compiled_timeline.find_unload_point(
                resolved_pat_id, max(0, shift_cycle - c_edt)
            )
            if u_pt is not None:
                unload_global_cyc = u_pt.global_cycle
                phys_ts = u_pt.physical_timestamp
                ph_kind = u_pt.phase_kind
                if u_pt.unload_pattern_id:
                    resolved_pat_id = u_pt.unload_pattern_id

        cand_chains, is_comp = cls.resolve_chains_for_channel(ir, chain_or_channel)
        default_clk = ir.shift_clock if ir.shift_clock and ir.shift_clock != "UNKNOWN" else "clk"

        if not cand_chains:
            return [
                UnifiedCompareCoordinate(
                    pattern_id=resolved_pat_id,
                    phase_kind=ph_kind,
                    capture_pulse_index=cap_pulse_idx,
                    shift_cycle=shift_cycle,
                    clock_domain=default_clk,
                    physical_timestamp=phys_ts,
                    compare_strobe=False,
                    edge_relation=e_rel,
                    chain_or_channel=chain_or_channel,
                    scan_cell_index=-1,
                    expected=expected,
                    observed=observed,
                    mask=True,
                    mapped_chain_id="",
                    chain_direction=c_dir,
                    cell_level_expected=expected,
                    cell_level_simulated=observed,
                    capture_sample_global_cycle=cap_global_cyc,
                    unload_sample_global_cycle=unload_global_cyc,
                    mapping_status="UNMAPPED_CHANNEL",
                    diagnostic_reason=f"Channel or chain '{chain_or_channel}' not found in ScanIR or compression network.",
                )
            ]

        # Check EDT configuration cycles (`0 .. c_edt - 1`)
        if shift_cycle < 0:
            sc0 = cand_chains[0]
            return [
                UnifiedCompareCoordinate(
                    pattern_id=resolved_pat_id,
                    phase_kind=ph_kind,
                    capture_pulse_index=cap_pulse_idx,
                    shift_cycle=shift_cycle,
                    clock_domain=default_clk,
                    physical_timestamp=phys_ts,
                    compare_strobe=False,
                    edge_relation=e_rel,
                    chain_or_channel=chain_or_channel,
                    scan_cell_index=-1,
                    expected=expected,
                    observed=observed,
                    mask=True,
                    mapped_chain_id=sc0.chain_id,
                    chain_direction=c_dir,
                    cell_level_expected=expected,
                    cell_level_simulated=observed,
                    capture_sample_global_cycle=cap_global_cyc,
                    unload_sample_global_cycle=unload_global_cyc,
                    mapping_status="OUT_OF_RANGE_SHIFT_CYCLE",
                    diagnostic_reason=f"Negative shift_cycle={shift_cycle} is out of bounds.",
                )
            ]

        # Note: if `shift_cycle >= n` when `c_edt > 0` and `shift_cycle - c_edt >= n`, it is out of range;
        # if `0 <= shift_cycle < c_edt` AND the caller explicitly marked `edt_configuration_cycles` as
        # masked prologue cycles, check whether `shift_cycle - c_edt < 0`.
        after_edt = shift_cycle - c_edt
        if after_edt < 0:
            sc0 = cand_chains[0]
            return [
                UnifiedCompareCoordinate(
                    pattern_id=resolved_pat_id,
                    phase_kind="EDT_CONFIG",
                    capture_pulse_index=cap_pulse_idx,
                    shift_cycle=shift_cycle,
                    clock_domain=default_clk,
                    physical_timestamp=phys_ts,
                    compare_strobe=False,
                    edge_relation=e_rel,
                    chain_or_channel=chain_or_channel,
                    scan_cell_index=-1,
                    expected=expected,
                    observed=observed,
                    mask=True,
                    mapped_chain_id=sc0.chain_id,
                    chain_direction=c_dir,
                    cell_level_expected=expected,
                    cell_level_simulated=observed,
                    capture_sample_global_cycle=cap_global_cyc,
                    unload_sample_global_cycle=unload_global_cyc,
                    effective_unload_shift_index=after_edt,
                    mapping_status="OUT_OF_RANGE_SHIFT_CYCLE",
                    diagnostic_reason=(
                        f"shift_cycle={shift_cycle} falls inside EDT configuration window "
                        f"(edt_configuration_cycles={c_edt}, effective={after_edt})."
                    ),
                )
            ]

        after_pipe = after_edt - p_lat
        if after_pipe < 0:
            sc0 = cand_chains[0]
            return [
                UnifiedCompareCoordinate(
                    pattern_id=resolved_pat_id,
                    phase_kind=ph_kind,
                    capture_pulse_index=cap_pulse_idx,
                    shift_cycle=shift_cycle,
                    clock_domain=default_clk,
                    physical_timestamp=phys_ts,
                    compare_strobe=False,
                    edge_relation=e_rel,
                    chain_or_channel=chain_or_channel,
                    scan_cell_index=-1,
                    expected=expected,
                    observed=observed,
                    mask=True,
                    mapped_chain_id=sc0.chain_id,
                    chain_direction=c_dir,
                    cell_level_expected=expected,
                    cell_level_simulated=observed,
                    capture_sample_global_cycle=cap_global_cyc,
                    unload_sample_global_cycle=unload_global_cyc,
                    effective_unload_shift_index=after_pipe,
                    mapping_status="EDT_PIPELINE_WARMUP",
                    diagnostic_reason=(
                        f"shift_cycle={shift_cycle} falls inside EDT output pipeline warmup "
                        f"(edt_pipeline_latency={p_lat}, effective={after_pipe})."
                    ),
                )
            ]

        post_offset = policy.unload_post_offset()
        results: List[UnifiedCompareCoordinate] = []
        internal_cands: List[Dict[str, object]] = []

        for sc in cand_chains:
            n = len(sc.cells)
            cell_idx, eff_unload_idx, map_st = policy.map_unload_shift_to_cell_index(
                n_cells=n,
                shift_cycle=shift_cycle,
                chain_direction=c_dir,
                edt_configuration_cycles=c_edt,
                edt_pipeline_latency=p_lat,
            )
            if n == 0 or map_st != "MAPPED_OK":
                reason = (
                    f"shift_cycle={shift_cycle} (effective={eff_unload_idx} after edt_offset={c_edt}, "
                    f"pipeline_latency={p_lat}, post_edge_offset={post_offset}, "
                    f"sampling={policy.calibration_status}/{e_rel}) is out of bounds for "
                    f"chain '{sc.chain_id}' of length {n} (valid effective shift_cycle: 0..{max(0, n - 1)})."
                )
                results.append(
                    UnifiedCompareCoordinate(
                        pattern_id=resolved_pat_id,
                        phase_kind=ph_kind,
                        capture_pulse_index=cap_pulse_idx,
                        shift_cycle=shift_cycle,
                        clock_domain=default_clk,
                        physical_timestamp=phys_ts,
                        compare_strobe=False,
                        edge_relation=e_rel,
                        chain_or_channel=chain_or_channel,
                        scan_cell_index=-1,
                        expected=expected,
                        observed=observed,
                        mask=True,
                        mapped_chain_id=sc.chain_id,
                        chain_direction=c_dir,
                        cell_level_expected=expected,
                        cell_level_simulated=observed,
                        capture_sample_global_cycle=cap_global_cyc,
                        unload_sample_global_cycle=unload_global_cyc,
                        effective_unload_shift_index=eff_unload_idx,
                        mapping_status=map_st if map_st != "EDT_CONFIG" else "EDT_PIPELINE_WARMUP",
                        diagnostic_reason=reason,
                    )
                )
                continue

            cell = sc.cells[cell_idx]
            inv_parity = cls.compute_tail_inversion_parity(sc, cell_idx, chain_direction=c_dir)
            c_exp = cls.invert_symbol(expected, inv_parity)
            c_sim = cls.invert_symbol(observed, inv_parity)
            c_clk = cell.clock_domain if cell.clock_domain and cell.clock_domain != "UNKNOWN" else default_clk
            is_masked = expected in ("X", "x", "Z", "z")

            if is_comp:
                internal_cands.append(
                    {
                        "chain_id": sc.chain_id,
                        "scan_cell_index": cell_idx,
                        "rtl_signal": cell.rtl_signal,
                        "cell_path": cell.cell_path,
                        "tail_inversion_parity": inv_parity,
                    }
                )

            results.append(
                UnifiedCompareCoordinate(
                    pattern_id=resolved_pat_id,
                    phase_kind=ph_kind,
                    capture_pulse_index=cap_pulse_idx,
                    shift_cycle=shift_cycle,
                    clock_domain=c_clk,
                    physical_timestamp=phys_ts,
                    compare_strobe=not is_masked,
                    edge_relation=e_rel,
                    chain_or_channel=chain_or_channel,
                    scan_cell_index=cell_idx,
                    expected=expected,
                    observed=observed,
                    mask=is_masked,
                    mapped_chain_id=sc.chain_id,
                    mapped_rtl_signal=cell.rtl_signal,
                    mapped_cell_path=cell.cell_path,
                    chain_direction=c_dir,
                    tail_inversion_parity=inv_parity,
                    cell_level_expected=c_exp,
                    cell_level_simulated=c_sim,
                    cell_expected_bit=cls.symbol_to_bit(c_exp),
                    cell_observed_bit=cls.symbol_to_bit(c_sim),
                    capture_sample_global_cycle=cap_global_cyc,
                    unload_sample_global_cycle=unload_global_cyc,
                    effective_unload_shift_index=eff_unload_idx,
                    mapping_status="MAPPED_OK",
                )
            )

        if internal_cands:
            for r in results:
                r.candidate_internal_cells = list(internal_cands)

        if proj is not None:
            for r in results:
                r.core_instance = proj.core_instance
                r.ssh_id = proj.ssh_id
                r.applied_transforms = list(proj.applied_transforms)

        return results

    @classmethod
    def map_cell_to_compare_point(
        cls,
        ir: CanonicalScanIR,
        pattern_id: str,
        chain_id: str,
        scan_cell_index: int,
        cell_bit: int = 0,
        compiled_timeline: Optional[CompiledProtocolTimeline] = None,
        edt_configuration_cycles: Optional[int] = None,
        edt_pipeline_latency: Optional[int] = None,
        edge_relation: Optional[str] = None,
        chain_direction: Optional[str] = None,
        post_edge_advances_cell: Optional[bool] = None,
    ) -> UnifiedCompareCoordinate:
        """
        Forward coordinate transformation: given a `CanonicalScanCell` at `(chain_id, scan_cell_index)`
        holding post-capture state `cell_bit` (`0` or `1`), computes the exact `shift_cycle`,
        `unload_sample_global_cycle`, `physical_timestamp`, and `ScanOut` expected value.
        """
        proc = dict(getattr(ir, "test_procedure", {}) or ir.protocol_ir.test_procedure or {})
        attached = getattr(getattr(ir, "timeline_ir", None), "sampling_policy", None)
        policy = attached if isinstance(attached, SamplingPolicy) else SamplingPolicy.from_test_procedure(proc)
        if edge_relation is not None:
            er = str(edge_relation).upper()
            if er in ("PRE_EDGE", "POST_EDGE"):
                policy.strobe_edge_relation = er
                if post_edge_advances_cell is None:
                    policy.post_edge_advances_cell = er == "POST_EDGE"
        if post_edge_advances_cell is not None:
            policy.post_edge_advances_cell = bool(post_edge_advances_cell)
        c_edt = (
            int(edt_configuration_cycles)
            if edt_configuration_cycles is not None
            else int(getattr(ir, "edt_configuration_cycles", 0) or proc.get("edt_configuration_cycles", 0) or 0)
        )
        p_lat = (
            int(edt_pipeline_latency)
            if edt_pipeline_latency is not None
            else int(proc.get("edt_pipeline_latency", 0) or (ir.compression_network or {}).get("pipeline_stages", 0) or 0)
        )
        e_rel = policy.strobe_edge_relation
        c_dir = (
            str(chain_direction or proc.get("chain_direction", "SI_TO_SO") or "SI_TO_SO").upper()
        )
        if c_dir not in ("SI_TO_SO", "SO_TO_SI"):
            c_dir = "SI_TO_SO"
        adv_post = bool(policy.post_edge_advances_cell)
        post_offset = policy.unload_post_offset()

        sc = ir.scan_chains[chain_id]
        n = len(sc.cells)
        if c_dir == "SO_TO_SI":
            eff_unload_idx = scan_cell_index
        else:
            eff_unload_idx = (n - 1) - scan_cell_index

        raw_shift_cycle = eff_unload_idx - post_offset + c_edt + p_lat
        inv_parity = cls.compute_tail_inversion_parity(sc, scan_cell_index, chain_direction=c_dir)
        so_bit = (int(cell_bit) & 1) ^ inv_parity
        so_sym = "H" if so_bit == 1 else "L"
        cell_sym = "H" if (int(cell_bit) & 1) == 1 else "L"

        coords = cls.map_compare_point_to_cell(
            ir=ir,
            pattern_id=pattern_id,
            chain_or_channel=chain_id,
            shift_cycle=raw_shift_cycle,
            expected=so_sym,
            observed=so_sym,
            compiled_timeline=compiled_timeline,
            edt_configuration_cycles=c_edt,
            edt_pipeline_latency=p_lat,
            edge_relation=e_rel,
            chain_direction=c_dir,
            post_edge_advances_cell=adv_post,
        )
        if coords:
            res = coords[0]
            res.cell_level_expected = cell_sym
            res.cell_level_simulated = cell_sym
            res.cell_expected_bit = int(cell_bit) & 1
            res.cell_observed_bit = int(cell_bit) & 1
            return res
        raise ValueError(f"Could not forward-map cell ({chain_id}, {scan_cell_index})")

    @classmethod
    def compute_loaded_cell_states(
        cls,
        chain: CanonicalScanChain,
        shift_in_vector: str,
        chain_direction: str = "SI_TO_SO",
    ) -> Dict[int, int]:
        """
        Computes the exact bit value (`0` or `1`) sitting in each `scan_cell_index` (`0..N-1`)
        after shifting in `shift_in_vector` of length `N` (where `shift_in_vector[s]` is driven
        onto `ScanIn` at load shift cycle `s = 0..N-1`).
        """
        n = len(chain.cells)
        if len(shift_in_vector) < n:
            raise ValueError(
                f"shift_in_vector length {len(shift_in_vector)} < chain length {n}"
            )
        state: Dict[int, int] = {}
        for s_cyc in range(n):
            ch = shift_in_vector[s_cyc]
            in_bit = 1 if ch in ("1", "H") else 0
            if chain_direction == "SO_TO_SI":
                target_idx = s_cyc
            else:
                target_idx = (n - 1) - s_cyc
            inv = cls.compute_head_inversion_parity(
                chain, target_idx, chain_direction=chain_direction
            )
            state[target_idx] = in_bit ^ inv
        return state
