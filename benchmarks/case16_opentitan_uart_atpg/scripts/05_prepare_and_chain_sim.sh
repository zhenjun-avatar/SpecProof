#!/usr/bin/env bash
# Sanitize scan netlist, extract chain spec, compile SKY130 models, run U0 chain integrity.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"

DFT_DIR="${OUT_DIR}/dft"
SIM_DIR="${OUT_DIR}/sim"
mkdir -p "${SIM_DIR}"

python3 "${SCRIPT_DIR}/sanitize_and_extract_scan.py" \
  --netlist "${DFT_DIR}/uart_scan.v" \
  --out-dir "${DFT_DIR}"

python3 "${SCRIPT_DIR}/gen_scan_tb.py" \
  --chain-json "${DFT_DIR}/scan_chain.json" \
  --scenario u0_clean \
  --vcd "${SIM_DIR}/u0_clean.vcd" \
  --flog "${SIM_DIR}/u0_clean.flog" \
  --tb "${SIM_DIR}/tb_u0_clean.sv"

echo "[case16] compiling SKY130 + UART scan netlist"
iverilog -g2012 -DFUNCTIONAL -o "${SIM_DIR}/u0_clean.vvp" \
  "${SKY130_PRIM}" \
  "${SKY130_V}" \
  "${DFT_DIR}/uart_scan_clean.v" \
  "${SIM_DIR}/tb_u0_clean.sv"

echo "[case16] running U0 chain integrity"
vvp "${SIM_DIR}/u0_clean.vvp" | tee "${SIM_DIR}/u0_clean.log"
echo "[case16] flog:"
cat "${SIM_DIR}/u0_clean.flog"
