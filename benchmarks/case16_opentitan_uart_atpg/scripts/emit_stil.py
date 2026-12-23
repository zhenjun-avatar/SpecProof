#!/usr/bin/env python3
"""Emit a minimal IEEE 1450 STIL/SPF file for the UART scan chain."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def pattern_bit(i: int) -> str:
    return "1" if ((i * 3 + 1) & 1) else "0"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chain-json", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    chain = json.loads(args.chain_json.read_text(encoding="utf-8"))
    cells = chain["cells"]
    n = len(cells)
    load = "".join(pattern_bit(i) for i in range(n))
    unload = load  # chain integrity unload equals the shifted-in vector
    lines = [
        "STIL 1.0 { Design 2005; }",
        'Header { Title "Case16 OpenTitan UART SKY130 scan"; Source "TraceProof Case16"; }',
        "Signals {",
        '  "clk_i" In; "rst_ni" In; "scan_enable_1" In; "scan_in_1" In; "scan_out_1" Out;',
        "}",
        "ScanStructures {",
        '  ScanChain "chain_0" {',
        f"    ScanLength {n};",
        '    ScanIn "scan_in_1";',
        '    ScanOut "scan_out_1";',
        "    ScanCells {",
    ]
    for c in cells:
        lines.append(f'      "{c["inst"]}" + ; // RTL={c["q"]} BIT=0')
    lines += [
        "    }",
        "  }",
        "}",
        "PatternBurst \"uart_burst\" { PatList { \"pat_chain_0\"; } }",
        'Pattern "pat_chain_0" {',
        "  W \"_default_WFT_\";",
        f'  V {{ "scan_enable_1"=1; "scan_in_1"={load}; "scan_out_1"={unload}; }}',
        "}",
        "",
    ]
    args.out.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {args.out} length={n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
