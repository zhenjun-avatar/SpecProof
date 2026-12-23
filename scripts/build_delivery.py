#!/usr/bin/env python3
"""
M4 delivery helper: print provenance IDs, optionally build a wheel.

Usage:
  python scripts/build_delivery.py
  python scripts/build_delivery.py --wheel
  python scripts/build_delivery.py --wheel --out dist
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _print_ids() -> dict:
    sys.path.insert(0, str(ROOT))
    from engine.atpg.runtime_provenance import (
        engine_semver,
        load_ruleset_manifest,
        load_runtime_policy,
        resolve_rules_dir,
        ruleset_hash,
        ruleset_version,
    )

    pol = load_runtime_policy()
    man = load_ruleset_manifest()
    info = {
        "project_version": _project_version(),
        "engine_semver": engine_semver(pol),
        "runtime_policy_id": pol.get("policy_id"),
        "ruleset_id": man.get("ruleset_id"),
        "ruleset_version": ruleset_version(),
        "ruleset_hash": ruleset_hash(),
        "rules_dir": str(resolve_rules_dir()),
    }
    print(json.dumps(info, indent=2))
    return info


def _project_version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.strip().startswith("version"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "unknown"


def _build_wheel(out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        str(ROOT),
        "-w",
        str(out),
        "--no-deps",
    ]
    print(f"[build_delivery] {' '.join(cmd)}")
    return int(subprocess.run(cmd, cwd=str(ROOT)).returncode)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="SpecProof M4 delivery helper")
    p.add_argument("--wheel", action="store_true", help="Build wheel into --out")
    p.add_argument("--out", type=Path, default=ROOT / "dist", help="Wheel output dir")
    args = p.parse_args(argv)
    _print_ids()
    if args.wheel:
        return _build_wheel(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
