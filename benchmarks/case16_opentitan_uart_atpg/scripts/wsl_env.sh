#!/usr/bin/env bash
# Shared WSL environment for Case 16 OpenTitan UART ATPG flow.
# Override any path below by exporting it before sourcing this file.
set -euo pipefail

_CASE16_ENV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export TRACEPROOF_ROOT="${TRACEPROOF_ROOT:-$(cd "${_CASE16_ENV_DIR}/../../.." && pwd)}"
export CASE_DIR="${TRACEPROOF_ROOT}/benchmarks/case16_opentitan_uart_atpg"
export OUT_DIR="${TRACEPROOF_ROOT}/artifacts/case16_opentitan_uart_atpg_out"
export OT_ROOT="${OT_ROOT:-${HOME}/src/opentitan}"
export OT_COMMIT_EXPECTED="8192152e6464699b133f294e79901c9779dfd315"
export VENV="${VENV:-${HOME}/src/traceproof-atpg-venv}"
export PDK_VERSION="c6d73a35f524070e85faff4a6a9eef49553ebc2b"
export SKY130A="${SKY130A:-${HOME}/.volare/volare/sky130/versions/${PDK_VERSION}/sky130A}"
export SKY130_LIB="${SKY130A}/libs.ref/sky130_fd_sc_hd/lib/sky130_fd_sc_hd__tt_025C_1v80.lib"
export SKY130_TLEF="${SKY130A}/libs.ref/sky130_fd_sc_hd/techlef/sky130_fd_sc_hd__nom.tlef"
export SKY130_CLEF="${SKY130A}/libs.ref/sky130_fd_sc_hd/lef/sky130_fd_sc_hd.lef"
export SKY130_V="${SKY130A}/libs.ref/sky130_fd_sc_hd/verilog/sky130_fd_sc_hd.v"
export SKY130_PRIM="${SKY130A}/libs.ref/sky130_fd_sc_hd/verilog/primitives.v"
export OSS_CAD_SUITE="${OSS_CAD_SUITE:-${HOME}/oss-cad-suite}"
export TOOLS_BIN="${TOOLS_BIN:-${HOME}/tools/bin}"
export OPENROAD="${OPENROAD:-${TOOLS_BIN}/openroad}"

# Prefer OSS CAD Suite for Yosys/slang; keep OpenROAD on tools/bin.
if [ -f "${OSS_CAD_SUITE}/environment" ]; then
  # shellcheck disable=SC1091
  source "${OSS_CAD_SUITE}/environment"
fi
export PATH="${HOME}/.cargo/bin:${VENV}/bin:${OSS_CAD_SUITE}/bin:${TOOLS_BIN}:${PATH}"
export YOSYS="${YOSYS:-${OSS_CAD_SUITE}/bin/yosys}"

mkdir -p "${OUT_DIR}"
