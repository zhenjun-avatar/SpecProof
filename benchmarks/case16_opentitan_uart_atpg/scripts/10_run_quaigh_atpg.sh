#!/usr/bin/env bash
# Convert the UART scan netlist and generate Quaigh stuck-at ATPG patterns.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"

ATPG_DIR="${OUT_DIR}/atpg"
mkdir -p "${ATPG_DIR}"

python3 "${SCRIPT_DIR}/netlist_to_quaigh.py" \
  --netlist "${OUT_DIR}/dft/uart_scan_clean.v" \
  --liberty "${SKY130_LIB}" \
  --chain-json "${OUT_DIR}/dft/scan_chain.json" \
  --bench "${ATPG_DIR}/uart_scan.bench" \
  --map "${ATPG_DIR}/quaigh_map.json"

echo "[case16] quaigh show"
quaigh show "${ATPG_DIR}/uart_scan.bench" | tee "${ATPG_DIR}/quaigh_show.log"

echo "[case16] quaigh atpg"
quaigh atpg "${ATPG_DIR}/uart_scan.bench" -o "${ATPG_DIR}/uart_scan.pat" | tee "${ATPG_DIR}/quaigh_atpg.log"

python3 - <<'PY' "${ATPG_DIR}/uart_scan.pat" "${ATPG_DIR}/quaigh_map.json" "${ATPG_DIR}/patterns.json"
import json, re, sys
from pathlib import Path
pat_path, map_path, out_path = map(Path, sys.argv[1:])
meta = json.loads(map_path.read_text(encoding="utf-8"))
nbits = meta["n_pi"] + meta["n_ff"]
patterns = []
for line in pat_path.read_text(encoding="utf-8", errors="ignore").splitlines():
    s = line.strip()
    if not s or s.startswith("*"):
        continue
    s = re.sub(r"^\d+\s*:\s*", "", s)
    bits = s.split()[0]
    if len(bits) != nbits:
        raise SystemExit(f"pattern width {len(bits)} != {nbits}: {line}")
    patterns.append(bits)
payload = {
    "pattern_count": len(patterns),
    "n_pi": meta["n_pi"],
    "n_ff": meta["n_ff"],
    "patterns": patterns,
}
out_path.write_text(json.dumps(payload), encoding="utf-8")
print(f"parsed {len(patterns)} patterns width={nbits}")
PY
