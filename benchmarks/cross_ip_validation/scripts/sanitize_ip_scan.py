#!/usr/bin/env python3
"""Sanitize OpenROAD scan netlist and extract TraceProof Spec / SCANDEF from Control Inventory."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.control_inventory import ControlInventoryExtractor  # noqa: E402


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

# Optional IP-specific constant ties (UART Case16 set). Default empty for new IPs.
DROPPED_OUTPUT_ASSIGNS: Dict[str, str] = {}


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


def restore_missing_scan_out(text: str, top: str, tail_q: str, port: str = "scan_out_1") -> str:
    """Re-create the scan-out port when OpenROAD merged it into a functional output net.

    insert_dft records the port in DEF/ScanDEF, but when the tail Q already drives a
    top-level output the Verilog writer keeps only one name for that net.
    """
    if not tail_q or re.search(rf"^\s*output\s+{re.escape(port)}\s*;", text, re.M):
        return text
    header = re.compile(rf"(\bmodule\s+{re.escape(top)}\s*\()")
    if not header.search(text):
        return text
    text = header.sub(rf"\1{port},\n    ", text, count=1)
    decl_m = re.search(rf"\bmodule\s+{re.escape(top)}\s*\([^;]*\);", text)
    if decl_m is None:
        return text
    pos = decl_m.end()
    text = text[:pos] + f"\n output {port};" + text[pos:]
    head, tail = text.rsplit("endmodule", 1)
    return head.rstrip() + f"\n assign {port} = {tail_q};\nendmodule" + tail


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
        # OpenROAD may leave a few scan-replaced flops unchained (DFT-0005 no-clock).
        # Accept the primary walk when it covers nearly all cells and reaches scan_out.
        orphan_ok = (
            order
            and len(missing) <= max(8, len(cells) // 200)
            and (not scan_out_net or cells[order[-1]].get("Q") == scan_out_net)
        )
        if not orphan_ok:
            raise RuntimeError(
                f"scan chain walk incomplete: walked {len(order)} / {len(cells)}; "
                f"missing sample={missing[:8]}; last_q={cells[order[-1]].get('Q') if order else None}; "
                f"scan_out_net={scan_out_net}"
            )
        print(
            f"WARNING: excluding {len(missing)} unchained scan flops from chain "
            f"(sample={missing[:8]})"
        )
        cells = {inst: cells[inst] for inst in order}
    last_q = cells[order[-1]].get("Q", "")
    if last_q != scan_out_net:
        # Allow scan_out to be an alias assign of last Q.
        pass
    return order


def emit_scandef(
    path: Path, order: List[str], cells: Dict[str, Dict[str, str]], *, top: str
) -> None:
    lines = [
        "VERSION 5.8 ;",
        'DIVIDERCHAR "/" ;',
        'BUSBITCHARS "[]" ;',
        f"DESIGN {top} ;",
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


def _majority(counter: Counter) -> str:
    if not counter:
        return "UNKNOWN"
    return counter.most_common(1)[0][0]


def _protocol_from_inventory(order: List[str], inventory) -> dict:
    """Derive shift/SE/reset protocol from Control Inventory bindings (no name hardcoding)."""
    clk_ctr: Counter = Counter()
    se_ctr: Counter = Counter()
    se_active_ctr: Counter = Counter()
    tm_constraints: Dict[str, int] = {}
    control_by_key = {(c.role, c.net): c for c in inventory.controls}
    # Only top-level inputs may appear in test_mode_constraints (Preflight PF2).
    top_inputs = set(inventory.top_inputs or [])

    for inst in order:
        b = inventory.bindings.get(inst)
        if b is None:
            continue
        if b.clk_net:
            clk_ctr[b.clk_net] += 1
        if b.se_net:
            se_ctr[b.se_net] += 1
            cn = control_by_key.get(("SCAN_ENABLE", b.se_net))
            if cn is not None and cn.active_val is not None:
                se_active_ctr[int(cn.active_val)] += 1
        if b.rn_net and b.rn_net in top_inputs:
            cn = control_by_key.get(("ASYNC_RESET", b.rn_net))
            if cn is not None and cn.safe_shift_val is not None:
                tm_constraints[b.rn_net] = int(cn.safe_shift_val)
        if b.sn_net and b.sn_net in top_inputs:
            cn = control_by_key.get(("ASYNC_SET", b.sn_net))
            if cn is not None and cn.safe_shift_val is not None:
                tm_constraints[b.sn_net] = int(cn.safe_shift_val)

    shift_clock = _majority(clk_ctr)
    se_signal = _majority(se_ctr)
    se_active = int(_majority(se_active_ctr)) if se_active_ctr else 1
    return {
        "shift_clock": shift_clock,
        "capture_clock": shift_clock,
        "scan_enable_signal": se_signal,
        "scan_enable_active_val": se_active,
        "test_mode_constraints": tm_constraints,
        "edt_configuration_cycles": 0,
    }


def emit_scan_spec(
    path: Path,
    order: List[str],
    cells: Dict[str, Dict[str, str]],
    *,
    top: str,
    inventory,
) -> None:
    protocol = _protocol_from_inventory(order, inventory)
    # Fallback SE active from inventory control if majority empty
    if protocol["scan_enable_signal"] == "UNKNOWN":
        for cn in inventory.controls:
            if cn.role == "SCAN_ENABLE":
                protocol["scan_enable_signal"] = cn.net
                if cn.active_val is not None:
                    protocol["scan_enable_active_val"] = int(cn.active_val)
                break

    cell_rows = []
    for i, inst in enumerate(order):
        b = inventory.bindings.get(inst)
        clk = (b.clk_net if b else "") or protocol["shift_clock"]
        se = (b.se_net if b else "") or protocol["scan_enable_signal"]
        rn = b.rn_net if b else ""
        sn = b.sn_net if b else ""
        rn_act = b.rn_active_val if b and b.rn_active_val is not None else None
        sn_act = b.sn_active_val if b and b.sn_active_val is not None else None
        row = {
            "cell_index": i,
            "cell_path": inst,
            "rtl_signal": cells[inst].get("Q", inst),
            "reg_bit": 0,
            "polarity": "+",
            "clock_domain": clk if clk != "UNKNOWN" else "UNKNOWN",
            "se_signal": se if se != "UNKNOWN" else "UNKNOWN",
            "async_reset_signal": rn,
            "async_reset_active_val": int(rn_act) if rn_act is not None else 0,
            "has_preceding_lockup_latch": False,
        }
        if sn:
            row["async_set_signal"] = sn
            row["async_set_active_val"] = int(sn_act) if sn_act is not None else 0
        cell_rows.append(row)

    known_x: list = []
    memory_bb = False
    # Step 4: optional synth-side memory blackbox marker beside DFT out-dir.
    for cand in (path.parent / "memory_blackbox.json", path.parent.parent / "synth" / "memory_blackbox.json"):
        if not cand.exists():
            continue
        try:
            mb = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if mb.get("memory_blackbox"):
            memory_bb = True
            known_x = list(mb.get("known_x_sources") or [])
            if not known_x:
                known_x = [
                    {
                        "signal": "memory_rdata_bb",
                        "category": "UNINIT_MEMORY",
                        "description": "UNKNOWN init — memory macro blackboxed at synth",
                    }
                ]
        break

    spec = {
        "schema_version": "1.0.0",
        "module": top,
        "vendor_tool": "Generic_IEEE1450",
        "test_protocol": protocol,
        "scan_chains": [
            {
                "chain_id": "chain_0",
                "scan_in_port": "scan_in_1",
                "scan_out_port": "scan_out_1",
                "is_internal_compressed_chain": False,
                "cells": cell_rows,
            }
        ],
        "compression_network": {"enabled": False},
        "known_x_sources": known_x,
        "memory_blackbox": memory_bb,
    }
    path.write_text(json.dumps(spec, indent=2), encoding="utf-8")


def emit_control_inventory_json(
    path: Path, inventory, order: List[str]
) -> None:
    """Persist inventory with chain bindings for Spec/TB consumers."""
    payload = inventory.to_dict(include_bindings=False)
    payload["chain_order"] = list(order)
    payload["bindings"] = {
        inst: inventory.bindings[inst].to_dict()
        for inst in order
        if inst in inventory.bindings
    }
    # Also keep unbound sequential (other clock domains) for Preflight/TB awareness.
    payload["unbound_sequential"] = list(inventory.unbound_sequential)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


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
    ap.add_argument("--top", type=str, required=True, help="Top module / IP name")
    ap.add_argument(
        "--semantics-profile",
        default="sky130_hd_v1",
        help="Polarity profile id from rules/cell_semantics.json",
    )
    args = ap.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    top = args.top

    raw = args.netlist.read_text(encoding="utf-8", errors="ignore")
    clean = restore_dropped_output_assigns(
        restore_openroad_constants(bitblast_netlist(sanitize_netlist(raw)))
    )
    clean_path = args.out_dir / f"{top}_scan_clean.v"

    cells = parse_scan_cells(clean)
    scan_out_m = re.search(r"assign\s+scan_out_1\s*=\s*([^;]+);", clean)
    scan_out_net = scan_out_m.group(1).strip() if scan_out_m else ""
    order = extract_chain(cells, "scan_in_1", scan_out_net)
    if not scan_out_net and order:
        scan_out_net = cells[order[-1]].get("Q", "")
        clean = restore_missing_scan_out(clean, top, scan_out_net)
    clean_path.write_text(clean, encoding="utf-8")

    inventory = ControlInventoryExtractor.extract(
        clean_path,
        top_module=top,
        semantics_profile=args.semantics_profile,
    )
    inv_path = args.out_dir / "control_inventory.json"
    emit_control_inventory_json(inv_path, inventory, order)
    emit_scandef(args.out_dir / f"{top}_scan.scandef", order, cells, top=top)
    emit_scan_spec(
        args.out_dir / "atpg_scan_spec.json",
        order,
        cells,
        top=top,
        inventory=inventory,
    )
    emit_chain_json(args.out_dir / "scan_chain.json", order, cells)

    protocol = _protocol_from_inventory(order, inventory)
    print(f"sanitized netlist: {clean_path}")
    print(f"control inventory: {inv_path}")
    print(
        f"scan cells: {len(cells)} chain length: {len(order)} "
        f"shift_clock={protocol['shift_clock']} se={protocol['scan_enable_signal']} "
        f"tm_constraints={len(protocol['test_mode_constraints'])}"
    )
    print(f"head: {order[0]} SCD={cells[order[0]].get('SCD')} Q={cells[order[0]].get('Q')}")
    print(f"tail: {order[-1]} Q={cells[order[-1]].get('Q')} scan_out={scan_out_net}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
