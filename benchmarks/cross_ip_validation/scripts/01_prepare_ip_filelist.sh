#!/usr/bin/env bash
# Elaborate OpenTitan IP with prim_generic + Earl Grey constants via FuseSoC.
# Usage: IP=spi_host ./01_prepare_ip_filelist.sh
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/xip_wsl_env.sh"

echo "[xip] IP=${IP}"
echo "[xip] OpenTitan commit: $(git -C "${OT_ROOT}" rev-parse HEAD)"
git -C "${OT_ROOT}" rev-parse HEAD > "${OUT_DIR}/opentitan_commit.txt"

BUILD_DIR="${OUT_DIR}/fusesoc_${IP}"
rm -rf "${BUILD_DIR}"
mkdir -p "${BUILD_DIR}"

# Committed .core files use a ${OT_ROOT} placeholder; FuseSoC does not expand env vars.
CORES_DIR="${BUILD_DIR}/_cores"
mkdir -p "${CORES_DIR}"
for core in "${ONBOARD_DIR}"/*.core; do
  sed "s|\${OT_ROOT}|${OT_ROOT}|g" "${core}" > "${CORES_DIR}/$(basename "${core}")"
done

cd "${BUILD_DIR}"
fusesoc --cores-root "${OT_ROOT}" --cores-root "${CORES_DIR}" run --target=default --tool=icarus --setup \
  --mapping="traceproof:opentitan:${IP}_atpg_map:0.1" \
  "traceproof:opentitan:${IP}_synth:0.1"

echo "[xip] FuseSoC build dir: ${BUILD_DIR}"
find "${BUILD_DIR}" -maxdepth 5 -type f \( -name '*.scr' -o -name '*.edam' \) | head -n 40
