#!/usr/bin/env bash
# Compile + run U0 scan-chain integrity for cross-IP gate netlist.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"

SIM_DIR="${OUT_DIR}/sim"
DFT_DIR="${OUT_DIR}/dft"
mkdir -p "${SIM_DIR}"

python3 "${SCRIPT_DIR}/gen_ip_scan_tb.py" \
  --netlist "${DFT_DIR}/${IP}_scan_clean.v" \
  --chain-json "${DFT_DIR}/scan_chain.json" \
  --inventory "${DFT_DIR}/control_inventory.json" \
  --spec "${DFT_DIR}/atpg_scan_spec.json" \
  --top "${IP}" \
  --scenario u0_clean \
  --vcd "${SIM_DIR}/u0_clean.vcd" \
  --flog "${SIM_DIR}/u0_clean.flog" \
  --tb "${SIM_DIR}/tb_u0_clean.sv" \
  --drive-plan "${SIM_DIR}/drive_plan.json"

# Step 1a-4: fail-fast before iverilog/vvp when Spec/TB contradict netlist controls.
STAGE=all bash "${SCRIPT_DIR}/run_ip_preflight.sh"

echo "[xip] compiling ${IP} scan U0"
iverilog -g2012 -DFUNCTIONAL -o "${SIM_DIR}/u0_clean.vvp" \
  "${SKY130_PRIM}" \
  "${SKY130_V}" \
  "${DFT_DIR}/${IP}_scan_clean.v" \
  "${SIM_DIR}/tb_u0_clean.sv" 2>&1 | tee "${SIM_DIR}/u0_compile.log"

echo "[xip] running U0 (N from scan_chain.json; may take minutes for multi-k cells)"
vvp "${SIM_DIR}/u0_clean.vvp" 2>&1 | tee "${SIM_DIR}/u0_clean.log"
echo "[xip] flog lines=$(wc -l < "${SIM_DIR}/u0_clean.flog")"
tail -5 "${SIM_DIR}/u0_clean.log"
