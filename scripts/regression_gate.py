#!/usr/bin/env python3
"""
TraceProof ATPG regression gate (cross-platform, no WSL required).

Default: pytest -k "atpg or cross_ip" with PYTHONPATH=repo root.
Exit 0 only when the selected suite is green (skips allowed).

Usage:
  python scripts/regression_gate.py
  python scripts/regression_gate.py --k "atpg and not field_scale"
  python scripts/regression_gate.py --quick   # exclude slow field/1m stress
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _run_pytest(expr: str, *, extra: list[str] | None = None) -> int:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        str(ROOT / "tests"),
        "-q",
        "--tb=line",
        "-p",
        "no:cacheprovider",
        "-k",
        expr,
    ]
    if extra:
        cmd.extend(extra)
    print(f"[regression_gate] ROOT={ROOT}")
    print(f"[regression_gate] {' '.join(cmd)}")
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env)
    dt = time.perf_counter() - t0
    print(f"[regression_gate] exit={proc.returncode} wall_s={dt:.1f}")
    return int(proc.returncode)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="TraceProof ATPG regression gate")
    p.add_argument(
        "--k",
        default="atpg or cross_ip",
        help="pytest -k expression (default: atpg or cross_ip)",
    )
    p.add_argument(
        "--quick",
        action="store_true",
        help="Exclude FieldScale / PartitionedSat1M stress tests",
    )
    p.add_argument(
        "--junit",
        type=Path,
        default=None,
        help="Optional JUnit XML path",
    )
    args = p.parse_args(argv)
    expr = args.k
    if args.quick:
        expr = f"({expr}) and not FieldScale and not PartitionedSat1M"
    extra: list[str] = []
    if args.junit:
        args.junit.parent.mkdir(parents=True, exist_ok=True)
        extra.extend([f"--junitxml={args.junit}"])
    return _run_pytest(expr, extra=extra or None)


if __name__ == "__main__":
    raise SystemExit(main())
