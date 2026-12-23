#!/usr/bin/env bash
# Blind-test harness: dump never depends on injection site.
# Usage: IP=sram_ctrl bash run_blind_scenarios.sh [--skip-sim] [--skip-diagnose]
#
# Prefer cross-platform:
#   python scripts/run_xip_declared_flow.py --ip "$IP" --blind [--skip-sim] [--skip-diagnose]
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TP="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"
cd "$TP"
export PYTHONPATH="$TP"

: "${IP:?set IP=sram_ctrl|spi_host|i2c|aes}"
OUT_DIR="${OUT_DIR:-$TP/artifacts/cross_ip_${IP}_out}"
export OUT_DIR
MANIFEST="${BLIND_MANIFEST:-$TP/benchmarks/cross_ip_validation/ip_onboarding/${IP}/blind_scenario_manifest.json}"
[[ -f "$MANIFEST" ]] || { echo "missing $MANIFEST"; exit 1; }
[[ -d "$OUT_DIR/dft" ]] || { echo "missing $OUT_DIR/dft"; exit 1; }

SKIP_SIM=0
SKIP_DIAG=0
for a in "$@"; do
  case "$a" in
    --skip-sim) SKIP_SIM=1 ;;
    --skip-diagnose) SKIP_DIAG=1 ;;
  esac
done

mkdir -p "$OUT_DIR/scenarios"
cp "$MANIFEST" "$OUT_DIR/scenarios/blind_scenario_manifest.json"

mapfile -t SIDS < <(python3 - <<PY
import json
from pathlib import Path
man=json.loads(Path(r"$MANIFEST").read_text(encoding="utf-8"))
for s in man.get("scenarios") or []:
    if isinstance(s, dict) and s.get("id"):
        print(s["id"])
PY
)

echo "[blind] scenarios: ${SIDS[*]}"
for sid in "${SIDS[@]}"; do
  echo "[blind] 08 $sid"
  CMD=(
    python3 "$SCRIPT_DIR/08_sim_declared_scenarios.py"
    --artifact-root "$OUT_DIR"
    --manifest "$MANIFEST"
    --top "$IP"
    --scenario-id "$sid"
    --all-scenarios
    --sky130-prim "$SKY130_PRIM"
    --sky130-v "$SKY130_V"
  )
  if [[ "$SKIP_SIM" -eq 0 ]]; then
    CMD+=(--run-sim)
  fi
  "${CMD[@]}"
  TB="$OUT_DIR/sim/tb_declared_${sid}.sv"
  if [[ -f "$TB" ]]; then
    echo "[blind] dumpvars/force preview ($sid):"
    grep -E '\$dumpvars|force dut' "$TB" | head -12 || true
  fi
done

# Static check: HEAD vs MID stuck-at TBs must share identical dumpvars lines
python3 - <<'PY'
from pathlib import Path
import re, sys, os
out = Path(os.environ["OUT_DIR"]) / "sim"
def dump_block(p: Path):
    text = p.read_text(encoding="utf-8", errors="ignore")
    return "\n".join(l for l in text.splitlines() if "$dumpvars" in l)
a, b = out / "tb_declared_b4_stuck_head.sv", out / "tb_declared_b4_stuck_mid.sv"
if a.exists() and b.exists():
    da, db = dump_block(a), dump_block(b)
    if da != db:
        print("[blind] FAIL: dumpvars differ between HEAD and MID (dump leaked injection site)")
        sys.exit(1)
    print("[blind] OK: dumpvars identical for HEAD vs MID (blind)")
else:
    print("[blind] skip dump equality check (TBs missing)")
PY

if [[ "$SKIP_DIAG" -eq 1 ]]; then
  echo "[blind] skip diagnose"
  exit 0
fi

echo "[blind] 09 diagnose"
LIB_ARGS=()
if [[ -f "${SKY130_LIB:-}" ]]; then
  LIB_ARGS=(--liberty "$SKY130_LIB")
fi
SCANDEF=$(ls "$OUT_DIR/dft/"*_scan.scandef 2>/dev/null | head -1 || true)
python3 "$SCRIPT_DIR/09_diagnose_declared_scenarios.py" \
  --artifact-root "$OUT_DIR" \
  --manifest "$MANIFEST" \
  --all-scenarios \
  "${LIB_ARGS[@]}" \
  ${SCANDEF:+--scandef "$SCANDEF"} \
  --scan-spec "$OUT_DIR/dft/atpg_scan_spec.json"

echo "[blind] summary:"
python3 - <<PY
import json
from pathlib import Path
p=Path(r"$OUT_DIR")/"scenarios"/"diagnose_summary.json"
if p.exists():
  d=json.loads(p.read_text(encoding="utf-8"))
  for s in d.get("scenarios") or []:
    print(f"  {s.get('id')}: {s.get('status') or s.get('detail')}")
PY
echo "[blind] DONE $IP"
