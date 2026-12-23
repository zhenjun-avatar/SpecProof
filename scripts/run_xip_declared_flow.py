#!/usr/bin/env python3
"""
Cross-platform Cross-IP declared S4 / blind flow (08 → 09 → 10).

Replaces ad-hoc artifacts/_*.sh and does not source xip_wsl_env.sh.
EDA synth/DFT (01–05) remain Linux/WSL prerequisites; this script only
orchestrates the Python diagnose path after DFT artifacts exist.

Usage:
  python scripts/run_xip_declared_flow.py --ip sram_ctrl
  python scripts/run_xip_declared_flow.py --ip sram_ctrl --blind --skip-sim
  python scripts/run_xip_declared_flow.py --ip aes --scenarios u0_clean,u4_stuck_at
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional


ROOT = Path(__file__).resolve().parents[1]
XIP_SCRIPTS = ROOT / "benchmarks" / "cross_ip_validation" / "scripts"
ONBOARD = ROOT / "benchmarks" / "cross_ip_validation" / "ip_onboarding"


def _load_env_file(path: Optional[Path]) -> None:
    if path is None or not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"env file must be a JSON object: {path}")
    for k, v in data.items():
        if v is None:
            continue
        os.environ.setdefault(str(k), str(v))


def _py(args: List[str]) -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, *args]
    print(f"[xip_flow] {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(ROOT), env=env, check=True)


def _first_scandef(dft: Path) -> Optional[Path]:
    hits = sorted(dft.glob("*_scan.scandef"))
    return hits[0] if hits else None


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Cross-IP declared/blind flow (Python)")
    p.add_argument("--ip", required=True, help="IP id (uart via case16; else spi_host/i2c/aes/sram_ctrl)")
    p.add_argument("--artifact-root", type=Path, default=None)
    p.add_argument("--manifest", type=Path, default=None)
    p.add_argument("--blind", action="store_true", help="Use blind_scenario_manifest + --all-scenarios")
    p.add_argument("--scenarios", default="", help="Comma list; default u0_clean,u4_stuck_at (non-blind)")
    p.add_argument("--skip-sim", action="store_true")
    p.add_argument("--skip-diagnose", action="store_true")
    p.add_argument("--skip-contracts", action="store_true")
    p.add_argument(
        "--env-json",
        type=Path,
        default=ROOT / "benchmarks" / "cross_ip_validation" / "scripts" / "traceproof_env.json",
        help="Optional JSON env (SKY130_PRIM/V/LIB, …); see traceproof_env.example.json",
    )
    args = p.parse_args(argv)

    _load_env_file(args.env_json if args.env_json.exists() else None)
    # Also accept example path when user copied keys into env already.
    example = XIP_SCRIPTS / "traceproof_env.example.json"
    if not args.env_json.exists() and example.exists():
        pass  # keys must come from process env

    ip = args.ip
    out = args.artifact_root or (ROOT / "artifacts" / f"cross_ip_{ip}_out")
    if ip == "uart":
        out = args.artifact_root or (ROOT / "artifacts" / "case16_opentitan_uart_atpg_out")

    if args.blind:
        man = args.manifest or (ONBOARD / ip / "blind_scenario_manifest.json")
    else:
        man = args.manifest or (ONBOARD / ip / "scenario_manifest.json")
    if not man.exists():
        raise SystemExit(f"missing manifest: {man}")
    if not (out / "dft").is_dir():
        raise SystemExit(
            f"missing DFT artifacts under {out / 'dft'} — run Linux/WSL gate 01–05 first"
        )

    scen_dir = out / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    dest_name = "blind_scenario_manifest.json" if args.blind else "scenario_manifest.json"
    shutil.copy2(man, scen_dir / dest_name)

    if args.blind:
        data = json.loads(man.read_text(encoding="utf-8"))
        sids = [s["id"] for s in (data.get("scenarios") or []) if isinstance(s, dict) and s.get("id")]
    elif args.scenarios.strip():
        sids = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    else:
        sids = ["u0_clean", "u4_stuck_at"]

    sky_prim = os.environ.get("SKY130_PRIM") or os.environ.get("TRACEPROOF_SKY130_PRIM") or ""
    sky_v = os.environ.get("SKY130_V") or os.environ.get("TRACEPROOF_SKY130_V") or ""
    sky_lib = os.environ.get("SKY130_LIB") or os.environ.get("TRACEPROOF_SKY130_LIB") or ""

    for sid in sids:
        cmd = [
            str(XIP_SCRIPTS / "08_sim_declared_scenarios.py"),
            "--artifact-root",
            str(out),
            "--manifest",
            str(man),
            "--top",
            ip if ip != "uart" else "uart",
            "--scenario-id",
            sid,
        ]
        if args.blind:
            cmd.append("--all-scenarios")
        if sky_prim:
            cmd.extend(["--sky130-prim", sky_prim])
        if sky_v:
            cmd.extend(["--sky130-v", sky_v])
        if not args.skip_sim:
            cmd.append("--run-sim")
        _py(cmd)

    if args.blind:
        # Dumpvars independence check (HEAD vs MID) when both TBs exist.
        sim = out / "sim"
        a = sim / "tb_declared_b4_stuck_head.sv"
        b = sim / "tb_declared_b4_stuck_mid.sv"
        if a.exists() and b.exists():
            def dump_lines(path: Path) -> str:
                return "\n".join(
                    ln for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if "$dumpvars" in ln
                )
            if dump_lines(a) != dump_lines(b):
                raise SystemExit("[blind] FAIL: dumpvars differ HEAD vs MID")
            print("[blind] OK: dumpvars identical for HEAD vs MID")

    if not args.skip_diagnose:
        cmd = [
            str(XIP_SCRIPTS / "09_diagnose_declared_scenarios.py"),
            "--artifact-root",
            str(out),
            "--manifest",
            str(man),
            "--scan-spec",
            str(out / "dft" / "atpg_scan_spec.json"),
        ]
        if args.blind:
            cmd.append("--all-scenarios")
        if sky_lib and Path(sky_lib).exists():
            cmd.extend(["--liberty", sky_lib])
        scandef = _first_scandef(out / "dft")
        if scandef:
            cmd.extend(["--scandef", str(scandef)])
        _py(cmd)

    if not args.skip_contracts and not args.blind:
        _py([str(XIP_SCRIPTS / "10_refresh_contracts.py"), "--targets", ip])

    print(f"[xip_flow] DONE ip={ip} out={out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
