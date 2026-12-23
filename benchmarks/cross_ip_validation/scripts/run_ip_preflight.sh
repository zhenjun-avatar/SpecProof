#!/usr/bin/env bash
# Run TraceProof Preflight Gate for one cross-IP artifact set.
# Usage (after sourcing xip_wsl_env.sh):
#   STAGE=spec|all bash run_ip_preflight.sh
# Exit codes mirror engine.atpg.preflight_gate:
#   0 PASS | 2 FAIL (block) | 3 PARTIAL | 1 tool error (block)
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"

STAGE="${STAGE:-all}"
DFT_DIR="${OUT_DIR}/dft"
SIM_DIR="${OUT_DIR}/sim"
REPORT="${DFT_DIR}/preflight_report.json"
NETLIST="${DFT_DIR}/${IP}_scan_clean.v"
SPEC="${DFT_DIR}/atpg_scan_spec.json"
SCANDEF="${DFT_DIR}/${IP}_scan.scandef"
TB="${SIM_DIR}/tb_u0_clean.sv"

if [ ! -f "${NETLIST}" ]; then
  echo "[xip] preflight: netlist missing: ${NETLIST}" >&2
  exit 1
fi

export PYTHONPATH="${TRACEPROOF_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

ARGS=(
  -m engine.atpg.preflight_gate
  --netlist "${NETLIST}"
  --top "${IP}"
  --stage "${STAGE}"
  --semantics-profile "${PREFLIGHT_SEMANTICS_PROFILE:-sky130_hd_v1}"
  --out "${REPORT}"
)

if [ -f "${SPEC}" ]; then
  ARGS+=(--spec "${SPEC}")
fi
if [ -f "${SCANDEF}" ]; then
  ARGS+=(--scandef "${SCANDEF}")
fi
DRIVE_PLAN="${SIM_DIR}/drive_plan.json"
if [ "${STAGE}" != "spec" ] && [ -f "${TB}" ]; then
  ARGS+=(--tb "${TB}")
fi
if [ "${STAGE}" != "spec" ] && [ -f "${DRIVE_PLAN}" ]; then
  ARGS+=(--drive-plan "${DRIVE_PLAN}")
fi

echo "[xip] preflight stage=${STAGE} ip=${IP} → ${REPORT}"
set +e
python3 "${ARGS[@]}"
rc=$?
set -e

case "${rc}" in
  0)
    echo "[xip] preflight PASS"
    exit 0
    ;;
  3)
    # Factory default: PARTIAL does not block U0 (report still records PARTIAL).
    # Set STRICT_PREFLIGHT=1 to treat PARTIAL as blocking.
    echo "[xip] preflight PARTIAL (gate_rc=3) — see ${REPORT}"
    if [ "${STRICT_PREFLIGHT:-0}" = "1" ]; then
      exit 3
    fi
    exit 0
    ;;
  *)
    echo "[xip] preflight FAIL/ERROR (rc=${rc}) — refusing downstream sim. See ${REPORT}" >&2
    if [ -f "${REPORT}" ]; then
      python3 -c "
import json,sys
p=sys.argv[1]
d=json.load(open(p,encoding='utf-8'))
print('  status=', d.get('preflight_status'), 'admissions=', d.get('admission_statuses'))
for c in d.get('checks') or []:
    if c.get('status') in ('FAIL','UNKNOWN','WARN'):
        print(' ', c.get('check_id'), c.get('status'), (c.get('detail') or '')[:120])
" "${REPORT}" || true
    fi
    exit "${rc}"
    ;;
esac
