"""
Core Data Models & Handoff Contracts for Engine 1: `DFTWeaver` (`dft_weaver/ir.py`).

Implements the Five Orthogonal Digital DFT Primitives:
  1. Core Graph Mutation (`CoreMutationConfig`: multi-chain stitching, lockup latches,
     ICG test_en bypass, control/observe test points, X-bounding gates, SRAM collar bypass).
  2. Spatial GF(2) Linear Transform (`SpatialCompactorConfig`: Broadcast / LFSR / Ring
     decompressor, Phase Shifter, Per-Chain X-Masking AND gates, XOR space compactor tree).
  3. Temporal State & Signature Accumulation (`TemporalStageConfig`: Head/Tail pipeline
     stages and optional OPMISR / MISR polynomial signature analyzer).
  4. Clock & Mode Sequencer (`OCCControllerConfig`: slow scan_clk / fast pll_clk glitch-free
     mux, programmable shift condition register, 1..8 pulse burst counter, LOC/LOS control).
  5. Hierarchical Routing & Packet Fabric DAG (`FabricShellConfig`: IEEE 1500 Core Wrapper,
     IEEE 1687 IJTAG SIB network, and Siemens SSN Streaming Scan Host TDM packet bus).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple


@dataclass
class WeavedScanCell:
    cell_index: int
    chain_id: str
    cell_path: str
    rtl_signal: str
    d_input_expr: str
    clock_domain: str = "clk_i"
    clock_active_edge: str = "posedge"
    se_signal: str = "scan_enable_1"
    async_reset_signal: str = "rst_ni"
    async_reset_active_val: int = 0
    polarity: str = "+"
    has_preceding_lockup_latch: bool = False
    is_test_point: bool = False

    def to_spec_dict(self) -> Dict[str, object]:
        out: Dict[str, object] = {
            "cell_index": self.cell_index,
            "cell_path": self.cell_path,
            "rtl_signal": self.rtl_signal,
            "reg_bit": 0,
            "polarity": self.polarity,
            "clock_domain": self.clock_domain,
            "se_signal": self.se_signal,
            "async_reset_signal": self.async_reset_signal,
            "async_reset_active_val": self.async_reset_active_val,
            "has_preceding_lockup_latch": self.has_preceding_lockup_latch,
        }
        if self.d_input_expr:
            out["d_expr_override"] = self.d_input_expr
        return out


@dataclass
class WeavedScanChain:
    chain_id: str
    scan_in_port: str
    scan_out_port: str
    cells: List[WeavedScanCell] = field(default_factory=list)
    is_internal_compressed_chain: bool = False
    core_id: str = "u_core"

    def to_spec_dict(self) -> Dict[str, object]:
        return {
            "chain_id": self.chain_id,
            "scan_in_port": self.scan_in_port,
            "scan_out_port": self.scan_out_port,
            "is_internal_compressed_chain": self.is_internal_compressed_chain,
            "cells": [c.to_spec_dict() for c in self.cells],
        }


@dataclass
class TestPointSpec:
    __test__ = False
    tp_id: str
    kind: str  # "CONTROL_0" | "CONTROL_1" | "OBSERVE" | "X_BOUND"
    target_signal: str
    enable_signal: str = "tp_en"
    clock_domain: str = "clk_i"


@dataclass
class OCCControllerConfig:
    occ_id: str = "u_occ_0"
    profile_id: str = "SIEMENS_TESSENT_OCC"
    clock_domain: str = "clk_i"
    fast_clock_pin: str = "pll_fast_clk"
    slow_clock_pin: str = "ate_scan_clk"
    scan_enable_pin: str = "scan_enable_1"
    clock_out_net: str = "occ_clk_out"
    expected_capture_pulses: int = 1
    condition_signals: List[str] = field(default_factory=lambda: ["occ_cond_en"])
    at_speed_mode: str = "LOC"  # "LOC" | "LOS"
    use_stateful_fsm: bool = False  # True emits synchronizer + pulse counter + glitch-free latch


@dataclass
class ExternalCompactorChannelConfig:
    ext_channel_id: str
    scan_in_signal: str
    scan_out_signal: str
    internal_chain_taps: List[str]
    mask_enable_signals: Dict[str, str] = field(default_factory=dict)


@dataclass
class SpatialCompactorConfig:
    enabled: bool = False
    compactor_type: str = "TESSENT_EDT_MASKED_XOR"  # "XOR_SPACE_COMPACTOR" | "TESSENT_EDT_MASKED_XOR" | "OPMISR"
    decompressor_type: str = "BROADCAST"  # "BROADCAST" | "LFSR_PHASE_SHIFTER" | "RING_GENERATOR"
    compressor_instance: str = "u_edt_compactor"
    head_pipeline_stages: int = 0
    tail_pipeline_stages: int = 0
    edt_configuration_cycles: int = 0
    lfsr_width: int = 4
    lfsr_taps: List[int] = field(default_factory=lambda: [0, 3])
    # Maps internal_chain_id -> list of external channel indices or LFSR state bit indices driving its SI
    decompressor_tap_map: Dict[str, List[int]] = field(default_factory=dict)
    external_channels: List[ExternalCompactorChannelConfig] = field(default_factory=list)
    misr_feedback_poly: List[int] = field(default_factory=lambda: [1, 0, 1, 1])


@dataclass
class SSHNodeConfig:
    ssh_id: str = "ssh_core0"
    core_instance: str = "u_core"
    ssh_instance: str = "u_ssh_0"
    slot_offset: int = 0
    slot_stride: int = 1
    packet_rotation_cycles: int = 0
    virtual_scan_enable: str = "ssh_virt_se"
    virtual_shift_clock: str = "ssh_virt_clk"
    packet_valid_signal: str = "ssh_pkt_valid"
    channel_map: Dict[str, str] = field(default_factory=dict)


@dataclass
class FabricShellConfig:
    enabled: bool = False
    fabric_type: str = "NONE"  # "SSN_PACKET_FABRIC" | "IEEE_1500_WRAPPER" | "IEEE_1687_IJTAG" | "NONE"
    bus_clock: str = "ssn_bus_clk"
    bus_width: int = 2
    ssh_nodes: List[SSHNodeConfig] = field(default_factory=list)
    wrapper_instruction_signal: str = "wir_intest_en"
    wrapper_transfer_signal: str = "wr_transfer_dr"
    ijtag_sib_select_signals: List[str] = field(default_factory=list)
    use_stateful_fabric: bool = False  # True emits WIR/WBY shift-update regs or SSN TDM bus datapath


@dataclass
class HardwareMutationSpec:
    """
    Optional hardware-level DFT defect injected directly into the emitted netlist
    (without requiring testbench `$force` statements).
    """

    mutation_id: str
    kind: str
    # Supported kinds:
    # - "CHAIN_CELL_STUCK_AT" (ties a scan cell SI or Q to 0/1)
    # - "CHAIN_CELL_SLOW_TO_RISE" (shift-healthy; capture cannot make a 0->1 rise)
    # - "CHAIN_CELL_SLOW_TO_FALL" (shift-healthy; capture cannot make a 1->0 fall)
    # - "CHAIN_D_CONE_STUCK_AT" (shift-healthy; combinational D wire stuck, flop still captures D)
    # - "TEST_POINT_ENABLE_STUCK" (CONTROL_0/1 enable stuck asserted, clamping D)
    # - "MISSING_LOCKUP_LATCH" (bypasses cross-domain lockup latch)
    # - "ICG_MISSING_TEST_ENABLE" (disconnects SE from gated clock enable)
    # - "OCC_PULSE_TRUNCATION" (suppresses OCC fast capture clock pulse)
    # - "EDT_XOR_TAP_STUCK" (corrupts an internal chain tap into the compactor)
    # - "WRAPPER_1500_BYPASS_STUCK" (forces WIR instruction out of INTEST)
    # - "SSN_PACKET_VALID_DROP" (drops SSH packet_valid_signal)
    target_chain_id: str = ""
    target_cell_index: int = 0
    stuck_value: int = 0
    target_occ_id: str = ""
    target_ssh_id: str = ""


@dataclass
class RealCoreWrapConfig:
    """
    Configuration for wrapping a real gate-level core netlist (e.g. OpenTitan +
    Yosys/SKY130 + OpenROAD `*_scan_clean.v` + `atpg_scan_spec.json`) inside
    `DFTWeaver`'s outer DFT hardware shells (OCC / EDT / Pipeline / 1500 / SSN).
    """

    core_netlist_path: Path
    core_scan_spec_path: Path
    core_scandef_path: Optional[Path] = None
    core_instance_name: str = "u_core"
    embed_core_netlist: bool = True
    tie_off_unused_inputs: bool = True


@dataclass
class DFTWeaverRecipe:
    """Declarative recipe driving Engine 1 (`DFTWeaver`)."""

    module_name: str = "weaved_dft_top"
    vendor_tool: str = "Siemens_Tessent_EDT"
    num_chains: int = 2
    cells_per_chain: int = 4
    chain_lengths: List[int] = field(default_factory=list)  # Optional unbalanced per-chain lengths
    inverted_cells: List[Tuple[int, int]] = field(default_factory=list)  # Optional (chain_idx, cell_idx) Q_N polarity="-"
    clock_domains: List[str] = field(default_factory=lambda: ["clk_i"])
    shift_clock: str = "clk_i"
    capture_clock: str = "clk_i"
    scan_enable_signal: str = "scan_enable_1"
    async_reset_signal: str = "rst_ni"
    async_reset_active_val: int = 0
    capture_pulse_count: int = 1
    insert_cross_domain_lockup: bool = True
    insert_icg_test_bypass: bool = False
    icg_func_enable_signal: str = "icg_func_en"
    known_x_sources: List[Dict[str, str]] = field(default_factory=list)
    test_points: List[TestPointSpec] = field(default_factory=list)
    occ_controllers: List[OCCControllerConfig] = field(default_factory=list)
    spatial_compactor: SpatialCompactorConfig = field(default_factory=SpatialCompactorConfig)
    fabric_shell: FabricShellConfig = field(default_factory=FabricShellConfig)
    hardware_mutations: List[HardwareMutationSpec] = field(default_factory=list)
    test_mode_constraints: Dict[str, int] = field(default_factory=dict)
    real_core_wrap: Optional[RealCoreWrapConfig] = None


@dataclass
class DFTHandoffBundle:
    """
    Immutable static handoff contract produced by Engine 1 (`DFTWeaver`)
    and consumed by Engine 2 (`PatternForge`) and `SpecProof`.
    """

    module_name: str
    netlist_path: Path
    scan_spec_path: Path
    scandef_path: Path
    tcd_path: Path
    scan_chains: List[WeavedScanChain]
    scan_spec_dict: Dict[str, object]
    injected_mutations: List[HardwareMutationSpec] = field(default_factory=list)
    core_module_name: str = ""
    is_real_gate_core: bool = False

    def to_dict(self) -> Dict[str, object]:
        return {
            "module_name": self.module_name,
            "core_module_name": self.core_module_name,
            "is_real_gate_core": self.is_real_gate_core,
            "netlist_path": str(self.netlist_path),
            "scan_spec_path": str(self.scan_spec_path),
            "scandef_path": str(self.scandef_path),
            "tcd_path": str(self.tcd_path),
            "num_chains": len(self.scan_chains),
            "total_scan_cells": sum(len(ch.cells) for ch in self.scan_chains),
            "injected_mutations": [m.__dict__ for m in self.injected_mutations],
        }
