#!/usr/bin/env python3
"""
Flow 08: For each counts_toward_s4 scenario — generate TB (07) then optional iverilog/vvp.

Usage (WSL with PDK env):
  python 08_sim_declared_scenarios.py \\
    --artifact-root artifacts/case16_opentitan_uart_atpg_out \\
    --manifest benchmarks/case16_opentitan_uart_atpg/scenario_manifest.json \\
    --top uart --sky130-prim ... --sky130-v ... --run-sim

Without --run-sim: only generate TB + resolve JSON (Windows-safe).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
GEN = Path(__file__).resolve().parent / "gen_declared_scenario_tb.py"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--artifact-root", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--top", required=True)
    ap.add_argument("--sky130-prim", type=Path, default=None)
    ap.add_argument("--sky130-v", type=Path, default=None)
    ap.add_argument("--run-sim", action="store_true")
    ap.add_argument("--scenario-id", action="append", default=None)
    ap.add_argument(
        "--all-scenarios",
        action="store_true",
        help="Include scenarios with counts_toward_s4=false (blind-test manifests).",
    )
    args = ap.parse_args()

    art = args.artifact_root.resolve()
    dft = art / "dft"
    sim = art / "sim"
    sim.mkdir(parents=True, exist_ok=True)
    man = json.loads(args.manifest.read_text(encoding="utf-8"))
    scenarios = [
        s
        for s in (man.get("scenarios") or [])
        if isinstance(s, dict)
        and (args.all_scenarios or args.scenario_id or s.get("counts_toward_s4", True))
    ]
    if args.scenario_id:
        want = set(args.scenario_id)
        scenarios = [s for s in scenarios if s.get("id") in want]

    nets = sorted(dft.glob("*_scan_clean.v"))
    if not nets:
        raise SystemExit(f"no *_scan_clean.v under {dft}")
    netlist = nets[0]
    inv = dft / "control_inventory.json"
    chain = dft / "scan_chain.json"
    spec = dft / "atpg_scan_spec.json"

    summary = []
    for sc in scenarios:
        sid = str(sc["id"])
        # Do not clobber Case16 legacy tb_*.sv / VCD goldens — write declared_* artifacts.
        tb = sim / f"tb_declared_{sid}.sv"
        vcd = sim / f"declared_{sid}.vcd"
        flog = sim / f"declared_{sid}.flog"
        resolve = sim / f"resolve_{sid}.json"
        cmd = [
            sys.executable,
            str(GEN),
            "--netlist",
            str(netlist),
            "--spec",
            str(spec),
            "--manifest",
            str(args.manifest),
            "--scenario-id",
            sid,
            "--top",
            args.top,
            "--vcd",
            str(vcd),
            "--flog",
            str(flog),
            "--tb",
            str(tb),
            "--resolve-out",
            str(resolve),
        ]
        if inv.exists():
            cmd += ["--inventory", str(inv)]
        if chain.exists():
            cmd += ["--chain-json", str(chain)]
        print(f"[08] gen {sid}", flush=True)
        subprocess.check_call(cmd)
        row = {"id": sid, "tb": str(tb).replace("\\", "/"), "resolve": str(resolve).replace("\\", "/")}
        if args.run_sim:
            if not args.sky130_prim or not args.sky130_v:
                raise SystemExit("--run-sim requires --sky130-prim and --sky130-v")
            if not shutil.which("iverilog") or not shutil.which("vvp"):
                raise SystemExit("iverilog/vvp not on PATH")
            # Never clobber gate-bar sim/{sid}.vvp|.log (e.g. u0_clean.*)
            vvp = sim / f"declared_{sid}.vvp"
            print(f"[08] iverilog {sid}", flush=True)
            subprocess.check_call(
                [
                    "iverilog",
                    "-g2012",
                    "-DFUNCTIONAL",
                    "-o",
                    str(vvp),
                    str(args.sky130_prim),
                    str(args.sky130_v),
                    str(netlist),
                    str(tb),
                ]
            )
            log = sim / f"declared_{sid}.log"
            print(f"[08] vvp {sid}", flush=True)
            with log.open("w", encoding="utf-8") as fd:
                subprocess.check_call(["vvp", str(vvp)], stdout=fd, stderr=subprocess.STDOUT)
            row["log"] = str(log).replace("\\", "/")
            tail = log.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[-2:]
            print("   ", tail, flush=True)
        summary.append(row)

    out = sim / "declared_scenarios_summary.json"
    out.write_text(
        json.dumps({"manifest": str(args.manifest).replace("\\", "/"), "scenarios": summary}, indent=2),
        encoding="utf-8",
    )
    print(f"[08] wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
