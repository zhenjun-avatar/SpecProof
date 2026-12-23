#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"
echo "== sky130 scan-like cells =="
grep -E 'cell \("sky130_fd_sc_hd__(s?edf|sdf|df)' "$SKY130_LIB" | sed 's/.*sky130_fd_sc_hd__/sky130_fd_sc_hd__/;s/") {//' | sort -u
echo "== test_cell count =="
grep -c test_cell "$SKY130_LIB"
echo "== edfxtp test_cell? =="
python3 - <<'PY' "$SKY130_LIB"
import sys,re
text=open(sys.argv[1],encoding='utf-8',errors='ignore').read()
for name in ["edfxtp_1","dfrtp_1","dfstp_2","dfxtp_1","sdfrtp_1","sdfxtp_1"]:
    m=re.search(r'cell \("sky130_fd_sc_hd__%s"\) \{' % name, text)
    print(name, "FOUND" if m else "MISSING")
    if not m: continue
    # naive body until next cell
    start=m.end()
    nxt=re.search(r'\n  cell \(', text[start:])
    body=text[start:start+(nxt.start() if nxt else 20000)]
    print("  test_cell", "test_cell" in body, "clocked_on", "clocked_on" in body)
PY
echo "== yosys log flops =="
grep -E 'edfxtp|dfrtp|dfstp|dfxtp|Number of cells' "${OUT_DIR}/synth/yosys.log" | tail -n 40
