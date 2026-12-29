"""
Stage 3: Composable Protocol Lifters (`pattern_forge/lifters.py`).

Mathematical Dual of `engine/atpg/dft_transform_pipeline.py`:
Reads the handoff `CanonicalScanIR` (`dft_transform_stack`, `compression_network`,
`clock_controllers`, `fabric_network`) and lifts internal `CoreTestCube` vectors
outward to chip-level pins/channels (`WaveTableIR`), using `GF2StateSpaceSolver`
for spatial/temporal compression and exact cycle padding for retiming pipelines.
"""

from __future__ import annotations

from typing import Dict, List, Sequence

from frontend_passes.atpg_format_adapters import CanonicalScanIR
from pattern_forge.gf2_solver import GF2StateSpaceSolver
from pattern_forge.ir import CoreTestCube, LiftedPatternWave, WaveTableIR


class ProtocolLifterPipeline:
    """Lifts internal `CoreTestCube` objects through the outer DFT shell hierarchy."""

    @classmethod
    def lift_cubes_to_wavetable(
        cls,
        ir: CanonicalScanIR,
        cubes: Sequence[CoreTestCube],
    ) -> WaveTableIR:
        max_core_len = max((len(ch.cells) for ch in ir.scan_chains.values()), default=1)
        comp = getattr(ir, "compression_network", {}) or {}
        comp_enabled = bool(comp.get("enabled", False))
        head_stages = int(comp.get("head_pipeline_stages", 0) or 0) if comp_enabled else 0
        tail_stages = int(comp.get("tail_pipeline_stages", 0) or 0) if comp_enabled else 0
        edt_cfg_cycles = int(getattr(ir, "edt_configuration_cycles", 0) or 0)
        comp_type = str(comp.get("compactor_type", "XOR_SPACE_COMPACTOR")).upper()
        is_opmisr = comp_type == "OPMISR"
        decomp_type = str(comp.get("decompressor_type", "BROADCAST")).upper()
        lfsr_width = max(2, int(comp.get("lfsr_width", 4) or 4))
        lfsr_taps = list(comp.get("lfsr_taps") or [0, lfsr_width - 1])
        decomp_tap_map = dict(comp.get("decompressor_tap_map") or {})
        ext_channels = comp.get("external_channels", []) or []
        lfsr_state_box: Dict[str, object] = {
            "lfsr": [0] * lfsr_width,
            "head_pipes": [[0] * head_stages for _ in range(max(1, len(ext_channels)))],
        }

        lifted_patterns: List[LiftedPatternWave] = []
        for cube in cubes:
            lifted_patterns.append(
                cls._lift_single_cube(
                    ir=ir,
                    cube=cube,
                    max_core_len=max_core_len,
                    comp_enabled=comp_enabled,
                    head_stages=head_stages,
                    tail_stages=tail_stages,
                    edt_cfg_cycles=edt_cfg_cycles,
                    is_opmisr=is_opmisr,
                    decomp_type=decomp_type,
                    lfsr_width=lfsr_width,
                    lfsr_taps=lfsr_taps,
                    decomp_tap_map=decomp_tap_map,
                    lfsr_state_box=lfsr_state_box,
                )
            )

        q_sigs: List[str] = []
        for ch in ir.scan_chains.values():
            for c in ch.cells:
                if c.rtl_signal not in q_sigs:
                    q_sigs.append(c.rtl_signal)

        boundary_sigs: List[str] = []
        for occ in getattr(ir, "clock_controllers", []) or []:
            clk_out = str(occ.get("clock_out_net", "")).strip()
            if clk_out:
                boundary_sigs.append(clk_out)
        if comp_enabled:
            for ch in ir.scan_chains.values():
                if ch.scan_out_port:
                    boundary_sigs.append(ch.scan_out_port)
                if ch.cells:
                    boundary_sigs.append(ch.cells[-1].rtl_signal)

        return WaveTableIR(
            module_name=ir.module,
            shift_clock=ir.shift_clock,
            capture_clock=ir.capture_clock or ir.shift_clock,
            scan_enable_signal=ir.scan_enable_signal,
            async_reset_signal="rst_ni",
            async_reset_active_val=0,
            patterns=lifted_patterns,
            internal_chain_q_signals=q_sigs,
            boundary_recapture_signals=boundary_sigs,
        )

    @classmethod
    def _lift_single_cube(
        cls,
        *,
        ir: CanonicalScanIR,
        cube: CoreTestCube,
        max_core_len: int,
        comp_enabled: bool,
        head_stages: int,
        tail_stages: int,
        edt_cfg_cycles: int,
        is_opmisr: bool,
        decomp_type: str = "BROADCAST",
        lfsr_width: int = 4,
        lfsr_taps: Sequence[int] = (0, 3),
        decomp_tap_map: Dict[str, Sequence[int]] | None = None,
        lfsr_state_box: Dict[str, object] | None = None,
    ) -> LiftedPatternWave:
        control_pins: Dict[str, int] = dict(getattr(ir, "test_mode_constraints", {}) or {})

        # 0. Clock gating enable pin if present
        cg = getattr(ir, "clock_gating", {}) or {}
        if cg.get("enable"):
            control_pins[str(cg["enable"])] = 1

        # 1. OCC condition signals
        for occ in getattr(ir, "clock_controllers", []) or []:
            for cond_sig in occ.get("condition_signals", []) or []:
                control_pins[str(cond_sig)] = 1

        # 2. IEEE 1500 / SSN Fabric control signals
        fab = getattr(ir, "fabric_network", {}) or {}
        if fab.get("enabled"):
            ftype = str(fab.get("fabric_type", "NONE")).upper()
            if ftype == "IEEE_1500_WRAPPER":
                control_pins["wir_intest_en"] = 1
                control_pins["wr_transfer_dr"] = 1
            elif ftype == "IEEE_1687_IJTAG":
                for s_sig in fab.get("ijtag_sib_select_signals") or ["ijtag_sib_sel_0"]:
                    if s_sig:
                        control_pins[str(s_sig)] = 1

        scan_in_streams: Dict[str, str] = {}
        scan_out_streams: Dict[str, str] = {}
        channel_id_to_port: Dict[str, str] = {}

        if not comp_enabled:
            for cid, ch in ir.scan_chains.items():
                n_c = len(ch.cells)
                pad_len = max(0, max_core_len - n_c)
                load_vec = cube.load_bits.get(cid, ["0"] * n_c)
                unload_vec = cube.expected_unload_bits.get(cid, ["L"] * n_c)

                # Account for cumulative Q_N (`polarity == "-"`) inversions along the chain:
                # - Load bit targeting cell `k` passes through cells `0 .. k-1` outputs (`head_parity`)
                # - Unload bit leaving cell `k` passes through cells `k .. n_c-1` outputs (`tail_parity`)
                inv_flags = [1 if getattr(c, "polarity", "+") == "-" else 0 for c in ch.cells]
                si_bits: List[str] = []
                so_bits: List[str] = []
                for cyc in range(n_c):
                    k = n_c - 1 - cyc
                    raw_in = 1 if load_vec[k] in ("1", "H") else 0
                    head_parity = sum(inv_flags[:k]) & 1
                    si_bits.append(str(raw_in ^ head_parity))

                    raw_out = unload_vec[k]
                    tail_parity = sum(inv_flags[k:]) & 1
                    if tail_parity and raw_out in ("L", "H"):
                        so_bits.append("L" if raw_out == "H" else "H")
                    else:
                        so_bits.append(raw_out)

                # Unbalanced shorter chains: pad `pad_len` leading load cycles ('0') so the
                # final `n_c` shift cycles land in cells `0..n_c-1`, and pad `pad_len` trailing
                # unload cycles ('X') after all `n_c` cells have exited.
                si_stream = ("0" * pad_len) + "".join(si_bits)
                so_stream = "".join(so_bits) + ("X" * pad_len)
                scan_in_streams[ch.scan_in_port] = si_stream
                scan_out_streams[ch.scan_out_port] = so_stream
                channel_id_to_port[cid] = ch.scan_out_port

            return LiftedPatternWave(
                pattern_id=cube.pattern_id,
                shift_cycles=max_core_len,
                capture_pulses=cube.capture_pulses,
                scan_in_streams=scan_in_streams,
                scan_out_streams=scan_out_streams,
                channel_id_to_port=channel_id_to_port,
                control_pins=control_pins,
                pi_stimulus=dict(cube.pi_stimulus),
                pi_second_frame_stimulus=dict(cube.pi_second_frame_stimulus),
            )

        # ------------------------------------------------------------------
        # Spatial Compactor + Head/Tail Pipeline Lifting
        # ------------------------------------------------------------------
        comp = getattr(ir, "compression_network", {}) or {}
        ext_channels = comp.get("external_channels", []) or []
        total_shift_cycles = max_core_len + head_stages + tail_stages + edt_cfg_cycles

        # Configure per-chain X-mask signals (default 1 = enabled, or overridden by cube)
        mask_en_by_chain: Dict[str, int] = {}
        for ec in ext_channels:
            for cid, msig in (ec.get("mask_enable_signals") or {}).items():
                val = int(cube.mask_overrides.get(cid, 1))
                mask_en_by_chain[cid] = val
                control_pins[str(msig)] = val

        # Build external scan_in streams (accounting for broadcast/LFSR + head_pipeline_stages)
        chain_list = list(ir.scan_chains.values())
        actual_loaded_bits: Dict[str, List[str]] = {}
        ext_si_streams_by_idx: Dict[int, str] = {}
        ext_si_ports: List[str] = []

        num_ext = max(1, len(ext_channels))
        for ext_idx, ec in enumerate(ext_channels):
            si_port = str(ec.get("scan_in_signal") or f"edt_si_ch{ext_idx}")
            ext_si_ports.append(si_port)
            # Pick representative internal chain driven by this external channel
            rep_chain = chain_list[ext_idx % len(chain_list)]
            rep_load = cube.load_bits.get(rep_chain.chain_id, ["0"] * max_core_len)
            core_si_bits = [
                "1" if rep_load[max_core_len - 1 - cyc] in ("1", "H") else "0"
                for cyc in range(max_core_len)
            ]
            # With `head_stages` pipeline registers, bits shifted in during the LAST
            # `max_core_len` cycles before capture_clock end up inside the core scan cells
            # if `tail_stages == 0`. More generally, across `total_shift_cycles`, the bits
            # that land in the core at the end of shift are those injected at cycles
            # `[total_shift_cycles - head_stages - max_core_len .. total_shift_cycles - head_stages - 1]`.
            prefix_len = edt_cfg_cycles + tail_stages
            suffix_len = head_stages
            full_si = ("0" * prefix_len) + "".join(core_si_bits) + ("0" * suffix_len)
            scan_in_streams[si_port] = full_si
            ext_si_streams_by_idx[ext_idx] = full_si

        if decomp_type in ("LFSR_PHASE_SHIFTER", "RING_GENERATOR"):
            chain_ids = [ch.chain_id for ch in chain_list]
            chain_lengths = {ch.chain_id: len(ch.cells) for ch in chain_list}
            init_lfsr = list((lfsr_state_box or {}).get("lfsr") or [0] * lfsr_width)
            init_pipes = [
                list(p)
                for p in ((lfsr_state_box or {}).get("head_pipes") or [[0] * head_stages for _ in range(num_ext)])
            ]
            fallback_list = [ext_si_streams_by_idx[i] for i in range(num_ext)]
            _, solved_streams = GF2StateSpaceSolver.solve_lfsr_decompressor_input(
                target_load_bits=cube.load_bits,
                initial_lfsr=init_lfsr,
                initial_head_pipes=init_pipes,
                num_ext_channels=num_ext,
                shift_cycles=total_shift_cycles,
                lfsr_width=lfsr_width,
                lfsr_taps=lfsr_taps,
                chain_ids=chain_ids,
                chain_lengths=chain_lengths,
                decompressor_tap_map=decomp_tap_map,
                fallback_streams=fallback_list,
            )
            for ext_idx, si_port in enumerate(ext_si_ports):
                scan_in_streams[si_port] = solved_streams[ext_idx]
                ext_si_streams_by_idx[ext_idx] = solved_streams[ext_idx]

            # Exact bit-level Shift Load simulation
            actual_loaded_bits, post_load_lfsr, post_load_pipes = (
                GF2StateSpaceSolver.simulate_lfsr_phase_shifter_shift(
                    initial_lfsr=init_lfsr,
                    initial_head_pipes=init_pipes,
                    ext_si_streams=solved_streams,
                    shift_cycles=total_shift_cycles,
                    lfsr_width=lfsr_width,
                    lfsr_taps=lfsr_taps,
                    chain_ids=chain_ids,
                    chain_lengths=chain_lengths,
                    decompressor_tap_map=decomp_tap_map,
                )
            )
            # Advance un-gated head_pipes through Capture pulses, then LFSR+pipes through Shift Unload
            held_si = [
                1 if (s and s[-1] in ("1", "H")) else 0 for s in solved_streams
            ]
            post_cap_pipes = GF2StateSpaceSolver.advance_head_pipes_capture(
                post_load_pipes, held_si, cube.capture_pulses
            )
            _, next_lfsr, next_pipes = GF2StateSpaceSolver.simulate_lfsr_phase_shifter_shift(
                initial_lfsr=post_load_lfsr,
                initial_head_pipes=post_cap_pipes,
                ext_si_streams=solved_streams,
                shift_cycles=total_shift_cycles,
                lfsr_width=lfsr_width,
                lfsr_taps=lfsr_taps,
                chain_ids=chain_ids,
                chain_lengths=chain_lengths,
                decompressor_tap_map=decomp_tap_map,
            )
            if lfsr_state_box is not None:
                lfsr_state_box["lfsr"] = next_lfsr
                lfsr_state_box["head_pipes"] = next_pipes
        else:
            # Reconstruct the exact load bits that land in EVERY internal chain under Broadcast
            for c_idx, ch in enumerate(chain_list):
                src_stream = ext_si_streams_by_idx[c_idx % num_ext]
                # After `total_shift_cycles` clocks with `head_stages` delay:
                # cell `k` (where cell 0 is closest to SI, cell N-1 is closest to SO)
                # holds the bit that entered the core `k + 1` cycles before shift ended,
                # which entered the external pin `head_stages + k + 1` cycles before shift ended.
                landed: List[str] = ["0"] * len(ch.cells)
                for k in range(len(ch.cells)):
                    ext_cyc = total_shift_cycles - head_stages - 1 - k
                    if 0 <= ext_cyc < len(src_stream):
                        landed[k] = src_stream[ext_cyc]
                actual_loaded_bits[ch.chain_id] = landed

        # Apply cumulative Q_N (`polarity == "-"`) head inversion parity to landed bits
        for ch in chain_list:
            inv_flags = [1 if getattr(c, "polarity", "+") == "-" else 0 for c in ch.cells]
            if any(inv_flags) and ch.chain_id in actual_loaded_bits:
                raw_landed = actual_loaded_bits[ch.chain_id]
                adj_landed: List[str] = []
                for k, b_ch in enumerate(raw_landed):
                    head_parity = sum(inv_flags[:k]) & 1
                    if head_parity and b_ch in ("0", "1"):
                        adj_landed.append("0" if b_ch == "1" else "1")
                    else:
                        adj_landed.append(b_ch)
                actual_loaded_bits[ch.chain_id] = adj_landed

        # Re-evaluate exact internal capture unload from the actual landed state
        from pattern_forge.generators import KleeneCoreSimulator

        exact_internal_unload = KleeneCoreSimulator.evaluate_capture_unload(
            ir=ir,
            load_bits=actual_loaded_bits,
            pi_frame0=cube.pi_stimulus,
            pi_frame1=cube.pi_second_frame_stimulus,
            capture_pulses=cube.capture_pulses,
        )

        # Apply cumulative Q_N (`polarity == "-"`) tail inversion parity before compactor XOR
        for ch in chain_list:
            inv_flags = [1 if getattr(c, "polarity", "+") == "-" else 0 for c in ch.cells]
            if any(inv_flags) and ch.chain_id in exact_internal_unload:
                raw_unload = exact_internal_unload[ch.chain_id]
                adj_unload: List[str] = []
                for k, u_ch in enumerate(raw_unload):
                    tail_parity = sum(inv_flags[k:]) & 1
                    if tail_parity and u_ch in ("L", "H"):
                        adj_unload.append("L" if u_ch == "H" else "H")
                    elif tail_parity and u_ch in ("0", "1"):
                        adj_unload.append("0" if u_ch == "1" else "1")
                    else:
                        adj_unload.append(u_ch)
                exact_internal_unload[ch.chain_id] = adj_unload

        # Compute expected external channel streams through Mask + XOR + Tail Pipeline
        for ext_idx, ec in enumerate(ext_channels):
            ch_id = str(ec.get("ext_channel_id") or f"CH{ext_idx}")
            so_port = str(ec.get("scan_out_signal") or f"edt_so_ch{ext_idx}")
            taps = list(ec.get("internal_chain_taps") or [])
            core_compacted = GF2StateSpaceSolver.compute_compacted_channel_stream(
                internal_unload_bits=exact_internal_unload,
                tap_chains=taps,
                mask_enables=mask_en_by_chain,
                shift_cycles=max_core_len,
                is_opmisr=is_opmisr,
            )
            # Prefix `tail_stages` cycles are tail pipeline flush ('X'),
            # followed by `max_core_len` valid compare cycles, followed by `edt_cfg_cycles + head_stages` ('X').
            prefix_x = "X" * tail_stages
            suffix_x = "X" * (edt_cfg_cycles + head_stages)
            full_so = prefix_x + core_compacted + suffix_x
            scan_out_streams[so_port] = full_so
            channel_id_to_port[ch_id] = so_port

        return LiftedPatternWave(
            pattern_id=cube.pattern_id,
            shift_cycles=total_shift_cycles,
            capture_pulses=cube.capture_pulses,
            scan_in_streams=scan_in_streams,
            scan_out_streams=scan_out_streams,
            channel_id_to_port=channel_id_to_port,
            control_pins=control_pins,
            pi_stimulus=dict(cube.pi_stimulus),
            pi_second_frame_stimulus=dict(cube.pi_second_frame_stimulus),
            head_pipeline_stages=head_stages,
            tail_pipeline_stages=tail_stages,
            edt_configuration_cycles=edt_cfg_cycles,
            is_temporal_signature=is_opmisr,
        )
