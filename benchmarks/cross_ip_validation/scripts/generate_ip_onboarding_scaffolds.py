#!/usr/bin/env python3
"""Create per-IP onboarding directories + placeholder FuseSoC cores / manifests."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT / "benchmarks" / "cross_ip_validation"
TEMPLATE = BASE / "templates" / "ip_project_manifest.json"
MAP_SRC = ROOT / "benchmarks" / "case16_opentitan_uart_atpg" / "uart_atpg_map.core"

IPS = {
    "spi_host": {
        "toplevel": "spi_host",
        "rtl_hint": "hw/ip/spi_host/rtl",
        "stress": "multi_clock + clock_gating",
    },
    "i2c": {
        "toplevel": "i2c",
        "rtl_hint": "hw/ip/i2c/rtl",
        "stress": "async_input + FSM",
    },
    "aes": {
        "toplevel": "aes",
        "rtl_hint": "hw/ip/aes/rtl",
        "stress": "deep combinational logic",
    },
    "sram_ctrl": {
        "toplevel": "sram_ctrl",
        "rtl_hint": "hw/ip/sram_ctrl/rtl",
        "stress": "memory blackbox + init",
    },
    "rv_core_ibex": {
        "toplevel": "rv_core_ibex",
        "rtl_hint": "hw/ip/rv_core_ibex",
        "stress": "cross-project CPU style",
    },
}


def _synth_core(ip: str, toplevel: str, rtl_hint: str) -> str:
    return f'''CAPI=2:
# Onboarding scaffold — replace files: with FuseSoC-resolved OT RTL after validation.
# Status: SCAFFOLD (does not satisfy plan§1 until gate artifacts exist).
name: "traceproof:opentitan:{ip}_synth:0.1"
description: "OpenTitan {ip} SKY130 synthesis scaffold ({rtl_hint})"

filesets:
  files_rtl:
    depend:
      - lowrisc:virtual_constants:top_pkg
      - lowrisc:virtual_constants:top_racl_pkg
      - lowrisc:prim:all
      - lowrisc:tlul:headers
      - lowrisc:tlul:common
      - lowrisc:tlul:adapter_reg
    files:
      # TODO: list concrete /home/.../hw/ip/{ip}/rtl/*.sv after FuseSoC probe
      - PLACEHOLDER_ADD_OT_RTL_FILES
    file_type: systemVerilogSource

parameters:
  SYNTHESIS:
    datatype: bool
    paramtype: vlogdefine

targets:
  default:
    filesets:
      - files_rtl
    toplevel: {toplevel}
'''


def main() -> int:
    for ip, meta in IPS.items():
        d = BASE / "ip_onboarding" / ip
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{ip}_synth.core").write_text(
            _synth_core(ip, meta["toplevel"], meta["rtl_hint"]), encoding="utf-8"
        )
        if MAP_SRC.exists():
            shutil.copyfile(MAP_SRC, d / f"{ip}_atpg_map.core")
            # rewrite name
            text = (d / f"{ip}_atpg_map.core").read_text(encoding="utf-8")
            text = text.replace("uart_atpg_map", f"{ip}_atpg_map")
            text = text.replace("UART", ip.upper())
            (d / f"{ip}_atpg_map.core").write_text(text, encoding="utf-8")
        man = json.loads(TEMPLATE.read_text(encoding="utf-8"))
        man["project_id"] = f"cross_ip_{ip}"
        man["netlist"]["path"] = f"dft/{ip}_scan_clean.v"
        man["netlist"]["top_module"] = meta["toplevel"]
        man["patterns"]["stil_path"] = f"dft/{ip}_scan.spf"
        man["patterns"]["scandef_path"] = f"dft/{ip}_scan.scandef"
        (d / "project_manifest.json").write_text(json.dumps(man, indent=2), encoding="utf-8")
        (d / "README.md").write_text(
            f"# {ip} onboarding\n\n"
            f"Stress focus: **{meta['stress']}**\n\n"
            "1. Fill `*_synth.core` RTL file list from OpenTitan.\n"
            "2. Run `../scripts/flow_skeleton.sh {ip}` steps A–F (clone Case16).\n"
            "3. Gate artifacts must land in `artifacts/cross_ip_{ip}_out/dft/`.\n"
            "4. Only then can matrix row M3/M4 mark PASS.\n"
            "5. Phase5 toy cases with the same IP *name* do **not** count.\n",
            encoding="utf-8",
        )
        print(f"wrote {d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
