#!/usr/bin/env python3
"""Generate synthetic scan-scale fixtures for M6 performance smoke (not real IP)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict


def generate_scale_fixture(
    out_dir: Path,
    *,
    n_cells: int = 10_000,
    n_patterns: int = 2,
    metadata_only: bool = False,
) -> Dict[str, object]:
    """
    Create a synthetic scan_spec (+ optional tiny flog) for budget/slicer soak tests.
    Explicitly labeled synthetic — does NOT satisfy plan §1 real-IP requirements.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    cells = []
    # Keep memory bounded: for huge N store compact ranges in metadata and sample cells only.
    sample_n = min(n_cells, 512 if metadata_only else min(n_cells, 2048))
    for i in range(sample_n):
        cells.append(
            {
                "cell_index": i,
                "cell_path": f"u_core/ff_{i}",
                "rtl_signal": f"q_{i}",
                "clock_domain": "clk",
                "se_signal": "scan_en",
                "async_reset_signal": "rst_n",
                "clock_active_edge": "posedge",
            }
        )
    spec = {
        "schema_version": "1.0.0",
        "module": f"synthetic_scan_{n_cells}",
        "synthetic": True,
        "plan_note": "M6 scale fixture only — not a real synth/scan/ATPG IP",
        "test_protocol": {
            "shift_clock": "clk",
            "capture_clock": "clk",
            "scan_enable_signal": "scan_en",
            "scan_enable_active_val": 1,
            "capture_pulse_count": 1,
        },
        "scan_chains": [
            {
                "chain_id": "chain_0",
                "scan_in_port": "si",
                "scan_out_port": "so",
                "cells": cells,
                "declared_length": n_cells,
            }
        ],
        "scale": {
            "declared_scan_cells": n_cells,
            "materialized_sample_cells": sample_n,
            "n_patterns": n_patterns,
            "metadata_only": metadata_only,
        },
    }
    spec_path = out_dir / "atpg_scan_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    flog_path = out_dir / "synthetic.flog"
    if not metadata_only:
        # A few mismatches near the end of the chain sample
        lines = []
        for pat in range(n_patterns):
            for sc in (0, 1, sample_n // 2, sample_n - 1):
                if sc < 0:
                    continue
                lines.append(
                    f"pattern pattern_{pat}, chain chain_0, shift_cycle {sc}, expected 1, got 0"
                )
        flog_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    meta = {
        "spec_path": str(spec_path),
        "flog_path": str(flog_path) if flog_path.exists() else "",
        "declared_scan_cells": n_cells,
        "materialized_sample_cells": sample_n,
        "synthetic": True,
    }
    (out_dir / "fixture_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--cells", type=int, default=10_000)
    ap.add_argument("--patterns", type=int, default=2)
    ap.add_argument("--metadata-only", action="store_true")
    args = ap.parse_args()
    meta = generate_scale_fixture(
        args.out, n_cells=args.cells, n_patterns=args.patterns, metadata_only=args.metadata_only
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
