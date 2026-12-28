"""
Phase 2B & 2.5: Static Mathematical `(Pattern, Channel, Shift_Cycle) <-> ScanCell` Inverse Mapper
& Failure-Log-Driven True Streaming COI Window Waveform Slicer (`engine/atpg/on_demand_wave_slicer.py`).

Upgrades over initial Phase 2B:
  1. Strict Coordinate Bounds Verification (`map_failure_log_to_scan_cells`):
     - Never clamps out-of-range `shift_cycle` values to cell 0!
     - Explicitly flags `OUT_OF_RANGE_SHIFT_CYCLE` or `UNMAPPED_CHANNEL` with diagnostic reasons
       (e.g., EDT configuration cycles, padding cycles, or chain length mismatch).
  2. Focused COI Signal Whitelist Extractor (`extract_target_coi_signal_set`):
     - When `target_cells` are mapped from `.flog`, traces ONLY those target cells (plus their
       immediate `k-1` scan neighbor and control pins) rather than adding all scan cells of the chip!
     - Fan-in expansion is true bounded depth (default 1-hop), not a transitive closure.
     - Trim priority when over `max_coi_signals`: controls ≻ scan seeds ≻ D-cone ≻ aliases ≻ fan-in
       (never let synthesized `_0xxxx_` nets or D-wires evict scan-cell Q / SI / SO seeds).
     - Gate-level instance pin aliases (`cell_path/Q`, `cell_path/SCD|SI`, …) bind into
       `rtl_signal` / previous-cell `rtl_signal` for VCD header matching.
  3. True Line-by-Line Streaming VCD Reader (`stream_vcd_window_for_coi`):
     - Streams `.vcd` via file iterator (`with vcd_path.open(...)`) without `read_text().splitlines()`.
     - Supports `center_cycle` time-window slicing while preserving global cycle index mapping.
     - Optional `signal_aliases` registers canonical RTL names onto retained VCD ids.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple

from frontend_passes.atpg_format_adapters import (
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
    FailureLogRecord,
)
from frontend_passes.canonical_atpg_ir import DesignIR
from frontend_passes.verilog_parser import ParsedVerilogModule

# Documented foundry / generic scan-cell pin names (sky130 + generic catalogs).
# Note: never alias complementary/inverted internal nets (e.g. Q_N/QN or internal RESET=~RESET_B)
# onto positive-polarity canonical RTL signals!
_Q_PIN_NAMES: Tuple[str, ...] = ("Q", "SO", "q_out")
_SI_PIN_NAMES: Tuple[str, ...] = ("SCD", "SI", "TI", "scan_in", "sdi", "sin")
_SE_PIN_NAMES: Tuple[str, ...] = ("SCE", "SE", "TE", "scan_enable", "test_en", "sen")
_RN_ACTIVE_LOW_PIN_NAMES: Tuple[str, ...] = ("RESET_B", "RN", "CDN", "rst_ni", "rst_n")
_RN_ACTIVE_HIGH_PIN_NAMES: Tuple[str, ...] = ("RESET", "RST", "CLR")
_RN_PIN_NAMES: Tuple[str, ...] = _RN_ACTIVE_LOW_PIN_NAMES + _RN_ACTIVE_HIGH_PIN_NAMES


@dataclass
class StaticInverseMappingEntry:
    pattern_id: str
    chain_or_channel: str
    shift_cycle: int
    mapped_chain_id: str
    mapped_cell_index: int
    mapped_rtl_signal: str
    mapped_cell_path: str
    tail_inversion_parity: int
    cell_level_expected: str
    cell_level_simulated: str
    mapping_status: str = "MAPPED_OK"  # "MAPPED_OK" | "OUT_OF_RANGE_SHIFT_CYCLE" | "UNMAPPED_CHANNEL"
    diagnostic_reason: str = ""

    def to_dict(self) -> dict:
        return {
            "pattern_id": self.pattern_id,
            "chain_or_channel": self.chain_or_channel,
            "shift_cycle": self.shift_cycle,
            "mapped_chain_id": self.mapped_chain_id,
            "mapped_cell_index": self.mapped_cell_index,
            "mapped_rtl_signal": self.mapped_rtl_signal,
            "mapped_cell_path": self.mapped_cell_path,
            "tail_inversion_parity": self.tail_inversion_parity,
            "cell_level_expected": self.cell_level_expected,
            "cell_level_simulated": self.cell_level_simulated,
            "mapping_status": self.mapping_status,
            "diagnostic_reason": self.diagnostic_reason,
        }


@dataclass
class OnDemandSlicingMetrics:
    enabled: bool = True
    total_vcd_signals: int = 0
    retained_coi_signals: int = 0
    signal_pruning_ratio: float = 0.0
    total_vcd_cycles: int = 0
    retained_window_cycles: int = 0
    cycle_pruning_ratio: float = 0.0
    window_start_cycle: int = 0
    skipped_pre_window_cycles: int = 0
    early_terminated_after_window: bool = False
    fsdb_extract_cmd: str = ""
    fst_extract_cmd: str = ""
    source_waveform_format: str = "vcd"
    static_inverse_mappings: List[StaticInverseMappingEntry] = field(default_factory=list)
    out_of_range_records: List[Dict[str, object]] = field(default_factory=list)
    scale_tier: str = ""
    neighbor_radius: int = 0
    sparse_stride: int = 0
    estimated_snapshot_mb: float = 0.0
    coi_mode: str = ""  # "target_neighborhood" | "sparse_discovery" | "full_chain_legacy" | "frontier_neighborhood"
    # Full header alias set for Stage-2 recoverability checks (not fully serialized).
    vcd_header_available_signals: Set[str] = field(default_factory=set)
    stage2_reslice_triggered: bool = False
    coi_pruned_needed_signals: List[str] = field(default_factory=list)
    physically_missing_signals: List[str] = field(default_factory=list)
    frontier_target_count: int = 0

    def to_dict(self) -> dict:
        header = self.vcd_header_available_signals or set()
        return {
            "enabled": self.enabled,
            "total_vcd_signals": self.total_vcd_signals,
            "retained_coi_signals": self.retained_coi_signals,
            "signal_pruning_ratio": round(self.signal_pruning_ratio, 4),
            "total_vcd_cycles": self.total_vcd_cycles,
            "retained_window_cycles": self.retained_window_cycles,
            "cycle_pruning_ratio": round(self.cycle_pruning_ratio, 4),
            "window_start_cycle": self.window_start_cycle,
            "skipped_pre_window_cycles": self.skipped_pre_window_cycles,
            "early_terminated_after_window": self.early_terminated_after_window,
            "fsdb_extract_cmd": self.fsdb_extract_cmd,
            "fst_extract_cmd": self.fst_extract_cmd,
            "source_waveform_format": self.source_waveform_format,
            "static_inverse_mappings": [m.to_dict() for m in self.static_inverse_mappings],
            "out_of_range_records": self.out_of_range_records,
            "scale_tier": self.scale_tier,
            "neighbor_radius": self.neighbor_radius,
            "sparse_stride": self.sparse_stride,
            "estimated_snapshot_mb": round(self.estimated_snapshot_mb, 3),
            "coi_mode": self.coi_mode,
            "vcd_header_signal_count": len(header),
            "vcd_header_signal_sample": sorted(header)[:32],
            "stage2_reslice_triggered": self.stage2_reslice_triggered,
            "coi_pruned_needed_signals": list(self.coi_pruned_needed_signals),
            "physically_missing_signals": list(self.physically_missing_signals),
            "frontier_target_count": self.frontier_target_count,
        }


class OnDemandWaveSlicer:
    """Phase 2B/2.5 Static `(Pattern, Shift_Cycle) -> ScanCell` Inverse Mapper & Streaming COI VCD Slicer."""

    @classmethod
    def map_failure_log_to_scan_cells(
        cls,
        ir: CanonicalScanIR,
        flog_records: List[FailureLogRecord],
        edt_offset: Optional[int] = None,
    ) -> Tuple[List[StaticInverseMappingEntry], List[CanonicalScanCell]]:
        """
        Analytically maps `(chain_or_channel, shift_cycle)` records from `.flog` to exact
        `CanonicalScanCell` objects via Phase 7 `CompareCoordinateMapper` without reading
        any shift waveform! Refuses to clamp out-of-range shift cycles to cell 0.
        """
        from engine.atpg.compare_coordinate_mapper import CompareCoordinateMapper

        entries: List[StaticInverseMappingEntry] = []
        target_cells: List[CanonicalScanCell] = []
        seen_cells: Set[Tuple[str, int]] = set()
        eff_offset = edt_offset if edt_offset is not None else getattr(ir, "edt_configuration_cycles", 0)
        compiled_tl = getattr(ir.timeline_ir, "_compiled_timeline_obj", None)
        unified_coords: List[Dict[str, object]] = []

        for rec in flog_records:
            mapped_list = CompareCoordinateMapper.map_compare_point_to_cell(
                ir=ir,
                pattern_id=rec.pattern_id,
                chain_or_channel=rec.chain_or_channel,
                shift_cycle=rec.shift_cycle,
                expected=rec.expected_symbol,
                observed=rec.simulated_symbol,
                compiled_timeline=compiled_tl,
                edt_configuration_cycles=eff_offset,
            )
            for m in mapped_list:
                unified_coords.append(m.to_dict())
                entry = StaticInverseMappingEntry(
                    pattern_id=m.pattern_id,
                    chain_or_channel=m.chain_or_channel,
                    shift_cycle=m.shift_cycle,
                    mapped_chain_id=m.mapped_chain_id,
                    mapped_cell_index=m.scan_cell_index,
                    mapped_rtl_signal=m.mapped_rtl_signal,
                    mapped_cell_path=m.mapped_cell_path,
                    tail_inversion_parity=m.tail_inversion_parity,
                    cell_level_expected=m.cell_level_expected,
                    cell_level_simulated=m.cell_level_simulated,
                    mapping_status=m.mapping_status,
                    diagnostic_reason=m.diagnostic_reason,
                )
                entries.append(entry)
                if m.mapping_status == "UNMAPPED_CHANNEL":
                    if ir.observation_ir.dialect_validation:
                        ir.observation_ir.dialect_validation.unmapped_channels.append(m.chain_or_channel)
                elif m.mapping_status in ("OUT_OF_RANGE_SHIFT_CYCLE", "EDT_PIPELINE_WARMUP"):
                    if ir.observation_ir.dialect_validation:
                        ir.observation_ir.dialect_validation.out_of_range_records.append(entry.to_dict())
                elif m.mapping_status == "MAPPED_OK":
                    sc = ir.scan_chains.get(m.mapped_chain_id)
                    if sc and 0 <= m.scan_cell_index < len(sc.cells):
                        if (sc.chain_id, m.scan_cell_index) not in seen_cells:
                            seen_cells.add((sc.chain_id, m.scan_cell_index))
                            target_cells.append(sc.cells[m.scan_cell_index])

        ir.timeline_ir.unified_compare_coordinates = unified_coords
        return entries, target_cells

    @classmethod
    def _capture_d_cone_seeds(
        cls,
        parsed: ParsedVerilogModule,
        cells: List[CanonicalScanCell],
    ) -> Set[str]:
        seeds: Set[str] = set()
        assigns = getattr(parsed, "assigns", None) or {}
        ident_re = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")
        seen_cells: Set[Tuple[str, int]] = set()
        for cell in cells:
            key = (str(getattr(cell, "chain_id", "")), int(getattr(cell, "cell_index", -1)))
            if key in seen_cells:
                continue
            seen_cells.add(key)
            q_sig = str(getattr(cell, "rtl_signal", "") or "")
            if not q_sig or q_sig == "UNKNOWN":
                continue
            d_name = f"{q_sig[:-2]}_d" if q_sig.endswith("_q") else f"{q_sig}_d"
            seeds.add(d_name)
            a_obj = assigns.get(d_name)
            if a_obj is not None:
                seeds |= set(getattr(a_obj, "fanin", None) or ())
            d_expr = str(getattr(cell, "d_expr_override", "") or "")
            for ident in ident_re.findall(d_expr):
                if ident not in {"0", "1"}:
                    seeds.add(ident)
            cell_path = str(getattr(cell, "cell_path", "") or "")
            if cell_path:
                seeds.add(f"{cell_path}/D")
        return {s for s in seeds if s and s != "UNKNOWN"}

    @classmethod
    def _control_seeds(cls, ir: CanonicalScanIR) -> Set[str]:
        seeds: Set[str] = {
            ir.shift_clock,
            ir.capture_clock,
            ir.scan_enable_signal,
            "clk",
            "clk_i",
            "rst_n",
            "rst_ni",
        }
        seeds.update(ir.test_mode_constraints.keys())
        for x_obj in ir.known_x_sources:
            if isinstance(x_obj, dict) and x_obj.get("signal"):
                seeds.add(str(x_obj["signal"]))
        if ir.compression_network.get("enabled"):
            for ext_ch in ir.compression_network.get("external_channels", []):
                seeds.add(ext_ch["scan_out_signal"])
                for tap in ext_ch.get("internal_chain_taps", []):
                    seeds.add(tap)
        for occ in getattr(ir, "clock_controllers", []) or []:
            if isinstance(occ, dict):
                for k in ("clock_out_net", "fast_clock_net", "slow_clock_net", "scan_enable_net"):
                    if occ.get(k):
                        seeds.add(str(occ[k]))
                for cs in occ.get("condition_signals", []) or []:
                    if cs:
                        seeds.add(str(cs))
        from engine.atpg.dft_transform_pipeline import DFTTransformPipeline

        dft_pipe = DFTTransformPipeline.from_ir(ir)
        if not dft_pipe.is_empty():
            seeds.update(dft_pipe.suggest_all_boundary_signals(ir))
        return {s for s in seeds if s and s != "UNKNOWN"}

    @classmethod
    def _hier_pin_forms(cls, cell_path: str, pin: str) -> List[str]:
        """Hierarchical VCD alias forms for `cell_path` + library pin (never bare pin alone)."""
        if not cell_path or not pin or cell_path == "UNKNOWN":
            return []
        norm = DesignIR.normalize_identifier(cell_path)
        leaf = norm.split("/")[-1].split("__")[-1]
        forms: List[str] = []
        for base in (norm, leaf):
            if not base or base == "UNKNOWN":
                continue
            forms.append(f"{base}/{pin}")
            forms.append(f"{base}__{pin}")
        # Dedup preserve order
        out: List[str] = []
        seen: Set[str] = set()
        for f in forms:
            if f not in seen:
                seen.add(f)
                out.append(f)
        return out

    @classmethod
    def _bind_cell_path_port_aliases(
        cls,
        ir: CanonicalScanIR,
        cells: List[CanonicalScanCell],
        pin_alias_seeds: Set[str],
        alias_map: Dict[str, str],
    ) -> None:
        """
        Bind gate-level instance pins into COI pin-alias tier + canonical RTL names:
          `cell_path/Q`  ↔ cell.rtl_signal
          `cell_path/SCD|SI` ↔ previous cell rtl_signal (scan shift source)
        Respects reset active polarity so internal inverted wires (e.g. sky130 `RESET = ~RESET_B`)
        never overwrite active-low `rst_ni`.
        """
        for cell in cells:
            path = getattr(cell, "cell_path", "") or ""
            rtl = getattr(cell, "rtl_signal", "") or ""
            if path and rtl and path != "UNKNOWN" and rtl != "UNKNOWN":
                for pin in _Q_PIN_NAMES:
                    for form in cls._hier_pin_forms(path, pin):
                        pin_alias_seeds.add(form)
                        alias_map.setdefault(form, rtl)
                for pin in _SE_PIN_NAMES:
                    se = getattr(cell, "se_signal", "") or ""
                    for form in cls._hier_pin_forms(path, pin):
                        pin_alias_seeds.add(form)
                        if se and se != "UNKNOWN":
                            alias_map.setdefault(form, se)
                rn = getattr(cell, "async_reset_signal", "") or ""
                rn_act = int(getattr(cell, "async_reset_active_val", 0) or 0)
                rn_pins = _RN_ACTIVE_HIGH_PIN_NAMES if rn_act == 1 else _RN_ACTIVE_LOW_PIN_NAMES
                for pin in rn_pins:
                    for form in cls._hier_pin_forms(path, pin):
                        pin_alias_seeds.add(form)
                        if rn and rn != "UNKNOWN":
                            alias_map.setdefault(form, rn)

            ch = ir.scan_chains.get(getattr(cell, "chain_id", ""))
            if not ch or not path or path == "UNKNOWN":
                continue
            idx = int(getattr(cell, "cell_index", -1))
            if idx <= 0:
                # Head cell: SI may be the chain scan_in port.
                si_canon = getattr(ch, "scan_in_port", "") or ""
            else:
                prev = ch.cells[idx - 1]
                si_canon = getattr(prev, "rtl_signal", "") or ""
            if not si_canon or si_canon == "UNKNOWN":
                continue
            for pin in _SI_PIN_NAMES:
                for form in cls._hier_pin_forms(path, pin):
                    pin_alias_seeds.add(form)
                    alias_map.setdefault(form, si_canon)

    @classmethod
    def _expand_fanin_bounded(
        cls,
        parsed: ParsedVerilogModule,
        seeds: Set[str],
        *,
        max_coi_signals: int,
        fanin_depth: int,
    ) -> Set[str]:
        """True bounded-depth fan-in (default 1-hop). Does not enqueue fan-in of fan-in beyond depth."""
        depth = max(0, int(fanin_depth))
        coi: Set[str] = set(seeds)
        if depth == 0:
            return coi
        frontier: Set[str] = set(seeds)
        hard_cap = max(max_coi_signals * 2, len(seeds))
        assigns = getattr(parsed, "assigns", None) or {}
        seq_updates = getattr(parsed, "seq_updates", None) or {}
        for _ in range(depth):
            nxt: Set[str] = set()
            for s in frontier:
                fans: Set[str] = set()
                if s in assigns:
                    fans |= set(getattr(assigns[s], "fanin", None) or ())
                if s in seq_updates:
                    fans |= set(getattr(seq_updates[s], "fanin", None) or ())
                for f in fans:
                    if not f or f in coi:
                        continue
                    coi.add(f)
                    nxt.add(f)
                    if len(coi) >= hard_cap:
                        return coi
            frontier = nxt
            if not frontier:
                break
        return coi

    @classmethod
    def _trim_coi_preserving_seeds(
        cls,
        coi: Set[str],
        *,
        controls: Set[str],
        seeds: Set[str],
        pin_aliases: Optional[Set[str]] = None,
        max_coi_signals: int,
        d_cone_seeds: Optional[Set[str]] = None,
    ) -> Set[str]:
        """
        Hard-cap COI with 5-tier priority:
          1. controls (clocks / resets / scan_enable)
          2. canonical scan seeds (`cell.rtl_signal`, chain SI/SO, cell controls)
          3. capture D-cone seeds (D-wires / D-pin fanin)
          4. gate-level instance pin aliases (`_xxxxx_/Q`, `_xxxxx_/SCD`, …)
          5. 1-hop fan-in remainder
        Deterministic (sorted) within each tier so `_xxxxx_/PIN` aliases never evict
        alphabetically-later `cell.rtl_signal` names. D-cone names must not evict
        chain SI/SO or scan Q seeds.
        """
        if len(coi) <= max_coi_signals:
            return set(coi)
        pin_set = set(pin_aliases or set())
        d_set = set(d_cone_seeds or set())
        kept: Set[str] = set()
        for s in sorted(c for c in controls if c in coi):
            if len(kept) >= max_coi_signals:
                return kept
            kept.add(s)
        for s in sorted(x for x in seeds if x not in kept and x not in pin_set and x in coi):
            if len(kept) >= max_coi_signals:
                return kept
            kept.add(s)
        for s in sorted(x for x in d_set if x not in kept and x not in pin_set and x in coi):
            if len(kept) >= max_coi_signals:
                return kept
            kept.add(s)
        for s in sorted(x for x in pin_set if x not in kept and x in coi):
            if len(kept) >= max_coi_signals:
                return kept
            kept.add(s)
        for s in sorted(x for x in coi if x not in kept):
            if len(kept) >= max_coi_signals:
                break
            kept.add(s)
        return kept

    @classmethod
    def extract_target_coi_signal_set(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        target_cells: Optional[List[CanonicalScanCell]] = None,
        *,
        neighbor_radius: int = 2,
        sparse_stride: int = 0,
        max_coi_signals: int = 2048,
        expand_fanin: bool = True,
        fanin_depth: int = 1,
        vcd_header_signals: Optional[Set[str]] = None,
    ) -> Tuple[Set[str], str, Dict[str, str]]:
        """
        Compact Cone-of-Influence whitelist for streaming VCD.

        Scale rules (100k path):
          - With mapped targets: only neighborhood around each target (NOT the whole chain).
          - Without targets: sparse discovery (HEAD/MID/TAIL + every stride-th cell + any
            VCD-header-present anchor scan cells).
          - Hard-cap at `max_coi_signals` with 4-tier priority:
            controls ≻ canonical scan seeds ≻ instance pin aliases ≻ fan-in.
          - `fanin_depth` defaults to 1 (true 1-hop); capped at 2.

        Returns `(coi_whitelist, mode, signal_aliases)` where `signal_aliases` maps
        hierarchical instance-pin forms onto canonical RTL / previous-cell names.
        """
        controls = cls._control_seeds(ir)
        canonical_seeds: Set[str] = set(controls)
        pin_alias_seeds: Set[str] = set()
        alias_map: Dict[str, str] = {}
        mode = "sparse_discovery"
        n_cells_total = sum(len(ch.cells) for ch in ir.scan_chains.values())
        stride = int(sparse_stride) if sparse_stride and sparse_stride > 0 else (
            max(1, n_cells_total // 256) if n_cells_total > 2048 else 1
        )
        radius = max(1, int(neighbor_radius))
        neighborhood_cells: List[CanonicalScanCell] = []

        if target_cells:
            mode = "target_neighborhood"
            touched_chains: Set[str] = set()
            for cell in target_cells:
                canonical_seeds.add(cell.rtl_signal)
                canonical_seeds.add(cell.se_signal)
                canonical_seeds.add(cell.async_reset_signal)
                canonical_seeds.add(cell.clock_domain)
                ch = ir.scan_chains.get(cell.chain_id)
                if not ch:
                    continue
                touched_chains.add(cell.chain_id)
                canonical_seeds.add(ch.scan_in_port)
                canonical_seeds.add(ch.scan_out_port)
                lo = max(0, cell.cell_index - radius)
                hi = min(len(ch.cells) - 1, cell.cell_index + radius)
                for j in range(lo, hi + 1):
                    nb = ch.cells[j]
                    canonical_seeds.add(nb.rtl_signal)
                    canonical_seeds.add(nb.clock_domain)
                    neighborhood_cells.append(nb)
            # P0-2: Always include chain structural landmarks (HEAD / MID / TAIL
            # and their immediate predecessors) on touched chains so upstream
            # independent faults and healthy shift barriers remain observable.
            for cid in sorted(touched_chains):
                ch = ir.scan_chains.get(cid)
                if not ch or not ch.cells:
                    continue
                n_ch = len(ch.cells)
                for landmark in (0, n_ch // 2, n_ch - 1):
                    l_lo = max(0, landmark - 1)
                    l_hi = min(n_ch - 1, landmark + 1)
                    for j in range(l_lo, l_hi + 1):
                        nb = ch.cells[j]
                        canonical_seeds.add(nb.rtl_signal)
                        canonical_seeds.add(nb.clock_domain)
                        neighborhood_cells.append(nb)
        else:
            anchor_budget = max(64, max_coi_signals // 2)
            anchors_added = 0
            for ch in ir.scan_chains.values():
                canonical_seeds.add(ch.scan_in_port)
                canonical_seeds.add(ch.scan_out_port)
                n = len(ch.cells)
                if n == 0:
                    continue
                idxs = {0, n // 2, n - 1}
                idxs.update(range(0, n, max(1, stride)))
                if vcd_header_signals:
                    for j, c in enumerate(ch.cells):
                        if anchors_added >= anchor_budget:
                            break
                        if c.rtl_signal and c.rtl_signal in vcd_header_signals and j not in idxs:
                            idxs.add(j)
                            anchors_added += 1
                for j in sorted(idxs):
                    c = ch.cells[j]
                    canonical_seeds.add(c.rtl_signal)
                    canonical_seeds.add(c.se_signal)
                    canonical_seeds.add(c.async_reset_signal)
                    canonical_seeds.add(c.clock_domain)
                    neighborhood_cells.append(c)

        cls._bind_cell_path_port_aliases(ir, neighborhood_cells, pin_alias_seeds, alias_map)
        # Capture / transition MBD needs the healthy D-cone even when seq_updates
        # were historically missing: seed D-wires, d_expr fanin, and Liberty D pins.
        d_cone_seeds = cls._capture_d_cone_seeds(parsed, neighborhood_cells or list(target_cells or []))
        d_cone_seeds = {s for s in d_cone_seeds if s and s != "UNKNOWN"}
        canonical_seeds = {s for s in canonical_seeds if s and s != "UNKNOWN"}
        pin_alias_seeds = {s for s in pin_alias_seeds if s and s != "UNKNOWN"}
        expand_seeds = canonical_seeds | d_cone_seeds

        depth = min(2, max(0, int(fanin_depth)))
        if expand_fanin and depth > 0:
            coi = cls._expand_fanin_bounded(
                parsed, expand_seeds, max_coi_signals=max_coi_signals, fanin_depth=depth
            )
            coi |= pin_alias_seeds
        else:
            coi = set(expand_seeds) | pin_alias_seeds

        coi = cls._trim_coi_preserving_seeds(
            coi,
            controls=controls,
            seeds=canonical_seeds,
            pin_aliases=pin_alias_seeds,
            max_coi_signals=max_coi_signals,
            d_cone_seeds=d_cone_seeds,
        )
        # Keep only aliases that survived the trim (still useful for streamer).
        alias_map = {k: v for k, v in alias_map.items() if k in coi}
        return coi, mode, alias_map

    @classmethod
    def infer_center_cycle_from_flog(
        cls,
        ir: CanonicalScanIR,
        mappings: List[StaticInverseMappingEntry],
    ) -> Optional[int]:
        """Estimate VCD cycle index near first mapped fail (load N + unload shift)."""
        for m in mappings:
            if m.mapping_status != "MAPPED_OK":
                continue
            ch = ir.scan_chains.get(m.mapped_chain_id)
            n = len(ch.cells) if ch else 0
            # Flush-style TB: fail often visible during unload after ~N load cycles.
            return max(0, n + int(m.shift_cycle))
        if ir.failure_log_records:
            rec = ir.failure_log_records[0]
            n = 0
            for ch in ir.scan_chains.values():
                n = max(n, len(ch.cells))
            return max(0, n + int(getattr(rec, "shift_cycle", 0) or 0))
        return None

    @classmethod
    def stream_vcd_window_for_coi(
        cls,
        vcd_path: Path,
        coi_whitelist: Set[str],
        clock_names: Tuple[str, ...] = ("clk", "clk_i", "scan_clk", "clock"),
        center_cycle: Optional[int] = None,
        window_radius: int = 8,
        clock_edge: str = "posedge",
        *,
        require_window_if_cycles_unknown: bool = False,
        scale_tier: str = "",
        neighbor_radius: int = 0,
        sparse_stride: int = 0,
        coi_mode: str = "",
        signal_aliases: Optional[Dict[str, str]] = None,
        tb_hierarchy_prefix: str = "",
    ) -> Tuple[List[Dict[str, int]], List[Dict[str, int]], OnDemandSlicingMetrics]:
        """
        Streams an IEEE 1364 `.vcd` waveform line-by-line while tracking ONLY signals in
        `coi_whitelist` and optionally slicing around `center_cycle`.

        For 100k-scale runs, callers should supply `center_cycle` (from flog mapping) so
        the reader can early-terminate after `center + window_radius`.

        `signal_aliases` maps hierarchical instance-pin forms (e.g. `_115906_/Q`) onto
        canonical RTL names so Locator/SAT can read `cell.rtl_signal` even when the VCD
        only dumped the gate-level instance scope.
        """
        from engine.atpg.io.fst_wave_adapter import (
            build_fst_extract_command,
            convert_fst_to_vcd,
        )

        orig_wave_path = Path(vcd_path)
        source_fmt = "fst" if orig_wave_path.suffix.lower() == ".fst" else "vcd"
        if source_fmt == "fst":
            vcd_path = convert_fst_to_vcd(orig_wave_path, orig_wave_path.parent)
        fst_cmd = build_fst_extract_command(orig_wave_path.with_suffix(".fst"))

        scope_stack: List[str] = []
        inferred_scope_prefix: str = ""
        id_to_names: Dict[str, List[str]] = {}
        id_to_width: Dict[str, int] = {}
        clk_ids: set = set()
        total_vcd_vars = 0
        retained_vcd_vars = 0
        pin_to_canonical = dict(signal_aliases or {})
        header_names: Set[str] = set()

        var_re = re.compile(
            r"^\$var\s+(\S+)\s+(\d+)\s+(\S+)\s+([^\s\$]+)(?:\s+\[\d+:\d+\])?\s+\$end"
        )
        scope_re = re.compile(r"^\$scope\s+\S+\s+(\S+)\s+\$end")

        cur_val: Dict[str, int] = {}
        cur_xmask: Dict[str, int] = {}
        val_snaps: List[Dict[str, int]] = []
        xmask_snaps: List[Dict[str, int]] = []
        prev_clk = 0 if clock_edge != "negedge" else 1
        pending_changes: List[Tuple[str, int, int]] = []
        in_header = True
        in_dumpoff = False

        win_lo = max(0, center_cycle - window_radius) if center_cycle is not None else 0
        win_hi = (center_cycle + window_radius) if center_cycle is not None else None
        observed_cycle_idx = 0
        skipped_pre_cycles = 0
        early_terminated = False

        def commit_pending() -> Tuple[int, int]:
            old_c = prev_clk
            new_c = prev_clk
            for vid, v_int, x_int in pending_changes:
                if vid in clk_ids:
                    new_c = v_int & 1
                for name in id_to_names.get(vid, ()):
                    cur_val[name] = v_int
                    cur_xmask[name] = x_int
            pending_changes.clear()
            return old_c, new_c

        with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                if in_header:
                    if line.startswith("$scope"):
                        m = scope_re.match(line)
                        if m:
                            scope_stack.append(m.group(1))
                            if not inferred_scope_prefix and len(scope_stack) == 2:
                                inferred_scope_prefix = "/" + "/".join(scope_stack[:2])
                        continue
                    if line.startswith("$upscope"):
                        if scope_stack:
                            scope_stack.pop()
                        continue
                    if line.startswith("$var"):
                        m = var_re.match(line)
                        if m:
                            _, width_s, vcd_id, raw_name = m.groups()
                            total_vcd_vars += 1
                            leaf = DesignIR.normalize_identifier(re.sub(r"\[\d+:\d+\]$", "", raw_name))
                            aliases = [leaf]
                            for s_idx in range(1, len(scope_stack)):
                                rel = scope_stack[s_idx:]
                                aliases.append("__".join(rel + [leaf]))
                                aliases.append("/".join(rel + [leaf]))
                            for a in aliases:
                                header_names.add(a)
                            is_clk = leaf in clock_names and len(scope_stack) <= 4
                            if is_clk:
                                clk_ids.add(vcd_id)

                            if is_clk or any(a in coi_whitelist for a in aliases):
                                retained_vcd_vars += 1
                                id_to_width[vcd_id] = int(width_s)
                                cur_list = id_to_names.setdefault(vcd_id, [])
                                for a in aliases:
                                    if a not in cur_list:
                                        cur_list.append(a)
                                    canon = pin_to_canonical.get(a)
                                    if canon and canon not in cur_list:
                                        cur_list.append(canon)
                        continue
                    if line.startswith("$enddefinitions"):
                        in_header = False
                        if not clk_ids:
                            for vid, names in id_to_names.items():
                                if any(n in clock_names for n in names):
                                    clk_ids.add(vid)
                                    break
                        for names in id_to_names.values():
                            for n in names:
                                cur_val[n] = 0
                                cur_xmask[n] = 0
                        continue
                    continue

                if line.startswith("$dumpoff"):
                    in_dumpoff = True
                    pending_changes.clear()
                    continue
                if line.startswith("$dumpon"):
                    in_dumpoff = False
                    pending_changes.clear()
                    continue
                if line.startswith("$"):
                    continue
                if in_dumpoff:
                    continue
                if line.startswith("#"):
                    old_c, new_c = commit_pending()
                    is_pos = old_c == 0 and new_c == 1
                    is_neg = old_c == 1 and new_c == 0
                    if (
                        (clock_edge == "posedge" and is_pos)
                        or (clock_edge == "negedge" and is_neg)
                        or (clock_edge == "both" and (is_pos or is_neg))
                    ):
                        if center_cycle is None:
                            val_snaps.append(dict(cur_val))
                            xmask_snaps.append(dict(cur_xmask))
                        else:
                            if observed_cycle_idx < win_lo:
                                skipped_pre_cycles += 1
                            elif win_hi is not None and observed_cycle_idx <= win_hi:
                                val_snaps.append(dict(cur_val))
                                xmask_snaps.append(dict(cur_xmask))
                            else:
                                # Past `center_cycle + window_radius`: stop reading the file immediately!
                                early_terminated = True
                                prev_clk = new_c
                                break
                        observed_cycle_idx += 1
                    prev_clk = new_c
                    continue

                if line[0] in ("0", "1", "x", "X", "z", "Z"):
                    ch = line[0].upper()
                    vid = line[1:].strip()
                    if vid in id_to_names:
                        v_b = 1 if ch == "1" else 0
                        x_b = 1 if ch in ("X", "Z") else 0
                        pending_changes.append((vid, v_b, x_b))
                elif line[0] in ("b", "B"):
                    parts = line[1:].split()
                    if len(parts) == 2:
                        bits_s, vid = parts
                        if vid in id_to_names:
                            w = id_to_width.get(vid, len(bits_s))
                            b_up = bits_s.upper()
                            if len(b_up) < w and b_up[0] in ("X", "Z"):
                                b_up = b_up[0] * (w - len(b_up)) + b_up
                            v_int = 0
                            x_int = 0
                            for bit_ch in b_up:
                                v_int = (v_int << 1) | (1 if bit_ch == "1" else 0)
                                x_int = (x_int << 1) | (1 if bit_ch in ("X", "Z") else 0)
                            pending_changes.append((vid, v_int, x_int))

        # End-of-dump state is kept as a snapshot but is not a clock cycle: counting it
        # would inflate total_vcd_cycles (e.g. a TB `release` after the last edge reads
        # as an extra capture pulse in protocol checks).
        trailing_snaps = 0
        if not early_terminated:
            commit_pending()
            if not val_snaps or cur_val != val_snaps[-1] or cur_xmask != xmask_snaps[-1]:
                if center_cycle is None or (win_hi is not None and observed_cycle_idx <= win_hi):
                    val_snaps.append(dict(cur_val))
                    xmask_snaps.append(dict(cur_xmask))
                    trailing_snaps = 1

        total_cycles = max(observed_cycle_idx, len(val_snaps) - trailing_snaps + skipped_pre_cycles)
        win_start = win_lo if center_cycle is not None else 0

        retained_cycles = len(val_snaps)
        sig_prune = (
            max(0.0, 1.0 - (retained_vcd_vars / total_vcd_vars))
            if total_vcd_vars > 0
            else 0.0
        )
        cyc_prune = (
            max(0.0, 1.0 - (retained_cycles / total_cycles))
            if total_cycles > 0
            else 0.0
        )

        raw_prefix = (tb_hierarchy_prefix or inferred_scope_prefix or "/tb/dut").replace(".", "/").strip("/")
        norm_prefix = f"/{raw_prefix}" if raw_prefix else "/tb/dut"
        sig_args = " ".join(f"-s {norm_prefix}/{s}" for s in sorted(coi_whitelist)[:8])
        bt_ns = max(0, win_start * 10)
        et_ns = max(100, (win_start + retained_cycles) * 10)
        fsdb_cmd = (
            f"fsdb2vcd {vcd_path.with_suffix('.fsdb').name} -o sliced_coi_window.vcd "
            f"{sig_args} -bt {bt_ns}ns -et {et_ns}ns"
        )

        from engine.atpg.resource_budget import ResourceBudget

        est_mb = ResourceBudget.estimate_snapshot_memory_mb(
            max(1, retained_vcd_vars), max(1, retained_cycles)
        )
        metrics = OnDemandSlicingMetrics(
            enabled=True,
            total_vcd_signals=total_vcd_vars,
            retained_coi_signals=retained_vcd_vars,
            signal_pruning_ratio=sig_prune,
            total_vcd_cycles=total_cycles,
            retained_window_cycles=retained_cycles,
            cycle_pruning_ratio=cyc_prune,
            window_start_cycle=win_start,
            skipped_pre_window_cycles=skipped_pre_cycles,
            early_terminated_after_window=early_terminated,
            fsdb_extract_cmd=fsdb_cmd,
            fst_extract_cmd=fst_cmd,
            source_waveform_format=source_fmt,
            scale_tier=scale_tier,
            neighbor_radius=neighbor_radius,
            sparse_stride=sparse_stride,
            estimated_snapshot_mb=est_mb,
            coi_mode=coi_mode
            or ("windowed" if center_cycle is not None else "full_timeline"),
            vcd_header_available_signals=header_names,
        )
        if require_window_if_cycles_unknown and center_cycle is None and retained_cycles > (
            2 * max(1, window_radius) + 1
        ) * 8:
            # Soft signal only — caller may downgrade via budget. Mark in metrics.
            metrics.coi_mode = (metrics.coi_mode or "") + "+unbounded_timeline_warning"
        return val_snaps, xmask_snaps, metrics

    @classmethod
    def scan_vcd_header_signal_names(cls, vcd_path: Path) -> Set[str]:
        """Header-only parse: all leaf + hierarchical alias names present in the VCD file."""
        var_re = re.compile(
            r"^\$var\s+(\S+)\s+(\d+)\s+(\S+)\s+([^\s\$]+)(?:\s+\[\d+:\d+\])?\s+\$end"
        )
        scope_re = re.compile(r"^\$scope\s+\S+\s+(\S+)\s+\$end")
        from engine.atpg.io.fst_wave_adapter import (
            build_fst_extract_command,
            convert_fst_to_vcd,
        )

        orig_wave_path = Path(vcd_path)
        source_fmt = "fst" if orig_wave_path.suffix.lower() == ".fst" else "vcd"
        if source_fmt == "fst":
            vcd_path = convert_fst_to_vcd(orig_wave_path, orig_wave_path.parent)
        fst_cmd = build_fst_extract_command(orig_wave_path.with_suffix(".fst"))

        scope_stack: List[str] = []
        names: Set[str] = set()
        with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("$enddefinitions"):
                    break
                if line.startswith("$scope"):
                    m = scope_re.match(line)
                    if m:
                        scope_stack.append(m.group(1))
                    continue
                if line.startswith("$upscope"):
                    if scope_stack:
                        scope_stack.pop()
                    continue
                if line.startswith("$var"):
                    m = var_re.match(line)
                    if not m:
                        continue
                    leaf = DesignIR.normalize_identifier(
                        re.sub(r"\[\d+:\d+\]$", "", m.group(4))
                    )
                    names.add(leaf)
                    for s_idx in range(1, len(scope_stack)):
                        rel = scope_stack[s_idx:]
                        names.add("__".join(rel + [leaf]))
                        names.add("/".join(rel + [leaf]))
        return names

    @staticmethod
    def _invert_sym(sym: str, parity: int) -> str:
        s = sym.upper()
        if parity == 0 or s in ("X", "Z"):
            return s
        if s in ("H", "1"):
            return "L"
        if s in ("L", "0"):
            return "H"
        return s
