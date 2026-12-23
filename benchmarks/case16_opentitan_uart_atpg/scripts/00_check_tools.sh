#!/usr/bin/env bash
# Verify WSL tools needed for Case 16 UART ATPG.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"

echo "== versions =="
yosys -V || true
which slang || true
which yosys || true
which iverilog || true
which vvp || true
which openroad || true
"$OPENROAD" -version || true
which cargo || true
which rustc || true
which atalanta || true
python3 -c "import z3, pysat; print('z3+pysat ok')" || true

echo "== PDK =="
ls -l "$SKY130_LIB" "$SKY130_V" "$SKY130_PRIM" "$SKY130_TLEF" "$SKY130_CLEF"

echo "== yosys slang plugin =="
yosys -Q -p "plugin -i slang; help slang" 2>&1 | head -n 30 || true

echo "== OpenROAD DFT commands =="
"$OPENROAD" -no_splash -exit <<'EOF' 2>&1 | head -n 80
help set_dft_config
help scan_replace
help preview_dft
help insert_dft
EOF
