#!/usr/bin/env bash
# Elaborate OpenTitan UART with prim_generic + Earl Grey constants via FuseSoC.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/wsl_env.sh"

echo "[case16] OpenTitan commit: $(git -C "${OT_ROOT}" rev-parse HEAD)"
git -C "${OT_ROOT}" rev-parse HEAD > "${OUT_DIR}/opentitan_commit.txt"

BUILD_DIR="${OUT_DIR}/fusesoc_uart"
rm -rf "${BUILD_DIR}"
mkdir -p "${BUILD_DIR}"

# Committed .core files use a ${OT_ROOT} placeholder; FuseSoC does not expand env vars.
CORES_DIR="${BUILD_DIR}/_cores"
mkdir -p "${CORES_DIR}"
for core in "${CASE_DIR}"/*.core; do
  sed "s|\${OT_ROOT}|${OT_ROOT}|g" "${core}" > "${CORES_DIR}/$(basename "${core}")"
done

# FuseSoC mapping flags select generic prims and Earl Grey packages.
cd "${BUILD_DIR}"
fusesoc --cores-root "${OT_ROOT}" --cores-root "${CORES_DIR}" run --target=default --tool=icarus --setup \
  --mapping=traceproof:opentitan:uart_atpg_map:0.1 \
  traceproof:opentitan:uart_synth:0.1

# Locate generated EDAM/file list.
EDALIZE_DIR="$(find "${BUILD_DIR}" -type d -name '*uart*' | head -n 1)"
echo "[case16] FuseSoC build dir: ${BUILD_DIR}"
find "${BUILD_DIR}" -maxdepth 4 -type f | head -n 50
