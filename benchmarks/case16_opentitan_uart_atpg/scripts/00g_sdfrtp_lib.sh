#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"
python3 - <<'PY' "$SKY130_LIB"
import sys,re
text=open(sys.argv[1],encoding='utf-8',errors='ignore').read()
for name in ["sdfrtp_1","sedfxtp_1","sdfstp_2","dfrtp_1"]:
    key='cell ("sky130_fd_sc_hd__%s") {' % name
    i=text.find(key)
    print("====", name, "idx", i)
    print(text[i:i+1800])
    print()
PY
