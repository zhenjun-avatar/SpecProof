"""
Pure-Python 4-Valued (`0` / `1` / `x`) Digital Scan Simulator (`bug_arena/pure_python_sim.py`).

Executes cycle-accurate, timestamped scan load -> capture -> unload simulation of
`DFTWeaverRecipe` + `WaveTableIR` + `DynamicFaultStimulusSpec` in < 5ms without
spawning external `iverilog`/`vvp` subprocesses:
  - Supports balanced & unbalanced multi-chains, `Q_N` (`polarity="-"`) inversions,
    EDT XOR space compactors, per-chain X-masking, head/tail pipelines, OPMISR,
    OCC clock gating/truncation, and single/multi-fault hardware + dynamic glitches.
  - Emits standard IEEE 1364 `.vcd` and vendor-dialect `.flog`.
  - Supports arbitrary `dump_signal_whitelist` so `ArenaRecursiveExplorer` can
    execute true self-driving `Pass-1 -> Pass-2 -> Pass-k` recapture loops feeding
    ONLY the `suggested_recapture_signals` requested by `SpecProof`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from dft_weaver.ir import DFTWeaverRecipe
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from pattern_forge.combinational_model import CombinationalCaptureModel
from pattern_forge.ir import DynamicFaultStimulusSpec, WaveTableIR


def _k_not(b: str) -> str:
    if b == "0":
        return "1"
    if b == "1":
        return "0"
    return "x"


def _k_and(a: str, b: str) -> str:
    if a == "0" or b == "0":
        return "0"
    if a == "1" and b == "1":
        return "1"
    return "x"


def _k_xor(a: str, b: str) -> str:
    if a in ("x", "X") or b in ("x", "X"):
        return "x"
    return "1" if (a != b) else "0"


def _format_flog_line(
    dialect: str,
    pattern_id: str,
    channel: str,
    shift_cycle: int,
    expected_char: str,
    obs_bit: str,
) -> str:
    obs_sym = "H" if obs_bit == "1" else ("L" if obs_bit == "0" else "X")
    if dialect == "siemens_tessent_flog":
        return (
            f"FAIL_PAT={pattern_id} | CH={channel} | "
            f"SHIFT_CYCLE={shift_cycle} | EXP={expected_char} | OBS={obs_sym}"
        )
    if dialect == "cadence_modus_xcelium_flog":
        return (
            f"*E,SCNFAIL pat={pattern_id} ch={channel} "
            f"cycle={shift_cycle} exp={expected_char} obs={obs_sym}"
        )
    if dialect == "siemens_tessent_ssn_core_flog":
        return (
            f"SSN_FAIL | PAT={pattern_id} | CH={channel} | "
            f"PACKET_CYCLE={shift_cycle} | EXP={expected_char} | OBS={obs_sym}"
        )
    return (
        f"pattern {pattern_id} chain {channel} "
        f"shift_cycle {shift_cycle} expected {expected_char} got {obs_sym}"
    )


class PurePythonScanSimulator:
    """Fast, self-contained 4-valued scan simulator emitting IEEE 1364 VCD & vendor flog."""

    @classmethod
    def simulate_to_vcd_and_flog(
        cls,
        *,
        recipe: DFTWeaverRecipe,
        ir: CanonicalScanIR,
        wavetable: WaveTableIR,
        stim: DynamicFaultStimulusSpec,
        vcd_out_path: Path,
        flog_out_path: Path,
        extra_recapture_signals: Optional[Sequence[str]] = None,
        active_fault_pattern_indices: Optional[Set[int]] = None,
        los_mode: bool = False,
    ) -> int:
        vcd_out_path = Path(vcd_out_path)
        flog_out_path = Path(flog_out_path)
        vcd_out_path.parent.mkdir(parents=True, exist_ok=True)
        flog_out_path.parent.mkdir(parents=True, exist_ok=True)

        comp = getattr(ir, "compression_network", {}) or {}
        comp_enabled = bool(comp.get("enabled", False))
        ext_channels = list(comp.get("external_channels", []) or [])
        head_stages = int(comp.get("head_pipeline_stages", 0) or 0) if comp_enabled else 0
        tail_stages = int(comp.get("tail_pipeline_stages", 0) or 0) if comp_enabled else 0
        is_opmisr = str(comp.get("compactor_type", "")).upper() == "OPMISR"

        # Index hardware mutations from `recipe`
        stuck_cell: Dict[Tuple[str, int], str] = {}
        dcone_stuck: Dict[Tuple[str, int], str] = {}
        edt_tap_stuck: Dict[str, str] = {}
        occ_truncated: Set[str] = set()
        icg_missing_te = False
        for mut in recipe.hardware_mutations:
            if mut.kind == "CHAIN_CELL_STUCK_AT":
                stuck_cell[(mut.target_chain_id, int(mut.target_cell_index))] = str(int(mut.stuck_value))
            elif mut.kind == "CHAIN_D_CONE_STUCK_AT":
                dcone_stuck[(mut.target_chain_id, int(mut.target_cell_index))] = str(int(mut.stuck_value))
            elif mut.kind == "EDT_XOR_TAP_STUCK":
                edt_tap_stuck[mut.target_chain_id] = str(int(mut.stuck_value))
            elif mut.kind == "OCC_PULSE_TRUNCATION":
                occ_truncated.add(mut.target_occ_id or "u_occ_0")
            elif mut.kind == "ICG_MISSING_TEST_ENABLE":
                icg_missing_te = True

        # Enumerate all tracked signals
        clk_sig = wavetable.shift_clock or "clk_i"
        rst_sig = wavetable.async_reset_signal or "rst_ni"
        se_sig = wavetable.scan_enable_signal or "scan_enable_1"
        boundary_sigs: List[str] = [clk_sig, rst_sig, se_sig]
        for dom in recipe.clock_domains:
            if dom and dom not in boundary_sigs:
                boundary_sigs.append(dom)
        for occ in recipe.occ_controllers:
            for p in (occ.fast_clock_pin, occ.slow_clock_pin, *occ.condition_signals):
                if p and p not in boundary_sigs:
                    boundary_sigs.append(p)

        if wavetable.patterns:
            p0 = wavetable.patterns[0]
            for s in (
                list(p0.scan_in_streams.keys())
                + list(p0.scan_out_streams.keys())
                + list(p0.pi_stimulus.keys())
                + list(p0.control_pins.keys())
            ):
                if s and s not in boundary_sigs:
                    boundary_sigs.append(s)

        internal_sigs: List[str] = []
        for occ in recipe.occ_controllers:
            if occ.clock_out_net and occ.clock_out_net not in internal_sigs:
                internal_sigs.append(occ.clock_out_net)
        if recipe.insert_icg_test_bypass and recipe.clock_domains:
            gclk = f"gclk_{recipe.clock_domains[-1]}"
            if gclk not in internal_sigs:
                internal_sigs.append(gclk)

        chain_list = list(ir.scan_chains.values())
        for ch in chain_list:
            if comp_enabled:
                for p in (ch.scan_in_port, ch.scan_out_port, f"masked_{ch.chain_id}_so"):
                    if p and p not in internal_sigs:
                        internal_sigs.append(p)
            for cell in ch.cells:
                if cell.rtl_signal not in internal_sigs:
                    internal_sigs.append(cell.rtl_signal)
                d_w = f"{cell.rtl_signal[:-2]}_d" if cell.rtl_signal.endswith("_q") else f"{cell.rtl_signal}_d"
                if d_w not in internal_sigs:
                    internal_sigs.append(d_w)

        all_sigs: List[str] = list(boundary_sigs) + [s for s in internal_sigs if s not in boundary_sigs]

        # Decide which signals are dumped into VCD
        recap_set = {str(s).split(".")[-1].split("/")[-1] for s in (extra_recapture_signals or []) if s}
        if stim.observability_mode == "PASS1_BOUNDARY_ONLY":
            dumped_sigs = [s for s in all_sigs if s in boundary_sigs or s in recap_set]
        else:
            dumped_sigs = list(all_sigs)

        # Assign VCD short IDs (`!`, `"`, `#`, ... multi-char base-94)
        def _vcd_id(idx: int) -> str:
            chars = [chr(c) for c in range(33, 127) if chr(c) != "$"]
            base = len(chars)
            out = ""
            n = idx
            while True:
                out = chars[n % base] + out
                n = n // base - 1
                if n < 0:
                    break
            return out

        sig_to_vid: Dict[str, str] = {s: _vcd_id(i) for i, s in enumerate(dumped_sigs)}
        vcd_lines: List[str] = [
            "$timescale 1ns $end",
            "$scope module tb $end",
            "$scope module dut $end",
        ]
        for s in dumped_sigs:
            vcd_lines.append(f"$var wire 1 {sig_to_vid[s]} {s} $end")
        vcd_lines.extend(["$upscope $end", "$upscope $end", "$enddefinitions $end"])

        state: Dict[str, str] = {s: "0" for s in all_sigs}
        last_dumped: Dict[str, str] = {}
        cur_time = 0

        def _flush_vcd(t: int, *, force_all: bool = False) -> None:
            changes: List[str] = []
            for s in dumped_sigs:
                v = state.get(s, "0").lower()
                if force_all or last_dumped.get(s) != v:
                    changes.append(f"{v}{sig_to_vid[s]}")
                    last_dumped[s] = v
            if changes or force_all:
                vcd_lines.append(f"#{t}")
                vcd_lines.extend(changes)

        comb_model = CombinationalCaptureModel.from_scan_ir(ir)
        head_pipes: List[List[str]] = [["0"] * head_stages for _ in range(max(1, len(ext_channels)))]
        tail_pipes: List[List[str]] = [["0"] * tail_stages for _ in range(max(1, len(ext_channels)))]
        misr_state: Dict[str, str] = {str(ec.get("ext_channel_id", f"CH{i}")): "0" for i, ec in enumerate(ext_channels)}

        def _update_comb_outputs() -> None:
            # Update OCC clock outputs & ICG gated clocks
            for occ in recipe.occ_controllers:
                if state.get(se_sig, "0") == "1":
                    state[occ.clock_out_net] = state.get(occ.slow_clock_pin, state.get(clk_sig, "0"))
                elif occ.occ_id in occ_truncated:
                    state[occ.clock_out_net] = "0"
                else:
                    cond_ok = all(state.get(cs, "1") == "1" for cs in occ.condition_signals)
                    state[occ.clock_out_net] = state.get(occ.fast_clock_pin, "0") if cond_ok else "0"

            if recipe.insert_icg_test_bypass and recipe.clock_domains:
                t_dom = recipe.clock_domains[-1]
                gclk = f"gclk_{t_dom}"
                en_v = state.get(recipe.icg_func_enable_signal, "0")
                if not icg_missing_te and state.get(se_sig, "0") == "1":
                    en_v = "1"
                state[gclk] = _k_and(state.get(t_dom, "0"), en_v)

            # Update D wires
            up_env = {k: ("X" if v == "x" else v) for k, v in state.items()}
            next_d_vals = comb_model.evaluate_kleene_frame(up_env, up_env)
            for ch in chain_list:
                for cell in ch.cells:
                    d_w = f"{cell.rtl_signal[:-2]}_d" if cell.rtl_signal.endswith("_q") else f"{cell.rtl_signal}_d"
                    if (ch.chain_id, cell.cell_index) in dcone_stuck:
                        state[d_w] = dcone_stuck[(ch.chain_id, cell.cell_index)]
                    else:
                        ev_b = next_d_vals.get(cell.rtl_signal, "0")
                        state[d_w] = "x" if ev_b == "X" else ev_b

            # Chain scan_out & EDT compactor combinational tree
            for ch in chain_list:
                if not ch.cells:
                    continue
                last_c = ch.cells[-1]
                q_v = state.get(last_c.rtl_signal, "0")
                so_v = _k_not(q_v) if getattr(last_c, "polarity", "+") == "-" else q_v
                state[ch.scan_out_port] = so_v

            if comp_enabled:
                for ec_idx, ec in enumerate(ext_channels):
                    so_port = str(ec.get("scan_out_signal") or f"edt_so_ch{ec_idx}")
                    mask_map = ec.get("mask_enable_signals") or {}
                    xor_acc = "0"
                    for cid in ec.get("internal_chain_taps") or []:
                        ch_obj = ir.scan_chains.get(cid)
                        raw_so = edt_tap_stuck[cid] if cid in edt_tap_stuck else (
                            state.get(ch_obj.scan_out_port, "0") if ch_obj else "0"
                        )
                        msig = mask_map.get(cid)
                        m_val = state.get(str(msig), "1") if msig else "1"
                        masked_v = _k_and(m_val, raw_so)
                        state[f"masked_{cid}_so"] = masked_v
                        xor_acc = _k_xor(xor_acc, masked_v)
                    cur_out = misr_state[str(ec.get("ext_channel_id", f"CH{ec_idx}"))] if is_opmisr else xor_acc
                    if tail_stages > 0:
                        cur_out = tail_pipes[ec_idx][-1]
                    state[so_port] = cur_out

        # Reset sequence (#0 -> #10 -> #15)
        state[rst_sig] = "0"
        _update_comb_outputs()
        _flush_vcd(0, force_all=True)
        cur_time = 10
        state[rst_sig] = "1"
        _update_comb_outputs()
        _flush_vcd(cur_time)
        cur_time = 15

        flog_lines: List[str] = []
        mismatches = 0

        def _clock_active_for_cell(cell_clk: str) -> bool:
            if stim.kind == "SECONDARY_CLOCK_HOLD" and stim.target_signal and cell_clk == stim.target_signal:
                return False
            if recipe.insert_icg_test_bypass and recipe.clock_domains:
                gclk = f"gclk_{recipe.clock_domains[-1]}"
                if cell_clk == gclk and icg_missing_te and state.get(recipe.icg_func_enable_signal, "0") == "0":
                    return False
            for occ in recipe.occ_controllers:
                if cell_clk == occ.clock_out_net and state.get(se_sig, "0") == "0":
                    if occ.occ_id in occ_truncated:
                        return False
                    if not all(state.get(cs, "1") == "1" for cs in occ.condition_signals):
                        return False
            return True

        def _step_clock(is_capture: bool) -> None:
            nonlocal cur_time
            # Pre-edge combinational settle
            _update_comb_outputs()
            _flush_vcd(cur_time)

            # Rising edge at +5ns
            cur_time += 5
            state[clk_sig] = "1"
            for dom in recipe.clock_domains:
                if not (stim.kind == "SECONDARY_CLOCK_HOLD" and dom == stim.target_signal):
                    state[dom] = "1"
            for occ in recipe.occ_controllers:
                if is_capture:
                    state[occ.fast_clock_pin] = "1"
                else:
                    state[occ.slow_clock_pin] = "1"

            # Async reset active clears all flops immediately
            if state.get(rst_sig, "1") == "0":
                for ch in chain_list:
                    for cell in ch.cells:
                        state[cell.rtl_signal] = "0"
            else:
                # Compute next flop values synchronously from pre-edge state
                next_q: Dict[str, str] = {}
                se_active = state.get(se_sig, "0") == "1"

                # Resolve internal chain SI values (direct or from EDT decompressor/head pipeline)
                eff_ext_si: List[str] = []
                if comp_enabled:
                    for ec_idx, ec in enumerate(ext_channels):
                        si_p = str(ec.get("scan_in_signal") or f"edt_si_ch{ec_idx}")
                        in_v = state.get(si_p, "0")
                        if head_stages > 0:
                            out_v = head_pipes[ec_idx][-1]
                            head_pipes[ec_idx] = [in_v] + head_pipes[ec_idx][:-1]
                            eff_ext_si.append(out_v)
                        else:
                            eff_ext_si.append(in_v)

                for c_idx, ch in enumerate(chain_list):
                    if comp_enabled and eff_ext_si:
                        ch_si_val = eff_ext_si[c_idx % len(eff_ext_si)]
                        state[ch.scan_in_port] = ch_si_val
                    else:
                        ch_si_val = state.get(ch.scan_in_port, "0")

                    prev_src_val = ch_si_val
                    for cell in ch.cells:
                        q_cur = state.get(cell.rtl_signal, "0")
                        if not _clock_active_for_cell(cell.clock_domain):
                            next_q[cell.rtl_signal] = q_cur
                        elif se_active:
                            if (ch.chain_id, cell.cell_index) in stuck_cell:
                                next_q[cell.rtl_signal] = stuck_cell[(ch.chain_id, cell.cell_index)]
                            else:
                                next_q[cell.rtl_signal] = prev_src_val
                        else:
                            d_w = f"{cell.rtl_signal[:-2]}_d" if cell.rtl_signal.endswith("_q") else f"{cell.rtl_signal}_d"
                            next_q[cell.rtl_signal] = state.get(d_w, q_cur)

                        prev_src_val = (
                            _k_not(q_cur) if getattr(cell, "polarity", "+") == "-" else q_cur
                        )

                # Update tail pipelines & OPMISR before committing next_q (pre-edge compactor output)
                if comp_enabled:
                    for ec_idx, ec in enumerate(ext_channels):
                        mask_map = ec.get("mask_enable_signals") or {}
                        xor_acc = "0"
                        for cid in ec.get("internal_chain_taps") or []:
                            ch_obj = ir.scan_chains.get(cid)
                            raw_so = edt_tap_stuck[cid] if cid in edt_tap_stuck else (
                                state.get(ch_obj.scan_out_port, "0") if ch_obj else "0"
                            )
                            msig = mask_map.get(cid)
                            m_val = state.get(str(msig), "1") if msig else "1"
                            xor_acc = _k_xor(xor_acc, _k_and(m_val, raw_so))
                        ch_key = str(ec.get("ext_channel_id", f"CH{ec_idx}"))
                        if is_opmisr and se_active:
                            misr_state[ch_key] = _k_xor(misr_state[ch_key], xor_acc)
                        pre_pipe = misr_state[ch_key] if is_opmisr else xor_acc
                        if tail_stages > 0:
                            tail_pipes[ec_idx] = [pre_pipe] + tail_pipes[ec_idx][:-1]

                state.update(next_q)

            _update_comb_outputs()
            _flush_vcd(cur_time)

            # Falling edge at +5ns
            cur_time += 5
            state[clk_sig] = "0"
            for dom in recipe.clock_domains:
                state[dom] = "0"
            for occ in recipe.occ_controllers:
                state[occ.fast_clock_pin] = "0"
                state[occ.slow_clock_pin] = "0"
            _update_comb_outputs()
            _flush_vcd(cur_time)

        for pat_idx, pat in enumerate(wavetable.patterns):
            fault_active_this_pat = (
                active_fault_pattern_indices is None or pat_idx in active_fault_pattern_indices
            )
            for ctrl_sig, ctrl_val in pat.control_pins.items():
                if (
                    fault_active_this_pat
                    and stim.kind == "OCC_CONDITION_DEASSERT"
                    and stim.target_signal == ctrl_sig
                ):
                    state[ctrl_sig] = "0"
                else:
                    state[ctrl_sig] = "1" if int(ctrl_val) else "0"
            for pi_sig, pi_val in pat.pi_stimulus.items():
                state[pi_sig] = "x" if str(pi_val).upper() == "X" else ("1" if str(pi_val) in ("1", "H") else "0")

            # 1) Shift Load
            state[se_sig] = "1"
            for cyc in range(pat.shift_cycles):
                for si_port, stream in pat.scan_in_streams.items():
                    state[si_port] = stream[cyc] if cyc < len(stream) else "0"
                if fault_active_this_pat and stim.kind == "SCAN_ENABLE_DROP_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    state[se_sig] = "0"
                elif fault_active_this_pat and stim.kind == "ASYNC_RESET_GLITCH_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    state[rst_sig] = "0"

                _step_clock(is_capture=False)

                if fault_active_this_pat and stim.kind == "SCAN_ENABLE_DROP_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    state[se_sig] = "1"
                elif fault_active_this_pat and stim.kind == "ASYNC_RESET_GLITCH_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    state[rst_sig] = "1"

            # 2) Capture Phase (DC / AC-LOC / AC-LOS)
            state[se_sig] = "1" if (los_mode and pat.capture_pulses >= 2) else "0"
            if fault_active_this_pat and stim.kind == "PRIMARY_INPUT_X_AT_CAPTURE" and stim.target_signal:
                state[stim.target_signal] = "x"
            _update_comb_outputs()
            for cap_i in range(pat.capture_pulses):
                if los_mode and cap_i >= 1:
                    state[se_sig] = "0"
                if cap_i == 1 and pat.pi_second_frame_stimulus:
                    for pi_sig, pi_val in pat.pi_second_frame_stimulus.items():
                        state[pi_sig] = "1" if str(pi_val) in ("1", "H") else "0"
                _step_clock(is_capture=True)

            # 3) Shift Unload & Strobe Compare
            state[se_sig] = "1"
            _update_comb_outputs()
            for cyc in range(pat.shift_cycles):
                for si_port, stream in pat.scan_in_streams.items():
                    state[si_port] = stream[cyc] if cyc < len(stream) else "0"
                _update_comb_outputs()
                cur_time += 2
                _flush_vcd(cur_time)
                for ch_id, so_port in pat.channel_id_to_port.items():
                    exp_stream = pat.scan_out_streams.get(so_port, "")
                    exp_ch = exp_stream[cyc] if cyc < len(exp_stream) else "X"
                    if exp_ch in ("L", "H"):
                        exp_b = "1" if exp_ch == "H" else "0"
                        obs_b = state.get(so_port, "x")
                        if obs_b != exp_b:
                            mismatches += 1
                            flog_lines.append(
                                _format_flog_line(
                                    dialect=stim.flog_dialect_profile,
                                    pattern_id=pat.pattern_id,
                                    channel=ch_id,
                                    shift_cycle=cyc,
                                    expected_char=exp_ch,
                                    obs_bit=obs_b,
                                )
                            )
                _step_clock(is_capture=False)

        vcd_out_path.write_text("\n".join(vcd_lines) + "\n", encoding="utf-8")
        flog_out_path.write_text(
            ("\n".join(flog_lines) + "\n") if flog_lines else "", encoding="utf-8"
        )
        return mismatches
