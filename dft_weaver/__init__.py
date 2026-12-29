"""
Engine 1: `dft_weaver` — Pluggable DFT Hardware Insertion & Handoff Bundle Generator.

Decoupled from `pattern_forge` (Engine 2) and `engine.atpg` (SpecProof Diagnosis).
Produces a static DFT Handoff Bundle (`<module>.v`, `<module>.scandef`, `<module>.tcd`,
`atpg_scan_spec.json`).
"""

from dft_weaver.exporter import DFTWeaverEngine
from dft_weaver.ir import (
    DFTHandoffBundle,
    DFTWeaverRecipe,
    ExternalCompactorChannelConfig,
    FabricShellConfig,
    HardwareMutationSpec,
    OCCControllerConfig,
    RealCoreWrapConfig,
    SpatialCompactorConfig,
    SSHNodeConfig,
    TestPointSpec,
    WeavedScanCell,
    WeavedScanChain,
)
from dft_weaver.netlist_wrapper import RealNetlistCoreAdapter, parse_verilog_top_ports
from dft_weaver.shells import DFTHardwareShellWeaver
from dft_weaver.stitcher import CoreScanStitcher

__all__ = [
    "CoreScanStitcher",
    "DFTHandoffBundle",
    "DFTHardwareShellWeaver",
    "DFTWeaverEngine",
    "DFTWeaverRecipe",
    "ExternalCompactorChannelConfig",
    "FabricShellConfig",
    "HardwareMutationSpec",
    "OCCControllerConfig",
    "RealCoreWrapConfig",
    "RealNetlistCoreAdapter",
    "SSHNodeConfig",
    "SpatialCompactorConfig",
    "TestPointSpec",
    "WeavedScanCell",
    "WeavedScanChain",
    "parse_verilog_top_ports",
]
