#!/usr/bin/env bash
# Synthesize OpenTitan IP (FuseSoC filelist) to a flattened SKY130 gate netlist.
# Usage: IP=spi_host ./02_synth_ip_sky130.sh
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"

EDALIZE_DIR="$(find "${OUT_DIR}/fusesoc_${IP}" -type d -name "default-icarus" 2>/dev/null | head -n 1 || true)"
if [ -z "${EDALIZE_DIR}" ] || [ ! -d "${EDALIZE_DIR}" ]; then
  echo "[xip] missing FuseSoC edalize dir under ${OUT_DIR}/fusesoc_${IP}" >&2
  exit 1
fi
SCR="$(find "${EDALIZE_DIR}" -maxdepth 1 -name '*.scr' | head -n 1)"
if [ -z "${SCR}" ] || [ ! -f "${SCR}" ]; then
  echo "[xip] missing FuseSoC scr in ${EDALIZE_DIR}" >&2
  exit 1
fi

SYNTH_DIR="${OUT_DIR}/synth"
mkdir -p "${SYNTH_DIR}"

SLANG_ARGS=()
FILES=()
while IFS= read -r line || [ -n "${line}" ]; do
  line="${line//$'\r'/}"
  [ -z "${line}" ] && continue
  if [[ "${line}" == +incdir+* ]]; then
    SLANG_ARGS+=("-I" "${EDALIZE_DIR}/${line#+incdir+}")
  elif [[ "${line}" == +define+* ]]; then
    SLANG_ARGS+=("-D" "${line#+define+}")
  else
    if [[ "${line}" = /* ]]; then
      FILES+=("${line}")
    else
      FILES+=("${EDALIZE_DIR}/${line}")
    fi
  fi
done < "${SCR}"

# Step 4: MEMORY_BLACKBOX=1 keeps prim_ram* as blackboxes (no generic RAM → scan-cell explosion).
MEMORY_BLACKBOX="${MEMORY_BLACKBOX:-0}"
MEMORY_BLACKBOX_MARK="${SYNTH_DIR}/memory_blackbox.json"

{
  echo "# Cross-IP ${IP} slang+Yosys SKY130 synthesis"
  echo "plugin -i slang"
  printf 'read_slang --std 1800-2017 -DSYNTHESIS=1'
  for a in "${SLANG_ARGS[@]}"; do
    printf ' %q' "${a}"
  done
  for f in "${FILES[@]}"; do
    printf ' %q' "${f}"
  done
  echo
  echo "hierarchy -check -top ${IP}"
  if [ "${MEMORY_BLACKBOX}" = "1" ]; then
    # Blackbox OT memory macros before flatten/memory expand them into flops.
    for bb in prim_ram_1p prim_generic_ram_1p prim_ram_1p_adv prim_ram_1p_scr; do
      echo "blackbox ${bb}"
    done
  fi
  echo "proc"
  echo "flatten"
  echo "opt"
  if [ "${MEMORY_BLACKBOX}" = "1" ]; then
    echo "memory -nomap"
  else
    echo "memory"
  fi
  echo "opt"
  echo "techmap"
  echo "opt"
  echo "dfflegalize -cell \$_DFF_P_ 01 -cell \$_DFF_PN0_ 01 -cell \$_DFF_PN1_ 01 -cell \$_DFF_PP0_ 01 -cell \$_DFF_PP1_ 01"
  echo "opt"
  echo "dfflibmap -liberty ${SKY130_LIB}"
  echo "abc -liberty ${SKY130_LIB}"
  echo "clean -purge"
  echo "stat -liberty ${SKY130_LIB}"
  echo "write_verilog -noattr -noexpr -nohex -nodec ${SYNTH_DIR}/${IP}_sky130.v"
  echo "write_json ${SYNTH_DIR}/${IP}_sky130.json"
} > "${SYNTH_DIR}/synth_${IP}.ys"

echo "[xip] running Yosys slang synthesis for ${IP} MEMORY_BLACKBOX=${MEMORY_BLACKBOX}"
"${YOSYS}" -ql "${SYNTH_DIR}/yosys.log" -s "${SYNTH_DIR}/synth_${IP}.ys"

python3 - <<'PY' "${MEMORY_BLACKBOX}" "${MEMORY_BLACKBOX_MARK}" "${IP}"
import json, sys
flag, out, ip = sys.argv[1], sys.argv[2], sys.argv[3]
payload = {
    "schema_version": "1.0.0",
    "ip": ip,
    "memory_blackbox": flag == "1",
    "known_x_sources": (
        [
            {
                "signal": "memory_rdata_bb",
                "category": "UNINIT_MEMORY",
                "description": "UNKNOWN init — SRAM/memory macro blackboxed at synth",
            }
        ]
        if flag == "1"
        else []
    ),
}
open(out, "w", encoding="utf-8").write(json.dumps(payload, indent=2) + "\n")
print("[xip] wrote", out, "memory_blackbox=", flag == "1")
PY

# OpenROAD cannot parse Verilog array memories left by `memory -nomap`.
# 1) Scrub large RAMs → X (UNINIT_MEMORY)
# 2) Yosys `proc; memory; …` maps leftover small ROMs to gates (OpenSTA-safe)
if [ "${MEMORY_BLACKBOX}" = "1" ]; then
  RAW_NET="${SYNTH_DIR}/${IP}_sky130_raw_mem.v"
  SCRUB_NET="${SYNTH_DIR}/${IP}_sky130_scrubbed.v"
  mv "${SYNTH_DIR}/${IP}_sky130.v" "${RAW_NET}"
  python3 "${SCRIPT_DIR}/scrub_verilog_memory_arrays.py" \
    --in "${RAW_NET}" \
    --out "${SCRUB_NET}" \
    --mark "${MEMORY_BLACKBOX_MARK}"
  {
    echo "# Map leftover small ROM arrays after large-RAM blackbox scrub"
    echo "read_liberty -lib ${SKY130_LIB}"
    echo "read_verilog ${SCRUB_NET}"
    echo "hierarchy -check -top ${IP}"
    echo "proc"
    echo "memory"
    echo "opt"
    echo "techmap"
    echo "opt"
    echo "dfflegalize -cell \$_DFF_P_ 01 -cell \$_DFF_PN0_ 01 -cell \$_DFF_PN1_ 01 -cell \$_DFF_PP0_ 01 -cell \$_DFF_PP1_ 01"
    echo "opt"
    echo "dfflibmap -liberty ${SKY130_LIB}"
    echo "abc -liberty ${SKY130_LIB}"
    echo "clean -purge"
    echo "write_verilog -noattr -noexpr -nohex -nodec ${SYNTH_DIR}/${IP}_sky130.v"
  } > "${SYNTH_DIR}/synth_${IP}_rommap.ys"
  echo "[xip] mapping leftover ROM arrays for OpenROAD"
  "${YOSYS}" -ql "${SYNTH_DIR}/yosys_rommap.log" -s "${SYNTH_DIR}/synth_${IP}_rommap.ys"
fi

echo "[xip] flop / cell histogram"
python3 - <<'PY' "${SYNTH_DIR}/${IP}_sky130.v" "${SYNTH_DIR}/cell_hist.txt"
import collections, re, sys
netlist, out = sys.argv[1], sys.argv[2]
text = open(netlist, encoding="utf-8", errors="ignore").read()
cells = re.findall(r"^\s*(sky130_fd_sc_hd__[A-Za-z0-9_]+)\s+", text, re.M)
hist = collections.Counter(cells)
with open(out, "w", encoding="utf-8") as fh:
    for name, n in hist.most_common():
        fh.write(f"{n:6d}  {name}\n")
    fh.write(f"TOTAL {sum(hist.values())}\n")
print(open(out, encoding="utf-8").read())
PY

echo "[xip] synthesis artifacts in ${SYNTH_DIR}"
ls -lh "${SYNTH_DIR}"
