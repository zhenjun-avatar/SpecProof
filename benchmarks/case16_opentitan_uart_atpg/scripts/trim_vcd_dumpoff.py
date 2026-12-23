#!/usr/bin/env python3
"""Drop the Icarus $dumpoff all-X tail so TraceProof does not treat it as a capture cycle."""
from __future__ import annotations

import argparse
from pathlib import Path


def trim_vcd(path: Path) -> bool:
    data = path.read_bytes()
    marker = b"\n$dumpoff"
    idx = data.rfind(marker)
    if idx < 0:
        return False
    path.write_bytes(data[: idx + 1])
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("vcd", nargs="+", type=Path)
    args = ap.parse_args()
    rc = 0
    for path in args.vcd:
        if not path.exists():
            print(f"missing {path}")
            rc = 1
            continue
        changed = trim_vcd(path)
        print(f"{'trimmed' if changed else 'unchanged'} {path}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
