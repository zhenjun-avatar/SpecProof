#!/usr/bin/env bash
# Flow 08: generate + iverilog/vvp each counts_toward_s4 scenario from scenario_manifest.
# Usage:
#   ARTIFACT_ROOT=... MANIFEST=... TOP=uart SKY130_PRIM=... SKY130_V=... bash 08_sim_declared_scenarios.sh
# Or source xip_wsl_env.sh and set IP=... for Cross-IP outs.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -f "${SCRIPT_DIR}/xip_wsl_env.sh" && -n "${IP:-}" ]]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/xip_wsl_env.sh"
  ARTIFACT_ROOT="${ARTIFACT_ROOT:-${OUT_DIR}}"
  TOP="${TOP:-${IP}}"
fi

ARTIFACT_ROOT="${ARTIFACT_ROOT:?set ARTIFACT_ROOT or IP}"
TOP="${TOP:?set TOP or IP}"
MANIFEST="${MANIFEST:-${ARTIFACT_ROOT}/scenarios/scenario_manifest.json}"
if [[ ! -f "${MANIFEST}" ]]; then
  # Fall back to TraceProof benchmarks templates
  TP="${TRACEPROOF_ROOT:-$(cd "${SCRIPT_DIR}/../../.." && pwd)}"
  if [[ -f "${TP}/benchmarks/case16_opentitan_uart_atpg/scenario_manifest.json" && "${TOP}" == "uart" ]]; then
    MANIFEST="${TP}/benchmarks/case16_opentitan_uart_atpg/scenario_manifest.json"
  elif [[ -f "${TP}/benchmarks/cross_ip_validation/ip_onboarding/${TOP}/scenario_manifest.json" ]]; then
    MANIFEST="${TP}/benchmarks/cross_ip_validation/ip_onboarding/${TOP}/scenario_manifest.json"
  fi
fi
[[ -f "${MANIFEST}" ]] || { echo "missing scenario_manifest: ${MANIFEST}"; exit 2; }

DFT="${ARTIFACT_ROOT}/dft"
SIM="${ARTIFACT_ROOT}/sim"
mkdir -p "${SIM}"

NETLIST="$(ls "${DFT}"/*_scan_clean.v | head -n 1)"
SPEC="${DFT}/atpg_scan_spec.json"
INV="${DFT}/control_inventory.json"
CHAIN="${DFT}/scan_chain.json"
SKY130_PRIM="${SKY130_PRIM:?}"
SKY130_V="${SKY130_V:?}"

python3 - <<PY
import json, subprocess, sys
from pathlib import Path
man = json.loads(Path(${MANIFEST@Q}).read_text(encoding="utf-8"))
scenarios = [s for s in man.get("scenarios") or [] if s.get("counts_toward_s4", True)]
script = Path(${SCRIPT_DIR@Q}) / "gen_declared_scenario_tb.py"
art = Path(${ARTIFACT_ROOT@Q})
dft = Path(${DFT@Q})
sim = Path(${SIM@Q})
netlist = Path(${NETLIST@Q})
inv = Path(${INV@Q})
for sc in scenarios:
    sid = sc["id"]
    tb = sim / f"tb_{sid}.sv"
    vcd = sim / f"{sid}.vcd"
    flog = sim / f"{sid}.flog"
    resolve = sim / f"resolve_{sid}.json"
    cmd = [
        sys.executable, str(script),
        "--netlist", str(netlist),
        "--spec", str(dft / "atpg_scan_spec.json"),
        "--manifest", str(Path(${MANIFEST@Q})),
        "--scenario-id", sid,
        "--top", ${TOP@Q},
        "--vcd", str(vcd),
        "--flog", str(flog),
        "--tb", str(tb),
        "--resolve-out", str(resolve),
    ]
    if inv.exists():
        cmd += ["--inventory", str(inv)]
    if Path(${CHAIN@Q}).exists():
        cmd += ["--chain-json", str(Path(${CHAIN@Q}))]
    print("[08] gen", sid, flush=True)
    subprocess.check_call(cmd)
    vvp = sim / f"{sid}.vvp"
    print("[08] iverilog", sid, flush=True)
    subprocess.check_call([
        "iverilog", "-g2012", "-DFUNCTIONAL",
        "-o", str(vvp),
        ${SKY130_PRIM@Q}, ${SKY130_V@Q},
        str(netlist), str(tb),
    ])
    print("[08] vvp", sid, flush=True)
    log = sim / f"{sid}.log"
    with log.open("w", encoding="utf-8") as fd:
        subprocess.check_call(["vvp", str(vvp)], stdout=fd, stderr=subprocess.STDOUT)
    print(log.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[-3:], flush=True)
print("[08] done", len(scenarios), "scenarios")
PY
