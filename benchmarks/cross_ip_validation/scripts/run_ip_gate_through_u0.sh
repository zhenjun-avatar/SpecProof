#!/usr/bin/env bash
# Run FuseSoC→Yosys→OpenROAD DFT→sanitize→U0 chain sim for one IP.
# Usage: IP=i2c ./run_ip_gate_through_u0.sh
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IP="${IP:?set IP=spi_host|i2c|aes|sram_ctrl|rv_core_ibex}"
export IP

bash "${SCRIPT_DIR}/01_prepare_ip_filelist.sh"
bash "${SCRIPT_DIR}/02_synth_ip_sky130.sh"
bash "${SCRIPT_DIR}/03_scan_replace.sh"
bash "${SCRIPT_DIR}/04_insert_dft.sh"

# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"
python3 "${SCRIPT_DIR}/sanitize_ip_scan.py" \
  --netlist "${OUT_DIR}/dft/${IP}_scan.v" \
  --out-dir "${OUT_DIR}/dft" \
  --top "${IP}"

# Step 1a-4: early Spec↔netlist preflight (before TB gen / iverilog).
STAGE=spec bash "${SCRIPT_DIR}/run_ip_preflight.sh"

bash "${SCRIPT_DIR}/05_sim_u0_chain.sh"
echo "[xip] ${IP} gate→U0 complete"
