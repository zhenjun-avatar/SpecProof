#!/usr/bin/env bash
# Parameterized OpenTitan IP onboarding skeleton (clone of Case 16 flow).
# Usage: ./flow_skeleton.sh <ip_name>
# Does NOT claim plan§1 PASS until synth→DFT→ATPG→sim artifacts exist under
# artifacts/cross_ip_<ip>_out/.
set -euo pipefail
IP="${1:?usage: flow_skeleton.sh <spi_host|i2c|aes|sram_ctrl|rv_core_ibex>}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TP_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
CASE16_SCRIPTS="${TP_ROOT}/benchmarks/case16_opentitan_uart_atpg/scripts"
# shellcheck disable=SC1091
source "${CASE16_SCRIPTS}/wsl_env.sh"

OUT="${TP_ROOT}/artifacts/cross_ip_${IP}_out"
ONBOARD="${TP_ROOT}/benchmarks/cross_ip_validation/ip_onboarding/${IP}"
mkdir -p "${OUT}" "${ONBOARD}"

echo "[xip-flow] IP=${IP}"
echo "[xip-flow] OT_ROOT=${OT_ROOT}"
echo "[xip-flow] OUT=${OUT}"

if [[ ! -d "${OT_ROOT}/hw/ip/${IP}" && "${IP}" != "rv_core_ibex" ]]; then
  # rv_core_ibex lives under hw/ip/rv_core_ibex
  if [[ ! -d "${OT_ROOT}/hw/ip/${IP}" ]]; then
    echo "[xip-flow] ERROR: OpenTitan IP directory missing: ${OT_ROOT}/hw/ip/${IP}"
    exit 2
  fi
fi

if [[ ! -f "${ONBOARD}/${IP}_synth.core" ]]; then
  echo "[xip-flow] ERROR: missing FuseSoC core ${ONBOARD}/${IP}_synth.core — generate onboarding scaffold first"
  exit 3
fi

echo "[xip-flow] Step A: FuseSoC setup (filelist) — implement after synth.core is validated"
echo "[xip-flow] Step B: Yosys SKY130 synth — clone 02_synth_uart_sky130.sh"
echo "[xip-flow] Step C: OpenROAD scan insert — clone 03/04"
echo "[xip-flow] Step D: Quaigh ATPG — clone 10_run_quaigh_atpg.sh"
echo "[xip-flow] Step E: Icarus scenarios — clone 11_run_atpg_scenarios.sh"
echo "[xip-flow] Step F: TraceProof diagnose — clone 09_diagnose_all.py"
echo "[xip-flow] SCAFFOLD ONLY: no automatic full rebuild in this skeleton."
