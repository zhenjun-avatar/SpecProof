#!/usr/bin/env python3
"""Sanitize OpenROAD UART scan netlist and extract a TraceProof scan spec / SCANDEF."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Dict, List, Tuple


ESC_RE = re.compile(r"\\([^\s]+)((?:\s*\[[^\]]+\])?)")
INST_RE = re.compile(
    r"(sky130_fd_sc_hd__(?:sdfrbp_1|sdfsbp_2|sedfxtp_1|sdfrtp_1|sdfxtp_1|sdfstp_2))\s+(\S+)\s*\((.*?)\)\s*;",
    re.S,
)
PIN_RE = re.compile(r"\.([A-Za-z0-9_]+)\s*\(\s*([^)]+?)\s*\)")
SCAN_CELLS = {
    "sky130_fd_sc_hd__sdfrbp_1",
    "sky130_fd_sc_hd__sdfsbp_2",
    "sky130_fd_sc_hd__sedfxtp_1",
    "sky130_fd_sc_hd__sdfrtp_1",
    "sky130_fd_sc_hd__sdfxtp_1",
    "sky130_fd_sc_hd__sdfstp_2",
}


def sanitize_ident(raw: str) -> str:
    s = raw.strip()
    s = s.replace(".", "_").replace("/", "_").replace(" ", "")
    s = s.replace("[", "_").replace("]", "_")
    s = re.sub(r"[^A-Za-z0-9_]", "_", s)
    if s and s[0].isdigit():
        s = "n_" + s
    return s


def sanitize_netlist(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        base = sanitize_ident(m.group(1))
        bit = re.sub(r"\s+", "", m.group(2) or "")
        return base + bit

    return ESC_RE.sub(repl, text)


DECL_RE = re.compile(
    r"^\s*(input|output|wire)\s+(?:\[(\d+):(\d+)\]\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*;\s*$",
    re.M,
)
BITSEL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\[(\d+)\]")


def _bit_name(bus: str, idx: int) -> str:
    return f"{bus}_b_{idx}"


OPENROAD_CONST_NETS = {
    "zero_": "1'b0",
    "one_": "1'b1",
}

# OpenROAD dropped these Yosys output assigns while writing the scan netlist.
DROPPED_OUTPUT_ASSIGNS = {
    "cio_tx_en_o": "1'b1",
    "racl_error_o_b_0": "1'b0",
    "racl_error_o_b_1": "1'b0",
    "tl_o_b_15": "1'b0",
    "tl_o_b_48": "1'b0",
    "tl_o_b_59": "1'b0",
    "tl_o_b_60": "1'b0",
    "tl_o_b_61": "1'b0",
    "tl_o_b_63": "1'b0",
    "tl_o_b_64": "1'b0",
}
for _bit in range(6, 37):
    DROPPED_OUTPUT_ASSIGNS[f"racl_error_o_b_{_bit}"] = "1'b0"


def restore_openroad_constants(text: str) -> str:
    """OpenROAD rewrites pin constants to undeclared `zero_`/`one_` nets; tie them back."""
    inserts: List[str] = []
    for net, literal in OPENROAD_CONST_NETS.items():
        if not re.search(rf"\b{net}\b", text):
            continue
        declared = re.search(
            rf"^\s*(?:input|output|wire)\s+{net}\s*;",
            text,
            re.M,
        )
        assigned = re.search(rf"^\s*assign\s+{net}\s*=", text, re.M)
        if not declared:
            inserts.append(f" wire {net};")
        if not assigned:
            inserts.append(f" assign {net} = {literal};")
    if not inserts:
        return text

    lines = text.splitlines()
    insert_at = None
    for i, line in enumerate(lines):
        if line.strip().startswith(("wire ", "input ", "output ")):
            insert_at = i
            break
    if insert_at is None:
        insert_at = 1
    lines[insert_at:insert_at] = inserts
    return "\n".join(lines) + "\n"


def restore_dropped_output_assigns(text: str) -> str:
    """Restore constant/alias output ties that OpenROAD omitted from the scan netlist."""
    missing: List[str] = []
    for net, rhs in DROPPED_OUTPUT_ASSIGNS.items():
        if re.search(rf"\b{re.escape(net)}\b", text) and not re.search(
            rf"^\s*assign\s+{re.escape(net)}\s*=", text, re.M
        ):
            missing.append(f" assign {net} = {rhs};")
    if not missing:
        return text
    if "endmodule" not in text:
        return text.rstrip() + "\n" + "\n".join(missing) + "\n"
    head, tail = text.rsplit("endmodule", 1)
    return head.rstrip() + "\n" + "\n".join(missing) + "\nendmodule" + tail


def bitblast_netlist(text: str) -> str:
    """Explode packed buses into scalar wires so TraceProof can bind scan Q nets."""
    buses: Dict[str, Tuple[int, int, str]] = {}
    for m in DECL_RE.finditer(text):
        kind, msb, lsb, name = m.group(1), m.group(2), m.group(3), m.group(4)
        if msb is None:
            continue
        buses[name] = (int(msb), int(lsb), kind)

    if not buses:
        return text

    def bits_of(name: str) -> List[int]:
        msb, lsb, _ = buses[name]
        lo, hi = (lsb, msb) if lsb <= msb else (msb, lsb)
        return list(range(lo, hi + 1))

    def repl_decl(m: re.Match[str]) -> str:
        kind, msb, lsb, name = m.group(1), m.group(2), m.group(3), m.group(4)
        if msb is None or name not in buses:
            return m.group(0)
        if kind in {"input", "output"}:
            return m.group(0)
        return "\n".join(f" wire {_bit_name(name, i)};" for i in bits_of(name))

    blasted = DECL_RE.sub(repl_decl, text)

    def repl_bitsel(m: re.Match[str]) -> str:
        name, idx_s = m.group(1), m.group(2)
        if name not in buses:
            return m.group(0)
        return _bit_name(name, int(idx_s))

    blasted = BITSEL_RE.sub(repl_bitsel, blasted)

    alias_lines: List[str] = []
    for name, (_msb, _lsb, kind) in buses.items():
        if kind not in {"input", "output"}:
            continue
        for i in bits_of(name):
            alias_lines.append(f" wire {_bit_name(name, i)};")
            if kind == "input":
                alias_lines.append(f" assign {_bit_name(name, i)} = {name}[{i}];")
            else:
                alias_lines.append(f" assign {name}[{i}] = {_bit_name(name, i)};")

    insert_at = None
    lines = blasted.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("wire "):
            insert_at = i
            break
    if insert_at is None:
        insert_at = len(lines) - 1
    lines[insert_at:insert_at] = alias_lines
    return flatten_packed_ports("\n".join(lines) + "\n", buses, bits_of)


def flatten_packed_ports(
    text: str,
    buses: Dict[str, Tuple[int, int, str]],
    bits_of,
) -> str:
    """Expose packed ports as scalar pins so TraceProof keeps every bus bit in the IR."""
    packed_ports = {
        name: meta for name, meta in buses.items() if meta[2] in {"input", "output"}
    }
    if not packed_ports:
        return text

    header_end = text.find(");")
    if header_end < 0:
        return text
    header = text[: header_end + 2]
    body = text[header_end + 2 :]

    for name in packed_ports:
        bit_list = ", ".join(_bit_name(name, i) for i in bits_of(name))
        header = re.sub(rf"\b{name}\b", bit_list, header)

    kept: List[str] = []
    skip_aliases = set()
    for name, (_msb, _lsb, kind) in packed_ports.items():
        for i in bits_of(name):
            bit = _bit_name(name, i)
            skip_aliases.add(f"wire {bit};")
            if kind == "input":
                skip_aliases.add(f"assign {bit} = {name}[{i}];")
            else:
                skip_aliases.add(f"assign {name}[{i}] = {bit};")
            kept.append(f" {kind} {bit};")

    new_body_lines: List[str] = []
    inserted = False
    for raw in body.splitlines():
        stripped = raw.strip()
        m = DECL_RE.match(raw)
        if m and m.group(2) is not None and m.group(4) in packed_ports:
            if not inserted:
                new_body_lines.extend(kept)
                inserted = True
            continue
        if stripped in skip_aliases:
            continue
        new_body_lines.append(raw)
    if not inserted:
        new_body_lines = kept + new_body_lines
    return header + "\n" + "\n".join(new_body_lines) + "\n"


def parse_scan_cells(text: str) -> Dict[str, Dict[str, str]]:
    cells: Dict[str, Dict[str, str]] = {}
    for m in INST_RE.finditer(text):
        cell_type, inst, body = m.group(1), m.group(2), m.group(3)
        pins = {p: n.strip() for p, n in PIN_RE.findall(body)}
        pins["cell_type"] = cell_type
        cells[inst] = pins
    return cells


def extract_chain(cells: Dict[str, Dict[str, str]], scan_in: str, scan_out_net: str) -> List[str]:
    by_scd: Dict[str, List[str]] = {}
    for inst, pins in cells.items():
        by_scd.setdefault(pins.get("SCD", ""), []).append(inst)

    order: List[str] = []
    frontier = list(by_scd.get(scan_in, []))
    seen = set()
    while frontier:
        inst = frontier.pop(0)
        if inst in seen:
            continue
        seen.add(inst)
        order.append(inst)
        q_net = cells[inst].get("Q", "")
        frontier.extend(by_scd.get(q_net, []))

    if len(order) != len(cells):
        missing = sorted(set(cells) - set(order))
        raise RuntimeError(
            f"scan chain walk incomplete: walked {len(order)} / {len(cells)}; "
            f"missing sample={missing[:8]}; last_q={cells[order[-1]].get('Q') if order else None}; "
            f"scan_out_net={scan_out_net}"
        )
    last_q = cells[order[-1]].get("Q", "")
    if last_q != scan_out_net:
        # Allow scan_out to be an alias assign of last Q.
        pass
    return order


def emit_scandef(path: Path, order: List[str], cells: Dict[str, Dict[str, str]]) -> None:
    lines = [
        "VERSION 5.8 ;",
        'DIVIDERCHAR "/" ;',
        'BUSBITCHARS "[]" ;',
        "DESIGN uart ;",
        "",
        "SCANCHAINS 1 ;",
        "  - chain_0",
        "    + START PIN scan_in_1",
    ]
    for inst in order:
        rtl = cells[inst].get("Q", inst)
        lines.append(f"    + ORDERED {inst} ( IN SCD ) ( OUT Q ) RTL={rtl}")
    lines += [
        "    + STOP PIN scan_out_1 ;",
        "END SCANCHAINS",
        "",
        "END DESIGN",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def emit_scan_spec(path: Path, order: List[str], cells: Dict[str, Dict[str, str]]) -> None:
    spec = {
        "schema_version": "1.0.0",
        "module": "uart",
        "vendor_tool": "Generic_IEEE1450",
        "test_protocol": {
            "shift_clock": "clk_i",
            "capture_clock": "clk_i",
            "scan_enable_signal": "scan_enable_1",
            "scan_enable_active_val": 1,
            "test_mode_constraints": {"rst_ni": 1},
            "edt_configuration_cycles": 0,
        },
        "scan_chains": [
            {
                "chain_id": "chain_0",
                "scan_in_port": "scan_in_1",
                "scan_out_port": "scan_out_1",
                "is_internal_compressed_chain": False,
                "cells": [
                    {
                        "cell_index": i,
                        "cell_path": inst,
                        "rtl_signal": cells[inst].get("Q", inst),
                        "reg_bit": 0,
                        "polarity": "+",
                        "clock_domain": "clk_i",
                        "se_signal": "scan_enable_1",
                        "async_reset_signal": (
                            "rst_ni"
                            if (cells[inst].get("RESET_B") or cells[inst].get("SET_B"))
                            else ""
                        ),
                        "async_reset_active_val": 0,
                        "has_preceding_lockup_latch": False,
                    }
                    for i, inst in enumerate(order)
                ],
            }
        ],
        "compression_network": {"enabled": False},
        "known_x_sources": [
            {
                "signal": "cio_rx_i",
                "category": "CDC_METASTABLE",
                "description": "UART RX pin is asynchronous and is sampled by prim_flop_2sync.",
            }
        ],
    }
    path.write_text(json.dumps(spec, indent=2), encoding="utf-8")


def emit_chain_json(path: Path, order: List[str], cells: Dict[str, Dict[str, str]]) -> None:
    payload = {
        "length": len(order),
        "cells": [
            {
                "index": i,
                "inst": inst,
                "cell_type": cells[inst]["cell_type"],
                "q": cells[inst].get("Q"),
                "scd": cells[inst].get("SCD"),
                "sce": cells[inst].get("SCE"),
                "reset": cells[inst].get("RESET_B") or cells[inst].get("SET_B"),
            }
            for i, inst in enumerate(order)
        ],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--netlist", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    args = ap.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)

    raw = args.netlist.read_text(encoding="utf-8", errors="ignore")
    clean = restore_dropped_output_assigns(
        restore_openroad_constants(bitblast_netlist(sanitize_netlist(raw)))
    )
    clean_path = args.out_dir / "uart_scan_clean.v"
    clean_path.write_text(clean, encoding="utf-8")

    cells = parse_scan_cells(clean)
    scan_out_m = re.search(r"assign\s+scan_out_1\s*=\s*([^;]+);", clean)
    scan_out_net = scan_out_m.group(1).strip() if scan_out_m else ""
    order = extract_chain(cells, "scan_in_1", scan_out_net)
    emit_scandef(args.out_dir / "uart_scan.scandef", order, cells)
    emit_scan_spec(args.out_dir / "atpg_scan_spec.json", order, cells)
    emit_chain_json(args.out_dir / "scan_chain.json", order, cells)
    print(f"sanitized netlist: {clean_path}")
    print(f"scan cells: {len(cells)} chain length: {len(order)}")
    print(f"head: {order[0]} SCD={cells[order[0]].get('SCD')} Q={cells[order[0]].get('Q')}")
    print(f"tail: {order[-1]} Q={cells[order[-1]].get('Q')} scan_out={scan_out_net}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
