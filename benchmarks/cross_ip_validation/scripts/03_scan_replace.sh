#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"
export OUT_DIR IP SKY130_LIB SKY130_TLEF SKY130_CLEF
mkdir -p "${OUT_DIR}/dft"
"${OPENROAD}" -no_splash -exit "${XIP_DIR}/openroad/scan_replace.tcl" | tee "${OUT_DIR}/dft/scan_replace.log"
python3 - <<PY "${OUT_DIR}/dft/${IP}_scan_replaced.v"
import collections, re, sys
text=open(sys.argv[1],encoding='utf-8',errors='ignore').read()
cells=re.findall(r'^\s*(sky130_fd_sc_hd__[A-Za-z0-9_]+)\s+', text, re.M)
hist=collections.Counter(cells)
for k,v in hist.most_common():
    if any(x in k for x in ("df","sd","edf")):
        print(f"{v:6d}  {k}")
print("TOTAL", sum(hist.values()))
PY
