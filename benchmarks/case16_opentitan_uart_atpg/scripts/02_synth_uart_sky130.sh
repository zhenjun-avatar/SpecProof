#!/usr/bin/env bash
# Synthesize OpenTitan UART (FuseSoC filelist) to a flattened SKY130 gate netlist.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"

EDALIZE_DIR="${OUT_DIR}/fusesoc_uart/build/traceproof_opentitan_uart_synth_0.1/default-icarus"
SCR="${EDALIZE_DIR}/traceproof_opentitan_uart_synth_0.1.scr"
SYNTH_DIR="${OUT_DIR}/synth"
mkdir -p "${SYNTH_DIR}"

if [ ! -f "${SCR}" ]; then
  echo "[case16] missing FuseSoC scr: ${SCR}" >&2
  exit 1
fi

# Convert FuseSoC .scr into a read_slang command plus a file list.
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

{
  echo "# Case 16 UART slang+Yosys SKY130 synthesis"
  echo "plugin -i slang"
  printf 'read_slang --std 1800-2017 -DSYNTHESIS=1'
  for a in "${SLANG_ARGS[@]}"; do
    printf ' %q' "${a}"
  done
  for f in "${FILES[@]}"; do
    printf ' %q' "${f}"
  done
  echo
  echo "hierarchy -check -top uart"
  echo "proc"
  echo "flatten"
  echo "opt"
  echo "memory"
  echo "opt"
  echo "techmap"
  echo "opt"
  echo "dfflegalize -cell \$_DFF_P_ 01 -cell \$_DFF_PN0_ 01 -cell \$_DFF_PN1_ 01 -cell \$_DFF_PP0_ 01 -cell \$_DFF_PP1_ 01"
  echo "opt"
  echo "dfflibmap -liberty ${SKY130_LIB}"
  echo "abc -liberty ${SKY130_LIB}"
  echo "clean -purge"
  echo "stat -liberty ${SKY130_LIB}"
  echo "write_verilog -noattr -noexpr -nohex -nodec ${SYNTH_DIR}/uart_sky130.v"
  echo "write_json ${SYNTH_DIR}/uart_sky130.json"
} > "${SYNTH_DIR}/synth_uart.ys"

echo "[case16] running Yosys slang synthesis"
"${YOSYS}" -ql "${SYNTH_DIR}/yosys.log" -s "${SYNTH_DIR}/synth_uart.ys"

echo "[case16] flop / cell histogram"
python3 - <<'PY' "${SYNTH_DIR}/uart_sky130.v" "${SYNTH_DIR}/cell_hist.txt"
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

echo "[case16] synthesis artifacts in ${SYNTH_DIR}"
ls -lh "${SYNTH_DIR}"
