#!/usr/bin/env python3
"""Parse Quaigh .pat into patterns.json using quaigh_map.json widths."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pat", type=Path, required=True)
    ap.add_argument("--map", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--note", default="")
    args = ap.parse_args()
    meta = json.loads(args.map.read_text(encoding="utf-8"))
    nbits = int(meta["n_pi"]) + int(meta["n_ff"])
    patterns = []
    for line in args.pat.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("*"):
            continue
        s = re.sub(r"^\d+\s*:\s*", "", s)
        bits = s.split()[0]
        if len(bits) == nbits:
            patterns.append(bits)
    payload = {
        "pattern_count": len(patterns),
        "n_pi": meta["n_pi"],
        "n_ff": meta["n_ff"],
        "patterns": patterns,
        "note": args.note,
    }
    args.out.write_text(json.dumps(payload), encoding="utf-8")
    print(f"parsed {len(patterns)} patterns width={nbits}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
