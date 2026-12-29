"""
DFT Handoff Bundle Exporter & Structural Self-Validator (`dft_weaver/exporter.py`).

Takes a `DFTWeaverRecipe`, runs `CoreScanStitcher` + `DFTHardwareShellWeaver`, and
deterministically exports the four synchronized handoff artifacts:
  1. `<module>.v` (Synthesizable & simulatable Verilog netlist with core + shells)
  2. `<module>.scandef` (DEF 5.8 `SCANCHAINS` physical/logical ordered chain table)
  3. `<module>.tcd` (Siemens Tessent-compatible scan cell & EDT/OCC descriptor table)
  4. `atpg_scan_spec.json` (Canonical SpecProof Scan & DFT Transform Stack specification)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

from dft_weaver.ir import (
    DFTHandoffBundle,
    DFTWeaverRecipe,
    RealCoreWrapConfig,
    WeavedScanChain,
)
from dft_weaver.netlist_wrapper import RealNetlistCoreAdapter, WrappedRealCoreResult
from dft_weaver.shells import DFTHardwareShellWeaver, ShellElaborationFragment
from dft_weaver.stitcher import CoreScanStitcher, StitchedCoreResult


class DFTWeaverEngine:
    """Engine 1: Pluggable DFT Hardware Insertion & Handoff Bundle Generator."""

    @classmethod
    def weave_and_export(
        cls,
        recipe: DFTWeaverRecipe,
        out_dir: Path,
    ) -> DFTHandoffBundle:
        if recipe.real_core_wrap is not None:
            return cls.weave_around_netlist(recipe, recipe.real_core_wrap, out_dir)

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        core_res = CoreScanStitcher.stitch_from_recipe(recipe)
        shell_frag = DFTHardwareShellWeaver.elaborate_shells(recipe, core_res.chains)

        netlist_path = out_dir / f"{recipe.module_name}.v"
        scandef_path = out_dir / f"{recipe.module_name}.scandef"
        tcd_path = out_dir / f"{recipe.module_name}.tcd"
        spec_path = out_dir / "atpg_scan_spec.json"

        verilog_text = cls._emit_verilog(recipe, core_res, shell_frag)
        netlist_path.write_text(verilog_text, encoding="utf-8")

        scandef_text = cls._emit_scandef(recipe, core_res.chains)
        scandef_path.write_text(scandef_text, encoding="utf-8")

        tcd_text = cls._emit_tcd(recipe, core_res.chains)
        tcd_path.write_text(tcd_text, encoding="utf-8")

        spec_dict = cls._build_scan_spec_dict(recipe, core_res.chains, shell_frag)
        spec_path.write_text(json.dumps(spec_dict, indent=2), encoding="utf-8")

        return DFTHandoffBundle(
            module_name=recipe.module_name,
            netlist_path=netlist_path,
            scan_spec_path=spec_path,
            scandef_path=scandef_path,
            tcd_path=tcd_path,
            scan_chains=core_res.chains,
            scan_spec_dict=spec_dict,
            injected_mutations=list(recipe.hardware_mutations),
        )

    @classmethod
    def weave_around_netlist(
        cls,
        recipe: DFTWeaverRecipe,
        wrap_cfg: RealCoreWrapConfig,
        out_dir: Path,
    ) -> DFTHandoffBundle:
        """
        Weave outer DFT shells (OCC / EDT / Pipeline / 1500 / SSN) around a real
        synthesized/OpenROAD gate-level netlist and export a synchronized DFT Handoff Bundle.
        """
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        wrapped = RealNetlistCoreAdapter.load_and_prepare(recipe, wrap_cfg)
        shell_frag = DFTHardwareShellWeaver.elaborate_shells(recipe, wrapped.chains)

        netlist_path = out_dir / f"{recipe.module_name}.v"
        scandef_path = out_dir / f"{recipe.module_name}.scandef"
        tcd_path = out_dir / f"{recipe.module_name}.tcd"
        spec_path = out_dir / "atpg_scan_spec.json"

        verilog_text = cls._emit_wrapped_verilog(recipe, wrapped, shell_frag)
        netlist_path.write_text(verilog_text, encoding="utf-8")

        scandef_text = cls._emit_scandef(recipe, wrapped.chains)
        scandef_path.write_text(scandef_text, encoding="utf-8")

        tcd_text = cls._emit_tcd(recipe, wrapped.chains)
        tcd_path.write_text(tcd_text, encoding="utf-8")

        spec_dict = cls._build_scan_spec_dict(recipe, wrapped.chains, shell_frag)
        spec_path.write_text(json.dumps(spec_dict, indent=2), encoding="utf-8")

        return DFTHandoffBundle(
            module_name=recipe.module_name,
            netlist_path=netlist_path,
            scan_spec_path=spec_path,
            scandef_path=scandef_path,
            tcd_path=tcd_path,
            scan_chains=wrapped.chains,
            scan_spec_dict=spec_dict,
            injected_mutations=list(recipe.hardware_mutations),
            core_module_name=wrapped.core_module_name,
            is_real_gate_core=True,
        )

    @staticmethod
    def _emit_wrapped_verilog(
        recipe: DFTWeaverRecipe,
        wrapped: WrappedRealCoreResult,
        shell: ShellElaborationFragment,
    ) -> str:
        in_ports: List[str] = []
        for p in (
            [recipe.shift_clock]
            + list(recipe.clock_domains)
            + [recipe.async_reset_signal, recipe.scan_enable_signal]
            + wrapped.exposed_input_ports
            + shell.input_ports
        ):
            if p and p not in in_ports:
                in_ports.append(p)

        out_ports: List[str] = []
        for p in wrapped.exposed_output_ports + shell.output_ports:
            if p and p not in out_ports:
                out_ports.append(p)

        port_lines = [f"  input  wire {p}" for p in in_ports] + [
            f"  output wire {p}" for p in out_ports
        ]
        lines: List[str] = ["`timescale 1ns / 1ps"]
        if wrapped.embedded_core_verilog:
            lines.append(
                f"// === Embedded real gate-level core ({wrapped.core_module_name}) ==="
            )
            lines.append(wrapped.embedded_core_verilog)
            lines.append("")

        lines.extend(
            [
                f"// === DFTWeaver Outer Shell Wrapper around {wrapped.core_module_name} ===",
                f"module {recipe.module_name} (",
                ",\n".join(port_lines),
                ");",
            ]
        )

        all_wires: List[str] = []
        for w in wrapped.internal_wires + shell.internal_wires:
            if w and w not in in_ports and w not in out_ports and w not in all_wires:
                all_wires.append(w)

        for w in all_wires:
            lines.append(f"  wire {w};")

        lines.extend(shell.assign_statements)
        lines.extend(wrapped.instantiation_lines)
        lines.extend(shell.sequential_blocks)
        lines.append("endmodule")
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _emit_verilog(
        recipe: DFTWeaverRecipe,
        core: StitchedCoreResult,
        shell: ShellElaborationFragment,
    ) -> str:
        in_ports: List[str] = []
        for p in (
            [recipe.shift_clock]
            + list(recipe.clock_domains)
            + [recipe.async_reset_signal, recipe.scan_enable_signal]
            + core.primary_inputs
            + shell.input_ports
        ):
            if p and p not in in_ports:
                in_ports.append(p)

        out_ports: List[str] = []
        for p in core.primary_outputs + shell.output_ports:
            if p and p not in out_ports:
                out_ports.append(p)

        port_lines = [f"  input  wire {p}" for p in in_ports] + [
            f"  output wire {p}" for p in out_ports
        ]
        lines: List[str] = [
            "`timescale 1ns / 1ps",
            f"// Auto-generated by DFTWeaver Engine for module {recipe.module_name}",
            f"module {recipe.module_name} (",
            ",\n".join(port_lines),
            ");",
        ]

        all_wires: List[str] = []
        for w in core.internal_wires + shell.internal_wires:
            if w and w not in in_ports and w not in out_ports and w not in all_wires:
                all_wires.append(w)

        for w in all_wires:
            lines.append(f"  wire {w};")

        lines.extend(shell.assign_statements)
        lines.extend(core.combinational_assigns)
        lines.extend(core.lockup_instances)
        lines.extend(core.sequential_blocks)
        lines.extend(shell.sequential_blocks)
        lines.append("endmodule")
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _emit_scandef(recipe: DFTWeaverRecipe, chains: List[WeavedScanChain]) -> str:
        lines: List[str] = [
            "VERSION 5.8 ;",
            f"DESIGN {recipe.module_name} ;",
            f"SCANCHAINS {len(chains)} ;",
        ]
        for ch in chains:
            lines.append(f"- {ch.chain_id}")
            lines.append(f"  + START PIN {ch.scan_in_port}")
            lines.append("  + FLOATING")
            lines.append("  + ORDERED")
            for cell in ch.cells:
                lines.append(f"    {cell.rtl_signal} ( IN SI ) ( OUT Q )")
            lines.append(f"  + STOP PIN {ch.scan_out_port} ;")
        lines.append("END SCANCHAINS")
        lines.append("END DESIGN")
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _emit_tcd(recipe: DFTWeaverRecipe, chains: List[WeavedScanChain]) -> str:
        lines: List[str] = [
            f"# Siemens Tessent Scan Cell Report (.tcd) for {recipe.module_name}",
            "# chain_id  cell_index  instance_path  rtl_signal  clock  scan_en  reset  polarity",
        ]
        for ch in chains:
            for c in ch.cells:
                lines.append(
                    f"{ch.chain_id}  {c.cell_index}  {c.cell_path}  {c.rtl_signal}  "
                    f"{c.clock_domain}  {c.se_signal}  {c.async_reset_signal}  {c.polarity}"
                )
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _build_scan_spec_dict(
        recipe: DFTWeaverRecipe,
        chains: List[WeavedScanChain],
        shell: ShellElaborationFragment,
    ) -> Dict[str, object]:
        spec: Dict[str, object] = {
            "schema_version": "1.0.0",
            "module": recipe.module_name,
            "vendor_tool": recipe.vendor_tool,
            "test_protocol": {
                "shift_clock": recipe.shift_clock,
                "capture_clock": recipe.capture_clock,
                "scan_enable_signal": recipe.scan_enable_signal,
                "scan_enable_active_val": 1,
                "edt_configuration_cycles": int(recipe.spatial_compactor.edt_configuration_cycles),
                "capture_pulse_count": int(recipe.capture_pulse_count),
                "test_mode_constraints": dict(recipe.test_mode_constraints or {}),
            },
            "scan_chains": [ch.to_spec_dict() for ch in chains],
        }

        if recipe.insert_icg_test_bypass and recipe.clock_domains:
            target_dom = recipe.clock_domains[-1]
            spec["clock_gating"] = {
                "gated_clock": f"gclk_{target_dom}",
                "ungated_clock": target_dom,
                "enable": recipe.icg_func_enable_signal,
            }

        if recipe.occ_controllers:
            spec["clock_controllers"] = [
                {
                    "occ_id": occ.occ_id,
                    "profile_id": occ.profile_id,
                    "clock_domain": occ.clock_domain,
                    "fast_clock_net": occ.fast_clock_pin,
                    "slow_clock_net": occ.slow_clock_pin,
                    "scan_enable_net": occ.scan_enable_pin,
                    "clock_out_net": occ.clock_out_net,
                    "expected_capture_pulses": occ.expected_capture_pulses,
                    "condition_signals": list(occ.condition_signals),
                    "use_stateful_fsm": bool(occ.use_stateful_fsm),
                }
                for occ in recipe.occ_controllers
            ]

        comp = recipe.spatial_compactor
        if comp.enabled:
            spec["compression_network"] = {
                "enabled": True,
                "compactor_type": comp.compactor_type,
                "compressor_instance": comp.compressor_instance,
                "head_pipeline_stages": comp.head_pipeline_stages,
                "tail_pipeline_stages": comp.tail_pipeline_stages,
                "decompressor_type": comp.decompressor_type,
                "lfsr_width": int(comp.lfsr_width),
                "lfsr_taps": list(comp.lfsr_taps),
                "decompressor_tap_map": {
                    str(k): list(v) for k, v in (comp.decompressor_tap_map or {}).items()
                },
                "external_channels": [
                    {
                        "ext_channel_id": ec.ext_channel_id,
                        "scan_in_signal": ec.scan_in_signal,
                        "scan_out_signal": ec.scan_out_signal,
                        "internal_chain_taps": list(ec.internal_chain_taps),
                        "mask_enable_signals": dict(ec.mask_enable_signals),
                    }
                    for ec in comp.external_channels
                ],
            }

        fab = recipe.fabric_shell
        if fab.enabled and fab.fabric_type != "NONE":
            spec["fabric_network"] = {
                "enabled": True,
                "fabric_type": fab.fabric_type,
                "bus_clock": fab.bus_clock,
                "bus_width": fab.bus_width,
                "ijtag_sib_select_signals": list(fab.ijtag_sib_select_signals)
                if fab.ijtag_sib_select_signals
                else (["ijtag_sib_sel_0"] if fab.fabric_type == "IEEE_1687_IJTAG" else []),
                "sib_active_signal": "ijtag_sib_active" if fab.fabric_type == "IEEE_1687_IJTAG" else "",
                "ssh_nodes": [
                    {
                        "ssh_id": ssh.ssh_id,
                        "core_instance": ssh.core_instance,
                        "ssh_instance": ssh.ssh_instance,
                        "slot_offset": ssh.slot_offset,
                        "slot_stride": ssh.slot_stride,
                        "packet_rotation_cycles": ssh.packet_rotation_cycles,
                        "virtual_scan_enable": ssh.virtual_scan_enable,
                        "virtual_shift_clock": ssh.virtual_shift_clock,
                        "packet_valid_signal": ssh.packet_valid_signal,
                        "channel_map": dict(ssh.channel_map),
                    }
                    for ssh in fab.ssh_nodes
                ],
            }

        if shell.transform_stack_entries:
            spec["dft_transform_stack"] = list(shell.transform_stack_entries)

        if recipe.known_x_sources:
            spec["known_x_sources"] = list(recipe.known_x_sources)

        return spec
