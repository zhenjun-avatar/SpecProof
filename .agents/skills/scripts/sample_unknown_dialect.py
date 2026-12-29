#!/usr/bin/env python3
"""
Sample customer failure logs / scan reports and verify a dialect profile.

  1. Extracts representative header and error lines from a large `.flog` / `.tcd` file.
  2. Tests the file against built-in dialect catalogs and optional `--dialect-profile` overrides.
  3. Cross-checks parsed `(pattern_id, channel, shift_cycle)` coordinates against `atpg_scan_spec.json`.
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

from engine.atpg.intake.dialect_sample import sample_failure_log


def main() -> int:
    p = argparse.ArgumentParser(description="Sample and deterministically validate failure log dialect profiles")
    p.add_argument("--flog", type=Path, required=True, help="Path to customer failure log (.flog / .diag / .log)")
    p.add_argument("--scan-spec", type=Path, default=None, help="Optional atpg_scan_spec.json for coordinate bounds checking")
    p.add_argument("--dialect-profile", type=Path, default=None, help="Optional custom dialect_profile.json synthesized by LLM")
    p.add_argument("--sample-lines", type=int, default=12, help="Number of representative header lines to sample")
    p.add_argument(
        "--sample-suspicious",
        type=int,
        default=12,
        help="Number of suspicious failure/mismatch lines to sample across the entire log",
    )
    args = p.parse_args()

    out = sample_failure_log(
        args.flog,
        scan_spec=args.scan_spec,
        dialect_profile=args.dialect_profile,
        sample_lines=args.sample_lines,
        sample_suspicious=args.sample_suspicious,
    )
    print(json.dumps(out, indent=2))
    return 0 if out["status"] == "DIALECT_VERIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())
