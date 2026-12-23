"""
M1: Step 1.5 wave intake — scale budget merge + COI streaming (or full parse).

Extracted from ATPGController so orchestration stays thin; semantics unchanged
except Step-2 convergence fixes:
  - Causal Frontier COI when many flog-mapped cells (never drop to sparse_discovery).
  - Stage-2 targeted VCD re-slice when broken/prev exist in VCD header but were COI-pruned.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from engine.atpg.on_demand_wave_slicer import (
    OnDemandSlicingMetrics,
    OnDemandWaveSlicer,
    StaticInverseMappingEntry,
)
from engine.atpg.resource_budget import ResourceBudget, ResourceBudgetMonitor
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters


def clock_names_for_ir(ir_obj: Any) -> Tuple[str, ...]:
    names = [
        getattr(ir_obj, "shift_clock", "") or "",
        getattr(ir_obj, "capture_clock", "") or "",
        "clk",
        "clk_i",
        "scan_clk",
    ]
    ordered: List[str] = []
    for name in names:
        if name and name != "UNKNOWN" and name not in ordered:
            ordered.append(name)
    return tuple(ordered)


@dataclass
class WaveIntakeResult:
    val_snaps: List[Dict[str, int]]
    xmask_snaps: List[Dict[str, int]]
    slicing_metrics: Optional[OnDemandSlicingMetrics]
    cycle_offset: int
    total_cycles: int
    n_scan_cells: int
    budget: ResourceBudget
    static_entries: list
    mapped_target_cells: list


def merge_scale_budget(
    budget: ResourceBudget,
    n_scan_cells: int,
    *,
    window_radius: int,
) -> ResourceBudget:
    scale_budget = ResourceBudget.for_scan_cells(n_scan_cells)
    if budget.wall_timeout_ms is None:
        budget.wall_timeout_ms = scale_budget.wall_timeout_ms
    if budget.peak_memory_mb is None:
        budget.peak_memory_mb = scale_budget.peak_memory_mb
    if budget.replay_timeout_s is None:
        budget.replay_timeout_s = scale_budget.replay_timeout_s
    budget.max_coi_signals = scale_budget.max_coi_signals
    budget.neighbor_radius = scale_budget.neighbor_radius
    budget.sparse_stride = scale_budget.sparse_stride
    budget.auto_center_from_flog = scale_budget.auto_center_from_flog
    budget.scale_tier = scale_budget.scale_tier
    if window_radius <= 8 and scale_budget.window_radius > window_radius:
        budget.window_radius = scale_budget.window_radius
    else:
        budget.window_radius = int(window_radius)
    return budget


def select_causal_frontier_targets(
    static_entries: Sequence[StaticInverseMappingEntry],
    mapped_target_cells: Sequence[Any],
    *,
    max_frontier: int = 16,
) -> List[Any]:
    """
    When flog maps hundreds/thousands of cells (shift cascade), keep the earliest
    unload failures as Causal Frontier seeds — never discard neighborhood COI.

    Sort by ascending `shift_cycle` (earliest SO observe first). Unique by
    `(chain_id, cell_index)`. Cap at `max_frontier` (default 16).
    """
    min_cycle: Dict[Tuple[str, int], int] = {}
    for e in static_entries:
        if getattr(e, "mapping_status", "") != "MAPPED_OK":
            continue
        key = (str(e.mapped_chain_id), int(e.mapped_cell_index))
        sc = int(e.shift_cycle)
        prev = min_cycle.get(key)
        if prev is None or sc < prev:
            min_cycle[key] = sc

    cell_by_key: Dict[Tuple[str, int], Any] = {}
    for c in mapped_target_cells:
        key = (str(getattr(c, "chain_id", "")), int(getattr(c, "cell_index", -1)))
        if key[1] < 0:
            continue
        cell_by_key[key] = c

    ordered_keys = sorted(
        min_cycle.keys(),
        key=lambda k: (min_cycle[k], k[0], k[1]),
    )
    out: List[Any] = []
    seen: Set[Tuple[str, int]] = set()
    for key in ordered_keys:
        if key in seen:
            continue
        cell = cell_by_key.get(key)
        if cell is None:
            continue
        seen.add(key)
        out.append(cell)
        if len(out) >= max(1, int(max_frontier)):
            break
    # Fallback: if entries lacked MAPPED_OK but cells exist, take first K in list order.
    if not out and mapped_target_cells:
        for c in mapped_target_cells:
            key = (str(getattr(c, "chain_id", "")), int(getattr(c, "cell_index", -1)))
            if key in seen or key[1] < 0:
                continue
            seen.add(key)
            out.append(c)
            if len(out) >= max(1, int(max_frontier)):
                break
    return out


def _signal_present_in_snaps(sig: str, val_snaps: Sequence[Dict[str, int]]) -> bool:
    if not sig or sig == "UNKNOWN" or not val_snaps:
        return False
    return any(sig in snap for snap in val_snaps)


def _header_covers_signal(sig: str, header: Set[str], cell: Any = None) -> bool:
    if not sig:
        return False
    if sig in header:
        return True
    path = getattr(cell, "cell_path", "") or "" if cell is not None else ""
    if path and path != "UNKNOWN":
        for pin in ("Q", "Q_N", "QN", "buf_Q", "SCD", "SI", "TI"):
            for form in OnDemandWaveSlicer._hier_pin_forms(path, pin):
                if form in header:
                    return True
    return False


def stage2_reslice_around_divergence(
    *,
    ir: Any,
    parsed: Any,
    vcd_path: Path,
    val_snaps: List[Dict[str, int]],
    xmask_snaps: List[Dict[str, int]],
    slicing_metrics: Optional[OnDemandSlicingMetrics],
    budget: ResourceBudget,
    div: Any,
    sample_edge: str,
    center_cycle: Optional[int],
    window_radius: int,
    tb_hierarchy_prefix: str = "",
) -> Tuple[List[Dict[str, int]], List[Dict[str, int]], Optional[OnDemandSlicingMetrics], bool]:
    """
    If Locator named broken/prev cells that are absent from Stage-1 snaps but present
    in the VCD header, re-slice with a tight target neighborhood (zero re-simulation).
    """
    if slicing_metrics is None or not getattr(div, "detected_failure", False):
        return val_snaps, xmask_snaps, slicing_metrics, False
    chain = ir.scan_chains.get(getattr(div, "chain_id", ""))
    k = int(getattr(div, "broken_cell_index", -1))
    if not chain or k < 0 or k >= len(chain.cells):
        return val_snaps, xmask_snaps, slicing_metrics, False

    broken = chain.cells[k]
    prev = chain.cells[k - 1] if k > 0 else None
    needed: List[Tuple[str, Any]] = [(broken.rtl_signal, broken)]
    if prev is not None:
        needed.append((prev.rtl_signal, prev))

    header = set(slicing_metrics.vcd_header_available_signals or set())
    if not header:
        header = OnDemandWaveSlicer.scan_vcd_header_signal_names(vcd_path)
        slicing_metrics.vcd_header_available_signals = header

    missing: List[str] = []
    recoverable: List[str] = []
    physical: List[str] = []
    for sig, cell in needed:
        if not sig or sig == "UNKNOWN":
            continue
        if _signal_present_in_snaps(sig, val_snaps):
            continue
        missing.append(sig)
        if _header_covers_signal(sig, header, cell):
            recoverable.append(sig)
        else:
            physical.append(sig)

    slicing_metrics.physically_missing_signals = list(physical)
    slicing_metrics.coi_pruned_needed_signals = list(recoverable)

    if not recoverable:
        return val_snaps, xmask_snaps, slicing_metrics, False

    targets = [broken]
    if prev is not None:
        targets.insert(0, prev)
    clocks = clock_names_for_ir(ir)
    coi_whitelist, coi_mode, signal_aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
        parsed,
        ir,
        target_cells=targets,
        neighbor_radius=max(1, int(budget.neighbor_radius or 2)),
        sparse_stride=budget.sparse_stride,
        max_coi_signals=budget.max_coi_signals,
        expand_fanin=True,
        fanin_depth=1,
    )
    for sig in recoverable:
        coi_whitelist.add(sig)
    for sig, _cell in needed:
        if sig:
            coi_whitelist.add(sig)

    eff_center = center_cycle
    if eff_center is None and slicing_metrics.window_start_cycle:
        # Reuse prior window center estimate when available.
        eff_center = int(slicing_metrics.window_start_cycle) + int(
            slicing_metrics.retained_window_cycles or 0
        ) // 2

    val2, x2, metrics2 = OnDemandWaveSlicer.stream_vcd_window_for_coi(
        vcd_path=vcd_path,
        coi_whitelist=coi_whitelist,
        clock_names=clocks,
        center_cycle=eff_center,
        window_radius=int(window_radius),
        clock_edge=sample_edge,
        scale_tier=budget.scale_tier,
        neighbor_radius=budget.neighbor_radius,
        sparse_stride=budget.sparse_stride,
        coi_mode=f"stage2_{coi_mode}",
        signal_aliases=signal_aliases,
        tb_hierarchy_prefix=tb_hierarchy_prefix,
    )
    metrics2.static_inverse_mappings = list(slicing_metrics.static_inverse_mappings or [])
    metrics2.out_of_range_records = list(slicing_metrics.out_of_range_records or [])
    metrics2.stage2_reslice_triggered = True
    metrics2.coi_pruned_needed_signals = list(recoverable)
    metrics2.physically_missing_signals = list(physical)
    metrics2.frontier_target_count = slicing_metrics.frontier_target_count
    if not metrics2.vcd_header_available_signals:
        metrics2.vcd_header_available_signals = header
    return val2, x2, metrics2, True


def prepare_wave_intake(
    *,
    ir: Any,
    parsed: Any,
    vcd_path: Path,
    budget: ResourceBudget,
    monitor: ResourceBudgetMonitor,
    enable_on_demand_slicing: bool,
    center_cycle: Optional[int],
    window_radius: int,
    sample_edge: str,
    tb_hierarchy_prefix: str = "",
) -> WaveIntakeResult:
    static_entries, mapped_target_cells = OnDemandWaveSlicer.map_failure_log_to_scan_cells(
        ir, ir.failure_log_records
    )
    n_scan_cells = sum(len(ch.cells) for ch in ir.scan_chains.values())
    budget = merge_scale_budget(budget, n_scan_cells, window_radius=window_radius)
    monitor.budget = budget

    eff_window = int(budget.window_radius)
    eff_center = center_cycle
    coi_pol = ResourceBudget.coi_policy()
    force_center_n = int(coi_pol["force_center_min_scan_cells"])
    require_window_n = int(coi_pol["require_window_min_scan_cells"])
    max_mapped_nb = int(coi_pol["max_mapped_targets_for_neighborhood"])
    max_frontier = int(coi_pol.get("max_frontier_targets_for_neighborhood") or 16)

    if eff_center is None and budget.auto_center_from_flog and n_scan_cells >= force_center_n:
        eff_center = OnDemandWaveSlicer.infer_center_cycle_from_flog(ir, static_entries)
    if eff_center is None and n_scan_cells >= force_center_n:
        eff_center = max(0, n_scan_cells)

    clocks = clock_names_for_ir(ir)
    frontier_count = 0
    full_clock_cycles = 0
    if enable_on_demand_slicing and budget.enable_on_demand_slicing:
        many_mapped = bool(mapped_target_cells) and len(mapped_target_cells) > max_mapped_nb
        if many_mapped:
            # Never drop to sparse_discovery: keep earliest Causal Frontier cells.
            mapped_for_coi = select_causal_frontier_targets(
                static_entries,
                mapped_target_cells,
                max_frontier=max_frontier,
            )
            frontier_count = len(mapped_for_coi)
            expand_fanin = True
            forced_mode_tag = "frontier_neighborhood"
        elif mapped_target_cells:
            mapped_for_coi = list(mapped_target_cells)
            expand_fanin = True
            forced_mode_tag = ""
        else:
            mapped_for_coi = None
            expand_fanin = n_scan_cells < force_center_n
            forced_mode_tag = ""

        header_for_sparse: Optional[Set[str]] = None
        if mapped_for_coi is None and vcd_path and vcd_path.exists():
            header_for_sparse = OnDemandWaveSlicer.scan_vcd_header_signal_names(vcd_path)

        coi_whitelist, coi_mode, signal_aliases = OnDemandWaveSlicer.extract_target_coi_signal_set(
            parsed,
            ir,
            target_cells=mapped_for_coi,
            neighbor_radius=budget.neighbor_radius,
            sparse_stride=budget.sparse_stride,
            max_coi_signals=budget.max_coi_signals,
            expand_fanin=expand_fanin,
            vcd_header_signals=header_for_sparse,
        )
        if forced_mode_tag:
            coi_mode = forced_mode_tag
        val_snaps, xmask_snaps, slicing_metrics = OnDemandWaveSlicer.stream_vcd_window_for_coi(
            vcd_path=vcd_path,
            coi_whitelist=coi_whitelist,
            clock_names=clocks,
            center_cycle=eff_center,
            window_radius=eff_window,
            clock_edge=sample_edge,
            require_window_if_cycles_unknown=(n_scan_cells >= require_window_n),
            scale_tier=budget.scale_tier,
            neighbor_radius=budget.neighbor_radius,
            sparse_stride=budget.sparse_stride,
            coi_mode=coi_mode,
            signal_aliases=signal_aliases,
            tb_hierarchy_prefix=tb_hierarchy_prefix,
        )
        slicing_metrics.static_inverse_mappings = static_entries
        slicing_metrics.frontier_target_count = frontier_count
        if ir.observation_ir.dialect_validation:
            slicing_metrics.out_of_range_records = list(
                ir.observation_ir.dialect_validation.out_of_range_records
            )
        monitor.check()
        if (
            budget.peak_memory_mb is not None
            and slicing_metrics.estimated_snapshot_mb > float(budget.peak_memory_mb)
        ):
            monitor.timeout = True
            monitor.timeout_reason = (
                f"ESTIMATED_SNAPSHOT_MB:{slicing_metrics.estimated_snapshot_mb:.1f}"
                f">BUDGET:{budget.peak_memory_mb}"
            )
    else:
        val_snaps, xmask_snaps, full_clock_cycles = ATPGFormatAdapters.parse_vcd_three_valued_snapshots(
            vcd_path=vcd_path,
            clock_names=clocks,
            clock_edge=sample_edge,
            with_clock_cycles=True,
        )
        slicing_metrics = None

    cycle_offset = slicing_metrics.window_start_cycle if slicing_metrics else 0
    if slicing_metrics and slicing_metrics.total_vcd_cycles:
        total_cycles = slicing_metrics.total_vcd_cycles
    elif slicing_metrics is None and full_clock_cycles > 0:
        total_cycles = full_clock_cycles
    else:
        total_cycles = len(val_snaps)
    return WaveIntakeResult(
        val_snaps=val_snaps,
        xmask_snaps=xmask_snaps,
        slicing_metrics=slicing_metrics,
        cycle_offset=cycle_offset,
        total_cycles=total_cycles,
        n_scan_cells=n_scan_cells,
        budget=budget,
        static_entries=static_entries,
        mapped_target_cells=list(mapped_target_cells or []),
    )
