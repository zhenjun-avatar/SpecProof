#!/usr/bin/env bash
# Apply Quaigh ATPG patterns to the UART scan netlist for U0-U5.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"

DFT_DIR="${OUT_DIR}/dft"
ATPG_DIR="${OUT_DIR}/atpg"
SIM_DIR="${OUT_DIR}/sim"
mkdir -p "${SIM_DIR}"
MAX_PATTERNS="${MAX_PATTERNS:-32}"

python3 "${SCRIPT_DIR}/emit_stil.py" \
  --chain-json "${DFT_DIR}/scan_chain.json" \
  --out "${DFT_DIR}/uart_scan.spf"
cp -f "${SKY130_LIB}" "${OUT_DIR}/sky130_fd_sc_hd__tt_025C_1v80.lib"

run_one() {
  local scen="$1"
  python3 "${SCRIPT_DIR}/gen_atpg_tb.py" \
    --patterns "${ATPG_DIR}/patterns.json" \
    --map "${ATPG_DIR}/quaigh_map.json" \
    --scenario "${scen}" \
    --vcd "${SIM_DIR}/${scen}.vcd" \
    --flog "${SIM_DIR}/${scen}.flog" \
    --tb "${SIM_DIR}/tb_${scen}.sv" \
    --max-patterns "${MAX_PATTERNS}" \
    --dump-pattern 0 \
    --golden "${SIM_DIR}/u0_clean.unload"
  iverilog -g2012 -DFUNCTIONAL -o "${SIM_DIR}/${scen}.vvp" \
    "${SKY130_PRIM}" "${SKY130_V}" \
    "${DFT_DIR}/uart_scan_clean.v" \
    "${SIM_DIR}/tb_${scen}.sv"
  vvp "${SIM_DIR}/${scen}.vvp" | tee "${SIM_DIR}/${scen}.log"
  python3 "${SCRIPT_DIR}/trim_vcd_dumpoff.py" "${SIM_DIR}/${scen}.vcd"
  echo "----- ${scen} flog -----"
  head -n 20 "${SIM_DIR}/${scen}.flog" || true
}

# U0 writes the golden unload stream used by the fault scenarios.
python3 "${SCRIPT_DIR}/gen_atpg_tb.py" \
  --patterns "${ATPG_DIR}/patterns.json" \
  --map "${ATPG_DIR}/quaigh_map.json" \
  --scenario u0_clean \
  --vcd "${SIM_DIR}/u0_clean.vcd" \
  --flog "${SIM_DIR}/u0_clean.flog" \
  --tb "${SIM_DIR}/tb_u0_clean.sv" \
  --max-patterns "${MAX_PATTERNS}" \
  --dump-pattern 0 \
  --write-golden "${SIM_DIR}/u0_clean.unload"
iverilog -g2012 -DFUNCTIONAL -o "${SIM_DIR}/u0_clean.vvp" \
  "${SKY130_PRIM}" "${SKY130_V}" \
  "${DFT_DIR}/uart_scan_clean.v" \
  "${SIM_DIR}/tb_u0_clean.sv"
vvp "${SIM_DIR}/u0_clean.vvp" | tee "${SIM_DIR}/u0_clean.log"
python3 "${SCRIPT_DIR}/trim_vcd_dumpoff.py" "${SIM_DIR}/u0_clean.vcd"

for scen in u1_reset_during_shift u2_scan_en_drop u3_rx_x_capture u4_stuck_at u5_incomplete; do
  echo "[case16] scenario ${scen}"
  run_one "${scen}"
done
