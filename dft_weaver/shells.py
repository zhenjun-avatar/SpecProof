"""
Primitives 2–5: Pluggable Outer DFT Hardware Shell Weavers (`dft_weaver/shells.py`).

Implements composable hardware shell plugins that wrap around the stitched scan core:
  - `OCCShellPlugin` (Primitive 4: Clock & Mode Sequencer)
  - `EDTSpatialShellPlugin` (Primitive 2: Spatial GF(2) Linear Transform + Per-Chain Masking)
  - `PipelineShellPlugin` (Primitive 3: Temporal Head/Tail Pipeline Shift Stages)
  - `OPMISRTemporalShellPlugin` (Primitive 3: Temporal Signature Accumulator)
  - `FabricShellPlugin` (Primitive 5: IEEE 1500 Wrapper / IEEE 1687 IJTAG / Siemens SSN Packet TDM)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Set

from dft_weaver.ir import (
    DFTWeaverRecipe,
    ExternalCompactorChannelConfig,
    WeavedScanChain,
)


@dataclass
class ShellElaborationFragment:
    input_ports: List[str] = field(default_factory=list)
    output_ports: List[str] = field(default_factory=list)
    internal_wires: List[str] = field(default_factory=list)
    assign_statements: List[str] = field(default_factory=list)
    sequential_blocks: List[str] = field(default_factory=list)
    transform_stack_entries: List[Dict[str, object]] = field(default_factory=list)


class DFTHardwareShellWeaver:
    """Composes outer DFT hardware shells around the stitched scan chains."""

    @classmethod
    def elaborate_shells(
        cls,
        recipe: DFTWeaverRecipe,
        chains: List[WeavedScanChain],
    ) -> ShellElaborationFragment:
        frag = ShellElaborationFragment()
        occ_truncated_ids: Set[str] = set()
        edt_tap_stuck_chains: Dict[str, int] = {}
        wrapper_bypass_stuck = False
        ijtag_sib_closed_stuck = False
        ssn_pkt_drop_ids: Set[str] = set()

        for mut in recipe.hardware_mutations:
            if mut.kind == "OCC_PULSE_TRUNCATION":
                occ_truncated_ids.add(mut.target_occ_id or "u_occ_0")
            elif mut.kind == "EDT_XOR_TAP_STUCK":
                edt_tap_stuck_chains[mut.target_chain_id] = int(mut.stuck_value)
            elif mut.kind == "WRAPPER_1500_BYPASS_STUCK":
                wrapper_bypass_stuck = True
            elif mut.kind == "IJTAG_SIB_CLOSED_STUCK":
                ijtag_sib_closed_stuck = True
            elif mut.kind == "SSN_PACKET_VALID_DROP":
                ssn_pkt_drop_ids.add(mut.target_ssh_id or "ssh_core0")

        # ------------------------------------------------------------------
        # 1. Primitive 4: On-Chip Clock Controller (OCC) Shell
        # ------------------------------------------------------------------
        for occ in recipe.occ_controllers:
            for p in (occ.fast_clock_pin, occ.slow_clock_pin):
                if p and p not in frag.input_ports:
                    frag.input_ports.append(p)
            for cond_sig in occ.condition_signals:
                if cond_sig and cond_sig not in frag.input_ports:
                    frag.input_ports.append(cond_sig)
            if occ.clock_out_net not in frag.internal_wires:
                frag.internal_wires.append(occ.clock_out_net)

            cond_expr = " & ".join(occ.condition_signals) if occ.condition_signals else "1'b1"
            if occ.use_stateful_fsm:
                # Stateful industrial OCC: 2-stage SE synchronizer + programmable capture pulse counter
                # + negative-level glitch-free clock gating latch.
                tag = occ.occ_id
                se_s0 = f"{tag}_se_sync0_q"
                se_s1 = f"{tag}_se_sync1_q"
                cnt_q = f"{tag}_pulse_cnt_q"
                fast_en_w = f"{tag}_fast_en"
                fast_lat_q = f"{tag}_fast_en_lat_q"
                max_p = max(0, int(occ.expected_capture_pulses))
                frag.internal_wires.append(fast_en_w)
                frag.sequential_blocks.append(
                    f"  // Stateful OCC FSM ({tag}): 2-stage sync + burst counter (pulses={max_p})\n"
                    f"  reg {se_s0}, {se_s1};\n"
                    f"  reg [3:0] {cnt_q};\n"
                    f"  reg {fast_lat_q};\n"
                    f"  always @(posedge {occ.fast_clock_pin} or negedge {recipe.async_reset_signal}) begin\n"
                    f"    if (!{recipe.async_reset_signal}) begin\n"
                    f"      {se_s0} <= 1'b1;\n"
                    f"      {se_s1} <= 1'b1;\n"
                    f"      {cnt_q} <= 4'd0;\n"
                    f"    end else begin\n"
                    f"      {se_s0} <= {recipe.scan_enable_signal};\n"
                    f"      {se_s1} <= {se_s0};\n"
                    f"      if ({se_s1}) {cnt_q} <= 4'd0;\n"
                    f"      else if (({cond_expr}) && ({cnt_q} < 4'd{max_p})) {cnt_q} <= {cnt_q} + 4'd1;\n"
                    f"    end\n"
                    f"  end\n"
                    f"  assign {fast_en_w} = (~{se_s1}) & ({cond_expr}) & ({cnt_q} < 4'd{max_p});\n"
                    f"  always @(negedge {occ.fast_clock_pin} or negedge {recipe.async_reset_signal}) begin\n"
                    f"    if (!{recipe.async_reset_signal}) {fast_lat_q} <= 1'b0;\n"
                    f"    else {fast_lat_q} <= {fast_en_w};\n"
                    f"  end"
                )
                if occ.occ_id in occ_truncated_ids:
                    frag.assign_statements.append(
                        f"  assign {occ.clock_out_net} = ({recipe.scan_enable_signal} & {occ.slow_clock_pin});"
                    )
                else:
                    frag.assign_statements.append(
                        f"  assign {occ.clock_out_net} = ({recipe.scan_enable_signal} & {occ.slow_clock_pin}) | ({fast_lat_q} & {occ.fast_clock_pin});"
                    )
            elif occ.occ_id in occ_truncated_ids:
                # Hardware mutation: OCC fast capture pulse truncated (only slow clock passes during shift)
                frag.assign_statements.append(
                    f"  assign {occ.clock_out_net} = {recipe.scan_enable_signal} ? {occ.slow_clock_pin} : 1'b0;"
                )
            else:
                frag.assign_statements.append(
                    f"  assign {occ.clock_out_net} = {recipe.scan_enable_signal} ? {occ.slow_clock_pin} : (({cond_expr}) ? {occ.fast_clock_pin} : 1'b0);"
                )
            frag.transform_stack_entries.append(
                {
                    "transform_id": f"occ_{occ.occ_id}",
                    "kind": "OCC_CLOCK_BURST",
                    "params": {
                        "occ_id": occ.occ_id,
                        "clock_domain": occ.clock_domain,
                        "fast_clock_net": occ.fast_clock_pin,
                        "slow_clock_net": occ.slow_clock_pin,
                        "scan_enable_net": occ.scan_enable_pin,
                        "clock_out_net": occ.clock_out_net,
                        "expected_capture_pulses": occ.expected_capture_pulses,
                        "condition_signals": list(occ.condition_signals),
                    },
                }
            )

        # ------------------------------------------------------------------
        # 2. Primitive 2 & 3: Spatial Compactor (EDT/DFTMAX/OPMISR) + Pipelines
        # ------------------------------------------------------------------
        comp = recipe.spatial_compactor
        if comp.enabled:
            for ch in chains:
                if ch.scan_in_port not in frag.internal_wires:
                    frag.internal_wires.append(ch.scan_in_port)
                if ch.scan_out_port not in frag.internal_wires:
                    frag.internal_wires.append(ch.scan_out_port)

            if not comp.external_channels:
                if len(chains) == 1:
                    only_cid = chains[0].chain_id
                    comp.external_channels = [
                        ExternalCompactorChannelConfig(
                            ext_channel_id="CH0",
                            scan_in_signal="edt_si_ch0",
                            scan_out_signal="edt_so_ch0",
                            internal_chain_taps=[only_cid],
                            mask_enable_signals={only_cid: f"xmask_{only_cid}"},
                        )
                    ]
                else:
                    # Auto-build 2 external channels across internal chains
                    ch0_taps = [c.chain_id for i, c in enumerate(chains) if i % 2 == 0 or i == len(chains) - 1]
                    ch1_taps = [c.chain_id for i, c in enumerate(chains) if i % 2 == 1 or i == len(chains) - 1]
                    comp.external_channels = [
                        ExternalCompactorChannelConfig(
                            ext_channel_id="CH0",
                            scan_in_signal="edt_si_ch0",
                            scan_out_signal="edt_so_ch0",
                            internal_chain_taps=ch0_taps,
                            mask_enable_signals={cid: f"xmask_{cid}" for cid in ch0_taps},
                        ),
                        ExternalCompactorChannelConfig(
                            ext_channel_id="CH1",
                            scan_in_signal="edt_si_ch1",
                            scan_out_signal="edt_so_ch1",
                            internal_chain_taps=ch1_taps,
                            mask_enable_signals={cid: f"xmask_{cid}" for cid in ch1_taps},
                        ),
                    ]

            ext_si_ports = [ec.scan_in_signal for ec in comp.external_channels]
            for si_p in ext_si_ports:
                if si_p not in frag.input_ports:
                    frag.input_ports.append(si_p)

            # Head pipeline stages on external scan inputs
            effective_ext_si: List[str] = []
            for idx, si_p in enumerate(ext_si_ports):
                cur_sig = si_p
                for stg in range(comp.head_pipeline_stages):
                    pipe_q = f"head_pipe_ch{idx}_s{stg}_q"
                    frag.sequential_blocks.append(
                        f"  reg {pipe_q};\n"
                        f"  always @(posedge {recipe.shift_clock} or negedge {recipe.async_reset_signal}) begin\n"
                        f"    if (!{recipe.async_reset_signal}) {pipe_q} <= 1'b0;\n"
                        f"    else {pipe_q} <= {cur_sig};\n"
                        f"  end"
                    )
                    cur_sig = pipe_q
                effective_ext_si.append(cur_sig)

            # Decompressor: Stateful LFSR / Ring-Generator Phase Shifter OR Broadcast
            decomp_kind = str(comp.decompressor_type or "BROADCAST").upper()
            if decomp_kind in ("LFSR_PHASE_SHIFTER", "RING_GENERATOR"):
                lfsr_w = max(2, int(comp.lfsr_width or 4))
                taps = sorted({int(t) % lfsr_w for t in (comp.lfsr_taps or [0, lfsr_w - 1])})
                fb_terms = [f"edt_lfsr_q[{t}]" for t in taps]
                ext_inject = " ^ ".join(effective_ext_si) if effective_ext_si else "1'b0"
                fb_expr = " ^ ".join(fb_terms + [ext_inject])
                frag.sequential_blocks.append(
                    f"  // Stateful EDT {decomp_kind} Decompressor (width={lfsr_w}, taps={taps})\n"
                    f"  reg [{lfsr_w - 1}:0] edt_lfsr_q;\n"
                    f"  always @(posedge {recipe.shift_clock} or negedge {recipe.async_reset_signal}) begin\n"
                    f"    if (!{recipe.async_reset_signal}) edt_lfsr_q <= {lfsr_w}'b0;\n"
                    f"    else if ({recipe.scan_enable_signal}) edt_lfsr_q <= {{edt_lfsr_q[{lfsr_w - 2}:0], ({fb_expr})}};\n"
                    f"  end"
                )
                for c_idx, ch in enumerate(chains):
                    ch_taps = comp.decompressor_tap_map.get(ch.chain_id)
                    if ch_taps:
                        ps_terms = [f"edt_lfsr_q[{int(t) % lfsr_w}]" for t in ch_taps]
                    else:
                        # Orthogonal default phase-shifter tap pair per internal chain
                        ps_terms = [
                            f"edt_lfsr_q[{c_idx % lfsr_w}]",
                            f"edt_lfsr_q[{(c_idx + 1) % lfsr_w}]",
                        ]
                    frag.assign_statements.append(
                        f"  assign {ch.scan_in_port} = {' ^ '.join(ps_terms)};"
                    )
            else:
                for c_idx, ch in enumerate(chains):
                    taps = comp.decompressor_tap_map.get(ch.chain_id)
                    if taps and len(taps) > 1:
                        xor_terms = [effective_ext_si[t % len(effective_ext_si)] for t in taps]
                        frag.assign_statements.append(
                            f"  assign {ch.scan_in_port} = {' ^ '.join(xor_terms)};"
                        )
                    else:
                        src_si = effective_ext_si[c_idx % len(effective_ext_si)]
                        frag.assign_statements.append(f"  assign {ch.scan_in_port} = {src_si};")

            # Per-chain X-masking + XOR Spatial Compactor Tree + Tail Pipeline Stages
            chain_map = {c.chain_id: c for c in chains}
            masked_so_by_chain: Dict[str, str] = {}
            all_mask_sigs: Dict[str, str] = {}
            for ec in comp.external_channels:
                for cid, msig in ec.mask_enable_signals.items():
                    all_mask_sigs[cid] = msig
                    if msig not in frag.input_ports:
                        frag.input_ports.append(msig)

            for cid, ch_obj in chain_map.items():
                msig = all_mask_sigs.get(cid)
                masked_w = f"masked_{cid}_so"
                frag.internal_wires.append(masked_w)
                if cid in edt_tap_stuck_chains:
                    raw_so = f"1'b{edt_tap_stuck_chains[cid]}"
                else:
                    raw_so = ch_obj.scan_out_port
                if msig:
                    frag.assign_statements.append(f"  assign {masked_w} = {msig} & {raw_so};")
                else:
                    frag.assign_statements.append(f"  assign {masked_w} = {raw_so};")
                masked_so_by_chain[cid] = masked_w

            for ec_idx, ec in enumerate(comp.external_channels):
                if ec.scan_out_signal not in frag.output_ports:
                    frag.output_ports.append(ec.scan_out_signal)
                tap_wires = [masked_so_by_chain[cid] for cid in ec.internal_chain_taps if cid in masked_so_by_chain]
                xor_expr = " ^ ".join(tap_wires) if tap_wires else "1'b0"

                if comp.compactor_type == "OPMISR":
                    misr_q = f"opmisr_{ec.ext_channel_id}_q"
                    frag.sequential_blocks.append(
                        f"  reg {misr_q};\n"
                        f"  always @(posedge {recipe.shift_clock} or negedge {recipe.async_reset_signal}) begin\n"
                        f"    if (!{recipe.async_reset_signal}) {misr_q} <= 1'b0;\n"
                        f"    else if ({recipe.scan_enable_signal}) {misr_q} <= {misr_q} ^ ({xor_expr});\n"
                        f"  end"
                    )
                    cur_out = misr_q
                else:
                    raw_xor_w = f"edt_xor_raw_{ec_idx}"
                    frag.internal_wires.append(raw_xor_w)
                    frag.assign_statements.append(f"  assign {raw_xor_w} = {xor_expr};")
                    cur_out = raw_xor_w

                for stg in range(comp.tail_pipeline_stages):
                    pipe_q = f"tail_pipe_ch{ec_idx}_s{stg}_q"
                    frag.sequential_blocks.append(
                        f"  reg {pipe_q};\n"
                        f"  always @(posedge {recipe.shift_clock} or negedge {recipe.async_reset_signal}) begin\n"
                        f"    if (!{recipe.async_reset_signal}) {pipe_q} <= 1'b0;\n"
                        f"    else {pipe_q} <= {cur_out};\n"
                        f"  end"
                    )
                    cur_out = pipe_q

                frag.assign_statements.append(f"  assign {ec.scan_out_signal} = {cur_out};")

            if comp.head_pipeline_stages > 0 or comp.tail_pipeline_stages > 0:
                frag.transform_stack_entries.insert(
                    0,
                    {
                        "transform_id": "edt_pipeline_shift",
                        "kind": "PIPELINE_SHIFT",
                        "params": {
                            "head_stages": comp.head_pipeline_stages,
                            "tail_stages": comp.tail_pipeline_stages,
                            "edt_configuration_cycles": comp.edt_configuration_cycles,
                        },
                    },
                )
            frag.transform_stack_entries.insert(
                1 if (comp.head_pipeline_stages > 0 or comp.tail_pipeline_stages > 0) else 0,
                {
                    "transform_id": "spatial_edt_compactor",
                    "kind": "SPATIAL_COMPACTOR",
                    "params": {
                        "compactor_type": comp.compactor_type,
                        "compressor_instance": comp.compressor_instance,
                    },
                },
            )
        else:
            # Uncompressed chains exposed directly at module boundary
            for ch in chains:
                if ch.scan_in_port not in frag.input_ports:
                    frag.input_ports.append(ch.scan_in_port)
                if ch.scan_out_port not in frag.output_ports:
                    frag.output_ports.append(ch.scan_out_port)

        # ------------------------------------------------------------------
        # 3. Primitive 5: Hierarchical Routing & Fabric Shell (1500 / 1687 / SSN)
        # ------------------------------------------------------------------
        fab = recipe.fabric_shell
        if fab.enabled and fab.fabric_type == "IEEE_1500_WRAPPER":
            for sig in (fab.wrapper_instruction_signal, fab.wrapper_transfer_signal):
                if sig and sig not in frag.input_ports:
                    frag.input_ports.append(sig)
            wir_active_w = "wir_intest_active"
            frag.internal_wires.append(wir_active_w)
            if fab.use_stateful_fabric:
                # Stateful IEEE 1500 WIR shift/update + WBY 1-bit bypass register
                for p in ("wsi", "shift_wr", "update_wr"):
                    if p not in frag.input_ports:
                        frag.input_ports.append(p)
                if "wso_bypass" not in frag.output_ports:
                    frag.output_ports.append("wso_bypass")
                frag.sequential_blocks.append(
                    f"  // Stateful IEEE 1500 WIR (shift/update) + WBY bypass register\n"
                    f"  reg wir_shift_q, wir_update_q, wby_reg_q;\n"
                    f"  always @(posedge {recipe.shift_clock} or negedge {recipe.async_reset_signal}) begin\n"
                    f"    if (!{recipe.async_reset_signal}) begin\n"
                    f"      wir_shift_q <= 1'b0;\n"
                    f"      wir_update_q <= 1'b0;\n"
                    f"      wby_reg_q <= 1'b0;\n"
                    f"    end else begin\n"
                    f"      if (shift_wr) wir_shift_q <= wsi;\n"
                    f"      if (update_wr) wir_update_q <= wir_shift_q;\n"
                    f"      wby_reg_q <= wsi;\n"
                    f"    end\n"
                    f"  end\n"
                    f"  assign wso_bypass = wby_reg_q;"
                )
            if wrapper_bypass_stuck:
                frag.assign_statements.append(f"  assign {wir_active_w} = 1'b0;")
            elif fab.use_stateful_fabric:
                frag.assign_statements.append(
                    f"  assign {wir_active_w} = ({fab.wrapper_instruction_signal} | wir_update_q) & {fab.wrapper_transfer_signal};"
                )
            else:
                frag.assign_statements.append(
                    f"  assign {wir_active_w} = {fab.wrapper_instruction_signal} & {fab.wrapper_transfer_signal};"
                )
            frag.transform_stack_entries.insert(
                0,
                {
                    "transform_id": "wrapper_1500_0",
                    "kind": "IEEE_1500_WRAPPER",
                    "params": {
                        "wrapper_instance": "u_wrapper_1500",
                        "instruction_signal": wir_active_w,
                        "transfer_dr_signal": fab.wrapper_transfer_signal,
                        "active_mode": "INTEST",
                    },
                },
            )
        elif fab.enabled and fab.fabric_type == "IEEE_1687_IJTAG":
            sib_sigs = list(fab.ijtag_sib_select_signals) if fab.ijtag_sib_select_signals else ["ijtag_sib_sel_0"]
            for sig in sib_sigs:
                if sig and sig not in frag.input_ports:
                    frag.input_ports.append(sig)
            sib_active_w = "ijtag_sib_active"
            frag.internal_wires.append(sib_active_w)
            if fab.use_stateful_fabric:
                for p in ("ijtag_si", "ijtag_se", "ijtag_ue"):
                    if p not in frag.input_ports:
                        frag.input_ports.append(p)
                if "ijtag_so" not in frag.output_ports:
                    frag.output_ports.append("ijtag_so")
                frag.sequential_blocks.append(
                    f"  // Stateful IEEE 1687 IJTAG SIB shift/update latch\n"
                    f"  reg ijtag_sib_shift_q, ijtag_sib_update_q;\n"
                    f"  always @(posedge {recipe.shift_clock} or negedge {recipe.async_reset_signal}) begin\n"
                    f"    if (!{recipe.async_reset_signal}) begin\n"
                    f"      ijtag_sib_shift_q <= 1'b0;\n"
                    f"      ijtag_sib_update_q <= 1'b0;\n"
                    f"    end else begin\n"
                    f"      if (ijtag_se) ijtag_sib_shift_q <= ijtag_si;\n"
                    f"      if (ijtag_ue) ijtag_sib_update_q <= ijtag_sib_shift_q;\n"
                    f"    end\n"
                    f"  end\n"
                    f"  assign ijtag_so = ijtag_sib_shift_q;"
                )
            if ijtag_sib_closed_stuck:
                frag.assign_statements.append(f"  assign {sib_active_w} = 1'b0;")
            else:
                sel_expr = " & ".join(sib_sigs)
                if fab.use_stateful_fabric:
                    frag.assign_statements.append(f"  assign {sib_active_w} = ({sel_expr}) | ijtag_sib_update_q;")
                else:
                    frag.assign_statements.append(f"  assign {sib_active_w} = {sel_expr};")
            frag.transform_stack_entries.insert(
                0,
                {
                    "transform_id": "ijtag_sib_0",
                    "kind": "IEEE_1687_IJTAG",
                    "params": {
                        "sib_instance": "u_ijtag_sib_0",
                        "sib_select_signals": sib_sigs,
                        "sib_active_signal": sib_active_w,
                    },
                },
            )
        elif fab.enabled and fab.fabric_type == "SSN_PACKET_FABRIC":
            if fab.bus_clock and fab.bus_clock not in frag.input_ports:
                frag.input_ports.append(fab.bus_clock)
            if fab.use_stateful_fabric:
                bw = max(1, int(fab.bus_width or 2))
                for b_i in range(bw):
                    if f"ssn_bus_in_{b_i}" not in frag.input_ports:
                        frag.input_ports.append(f"ssn_bus_in_{b_i}")
                    if f"ssn_bus_out_{b_i}" not in frag.output_ports:
                        frag.output_ports.append(f"ssn_bus_out_{b_i}")
                bus_in_vec = "{" + ", ".join(f"ssn_bus_in_{i}" for i in reversed(range(bw))) + "}"
                frag.sequential_blocks.append(
                    f"  // Stateful Siemens SSN Parallel TDM Bus Pipeline & Slot Counter (width={bw})\n"
                    f"  reg [{bw - 1}:0] ssn_bus_pipe_q;\n"
                    f"  reg [3:0] ssn_tdm_slot_cnt_q;\n"
                    f"  always @(posedge {fab.bus_clock} or negedge {recipe.async_reset_signal}) begin\n"
                    f"    if (!{recipe.async_reset_signal}) begin\n"
                    f"      ssn_bus_pipe_q <= {bw}'b0;\n"
                    f"      ssn_tdm_slot_cnt_q <= 4'd0;\n"
                    f"    end else begin\n"
                    f"      ssn_bus_pipe_q <= {bus_in_vec};\n"
                    f"      ssn_tdm_slot_cnt_q <= ssn_tdm_slot_cnt_q + 4'd1;\n"
                    f"    end\n"
                    f"  end"
                )
                for b_i in range(bw):
                    frag.assign_statements.append(f"  assign ssn_bus_out_{b_i} = ssn_bus_pipe_q[{b_i}];")
            for ssh in fab.ssh_nodes:
                for sig in (ssh.virtual_scan_enable, ssh.virtual_shift_clock, ssh.packet_valid_signal):
                    if sig and sig not in frag.input_ports and sig not in frag.internal_wires:
                        frag.internal_wires.append(sig)
                if ssh.ssh_id in ssn_pkt_drop_ids:
                    frag.assign_statements.append(f"  assign {ssh.packet_valid_signal} = 1'b0;")
                else:
                    frag.assign_statements.append(
                        f"  assign {ssh.packet_valid_signal} = {recipe.scan_enable_signal};"
                    )
                frag.assign_statements.append(
                    f"  assign {ssh.virtual_scan_enable} = {recipe.scan_enable_signal} & {ssh.packet_valid_signal};"
                )
                frag.assign_statements.append(
                    f"  assign {ssh.virtual_shift_clock} = {recipe.shift_clock};"
                )
            frag.transform_stack_entries.insert(
                0,
                {
                    "transform_id": "ssn_packet_demux_0",
                    "kind": "SSN_PACKET_DEMUX",
                    "params": {
                        "bus_width": fab.bus_width,
                        "bus_clock": fab.bus_clock,
                    },
                },
            )

        return frag
