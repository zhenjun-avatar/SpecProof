#!/usr/bin/env python3
"""
Standalone CLI for Engine 1: `DFTWeaver` (`python -m dft_weaver.cli`).

Weaves multi-chain scan cores and outer DFT shells (OCC, EDT, Pipeline, OPMISR,
IEEE 1500/1687, SSN) and emits a static DFT Handoff Bundle (`<module>.v`,
`<module>.scandef`, `<module>.tcd`, `atpg_scan_spec.json`).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from dft_weaver.exporter import DFTWeaverEngine
from dft_weaver.ir import (
    DFTWeaverRecipe,
    FabricShellConfig,
    OCCControllerConfig,
    RealCoreWrapConfig,
    SSHNodeConfig,
    SpatialCompactorConfig,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="dft-weaver",
        description="Engine 1: Pluggable DFT Hardware Insertion & Handoff Bundle Generator",
    )
    ap.add_argument("--module", default="weaved_dft_top", help="Top-level module name")
    ap.add_argument("--chains", type=int, default=2, help="Number of internal scan chains")
    ap.add_argument("--cells-per-chain", type=int, default=4, help="Scan cells per chain")
    ap.add_argument("--enable-edt", action="store_true", help="Weave EDT spatial compactor shell")
    ap.add_argument("--head-stages", type=int, default=0, help="Head pipeline stages")
    ap.add_argument("--tail-stages", type=int, default=0, help="Tail pipeline stages")
    ap.add_argument("--enable-occ", action="store_true", help="Weave OCC clock burst controller")
    ap.add_argument("--enable-ssn", action="store_true", help="Weave SSN packet TDM fabric shell")
    ap.add_argument("--wrap-netlist", type=Path, default=None, help="Real gate-level core netlist (.v) to wrap")
    ap.add_argument("--wrap-scan-spec", type=Path, default=None, help="Real core atpg_scan_spec.json to wrap")
    ap.add_argument("-o", "--out-dir", type=Path, required=True, help="Output directory for DFT handoff bundle")
    args = ap.parse_args(argv)

    wrap_cfg = None
    if args.wrap_netlist is not None:
        if args.wrap_scan_spec is None:
            ap.error("--wrap-scan-spec is required when --wrap-netlist is specified")
        wrap_cfg = RealCoreWrapConfig(
            core_netlist_path=args.wrap_netlist,
            core_scan_spec_path=args.wrap_scan_spec,
        )

    occs = (
        [
            OCCControllerConfig(
                occ_id="u_occ_0",
                clock_domain="clk_i",
                fast_clock_pin="pll_fast_clk",
                slow_clock_pin="clk_i",
                clock_out_net="occ_clk_out",
                expected_capture_pulses=1,
            )
        ]
        if args.enable_occ
        else []
    )
    comp = SpatialCompactorConfig(
        enabled=bool(args.enable_edt),
        head_pipeline_stages=args.head_stages,
        tail_pipeline_stages=args.tail_stages,
    )
    fab = FabricShellConfig(
        enabled=bool(args.enable_ssn),
        fabric_type="SSN_PACKET_FABRIC" if args.enable_ssn else "NONE",
        ssh_nodes=[SSHNodeConfig(ssh_id="ssh_core0")] if args.enable_ssn else [],
    )
    recipe = DFTWeaverRecipe(
        module_name=args.module,
        num_chains=args.chains,
        cells_per_chain=args.cells_per_chain,
        occ_controllers=occs,
        spatial_compactor=comp,
        fabric_shell=fab,
        real_core_wrap=wrap_cfg,
    )
    bundle = DFTWeaverEngine.weave_and_export(recipe, args.out_dir)
    print(json.dumps(bundle.to_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
