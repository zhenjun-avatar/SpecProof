#!/usr/bin/env python3
"""
ATPG scan spec and multi-source input/protocol consistency gate.

  - Input consistency: netlist, Liberty, ScanDEF, VCD, and failure-log coordinates
  - Protocol consistency: expected protocol versus observed waveform when VCD/TB is provided
"""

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

from engine.atpg.intake.spec_validate import validate_spec


def main() -> int:
    p = argparse.ArgumentParser(description="Validate ATPG Scan IR Spec against Netlist, Liberty, ScanDEF, STIL, and VCD")
    p.add_argument("--spec", type=Path, required=True)
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("-f", "--filelist", type=Path, help="Multi-file gate-netlist filelist (.f / .flist)")
    grp.add_argument(
        "--rtl",
        type=Path,
        help="Single gate-level netlist (.v / .vg / .sv). Historical flag name; use -f for a filelist",
    )
    p.add_argument("--liberty", type=Path, default=None)
    p.add_argument("--scandef", type=Path, default=None)
    p.add_argument("--stil", type=Path, default=None)
    p.add_argument("--tcd", type=Path, default=None)
    p.add_argument("--vcd", type=Path, default=None)
    p.add_argument("--flog", type=Path, default=None)
    p.add_argument("--dialect-profile", type=Path, default=None)
    p.add_argument("--golden-vcd", type=Path, default=None)
    p.add_argument("--tb", type=Path, default=None)
    p.add_argument("--golden-tb", type=Path, default=None)
    args = p.parse_args()

    target = args.filelist if args.filelist is not None else args.rtl
    res = validate_spec(
        spec_path=args.spec,
        rtl_or_filelist=target,
        liberty_path=args.liberty,
        scandef_path=args.scandef,
        stil_path=args.stil,
        tcd_path=args.tcd,
        vcd_path=args.vcd,
        flog_path=args.flog,
        dialect_profile_path=args.dialect_profile,
        golden_vcd_path=args.golden_vcd,
        tb_path=args.tb,
        golden_tb_path=args.golden_tb,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
