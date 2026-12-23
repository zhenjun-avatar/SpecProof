#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"
grep -E 'cell \("?sky130_fd_sc_hd__(dfrtp|dfxtp|sdfrtp|sdfxtp|dlrtp)_1"?' "$SKY130_LIB" | head
echo "--- yosys dfflegalize help ---"
"$YOSYS" -Q -p "help dfflegalize" | head -n 40
