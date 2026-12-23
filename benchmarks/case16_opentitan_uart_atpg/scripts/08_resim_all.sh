#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"
DFT_DIR="${OUT_DIR}/dft"
SIM_DIR="${OUT_DIR}/sim"
python3 "${SCRIPT_DIR}/emit_stil.py" \
  --chain-json "${DFT_DIR}/scan_chain.json" \
  --out "${DFT_DIR}/uart_scan.spf"

run_one() {
  local scen="$1"
  python3 "${SCRIPT_DIR}/gen_scan_tb.py" \
    --chain-json "${DFT_DIR}/scan_chain.json" \
    --scenario "${scen}" \
    --vcd "${SIM_DIR}/${scen}.vcd" \
    --flog "${SIM_DIR}/${scen}.flog" \
    --tb "${SIM_DIR}/tb_${scen}.sv"
  iverilog -g2012 -DFUNCTIONAL -o "${SIM_DIR}/${scen}.vvp" \
    "${SKY130_PRIM}" "${SKY130_V}" \
    "${DFT_DIR}/uart_scan_clean.v" \
    "${SIM_DIR}/tb_${scen}.sv"
  vvp "${SIM_DIR}/${scen}.vvp" | tee "${SIM_DIR}/${scen}.log"
}

for scen in u0_clean u1_reset_during_shift u2_scan_en_drop u3_rx_x_capture u4_stuck_at u5_incomplete; do
  echo "[case16] scenario ${scen}"
  run_one "${scen}"
done
