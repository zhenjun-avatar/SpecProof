#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"
export OUT_DIR IP SKY130_LIB SKY130_TLEF SKY130_CLEF
mkdir -p "${OUT_DIR}/dft"
"${OPENROAD}" -no_splash -exit "${XIP_DIR}/openroad/insert_dft.tcl" | tee "${OUT_DIR}/dft/insert_dft.log"
echo "== scan ports / chains =="
grep -E "scan_|SCANCHAINS|chain" "${OUT_DIR}/dft/insert_dft.log" | head -n 40 || true
python3 - <<PY "${OUT_DIR}/dft/${IP}_scan.v" "${OUT_DIR}/dft/${IP}_scan.def"
import collections, re, sys
v, d = sys.argv[1], sys.argv[2]
text=open(v,encoding='utf-8',errors='ignore').read()
print("verilog has scan_in", "scan_in" in text, "scan_en", "scan_en" in text or "scan_enable" in text)
cells=re.findall(r'^\s*(sky130_fd_sc_hd__[A-Za-z0-9_]+)\s+', text, re.M)
hist=collections.Counter(cells)
for k,n in hist.most_common():
    if any(x in k for x in ("sdf","sedf","df")):
        print(f"{n:6d}  {k}")
deft=open(d,encoding='utf-8',errors='ignore').read()
print("DEF SCANCHAINS", "SCANCHAINS" in deft)
m=re.search(r"SCANCHAINS[\s\S]+END SCANCHAINS", deft)
if m:
    print(m.group(0)[:2500])
    print("... chain lines", m.group(0).count("\\n"))
PY
