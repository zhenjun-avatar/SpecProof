"""
Real Gate-Level Netlist Wrapper Adapter (`dft_weaver/netlist_wrapper.py`).

Connects `DFTWeaver`'s pluggable outer DFT hardware shells (OCC, EDT, Pipeline,
IEEE 1500/1687, SSN) to real synthesized/OpenROAD gate-level netlists (e.g.
OpenTitan `rv_timer`, `pattgen`, `sram_ctrl` mapped to SKY130) without any
IP-specific pin hardcoding.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple

from dft_weaver.ir import (
    DFTWeaverRecipe,
    RealCoreWrapConfig,
    WeavedScanCell,
    WeavedScanChain,
)
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters


@dataclass
class WrappedRealCoreResult:
    core_module_name: str
    core_instance_name: str
    chains: List[WeavedScanChain]
    exposed_input_ports: List[str]
    exposed_output_ports: List[str]
    internal_wires: List[str]
    instantiation_lines: List[str]
    embedded_core_verilog: str
    test_mode_constraints: Dict[str, int] = field(default_factory=dict)


def parse_verilog_top_ports(
    netlist_path: Path,
    top_module: Optional[str] = None,
) -> Tuple[str, List[str], List[str]]:
    """
    Parse a Verilog netlist (ANSI or non-ANSI style, including OpenROAD
    `*_scan_clean.v` netlists) and return `(module_name, input_ports, output_ports)`.
    """
    text = Path(netlist_path).read_text(encoding="utf-8", errors="ignore")
    # Strip line/block comments
    text_nc = re.sub(r"//[^\n]*", "", text)
    text_nc = re.sub(r"/\*.*?\*/", "", text_nc, flags=re.S)

    mod_iter = list(
        re.finditer(
            r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\s*\((.*?)\)\s*;(.*?)\bendmodule\b",
            text_nc,
            flags=re.S,
        )
    )
    if not mod_iter:
        raise ValueError(f"No Verilog module declaration found in {netlist_path}")

    chosen = None
    if top_module:
        for m in mod_iter:
            if m.group(1) == top_module:
                chosen = m
                break
    if chosen is None:
        chosen = mod_iter[-1]

    mod_name = chosen.group(1)
    header = chosen.group(2)
    body = chosen.group(3)

    inputs: List[str] = []
    outputs: List[str] = []

    def _collect_decls(chunk: str) -> None:
        # Match scalar/vector input/output declarations in ANSI headers or non-ANSI bodies
        for decl in re.finditer(
            r"\b(input|output)\s+(?:(?:wire|reg|logic|signed)\s+)*(?:\[[^\]]+\]\s*)?([^;,\)]+(?:\s*,\s*[^;,\)]+)*)",
            chunk,
        ):
            direction = decl.group(1)
            names_raw = decl.group(2)
            # In ANSI headers, stop before next direction keyword if regex spanned across commas
            for tok in names_raw.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                if re.match(r"^(?:input|output|inout)\b", tok):
                    break
                # Take the final identifier token
                id_m = re.search(r"([A-Za-z_][A-Za-z0-9_$]*)\s*$", tok)
                if not id_m:
                    continue
                pname = id_m.group(1)
                if direction == "input":
                    if pname not in inputs:
                        inputs.append(pname)
                else:
                    if pname not in outputs:
                        outputs.append(pname)

    # Try ANSI header first; if no directions in header, parse body declarations
    if re.search(r"\b(?:input|output)\b", header):
        for seg in header.split(","):
            _collect_decls(seg + ";")
    else:
        # Non-ANSI: parse statements up to first instance/assign/always or full body
        for line in body.split(";"):
            stripped = line.strip()
            if re.match(r"^(?:input|output)\b", stripped):
                _collect_decls(stripped + ";")

    return mod_name, inputs, outputs


class RealNetlistCoreAdapter:
    """Adapts a real OpenROAD/Yosys gate-level scan netlist to `DFTWeaver`'s shell interface."""

    @classmethod
    def load_and_prepare(
        cls,
        recipe: DFTWeaverRecipe,
        wrap_cfg: RealCoreWrapConfig,
    ) -> WrappedRealCoreResult:
        core_netlist = Path(wrap_cfg.core_netlist_path).resolve()
        core_spec = Path(wrap_cfg.core_scan_spec_path).resolve()
        if not core_netlist.exists():
            raise FileNotFoundError(f"Core netlist not found: {core_netlist}")
        if not core_spec.exists():
            raise FileNotFoundError(f"Core scan spec not found: {core_spec}")

        ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=core_spec)
        core_mod, core_inputs, core_outputs = parse_verilog_top_ports(
            core_netlist, top_module=ir.module or None
        )

        # Synchronize recipe protocol fields with authoritative real core spec
        if ir.shift_clock:
            recipe.shift_clock = ir.shift_clock
        if ir.capture_clock:
            recipe.capture_clock = ir.capture_clock
        if ir.scan_enable_signal:
            recipe.scan_enable_signal = ir.scan_enable_signal

        # Infer async reset signal from core scan cells or test_mode_constraints
        inferred_rst = ""
        inferred_rst_val = 0
        for ch in ir.scan_chains.values():
            for cell in ch.cells:
                if cell.async_reset_signal:
                    inferred_rst = cell.async_reset_signal
                    inferred_rst_val = int(cell.async_reset_active_val)
                    break
            if inferred_rst:
                break
        if inferred_rst and inferred_rst in core_inputs:
            recipe.async_reset_signal = inferred_rst
            recipe.async_reset_active_val = inferred_rst_val

        # Merge test_mode_constraints from core spec
        merged_tmc: Dict[str, int] = {
            str(k): int(v) for k, v in (getattr(ir, "test_mode_constraints", {}) or {}).items()
        }
        for k, v in (recipe.test_mode_constraints or {}).items():
            merged_tmc[str(k)] = int(v)
        recipe.test_mode_constraints = merged_tmc

        # Synchronize OCC slow clock / clock domain to core shift_clock if not explicitly set
        for occ in recipe.occ_controllers:
            if not occ.clock_domain:
                occ.clock_domain = recipe.shift_clock
            if not occ.scan_enable_pin:
                occ.scan_enable_pin = recipe.scan_enable_signal

        is_compressed = bool(recipe.spatial_compactor.enabled)
        is_fabric = bool(recipe.fabric_shell.enabled and recipe.fabric_shell.fabric_type != "NONE")
        shells_own_scan_io = is_compressed or is_fabric

        # Convert real CanonicalScanIR chains into WeavedScanChain objects
        chains: List[WeavedScanChain] = []
        core_si_map: Dict[str, str] = {}  # core port name -> wrapper internal/top wire
        core_so_map: Dict[str, str] = {}
        internal_wires: List[str] = []
        exposed_inputs: List[str] = []
        exposed_outputs: List[str] = []

        for c_idx, (orig_cid, ch) in enumerate(ir.scan_chains.items()):
            chain_id = f"int_c{c_idx}" if is_compressed else str(orig_cid)
            if shells_own_scan_io:
                si_wire = f"int_si_{c_idx}"
                so_wire = f"int_so_{c_idx}"
                internal_wires.extend([si_wire, so_wire])
            else:
                si_wire = ch.scan_in_port
                so_wire = ch.scan_out_port
                if si_wire not in exposed_inputs:
                    exposed_inputs.append(si_wire)
                if so_wire not in exposed_outputs:
                    exposed_outputs.append(so_wire)

            core_si_map[ch.scan_in_port] = si_wire
            core_so_map[ch.scan_out_port] = so_wire

            w_cells: List[WeavedScanCell] = []
            for cell in ch.cells:
                prefixed_path = (
                    cell.cell_path
                    if cell.cell_path.startswith(f"{wrap_cfg.core_instance_name}/")
                    else f"{wrap_cfg.core_instance_name}/{cell.cell_path}"
                )
                w_cells.append(
                    WeavedScanCell(
                        cell_index=int(cell.cell_index),
                        chain_id=chain_id,
                        cell_path=prefixed_path,
                        rtl_signal=cell.rtl_signal,
                        d_input_expr="",  # Real gate-level cell: no synthetic D-expr override
                        clock_domain=cell.clock_domain or recipe.shift_clock,
                        clock_active_edge=cell.clock_active_edge or "posedge",
                        se_signal=cell.se_signal or recipe.scan_enable_signal,
                        async_reset_signal=cell.async_reset_signal or recipe.async_reset_signal,
                        async_reset_active_val=int(cell.async_reset_active_val),
                        polarity=cell.polarity or "+",
                        has_preceding_lockup_latch=bool(cell.has_preceding_lockup_latch),
                    )
                )

            chains.append(
                WeavedScanChain(
                    chain_id=chain_id,
                    scan_in_port=si_wire,
                    scan_out_port=so_wire,
                    cells=w_cells,
                    is_internal_compressed_chain=is_compressed,
                    core_id=wrap_cfg.core_instance_name,
                )
            )

        # Build clock connection map (OCC clock_out_net overrides matching clock domain)
        occ_clk_by_domain: Dict[str, str] = {}
        for occ in recipe.occ_controllers:
            if occ.clock_domain and occ.clock_out_net:
                occ_clk_by_domain[occ.clock_domain] = occ.clock_out_net

        # Determine which non-scan core inputs must be exposed at wrapper top-level
        must_expose_inputs: Set[str] = {
            recipe.shift_clock,
            recipe.capture_clock,
            recipe.scan_enable_signal,
            recipe.async_reset_signal,
        }
        must_expose_inputs.update(recipe.clock_domains)
        must_expose_inputs.update(merged_tmc.keys())
        for x_src in recipe.known_x_sources:
            sig = str(x_src.get("signal", "")).strip()
            if sig:
                must_expose_inputs.add(sig)

        # Build core module instantiation connections
        port_conns: List[str] = []
        for p in core_inputs:
            if p in core_si_map:
                port_conns.append(f"    .{p}({core_si_map[p]})")
            elif p in occ_clk_by_domain:
                port_conns.append(f"    .{p}({occ_clk_by_domain[p]})")
            elif p in must_expose_inputs or not wrap_cfg.tie_off_unused_inputs:
                if p not in exposed_inputs:
                    exposed_inputs.append(p)
                port_conns.append(f"    .{p}({p})")
            else:
                port_conns.append(f"    .{p}(1'b0)")

        for p in core_outputs:
            if p in core_so_map:
                port_conns.append(f"    .{p}({core_so_map[p]})")
            elif not wrap_cfg.tie_off_unused_inputs:
                if p not in exposed_outputs:
                    exposed_outputs.append(p)
                port_conns.append(f"    .{p}({p})")
            else:
                port_conns.append(f"    .{p}()")

        inst_lines: List[str] = [
            f"  // Real gate-level core instance wrapped by DFTWeaver ({core_mod})",
            f"  {core_mod} {wrap_cfg.core_instance_name} (",
            ",\n".join(port_conns),
            "  );",
        ]

        embedded_v = ""
        if wrap_cfg.embed_core_netlist:
            embedded_v = core_netlist.read_text(encoding="utf-8", errors="ignore").rstrip()

        return WrappedRealCoreResult(
            core_module_name=core_mod,
            core_instance_name=wrap_cfg.core_instance_name,
            chains=chains,
            exposed_input_ports=exposed_inputs,
            exposed_output_ports=exposed_outputs,
            internal_wires=internal_wires,
            instantiation_lines=inst_lines,
            embedded_core_verilog=embedded_v,
            test_mode_constraints=merged_tmc,
        )
