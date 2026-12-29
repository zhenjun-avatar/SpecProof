#!/usr/bin/env python3
"""
Standalone CLI for Engine 2: `PatternForge` (`python -m pattern_forge.cli`).

Reads any compliant DFT Handoff Bundle (`<module>.v` + `atpg_scan_spec.json`),
solves K-Frame ATPG test cubes, lifts them through the outer DFT shell stack
via GF(2) state-space algebra, emits synchronized STIL/WGL/TB artifacts, and
verifies algebraic round-trip identity & U0 golden simulation.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pattern_forge.ir import DynamicFaultStimulusSpec
from pattern_forge.verifier import PatternForgeEngine


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="pattern-forge",
        description="Engine 2: Standalone ATPG Pattern Generator, GF(2) Lifter & SSOT Multi-Format Compiler",
    )
    ap.add_argument("--rtl", type=Path, required=True, help="Path to DFT gate/RTL netlist (.v)")
    ap.add_argument("--scan-spec", type=Path, required=True, help="Path to atpg_scan_spec.json handoff contract")
    ap.add_argument("--time-frames", type=int, default=1, choices=[1, 2], help="K=1 Stuck-at or K=2 At-Speed LOC")
    ap.add_argument("--dialect", default="synopsys_tmax_vcs_flog", help="Target failure log dialect profile ID")
    ap.add_argument("--waveform-format", default="vcd", choices=["vcd", "fst"], help="Waveform dump format (vcd or fst)")
    ap.add_argument("--no-sim", action="store_true", help="Skip Icarus Verilog simulation")
    ap.add_argument("-o", "--out-dir", type=Path, required=True, help="Output directory for STIL/WGL/TB/VCD/flog")
    args = ap.parse_args(argv)

    art = PatternForgeEngine.generate_and_compile(
        netlist_path=args.rtl,
        scan_spec_path=args.scan_spec,
        out_dir=args.out_dir,
        time_frames=args.time_frames,
        stimulus_fault=DynamicFaultStimulusSpec(
            scenario_id="u0_clean",
            flog_dialect_profile=args.dialect,
            waveform_format=args.waveform_format,
        ),
        run_simulation=(not args.no_sim),
    )
    print(
        json.dumps(
            {
                "stil_path": str(art.stil_path),
                "wgl_path": str(art.wgl_path),
                "tb_path": str(art.tb_path),
                "vcd_path": str(art.vcd_path) if art.vcd_path else None,
                "fst_path": str(art.fst_path) if art.fst_path else None,
                "flog_path": str(art.flog_path) if art.flog_path else None,
                "algebraic_roundtrip_passed": art.algebraic_roundtrip_passed,
                "golden_u0_mismatches": art.golden_u0_mismatches,
                "atpg_coverage": (
                    {
                        "total_faults": art.atpg_coverage.total_faults,
                        "detected_faults": art.atpg_coverage.detected_faults,
                        "untestable_faults": art.atpg_coverage.untestable_faults,
                        "fault_coverage_ratio": art.atpg_coverage.fault_coverage_ratio,
                    }
                    if art.atpg_coverage is not None
                    else None
                ),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
