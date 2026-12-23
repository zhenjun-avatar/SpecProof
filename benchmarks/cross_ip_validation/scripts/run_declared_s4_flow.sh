#!/usr/bin/env bash
# Declared S4 path (option A): restore gate U0 → 08 U0+U4 → 09 → 10.
# Usage: IP=spi_host bash run_declared_s4_flow.sh
#
# Prefer cross-platform (no WSL env source): 
#   python scripts/run_xip_declared_flow.py --ip "$IP"
# This bash entry remains for Linux/WSL operators who already use xip_wsl_env.sh.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TP="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"
cd "$TP"
export PYTHONPATH="$TP"

: "${IP:?set IP=spi_host|i2c|aes|sram_ctrl}"
OUT_DIR="${OUT_DIR:-$TP/artifacts/cross_ip_${IP}_out}"
export OUT_DIR
MANIFEST="$TP/benchmarks/cross_ip_validation/ip_onboarding/${IP}/scenario_manifest.json"
[[ -f "$MANIFEST" ]] || { echo "missing $MANIFEST"; exit 1; }
[[ -d "$OUT_DIR/dft" ]] || { echo "missing $OUT_DIR/dft"; exit 1; }

mkdir -p "$OUT_DIR/scenarios"
cp "$MANIFEST" "$OUT_DIR/scenarios/scenario_manifest.json"

# Gate U0 is needed for S1/S3. Skip re-sim when already mismatches=0.
if [[ -f "$OUT_DIR/sim/u0_clean.log" ]] && grep -qE 'SCENARIO u0_clean mismatches=0' "$OUT_DIR/sim/u0_clean.log"; then
  echo "[s4] keep existing gate U0 (mismatches=0)"
else
  echo "[s4] restore gate U0 for $IP"
  bash "$SCRIPT_DIR/05_sim_u0_chain.sh"
fi
grep -E 'SCENARIO' "$OUT_DIR/sim/u0_clean.log" || true

for sid in u0_clean u4_stuck_at; do
  echo "[s4] 08 gen+sim $sid"
  python3 "$SCRIPT_DIR/08_sim_declared_scenarios.py" \
    --artifact-root "$OUT_DIR" \
    --manifest "$MANIFEST" \
    --top "$IP" \
    --scenario-id "$sid" \
    --sky130-prim "$SKY130_PRIM" \
    --sky130-v "$SKY130_V" \
    --run-sim
  grep -E 'SCENARIO' "$OUT_DIR/sim/declared_${sid}.log" || true
done

echo "[s4] 09 diagnose"
LIB_ARGS=()
if [[ -f "${SKY130_LIB:-}" ]]; then
  LIB_ARGS=(--liberty "$SKY130_LIB")
fi
SCANDEF=$(ls "$OUT_DIR/dft/"*_scan.scandef 2>/dev/null | head -1 || true)
python3 "$SCRIPT_DIR/09_diagnose_declared_scenarios.py" \
  --artifact-root "$OUT_DIR" \
  --manifest "$MANIFEST" \
  "${LIB_ARGS[@]}" \
  ${SCANDEF:+--scandef "$SCANDEF"} \
  --scan-spec "$OUT_DIR/dft/atpg_scan_spec.json"

echo "[s4] 10 contracts"
python3 "$SCRIPT_DIR/10_refresh_contracts.py" --targets "$IP"
echo "[s4] DONE $IP"
