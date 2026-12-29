#!/usr/bin/env python3
"""Inspect netlist scan-chain topology and emit a canonical scan spec."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from _bootstrap import ensure_specproof_importable

ensure_specproof_importable()

from engine.atpg.scan_topology_extractor import ScanTopologyExtractor


def main() -> int:
    p = argparse.ArgumentParser(description="Extract scan chain topology and EDT compactors from netlist")
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("-f", "--filelist", type=Path, help="Multi-file gate-netlist filelist (.f / .flist)")
    grp.add_argument(
        "--rtl",
        type=Path,
        help="Single gate-level netlist (.v / .vg / .sv). Historical flag name; use -f for a filelist",
    )
    p.add_argument("--stil", type=Path, default=None)
    p.add_argument("--scandef", type=Path, default=None)
    p.add_argument("--tcd", type=Path, default=None)
    p.add_argument("--liberty", type=Path, default=None)
    p.add_argument("--dialect-profile", type=Path, default=None)
    p.add_argument("--cell-semantics-profile", type=str, default=None)
    p.add_argument("--cell-semantics-catalog", type=Path, default=None)
    p.add_argument("-o", "--output", type=Path, required=True)
    args = p.parse_args()

    target = args.filelist if args.filelist is not None else args.rtl
    ir, parsed = ScanTopologyExtractor.extract_from_netlist(
        verilog_or_filelist=target,
        stil_path=args.stil,
        scandef_path=args.scandef,
        tcd_report_path=args.tcd,
        output_spec_path=args.output,
        liberty_path=args.liberty,
        dialect_profile_path=args.dialect_profile,
        cell_semantics_profile=args.cell_semantics_profile,
        cell_semantics_catalog_path=args.cell_semantics_catalog,
    )
    summary = {
        "status": "OK",
        "module": parsed.module_name,
        "shift_clock": ir.shift_clock,
        "capture_clock": ir.capture_clock,
        "scan_enable_signal": ir.scan_enable_signal,
        "scan_enable_active_val": ir.scan_enable_active_val,
        "capture_pulse_count": ir.protocol_ir.capture_pulse_count,
        "scan_chains_count": len(ir.scan_chains),
        "total_scan_cells": sum(len(c.cells) for c in ir.scan_chains.values()),
        "compression_enabled": bool(ir.compression_network.get("enabled")),
        "known_x_sources": ir.known_x_sources,
        "output_spec_path": str(args.output),
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
