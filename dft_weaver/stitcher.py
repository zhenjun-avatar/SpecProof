"""
Primitive 1: Core Scan Stitcher & Graph Mutator (`dft_weaver/stitcher.py`).

Handles:
  - Multi-clock-domain bucketed scan chain partitioning (`int_c0 .. int_cM` or `chain_0 .. chain_M`)
  - Automatic cross-clock-domain negative-level Lockup Latch (`LOCKUP_LATCHN`) insertion
  - Integrated Clock Gating (ICG) test-enable (`test_se`) bypass weaving
  - Test Point (`CONTROL_0`, `CONTROL_1`, `OBSERVE`) & `X_BOUND` gate insertion
  - Functional combinational next-state logic generation (`d_input_expr`) for realistic
    1-frame (Stuck-at / Capture-X) and 2-frame (At-Speed LOC/LOS) ATPG exercises.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from dft_weaver.ir import (
    DFTWeaverRecipe,
    HardwareMutationSpec,
    TestPointSpec,
    WeavedScanCell,
    WeavedScanChain,
)


@dataclass
class StitchedCoreResult:
    chains: List[WeavedScanChain]
    primary_inputs: List[str]
    primary_outputs: List[str]
    internal_wires: List[str]
    combinational_assigns: List[str]
    sequential_blocks: List[str]
    lockup_instances: List[str]


class CoreScanStitcher:
    """Builds or stitches a multi-chain scan core with optional lockup latches, ICGs, and test points."""

    @classmethod
    def stitch_from_recipe(cls, recipe: DFTWeaverRecipe) -> StitchedCoreResult:
        chains: List[WeavedScanChain] = []
        func_pis: List[str] = ["func_pi_0", "func_pi_1"]
        pis: List[str] = list(func_pis)
        pos: List[str] = []
        wires: List[str] = []
        assigns: List[str] = []
        seq_blocks: List[str] = []
        lockups: List[str] = []

        if recipe.insert_icg_test_bypass:
            if recipe.icg_func_enable_signal not in pis:
                pis.append(recipe.icg_func_enable_signal)

        for x_src in recipe.known_x_sources:
            sig = str(x_src.get("signal", "")).strip()
            if sig and sig not in pis:
                pis.append(sig)

        for tp in recipe.test_points:
            if tp.enable_signal and tp.enable_signal not in pis:
                pis.append(tp.enable_signal)

        mut_by_cell: Dict[Tuple[str, int], HardwareMutationSpec] = {}
        str_by_cell: Dict[Tuple[str, int], HardwareMutationSpec] = {}
        stf_by_cell: Dict[Tuple[str, int], HardwareMutationSpec] = {}
        dcone_by_cell: Dict[Tuple[str, int], HardwareMutationSpec] = {}
        missing_lockup_chains = set()
        icg_missing_te = False
        tp_enable_stuck = False
        for mut in recipe.hardware_mutations:
            if mut.kind == "CHAIN_CELL_STUCK_AT":
                mut_by_cell[(mut.target_chain_id, mut.target_cell_index)] = mut
            elif mut.kind == "CHAIN_CELL_SLOW_TO_RISE":
                str_by_cell[(mut.target_chain_id, mut.target_cell_index)] = mut
            elif mut.kind == "CHAIN_CELL_SLOW_TO_FALL":
                stf_by_cell[(mut.target_chain_id, mut.target_cell_index)] = mut
            elif mut.kind == "CHAIN_D_CONE_STUCK_AT":
                dcone_by_cell[(mut.target_chain_id, mut.target_cell_index)] = mut
            elif mut.kind == "TEST_POINT_ENABLE_STUCK":
                tp_enable_stuck = True
            elif mut.kind == "MISSING_LOCKUP_LATCH":
                missing_lockup_chains.add(mut.target_chain_id)
            elif mut.kind == "ICG_MISSING_TEST_ENABLE":
                icg_missing_te = True

        is_compressed = bool(recipe.spatial_compactor.enabled)
        domains = list(recipe.clock_domains) if recipe.clock_domains else [recipe.shift_clock]

        # Resolve per-chain lengths (supports unbalanced chains via `recipe.chain_lengths`)
        eff_num_chains = len(recipe.chain_lengths) if recipe.chain_lengths else int(recipe.num_chains)
        len_by_chain = [
            max(1, int(recipe.chain_lengths[i]))
            if i < len(recipe.chain_lengths)
            else max(1, int(recipe.cells_per_chain))
            for i in range(eff_num_chains)
        ]
        inv_set = {(int(ci), int(ki)) for (ci, ki) in (recipe.inverted_cells or [])}

        # Build functional state names first so combinational logic can reference neighbor flops
        all_cell_sigs: Dict[Tuple[int, int], str] = {}
        for c_idx in range(eff_num_chains):
            for k in range(len_by_chain[c_idx]):
                all_cell_sigs[(c_idx, k)] = f"c{c_idx}_cell{k}_q"

        # Optional ICG gated clock generation for secondary domain
        gated_clock_map: Dict[str, str] = {}
        if recipe.insert_icg_test_bypass:
            target_dom = domains[-1]
            gclk = f"gclk_{target_dom}"
            wires.append(gclk)
            if icg_missing_te:
                assigns.append(f"  assign {gclk} = {target_dom} & {recipe.icg_func_enable_signal};")
            else:
                assigns.append(
                    f"  assign {gclk} = {target_dom} & ({recipe.icg_func_enable_signal} | {recipe.scan_enable_signal});"
                )
            gated_clock_map[target_dom] = gclk

        # Optional X-bounding or TestPoint wires
        tp_override_d: Dict[str, str] = {}
        for tp in recipe.test_points:
            tp_en_expr = "1'b1" if tp_enable_stuck else tp.enable_signal
            if tp.kind == "X_BOUND":
                bounded_w = f"{tp.target_signal}_xbounded"
                wires.append(bounded_w)
                assigns.append(
                    f"  assign {bounded_w} = {tp_en_expr} ? 1'b0 : {tp.target_signal};"
                )
                tp_override_d[tp.target_signal] = tp.target_signal
            elif tp.kind == "CONTROL_1":
                ctrl_w = f"{tp.target_signal}_tp_ctrl1"
                wires.append(ctrl_w)
                assigns.append(
                    f"  assign {ctrl_w} = {tp_en_expr} ? 1'b1 : {tp.target_signal};"
                )
                tp_override_d[tp.target_signal] = ctrl_w
            elif tp.kind == "CONTROL_0":
                ctrl_w = f"{tp.target_signal}_tp_ctrl0"
                wires.append(ctrl_w)
                assigns.append(
                    f"  assign {ctrl_w} = {tp_en_expr} ? 1'b0 : {tp.target_signal};"
                )
                tp_override_d[tp.target_signal] = ctrl_w

        for c_idx in range(eff_num_chains):
            ch_len = len_by_chain[c_idx]
            chain_id = f"int_c{c_idx}" if is_compressed else f"chain_{c_idx}"
            si_port = f"int_si_{c_idx}" if is_compressed else f"scan_in_{c_idx}"
            so_port = f"int_so_{c_idx}" if is_compressed else f"scan_out_{c_idx}"
            cells: List[WeavedScanCell] = []

            prev_shift_source = si_port
            prev_domain: Optional[str] = None

            for k in range(ch_len):
                q_sig = all_cell_sigs[(c_idx, k)]
                d_wire = f"c{c_idx}_cell{k}_d"
                wires.append(d_wire)

                # Assign clock domain across chain (support multi-domain transition mid-chain)
                if len(domains) > 1 and k >= max(1, ch_len // 2):
                    raw_dom = domains[min(1, len(domains) - 1)]
                else:
                    raw_dom = domains[c_idx % len(domains)]
                effective_clk = gated_clock_map.get(raw_dom, raw_dom)

                # If OCC is enabled for this domain, route through OCC output clock net
                for occ in recipe.occ_controllers:
                    if occ.clock_domain in (raw_dom, effective_clk):
                        effective_clk = occ.clock_out_net

                # Check if cross-clock-domain lockup latch is needed
                has_lockup = False
                if (
                    prev_domain is not None
                    and prev_domain != effective_clk
                    and recipe.insert_cross_domain_lockup
                ):
                    has_lockup = True
                    if chain_id not in missing_lockup_chains:
                        lockup_q = f"lockup_{chain_id}_{k}_q"
                        lockups.append(
                            f"  reg {lockup_q};\n"
                            f"  always @({prev_domain} or {prev_shift_source}) begin\n"
                            f"    if (!{prev_domain}) {lockup_q} <= {prev_shift_source};\n"
                            f"  end"
                        )
                        prev_shift_source = lockup_q

                # Construct realistic combinational capture cone (D input).
                # scan_spec keeps the healthy ATPG equation; DUT may see TP clamps.
                if recipe.known_x_sources and c_idx == 0 and k == 0:
                    x_sig = str(recipe.known_x_sources[0]["signal"])
                    x_eff = tp_override_d.get(x_sig, x_sig)
                    healthy_d_expr = f"({x_sig} ^ func_pi_0)"
                    dut_d_expr = f"({x_eff} ^ func_pi_0)"
                else:
                    neighbor_q = all_cell_sigs[(c_idx, (k - 1) % ch_len)]
                    pi_sig = func_pis[(c_idx + k) % len(func_pis)]
                    pi_eff = tp_override_d.get(pi_sig, pi_sig)
                    healthy_d_expr = f"({neighbor_q} ^ {pi_sig})"
                    dut_d_expr = f"({neighbor_q} ^ {pi_eff})"

                dcone_mut = dcone_by_cell.get((chain_id, k))
                if dcone_mut is not None:
                    # Keep the healthy D equation in scan_spec; only the DUT assign is stuck.
                    assigns.append(f"  assign {d_wire} = 1'b{int(dcone_mut.stuck_value)};")
                else:
                    assigns.append(f"  assign {d_wire} = {dut_d_expr};")

                # Check for hardware stuck-at / slow-to-rise mutation on this scan cell
                cell_mut = mut_by_cell.get((chain_id, k))
                str_mut = str_by_cell.get((chain_id, k))
                stf_mut = stf_by_cell.get((chain_id, k))
                if cell_mut is not None:
                    shift_in_expr = f"1'b{int(cell_mut.stuck_value)}"
                else:
                    shift_in_expr = prev_shift_source

                rst_sig = recipe.async_reset_signal
                rst_edge = "negedge" if recipe.async_reset_active_val == 0 else "posedge"
                rst_cond = f"!{rst_sig}" if recipe.async_reset_active_val == 0 else rst_sig

                if str_mut is not None:
                    capture_assign = (
                        f"    else if (({q_sig} == 1'b0) && ({d_wire} == 1'b1)) {q_sig} <= 1'b0;\n"
                        f"    else {q_sig} <= {d_wire};"
                    )
                elif stf_mut is not None:
                    capture_assign = (
                        f"    else if (({q_sig} == 1'b1) && ({d_wire} == 1'b0)) {q_sig} <= 1'b1;\n"
                        f"    else {q_sig} <= {d_wire};"
                    )
                else:
                    capture_assign = f"    else {q_sig} <= {d_wire};"

                # Gate scan-shift enable with outer fabric shell when present so
                # IEEE 1500 WIR bypass, IEEE 1687 IJTAG SIB, and SSN SSH packet_valid are causally live.
                eff_se_expr = recipe.scan_enable_signal
                if recipe.fabric_shell.enabled:
                    if recipe.fabric_shell.fabric_type == "IEEE_1500_WRAPPER":
                        eff_se_expr = f"({recipe.scan_enable_signal} & wir_intest_active)"
                    elif recipe.fabric_shell.fabric_type == "IEEE_1687_IJTAG":
                        eff_se_expr = f"({recipe.scan_enable_signal} & ijtag_sib_active)"
                    elif (
                        recipe.fabric_shell.fabric_type == "SSN_PACKET_FABRIC"
                        and recipe.fabric_shell.ssh_nodes
                    ):
                        eff_se_expr = recipe.fabric_shell.ssh_nodes[0].virtual_scan_enable

                seq_blocks.append(
                    f"  reg {q_sig};\n"
                    f"  always @(posedge {effective_clk} or {rst_edge} {rst_sig}) begin\n"
                    f"    if ({rst_cond}) {q_sig} <= 1'b0;\n"
                    f"    else if ({eff_se_expr}) {q_sig} <= {shift_in_expr};\n"
                    f"{capture_assign}\n"
                    f"  end"
                )

                is_inv = (c_idx, k) in inv_set
                pol = "-" if is_inv else "+"
                cells.append(
                    WeavedScanCell(
                        cell_index=k,
                        chain_id=chain_id,
                        cell_path=f"u_core/{q_sig}_reg",
                        rtl_signal=q_sig,
                        d_input_expr=healthy_d_expr,
                        clock_domain=effective_clk,
                        se_signal=recipe.scan_enable_signal,
                        async_reset_signal=rst_sig,
                        async_reset_active_val=recipe.async_reset_active_val,
                        polarity=pol,
                        has_preceding_lockup_latch=has_lockup,
                    )
                )
                if is_inv:
                    qn_wire = f"{q_sig}_n"
                    wires.append(qn_wire)
                    assigns.append(f"  assign {qn_wire} = ~{q_sig};")
                    prev_shift_source = qn_wire
                else:
                    prev_shift_source = q_sig
                prev_domain = effective_clk

            assigns.append(f"  assign {so_port} = {prev_shift_source};")
            chains.append(
                WeavedScanChain(
                    chain_id=chain_id,
                    scan_in_port=si_port,
                    scan_out_port=so_port,
                    cells=cells,
                    is_internal_compressed_chain=is_compressed,
                )
            )

        return StitchedCoreResult(
            chains=chains,
            primary_inputs=pis,
            primary_outputs=pos,
            internal_wires=wires,
            combinational_assigns=assigns,
            sequential_blocks=seq_blocks,
            lockup_instances=lockups,
        )
