#!/usr/bin/env python3
"""Flow step 10: refresh four-type acceptance contracts (S4 option A)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.acceptance_contract import AcceptanceContractEvaluator  # noqa: E402

POLICY = ROOT / "benchmarks" / "cross_ip_validation" / "acceptance_policy.json"
OUT = ROOT / "artifacts" / "cross_ip_validation_out" / "contracts"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--targets",
        nargs="+",
        default=["uart", "spi_host", "i2c", "aes", "sram_ctrl"],
    )
    args = ap.parse_args()
    ev = AcceptanceContractEvaluator.from_paths(POLICY, root=ROOT)
    matrix = json.loads(
        (ROOT / "benchmarks" / "cross_ip_validation" / "matrix.json").read_text(encoding="utf-8")
    )
    catalog = {e["id"]: e for e in (matrix.get("ip_catalog") or []) if e.get("id")}
    OUT.mkdir(parents=True, exist_ok=True)
    for tid in args.targets:
        rep = ev.evaluate_target(tid, catalog_entry=catalog.get(tid))
        path = ev.write_target_report(rep, OUT)
        print(
            f"[10] {tid}: gate_bar={rep.bars['gate_bar']} full_bar={rep.bars['full_bar']} "
            f"S4={rep.success_types['S4_ROOT_CAUSE'].status} -> {path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
