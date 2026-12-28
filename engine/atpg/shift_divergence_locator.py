"""
Primitive P2: Spatio-Temporal Waveform vs. STIL Shift & Capture Divergence Locator
(`engine/atpg/shift_divergence_locator.py`).

Performs 100% deterministic matrix alignment and differential localization between
three-valued `.vcd` simulation snapshots and STIL (`.spf`/`.stil`) expected vectors:
  1. In `SHIFT_LOAD_UNLOAD` phase:
     Checks the scan shift invariant across every cell `k` and shift clock edge `t`:
       `Q_k(t) == polarity(k) ^ Q_{k-1}(t-1)`
     Directly pinpoints the exact first broken flip-flop `(chain_id, cell_index k*, shift_cycle t*)`
     even before the corrupted bit reaches `ScanOut`!
  2. In `CAPTURE_STROBE` phase:
     Compares the post-capture register state against STIL expected capture unload values
     keyed by `(pattern_id, chain_id, cell_index)` (preventing cross-pattern overwrite!),
     identifying every cell that captured `'X'` or an inverted logic `0/1` mismatch.
  3. Tracks `missing_waveform_signals` so unobserved signals are never silently conflated with
     verified passing hardware.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from frontend_passes.atpg_format_adapters import CanonicalScanCell, CanonicalScanIR


@dataclass
class ShiftDivergenceResult:
    detected_failure: bool
    phase: str  # "SHIFT_LOAD_UNLOAD" | "CAPTURE_STROBE" | "EDT_COMPRESSED_UNLOAD" | "NONE"
    pattern_id: str = "pattern_0"
    chain_id: str = ""
    first_fail_cycle: int = -1
    broken_cell_index: int = -1
    broken_cell_rtl_signal: str = ""
    broken_cell_hier_path: str = ""
    expected_symbol: str = ""
    simulated_symbol: str = ""
    # For Capture X / Mismatch: all affected scan cells at the capture cycle
    capture_cycle: int = -1
    capture_x_cells: List[CanonicalScanCell] = field(default_factory=list)
    capture_mismatch_cells: List[Tuple[CanonicalScanCell, int, int]] = field(default_factory=list)
    # For EDT Compressed Unload: external channel syndromes
    edt_syndromes: List[Dict[str, object]] = field(default_factory=list)
    # Epistemic observability tracking
    missing_waveform_signals: List[str] = field(default_factory=list)
    clock_domain: str = ""
    per_clock_domain_first_divergence: Dict[str, Dict[str, object]] = field(default_factory=dict)
    unified_compare_coordinate: Dict[str, object] = field(default_factory=dict)
    # P0-2: Multi-site independent cell-transition violations & observed healthy barriers
    co_violating_cells: List[Dict[str, object]] = field(default_factory=list)
    observed_healthy_cells: List[int] = field(default_factory=list)


class ShiftDivergenceLocator:
    """Deterministic Primitive P2 (`locate-shift-divergence`)."""

    @classmethod
    def locate_divergence(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        xmask_snaps: List[Dict[str, int]],
        cycle_offset: int = 0,
        total_cycles: Optional[int] = None,
        diagnosis_mode: str = "auto",
    ) -> ShiftDivergenceResult:
        if not val_snaps or all(len(snap) == 0 for snap in val_snaps):
            return ShiftDivergenceResult(
                detected_failure=False,
                phase="NONE",
                missing_waveform_signals=["<EMPTY_WAVEFORM>"],
            )

        ir.sync_sub_models()
        se_sig = ir.scan_enable_signal
        se_active = ir.scan_enable_active_val
        missing_sigs: Set[str] = set()

        # Compressed dumps often declare only internal chains. Timeline length must
        # still follow those chain depths; excluding them collapses n_shift_cells to 0
        # and makes unload sampling land on the wrong VCD cycles.
        chain_lengths = [len(ch.cells) for ch in ir.scan_chains.values() if ch.cells]
        reset_sig = ""
        for ch in ir.scan_chains.values():
            if ch.cells:
                reset_sig = ch.cells[0].async_reset_signal
                break
        proc = dict(getattr(ir, "test_procedure", {}) or ir.protocol_ir.test_procedure or {})
        if "capture_cycle_count" not in proc and "capture_pulse_count" not in proc:
            proc["capture_pulse_count"] = int(
                getattr(ir.protocol_ir, "capture_pulse_count", 1) or 1
            )
        comp_net = ir.compression_network or {}
        if "edt_pipeline_latency" not in proc:
            proc["edt_pipeline_latency"] = int(comp_net.get("head_pipeline_stages", 0) or 0) + int(
                comp_net.get("tail_pipeline_stages", 0) or comp_net.get("pipeline_stages", 0) or 0
            )
        ir.timeline_ir.build_expected_vs_observed_timeline(
            val_snaps=val_snaps,
            se_signal=se_sig,
            se_active_val=se_active,
            chain_lengths=chain_lengths,
            edt_configuration_cycles=ir.edt_configuration_cycles,
            test_procedure=proc,
            patterns=ir.patterns,
            cycle_offset=cycle_offset,
            total_cycles=total_cycles,
            diagnosis_mode=diagnosis_mode,
            clock_signal=ir.shift_clock,
            reset_signal=reset_sig,
        )

        # Partition by the protocol-expected timeline. Measured SE is recorded only
        # on the observed timeline and never decides whether a cycle is shift or capture.
        shift_cycles: List[int] = []
        capture_cycles: List[int] = []
        phase_map = ir.timeline_ir.expected_phase_by_cycle
        cycle_offset = int(getattr(ir.timeline_ir, "cycle_offset", 0) or 0)
        compiled_tl = getattr(ir.timeline_ir, "_compiled_timeline_obj", None)
        for t, _snap in enumerate(val_snaps):
            if t == 0:
                continue  # alignment / first sampled edge
            # Icarus dumps often append a trailing settled sample after the last
            # clock. If that duplicate sits outside the compiled timeline, do not
            # treat it as an extra shift cycle.
            global_t = cycle_offset + t
            if global_t not in phase_map and t > 0 and cls._trailing_sample_is_duplicate(
                ir, val_snaps[t - 1], val_snaps[t]
            ):
                continue
            # Prefer the compiled Frame Graph (`pattern_id`, `phase_kind`,
            # `capture_pulse_index`) so locator cycles stay aligned with
            # ProtocolTimelineCompiler instead of re-deriving capture windows.
            compiled_pt = None
            if compiled_tl is not None and hasattr(compiled_tl, "point_at"):
                compiled_pt = compiled_tl.point_at(global_t)
            if compiled_pt is not None:
                exp_phase = str(getattr(compiled_pt, "phase", "") or "")
            else:
                exp_phase = ir.timeline_ir.expected_phase_at(t)
            if exp_phase == "CAPTURE_STROBE":
                capture_cycles.append(t)
            else:
                shift_cycles.append(t)

        # 1. EDT / XOR Compression: keep chain-level routing when internals are
        #    unobserved or shift is broken. If internal Q is visible and shift is
        #    healthy, a capture H/L or X mismatch is diagnosed as CAPTURE_STROBE.
        edt_res = None
        if ir.compression_network.get("enabled"):
            edt_res = cls._check_edt_compressed_channels(ir, val_snaps, xmask_snaps, shift_cycles)
            if edt_res is not None and edt_res.detected_failure:
                internals_visible = cls._internal_scan_qs_visible(ir, val_snaps)
                if (not internals_visible) or cls._compressed_internal_shift_broken(
                    ir, val_snaps, xmask_snaps, shift_cycles
                ):
                    return edt_res
                # Missing OCC capture pulses explain unload mismatches without being
                # a Capture-X / D-cone defect. Keep EDT routing so the OCC boundary
                # check remains the first proven shell fault.
                if cls._occ_capture_pulses_missing(ir, val_snaps, capture_cycles):
                    return edt_res

        # 2. Check Shift Chain Invariant on protocol-expected shift cycles.
        #    A mid-shift SE drop is still an expected shift cycle, so Q must follow SI
        #    even when the observed SE waveform is inactive.
        #    Multi-clock: a cell is checked only when its local clock produced an active edge.
        shift_hits: List[ShiftDivergenceResult] = []
        per_domain: Dict[str, Dict[str, object]] = {}
        co_viol_by_cell: Dict[Tuple[str, int], Dict[str, object]] = {}
        ever_violated_cells: Set[Tuple[str, int]] = set()
        seen_vals_by_cell: Dict[Tuple[str, int], Set[int]] = {}
        cell0_si_from_curr = cls._cell0_si_sampled_with_q(ir, val_snaps, shift_cycles)
        for cid, chain in ir.scan_chains.items():
            if chain.is_internal_compressed_chain:
                continue
            chain_clock_domains = {
                (c.clock_domain or ir.shift_clock) for c in chain.cells if (c.clock_domain or ir.shift_clock)
            }
            is_mixed_clock_single_chain = len(chain_clock_domains) > 1
            for t in shift_cycles:
                if t < 2:
                    continue
                prev_snap = val_snaps[t - 1]
                prev_x = xmask_snaps[t - 1]
                curr_snap = val_snaps[t]
                curr_x = xmask_snaps[t]

                for k, cell in enumerate(chain.cells):
                    clk_dom = cell.clock_domain or ir.shift_clock
                    gated_clock = str((getattr(ir, "clock_gating", {}) or {}).get("gated_clock") or "")
                    local_edged = cls._local_clock_had_edge(cell, prev_snap, curr_snap, ir.shift_clock)
                    # Independent secondary chains skip unsampled local edges. A declared
                    # gated clock or a secondary clock domain stitched into a mixed-clock
                    # serial scan chain (with lockup latch) that failed to toggle during
                    # shift must still be checked: frozen Q against a changing SI is the
                    # clock-gating / secondary-clock hold fault.
                    if (
                        not local_edged
                        and not (gated_clock and clk_dom == gated_clock)
                        and not is_mixed_clock_single_chain
                    ):
                        continue
                    if k == 0:
                        src_sig, src_bit = chain.scan_in_port, 0
                        src_snap = curr_snap if cell0_si_from_curr else prev_snap
                        src_xmap = curr_x if cell0_si_from_curr else prev_x
                    else:
                        prev_cell = chain.cells[k - 1]
                        src_sig, src_bit = prev_cell.rtl_signal, prev_cell.reg_bit
                        src_snap = prev_snap
                        src_xmap = prev_x

                    if src_sig not in src_snap:
                        missing_sigs.add(src_sig)
                        continue
                    if cell.rtl_signal not in curr_snap:
                        missing_sigs.add(cell.rtl_signal)
                        continue

                    src_is_x = (src_xmap.get(src_sig, 0) >> src_bit) & 1
                    dst_is_x = (curr_x.get(cell.rtl_signal, 0) >> cell.reg_bit) & 1
                    src_v = (src_snap.get(src_sig, 0) >> src_bit) & 1
                    if cell.polarity == "!":
                        src_v ^= 1
                    dst_v = (curr_snap.get(cell.rtl_signal, 0) >> cell.reg_bit) & 1

                    if (src_is_x == 0 and dst_is_x == 1) or (
                        src_is_x == 0 and dst_is_x == 0 and dst_v != src_v
                    ):
                        ever_violated_cells.add((cid, k))
                        exp_sym = "H" if src_v == 1 else "L"
                        sim_sym = "X" if dst_is_x == 1 else ("H" if dst_v == 1 else "L")
                        hit = ShiftDivergenceResult(
                            detected_failure=True,
                            phase="SHIFT_LOAD_UNLOAD",
                            pattern_id=ir.patterns[0].pattern_id if ir.patterns else "pattern_0",
                            chain_id=cid,
                            first_fail_cycle=t,
                            broken_cell_index=k,
                            broken_cell_rtl_signal=cell.rtl_signal,
                            broken_cell_hier_path=cell.cell_path,
                            expected_symbol=exp_sym,
                            simulated_symbol=sim_sym,
                            missing_waveform_signals=sorted(missing_sigs),
                            clock_domain=clk_dom,
                        )
                        shift_hits.append(hit)
                        # Record independent cell-level transition violation only when
                        # scan_enable and async reset/set are healthy at (t-1 -> t).
                        cell_se = cell.se_signal or se_sig
                        se_healthy = True
                        if cell_se and cell_se != "UNKNOWN":
                            if (
                                curr_snap.get(cell_se, se_active) != se_active
                                or prev_snap.get(cell_se, se_active) != se_active
                            ):
                                se_healthy = False
                        rst_healthy = True
                        rst_s = getattr(cell, "async_reset_signal", "") or ""
                        if rst_s and rst_s in curr_snap:
                            r_act = int(getattr(cell, "async_reset_active_val", 0))
                            if curr_snap.get(rst_s) == r_act or prev_snap.get(rst_s) == r_act:
                                rst_healthy = False
                        set_s = getattr(cell, "async_set_signal", "") or ""
                        if set_s and set_s in curr_snap:
                            s_act = int(getattr(cell, "async_set_active_val", 0))
                            if curr_snap.get(set_s) == s_act or prev_snap.get(set_s) == s_act:
                                rst_healthy = False
                        if local_edged and se_healthy and rst_healthy and (cid, k) not in co_viol_by_cell:
                            co_viol_by_cell[(cid, k)] = {
                                "chain_id": cid,
                                "cell_index": k,
                                "rtl_signal": cell.rtl_signal,
                                "cell_path": cell.cell_path,
                                "first_fail_cycle": t,
                                "expected_symbol": exp_sym,
                                "simulated_symbol": sim_sym,
                            }
                        if clk_dom not in per_domain:
                            per_domain[clk_dom] = {
                                "clock_domain": clk_dom,
                                "first_fail_cycle": t,
                                "chain_id": cid,
                                "broken_cell_index": k,
                                "broken_cell_rtl_signal": cell.rtl_signal,
                            }
                    elif src_is_x == 0 and dst_is_x == 0:
                        seen_vals_by_cell.setdefault((cid, k), set()).add(int(dst_v))
        if shift_hits:
            shift_hits.sort(key=lambda h: (h.first_fail_cycle, h.chain_id, h.broken_cell_index))
            first = shift_hits[0]
            first.missing_waveform_signals = sorted(missing_sigs)
            first.per_clock_domain_first_divergence = per_domain
            first.unified_compare_coordinate = cls._build_unified_coordinate_for_result(ir, first)
            first.co_violating_cells = [
                co_viol_by_cell[key]
                for key in sorted(co_viol_by_cell.keys())
                if key[0] == first.chain_id
            ]
            first.observed_healthy_cells = sorted(
                k_idx
                for (c_id, k_idx), vals in seen_vals_by_cell.items()
                if c_id == first.chain_id
                and len(vals) >= 2
                and (c_id, k_idx) not in ever_violated_cells
            )
            return first

        # 3. Check protocol-expected capture cycles for X-state / mismatch.
        #    K>=2 LOC dumps have launch + capture pulses; STIL unload expects the
        #    post-final-capture state, so only the last pulse of each capture group
        #    is compared against expected cell values.
        grouped_caps: List[List[int]] = []
        grouped_pat_ids: List[str] = []
        if compiled_tl is not None and hasattr(compiled_tl, "find_capture_points"):
            pat_order: List[str] = []
            pts_by_pat: Dict[str, List[int]] = {}
            for cap_t in capture_cycles:
                pt = compiled_tl.point_at(cycle_offset + cap_t) if hasattr(compiled_tl, "point_at") else None
                pid = str(getattr(pt, "pattern_id", "") or "") if pt is not None else ""
                if not pid:
                    pid = f"_ungrouped_{len(pat_order)}"
                if pid not in pts_by_pat:
                    pts_by_pat[pid] = []
                    pat_order.append(pid)
                pts_by_pat[pid].append(cap_t)
            for pid in pat_order:
                grouped_caps.append(pts_by_pat[pid])
                grouped_pat_ids.append(pid if not pid.startswith("_ungrouped_") else "")
        if not grouped_caps:
            for cap_t in capture_cycles:
                if grouped_caps and cap_t == grouped_caps[-1][-1] + 1:
                    grouped_caps[-1].append(cap_t)
                else:
                    grouped_caps.append([cap_t])
        target_cap_cycles = [grp[-1] for grp in grouped_caps] if grouped_caps else []
        if diagnosis_mode == "capture_x" and not target_cap_cycles:
            target_cap_cycles = [len(val_snaps) - 1]
        multi_pat_exp = cls.build_multi_pattern_expected_capture_map(ir)
        # Ordered list of pattern IDs that carry expected unload vectors
        unload_patterns = [
            p.pattern_id for p in ir.patterns if p.expected_unload_vectors
        ]

        from engine.atpg.sampling_semantics import SamplingPolicy

        attached = getattr(ir.timeline_ir, "sampling_policy", None)
        if isinstance(attached, SamplingPolicy):
            sampling = attached
        else:
            sampling = SamplingPolicy.from_test_procedure(
                getattr(ir, "test_procedure", {}) or ir.protocol_ir.test_procedure
            )

        for cap_idx, cap_t in enumerate(target_cap_cycles):
            sample_t = sampling.capture_state_snapshot_index(cap_t, len(val_snaps))
            v_snap = val_snaps[sample_t]
            x_snap = xmask_snaps[sample_t]

            # Match this capture cycle to its corresponding pattern without cross-pattern overwrite
            compiled_pid = grouped_pat_ids[cap_idx] if cap_idx < len(grouped_pat_ids) else ""
            if compiled_pid:
                active_pat_id = compiled_pid
            elif cap_idx < len(unload_patterns):
                active_pat_id = unload_patterns[cap_idx]
            elif unload_patterns:
                active_pat_id = unload_patterns[-1]
            elif ir.patterns:
                active_pat_id = ir.patterns[-1].pattern_id
            else:
                active_pat_id = "pattern_0"

            exp_map = cls._build_expected_capture_map(ir, pattern_id=active_pat_id)

            x_cells: List[CanonicalScanCell] = []
            mismatch_cells: List[Tuple[CanonicalScanCell, int, int]] = []
            seen_x: set = set()

            def _collect_from_snap(vs: dict, xs: dict, *, primary: bool) -> None:
                for cid, chain in ir.scan_chains.items():
                    for cell in chain.cells:
                        sig = cell.rtl_signal
                        bit = cell.reg_bit
                        if sig not in vs:
                            if primary:
                                missing_sigs.add(sig)
                            continue
                        is_x = (xs.get(sig, 0) >> bit) & 1
                        val_b = (vs.get(sig, 0) >> bit) & 1
                        key = (cid, cell.cell_index)
                        if is_x == 1:
                            if key not in seen_x:
                                x_cells.append(cell)
                                seen_x.add(key)
                        elif primary and (active_pat_id, cid, cell.cell_index) in multi_pat_exp:
                            exp_b = multi_pat_exp[(active_pat_id, cid, cell.cell_index)]
                            if val_b != exp_b and key not in seen_x:
                                mismatch_cells.append((cell, exp_b, val_b))
                        elif primary and (cid, cell.cell_index) in exp_map:
                            exp_b = exp_map[(cid, cell.cell_index)]
                            if val_b != exp_b and key not in seen_x:
                                mismatch_cells.append((cell, exp_b, val_b))
                        elif primary and key not in seen_x:
                            healthy_b = cls._healthy_capture_bit(cell, val_snaps, sample_t)
                            if healthy_b is not None and val_b != healthy_b:
                                mismatch_cells.append((cell, healthy_b, val_b))

            # Primary: policy snapshot (drives first_cell / broken_cell reporting).
            _collect_from_snap(v_snap, x_snap, primary=True)
            # Secondary: capture-edge snapshot — union extra X cells for Dual-Rail
            # (sync stage-1 may only be X here under NEXT_EDGE_SETTLED).
            if sample_t != cap_t and 0 <= cap_t < len(val_snaps):
                _collect_from_snap(val_snaps[cap_t], xmask_snaps[cap_t], primary=False)

            if x_cells or mismatch_cells:
                first_cell = x_cells[0] if x_cells else mismatch_cells[0][0]
                exp_s = (
                    "H/L"
                    if x_cells and (first_cell.chain_id, first_cell.cell_index) not in exp_map
                    else (
                        "H"
                        if exp_map.get((first_cell.chain_id, first_cell.cell_index), 0) == 1
                        else "L"
                    )
                )
                sim_s = "X" if x_cells else ("H" if mismatch_cells[0][2] == 1 else "L")
                res_cap = ShiftDivergenceResult(
                    detected_failure=True,
                    phase="CAPTURE_STROBE",
                    pattern_id=active_pat_id,
                    chain_id=first_cell.chain_id,
                    first_fail_cycle=cap_t,
                    broken_cell_index=first_cell.cell_index,
                    broken_cell_rtl_signal=first_cell.rtl_signal,
                    broken_cell_hier_path=first_cell.cell_path,
                    expected_symbol=exp_s,
                    simulated_symbol=sim_s,
                    capture_cycle=cap_t,
                    capture_x_cells=x_cells,
                    capture_mismatch_cells=mismatch_cells,
                    missing_waveform_signals=sorted(missing_sigs),
                    clock_domain=first_cell.clock_domain,
                )
                res_cap.unified_compare_coordinate = cls._build_unified_coordinate_for_result(ir, res_cap)
                return res_cap

        for chain in ir.scan_chains.values():
            for cell in chain.cells:
                if all(cell.rtl_signal not in snap for snap in val_snaps):
                    missing_sigs.add(cell.rtl_signal)
        ir.observation_ir.missing_waveform_signals = sorted(missing_sigs)
        if edt_res is not None and edt_res.detected_failure:
            return edt_res
        return ShiftDivergenceResult(
            detected_failure=False,
            phase="NONE",
            missing_waveform_signals=sorted(missing_sigs),
        )

    @classmethod
    def _internal_scan_qs_visible(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
    ) -> bool:
        if not val_snaps:
            return False
        for chain in ir.scan_chains.values():
            for cell in chain.cells:
                if cell.rtl_signal and any(cell.rtl_signal in snap for snap in val_snaps):
                    return True
        return False

    @classmethod
    def _compressed_internal_shift_broken(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        xmask_snaps: List[Dict[str, int]],
        shift_cycles: List[int],
    ) -> bool:
        """True when an observable internal compressed chain violates Q(t)==SI/Qprev."""
        se_sig = ir.scan_enable_signal
        se_act = int(ir.scan_enable_active_val)
        # Skip cell-0 vs int_si: EDT head/tail pipelines make SI-to-Q0 timing
        # incomparable to a bare-chain invariant. Cell-to-cell shift is enough
        # to distinguish a stuck flop from a healthy-shift capture fault.
        for cid, chain in ir.scan_chains.items():
            if not chain.is_internal_compressed_chain:
                continue
            for t in shift_cycles:
                if t < 2 or t >= len(val_snaps):
                    continue
                prev_snap = val_snaps[t - 1]
                curr_snap = val_snaps[t]
                prev_x = xmask_snaps[t - 1] if t - 1 < len(xmask_snaps) else {}
                curr_x = xmask_snaps[t] if t < len(xmask_snaps) else {}
                se_v = curr_snap.get(se_sig, se_act) if se_sig else se_act
                if se_sig and int(se_v) != se_act:
                    continue
                for k, cell in enumerate(chain.cells):
                    if k == 0:
                        continue
                    if cell.rtl_signal not in curr_snap:
                        continue
                    prev_cell = chain.cells[k - 1]
                    src_sig, src_bit = prev_cell.rtl_signal, prev_cell.reg_bit
                    if src_sig not in prev_snap:
                        continue
                    src_v = (int(prev_snap.get(src_sig, 0)) >> src_bit) & 1
                    if cell.polarity == "!":
                        src_v ^= 1
                    dst_v = (int(curr_snap.get(cell.rtl_signal, 0)) >> cell.reg_bit) & 1
                    dst_x = (int(curr_x.get(cell.rtl_signal, 0)) >> cell.reg_bit) & 1
                    src_x = (int(prev_x.get(src_sig, 0)) >> src_bit) & 1
                    if src_x == 0 and dst_x == 0 and dst_v != src_v:
                        return True
        return False

    @classmethod
    def _occ_capture_pulses_missing(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        capture_cycles: List[int],
    ) -> bool:
        """True when a configured OCC `clock_out` is observed and under-pulsed."""
        occs = list(getattr(ir, "clock_controllers", None) or [])
        if not occs or not val_snaps:
            return False
        se_sig = ir.scan_enable_signal
        se_act = int(ir.scan_enable_active_val)
        capture_indices: List[int] = []
        se_observed = any(se_sig in snap for snap in val_snaps) if se_sig else False
        for idx, snap in enumerate(val_snaps):
            if idx == 0:
                continue
            if se_observed:
                if snap.get(se_sig) == (1 - se_act):
                    capture_indices.append(idx)
                continue
            if idx in capture_cycles:
                capture_indices.append(idx)
        if not capture_indices:
            return False
        windows: List[List[int]] = []
        for c_idx in capture_indices:
            if not windows or c_idx != windows[-1][-1] + 1:
                windows.append([c_idx])
            else:
                windows[-1].append(c_idx)
        all_keys = {k for snap in val_snaps for k in snap.keys()}
        for occ in occs:
            if not isinstance(occ, dict):
                continue
            clk_out = str(occ.get("clock_out_net") or "")
            if not clk_out or clk_out not in all_keys:
                continue
            exp_pulses = int(
                occ.get("expected_capture_pulses")
                if occ.get("expected_capture_pulses") is not None
                else (getattr(getattr(ir, "protocol_ir", None), "capture_pulse_count", None) or 1)
            )
            for win in windows:
                cnt = sum(
                    1
                    for c_idx in win
                    if 0 <= c_idx < len(val_snaps) and val_snaps[c_idx].get(clk_out) == 1
                )
                if cnt != exp_pulses:
                    return True
        return False

    @classmethod
    def _healthy_capture_bit(
        cls,
        cell: CanonicalScanCell,
        val_snaps: List[Dict[str, int]],
        sample_t: int,
    ) -> Optional[int]:
        """Healthy post-capture Q from scan_spec D equation at the pre-capture snap."""
        d_expr = str(getattr(cell, "d_expr_override", "") or "").strip()
        if not d_expr or sample_t <= 0 or sample_t > len(val_snaps):
            return None
        pre_idx = sample_t - 1
        if pre_idx < 0 or pre_idx >= len(val_snaps):
            return None
        try:
            from engine.atpg.binary_capture_transition_mbd import (
                BinaryCaptureTransitionMBDSolver,
            )

            bit = BinaryCaptureTransitionMBDSolver._eval_override_expr(
                d_expr, val_snaps[pre_idx]
            )
        except Exception:
            return None
        if bit is None:
            return None
        if cell.polarity == "!":
            return 1 - (int(bit) & 1)
        return int(bit) & 1

    @classmethod
    def _trailing_sample_is_duplicate(
        cls,
        ir: CanonicalScanIR,
        prev_snap: Dict[str, int],
        curr_snap: Dict[str, int],
    ) -> bool:
        """True when a post-timeline sample repeats scan Q and scan controls."""
        watched: List[str] = []
        for chain in ir.scan_chains.values():
            if chain.scan_in_port:
                watched.append(chain.scan_in_port)
            for cell in chain.cells:
                if cell.rtl_signal:
                    watched.append(cell.rtl_signal)
                if cell.se_signal:
                    watched.append(cell.se_signal)
                if cell.async_reset_signal:
                    watched.append(cell.async_reset_signal)
        if ir.scan_enable_signal:
            watched.append(ir.scan_enable_signal)
        seen = False
        for sig in watched:
            if not sig or sig not in prev_snap or sig not in curr_snap:
                continue
            seen = True
            if int(prev_snap[sig]) != int(curr_snap[sig]):
                return False
        return seen

    @classmethod
    def _cell0_si_sampled_with_q(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        shift_cycles: List[int],
    ) -> bool:
        """
        Posedge VCD snapshots from Icarus often include NBA updates, so chain-head
        `Q(t)` tracks `SI(t)`. Pre-NBA / delayed dumps track `SI(t-1)`. Pick the
        alignment that better matches healthy-looking shift cycles.
        """
        agree_curr = 0
        agree_prev = 0
        for chain in ir.scan_chains.values():
            if chain.is_internal_compressed_chain or not chain.cells:
                continue
            si = chain.scan_in_port
            q_sig = chain.cells[0].rtl_signal
            bit = chain.cells[0].reg_bit
            if not si or not q_sig:
                continue
            for t in shift_cycles:
                if t < 1 or t >= len(val_snaps):
                    continue
                curr = val_snaps[t]
                prev = val_snaps[t - 1]
                if si not in curr or si not in prev or q_sig not in curr:
                    continue
                q_v = (int(curr.get(q_sig, 0)) >> bit) & 1
                si_curr = int(curr.get(si, 0)) & 1
                si_prev = int(prev.get(si, 0)) & 1
                if chain.cells[0].polarity == "!":
                    si_curr ^= 1
                    si_prev ^= 1
                if q_v == si_curr:
                    agree_curr += 1
                if q_v == si_prev:
                    agree_prev += 1
        return agree_curr > agree_prev

    @classmethod
    def _local_clock_had_edge(
        cls,
        cell: CanonicalScanCell,
        prev_snap: Dict[str, int],
        curr_snap: Dict[str, int],
        default_clock: str,
    ) -> bool:
        """True when the cell's local clock produced its declared active edge, or the clock is not dumped."""
        clk = cell.clock_domain or default_clock
        if not clk:
            return True
        # Primary shift-clock cells keep the legacy snapshot checks, including the
        # trailing post-edge sample used by existing dumps. Secondary domains are
        # gated by their own local clock edges.
        if default_clock and clk == default_clock:
            return True
        if clk not in curr_snap and clk not in prev_snap:
            return True
        edge = getattr(cell, "clock_active_edge", "posedge") or "posedge"
        prev_v = int(prev_snap.get(clk, curr_snap.get(clk, 0))) & 1
        curr_v = int(curr_snap.get(clk, prev_v)) & 1
        if edge == "negedge":
            return (prev_v == 1 and curr_v == 0) or curr_v == 0
        if edge == "both":
            return prev_v != curr_v or curr_v in (0, 1)
        # Posedge-sampled dumps typically hold clk=1 at the snapshot; treat a dumped-1
        # or a 0->1 transition as an active posedge for that local clock.
        return curr_v == 1 or (prev_v == 0 and curr_v == 1)

    @classmethod
    def build_multi_pattern_expected_capture_map(
        cls, ir: CanonicalScanIR
    ) -> Dict[Tuple[str, str, int], int]:
        """
        Builds a pattern-isolated expected capture dictionary keyed by
        `(pattern_id, chain_id, cell_index) -> expected_bit (0 or 1)`.
        Guarantees that Pattern N+1 never overwrites Pattern N's expected values!
        """
        ir.timeline_ir.patterns = ir.patterns
        ir.timeline_ir.build_pattern_expectations(ir.scan_chains)
        return dict(ir.timeline_ir.expected_capture_by_pattern)

    @classmethod
    def _build_expected_capture_map(
        cls,
        ir: CanonicalScanIR,
        pattern_id: Optional[str] = None,
    ) -> Dict[Tuple[str, int], int]:
        """
        Returns `(chain_id, cell_index) -> expected_bit` for a specific `pattern_id`
        (or the first pattern when `pattern_id` is None and multiple patterns exist,
        preventing blind last-pattern overwrite).
        """
        multi_map = cls.build_multi_pattern_expected_capture_map(ir)
        target_pat = pattern_id
        if target_pat is None and ir.patterns:
            for p in ir.patterns:
                if p.expected_unload_vectors:
                    target_pat = p.pattern_id
                    break
        exp_map: Dict[Tuple[str, int], int] = {}
        for (p_id, cid, idx), val_b in multi_map.items():
            if target_pat is None or p_id == target_pat:
                exp_map[(cid, idx)] = val_b
        return exp_map

    @classmethod
    def _check_edt_compressed_channels(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        xmask_snaps: List[Dict[str, int]],
        shift_cycles: List[int],
    ) -> Optional[ShiftDivergenceResult]:
        syndromes: List[Dict[str, object]] = []

        # Collect from explicit failure_log_records if present
        for rec in ir.failure_log_records:
            syndromes.append(
                {
                    "pattern_id": rec.pattern_id,
                    "ext_channel_id": rec.chain_or_channel,
                    "shift_cycle": rec.shift_cycle,
                    "expected_symbol": rec.expected_symbol,
                    "simulated_symbol": rec.simulated_symbol,
                }
            )

        # Do not synthesize extra EDT syndromes from STIL-vs-VCD unload compares on
        # PatternForge multi-pattern dumps until the unload strobe is cycle-accurate.
        # Misaligned sampling inverts H/L and creates false failures on healthy goldens.
        # Tester failure-log records remain the authoritative syndrome source.

        # After capture/shift checks, caller may still need the EDT syndrome object.
        if syndromes:
            first = syndromes[0]
            res_edt = ShiftDivergenceResult(
                detected_failure=True,
                phase="EDT_COMPRESSED_UNLOAD",
                pattern_id=str(first["pattern_id"]),
                chain_id=str(first["ext_channel_id"]),
                first_fail_cycle=int(first["shift_cycle"]),
                broken_cell_index=int(first["shift_cycle"]),
                broken_cell_rtl_signal=str(first["ext_channel_id"]),
                broken_cell_hier_path=str(first["ext_channel_id"]),
                expected_symbol=str(first["expected_symbol"]),
                simulated_symbol=str(first["simulated_symbol"]),
                edt_syndromes=syndromes,
            )
            res_edt.unified_compare_coordinate = cls._build_unified_coordinate_for_result(ir, res_edt)
            return res_edt
        return None

    @classmethod
    def from_failure_log(
        cls,
        ir: CanonicalScanIR,
        *,
        prefer_x: bool = True,
    ) -> Optional[ShiftDivergenceResult]:
        """
        Seed divergence from authoritative unload `.flog` when VCD invariant /
        capture checks find nothing (shallow dump, unload-only stuck-at, etc.).

        Never claim NO_FAILURE_DETECTED while flog mismatches remain unconsumed.
        """
        recs = list(getattr(ir, "failure_log_records", None) or [])
        if not recs:
            return None
        from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer

        seed_recs = recs
        if prefer_x:
            x_recs = [
                r
                for r in recs
                if str(getattr(r, "simulated_symbol", "") or "").upper() in ("X", "Z")
            ]
            if x_recs:
                seed_recs = x_recs
        def _shift_cycle(r: object) -> int:
            # shift_cycle=0 is valid — never use `x or default` (0 is falsy).
            raw = getattr(r, "shift_cycle", None)
            if raw is None:
                return 10**9
            try:
                return int(raw)
            except (TypeError, ValueError):
                return 10**9

        # Earliest unload cycle first (stable physical order).
        seed_recs = sorted(
            seed_recs,
            key=lambda r: (
                _shift_cycle(r),
                str(getattr(r, "pattern_id", "") or ""),
                str(getattr(r, "chain_or_channel", "") or ""),
            ),
        )
        # Only map the first failing compare — mapping the whole flog would
        # union nearly every cell and then wrongly pick cell_index=0.
        first_batch = seed_recs[:1]
        _entries, cells = OnDemandWaveSlicer.map_failure_log_to_scan_cells(ir, first_batch)
        rec0 = first_batch[0]
        cyc0 = _shift_cycle(rec0)
        if cyc0 >= 10**9:
            cyc0 = -1
        if not cells:
            # Unmappable flog still proves a failure exists — report cycle from first record.
            return ShiftDivergenceResult(
                detected_failure=True,
                phase="SHIFT_LOAD_UNLOAD",
                pattern_id=str(getattr(rec0, "pattern_id", "") or "pattern_0"),
                chain_id=str(getattr(rec0, "chain_or_channel", "") or ""),
                first_fail_cycle=cyc0,
                broken_cell_index=-1,
                broken_cell_rtl_signal="",
                broken_cell_hier_path="",
                expected_symbol=str(getattr(rec0, "expected_symbol", "") or ""),
                simulated_symbol=str(getattr(rec0, "simulated_symbol", "") or ""),
                missing_waveform_signals=["<FLOG_UNMAPPED>"],
                unified_compare_coordinate={
                    "source": "flog_seed_unmapped",
                    "shift_cycle": cyc0,
                    "flog_shift_cycle": cyc0,
                },
            )
        primary = cells[0]
        sim_sym = str(getattr(rec0, "simulated_symbol", "") or "")
        phase = "CAPTURE_STROBE" if sim_sym.upper() in ("X", "Z") else "SHIFT_LOAD_UNLOAD"
        res = ShiftDivergenceResult(
            detected_failure=True,
            phase=phase,
            pattern_id=str(getattr(rec0, "pattern_id", "") or "pattern_0"),
            chain_id=primary.chain_id,
            # Raw unload flog coordinate until bind_flog_seed_to_vcd_snaps remaps.
            first_fail_cycle=cyc0,
            broken_cell_index=primary.cell_index,
            broken_cell_rtl_signal=primary.rtl_signal,
            broken_cell_hier_path=primary.cell_path,
            expected_symbol=str(getattr(rec0, "expected_symbol", "") or ""),
            simulated_symbol=sim_sym,
            capture_cycle=cyc0 if phase == "CAPTURE_STROBE" else -1,
            capture_x_cells=[primary] if phase == "CAPTURE_STROBE" else [],
            missing_waveform_signals=[],
            clock_domain=primary.clock_domain,
            unified_compare_coordinate={
                "source": "flog_seed",
                "scan_cell_index": primary.cell_index,
                "shift_cycle": cyc0,
                "flog_shift_cycle": cyc0,
                "mapped_rtl_signal": primary.rtl_signal,
            },
        )
        return res

    @classmethod
    def _max_chain_length(cls, ir: CanonicalScanIR) -> int:
        n = 0
        for ch in ir.scan_chains.values():
            n = max(n, len(ch.cells))
        return n

    @classmethod
    def _capture_pulse_count(cls, ir: CanonicalScanIR) -> int:
        proc = getattr(ir, "test_procedure", None) or {}
        if not isinstance(proc, dict):
            proc = {}
        proto = getattr(ir, "protocol_ir", None)
        if not proc and proto is not None:
            proc = getattr(proto, "test_procedure", None) or {}
        try:
            return max(0, int(proc.get("capture_pulse_count") or getattr(proto, "capture_pulse_count", 0) or 0))
        except (TypeError, ValueError):
            return 0

    @classmethod
    def estimate_unload_start_global_cycle(cls, ir: CanonicalScanIR) -> Tuple[int, str]:
        """
        Estimate global VCD cycle index where unload shift_cycle=0 begins.

        Priority:
          1. Explicit test_procedure unload / shift markers if present
          2. n_load + capture_pulse_count (load-then-capture-then-unload TB)
          3. n_cells (flush-style overlapping load/unload heuristic)
        """
        proc = getattr(ir, "test_procedure", None) or {}
        if not isinstance(proc, dict):
            proc = {}
        for key in ("unload_start_cycle", "unload_shift_start_cycle", "vcd_unload_start"):
            if key in proc and proc[key] is not None:
                try:
                    return max(0, int(proc[key])), f"test_procedure.{key}"
                except (TypeError, ValueError):
                    pass
        n = cls._max_chain_length(ir)
        cap = cls._capture_pulse_count(ir)
        if cap > 0:
            return max(0, n + cap), "n_plus_capture_pulse_count"
        return max(0, n), "n_cells_load_heuristic"

    @classmethod
    def find_unload_start_in_snaps(
        cls,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        *,
        cycle_offset: int = 0,
    ) -> Optional[Tuple[int, str]]:
        """
        Detect unload start from SE waveform inside the current snap window.

        Looks for a low→high SE transition after at least one inactive sample
        (capture gap). Returns global cycle index of the first unload shift edge.
        """
        if not val_snaps:
            return None
        se = getattr(ir, "scan_enable_signal", "") or ""
        if not se or se == "UNKNOWN":
            return None
        se_active = int(getattr(ir, "scan_enable_active_val", 1) or 1)
        saw_inactive = False
        for local_t, snap in enumerate(val_snaps):
            if se not in snap:
                continue
            active = int(snap.get(se, 0)) == se_active
            if not active:
                saw_inactive = True
                continue
            if saw_inactive and active:
                # First SE-active sample after capture gap ≈ unload shift cycle 0 edge.
                return int(cycle_offset) + local_t, "se_phase_unload_edge"
        return None

    @classmethod
    def map_flog_shift_to_vcd_snap_index(
        cls,
        ir: CanonicalScanIR,
        flog_shift_cycle: int,
        *,
        val_snaps: Optional[List[Dict[str, int]]] = None,
        cycle_offset: int = 0,
        total_cycles: Optional[int] = None,
    ) -> Tuple[int, Dict[str, object]]:
        """
        Map ATPG unload `shift_cycle` → index into `val_snaps` (SAT/Evidence coordinate).

        Never conflates flog shift_cycle=0 with VCD reset/load snapshot t=0.
        """
        sc = max(0, int(flog_shift_cycle))
        meta: Dict[str, object] = {
            "flog_shift_cycle": sc,
            "cycle_offset": int(cycle_offset),
        }
        unload_global: Optional[int] = None
        source = ""
        if val_snaps:
            se_hit = cls.find_unload_start_in_snaps(ir, val_snaps, cycle_offset=cycle_offset)
            if se_hit is not None:
                unload_global, source = se_hit
        if unload_global is None:
            unload_global, source = cls.estimate_unload_start_global_cycle(ir)
        global_t = int(unload_global) + sc
        meta["unload_start_global_cycle"] = int(unload_global)
        meta["vcd_global_cycle"] = global_t
        meta["mapping_source"] = source
        if total_cycles is not None and total_cycles > 0:
            global_t = max(0, min(global_t, int(total_cycles) - 1))
            meta["vcd_global_cycle_clamped"] = global_t
        if val_snaps:
            local = int(global_t) - int(cycle_offset)
            local = max(0, min(local, len(val_snaps) - 1))
            meta["vcd_snap_index"] = local
            return local, meta
        meta["vcd_snap_index"] = global_t
        return global_t, meta

    @classmethod
    def bind_flog_seed_to_vcd_snaps(
        cls,
        ir: CanonicalScanIR,
        div: ShiftDivergenceResult,
        *,
        val_snaps: Optional[List[Dict[str, int]]] = None,
        cycle_offset: int = 0,
        total_cycles: Optional[int] = None,
    ) -> ShiftDivergenceResult:
        """
        Remap a flog-seeded divergence so `first_fail_cycle` indexes `val_snaps`
        (or global VCD time when snaps are absent). Preserves flog shift in
        `unified_compare_coordinate`.
        """
        if not div.detected_failure:
            return div
        coord = dict(div.unified_compare_coordinate or {})
        source = str(coord.get("source", ""))
        # Only remap flog-seeded / previously bound seeds (VCD locate already uses snap indices).
        if source not in ("flog_seed", "flog_seed_unmapped", "flog_seed_vcd_bound") and (
            coord.get("flog_shift_cycle") is None
        ):
            return div
        flog_sc = coord.get("flog_shift_cycle", coord.get("shift_cycle", div.first_fail_cycle))
        try:
            flog_sc_i = int(flog_sc)
        except (TypeError, ValueError):
            flog_sc_i = max(0, int(div.first_fail_cycle))
        local_t, meta = cls.map_flog_shift_to_vcd_snap_index(
            ir,
            flog_sc_i,
            val_snaps=val_snaps,
            cycle_offset=cycle_offset,
            total_cycles=total_cycles,
        )
        # When SO observe edge (e.g. negedge force right before unload shift_cycle=0)
        # happens 1 cycle before `Q(t) != prev_Q(t-1)` first contradicts the shift
        # transition equation, align onto the first shift-transition violation in
        # `[local_t .. local_t + 3]` if both broken and predecessor signals are in snaps.
        if (
            val_snaps
            and div.phase == "SHIFT_LOAD_UNLOAD"
            and div.chain_id in ir.scan_chains
        ):
            chain = ir.scan_chains[div.chain_id]
            k = int(div.broken_cell_index)
            if 0 <= k < len(chain.cells):
                broken_cell = chain.cells[k]
                if k == 0:
                    src_sig, src_bit = chain.scan_in_port, 0
                else:
                    prev_cell = chain.cells[k - 1]
                    src_sig, src_bit = prev_cell.rtl_signal, prev_cell.reg_bit
                se_sig = getattr(ir, "scan_enable_signal", "") or ""
                se_active = int(getattr(ir, "scan_enable_active_val", 1) or 1)
                hi_t = min(len(val_snaps) - 1, max(1, int(local_t)) + 3)
                for cand_t in range(max(1, int(local_t)), hi_t + 1):
                    prev_snap = val_snaps[cand_t - 1]
                    curr_snap = val_snaps[cand_t]
                    if se_sig and se_sig != "UNKNOWN" and se_sig in curr_snap:
                        if (int(curr_snap[se_sig]) & 1) != se_active:
                            continue
                    if src_sig not in prev_snap or broken_cell.rtl_signal not in curr_snap:
                        continue
                    src_v = (int(prev_snap[src_sig]) >> src_bit) & 1
                    if broken_cell.polarity == "!":
                        src_v ^= 1
                    dst_v = (int(curr_snap[broken_cell.rtl_signal]) >> broken_cell.reg_bit) & 1
                    if dst_v != src_v:
                        local_t = cand_t
                        meta["transition_aligned_snap_index"] = cand_t
                        meta["vcd_snap_index"] = cand_t
                        meta["vcd_global_cycle"] = int(cycle_offset) + cand_t
                        div.expected_symbol = "H" if src_v == 1 else "L"
                        div.simulated_symbol = "H" if dst_v == 1 else "L"
                        break
        div.first_fail_cycle = int(local_t)
        if div.phase == "CAPTURE_STROBE":
            div.capture_cycle = int(local_t)
        coord.update(meta)
        coord["source"] = "flog_seed_vcd_bound"
        div.unified_compare_coordinate = coord
        return div

    @classmethod
    def _build_unified_coordinate_for_result(
        cls,
        ir: CanonicalScanIR,
        res: ShiftDivergenceResult,
    ) -> Dict[str, object]:
        from engine.atpg.compare_coordinate_mapper import CompareCoordinateMapper

        compiled_tl = getattr(ir.timeline_ir, "_compiled_timeline_obj", None)
        if res.phase in ("SHIFT_LOAD_UNLOAD", " CAPTURE_STROBE") or res.phase == "CAPTURE_STROBE":
            if res.chain_id in ir.scan_chains and 0 <= res.broken_cell_index < len(ir.scan_chains[res.chain_id].cells):
                exp_b = 1 if res.expected_symbol in ("H", "1") else 0
                coord = CompareCoordinateMapper.map_cell_to_compare_point(
                    ir=ir,
                    pattern_id=res.pattern_id,
                    chain_id=res.chain_id,
                    scan_cell_index=res.broken_cell_index,
                    cell_bit=exp_b,
                    compiled_timeline=compiled_tl,
                )
                coord.observed = CompareCoordinateMapper.invert_symbol(
                    res.simulated_symbol, coord.tail_inversion_parity
                )
                coord.cell_level_expected = res.expected_symbol
                coord.cell_level_simulated = res.simulated_symbol
                return coord.to_dict()
        coords = CompareCoordinateMapper.map_compare_point_to_cell(
            ir=ir,
            pattern_id=res.pattern_id,
            chain_or_channel=res.chain_id,
            shift_cycle=max(0, res.first_fail_cycle),
            expected=res.expected_symbol,
            observed=res.simulated_symbol,
            compiled_timeline=compiled_tl,
        )
        return coords[0].to_dict() if coords else {}
