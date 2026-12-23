#!/usr/bin/env python3
"""
Step 4: Make Yosys `memory -nomap` netlists OpenROAD-safe (no array regs).

  - Large / uninitialized RAMs → drop array + writes; drive reads with X (UNINIT_MEMORY)
  - Small initialized ROMs with plain ids (_123_) → nested ternary assigns

Usage:
  python3 scrub_verilog_memory_arrays.py --in net.v --out net_scrubbed.v [--mark memory_blackbox.json]
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple


_RE_ARRAY = re.compile(
    r"(?P<indent>^\s*)reg\s+(?P<width>\[[^\]]+\])\s+(?P<name>\\[^\s]+|\w+)\s+(?P<depth>\[[^\]]+\])\s*;",
    re.M,
)


def _bits(rng: str) -> int:
    m = re.match(r"\[(\d+)\s*:\s*(\d+)\]", rng.strip())
    if not m:
        return 1
    return abs(int(m.group(1)) - int(m.group(2))) + 1


def _match_brackets(text: str, open_idx: int) -> int:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "[":
        return -1
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "[":
            depth += 1
        elif text[i] == "]":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _find_initial_block(text: str, decl_end: int) -> Optional[Tuple[int, int, str]]:
    rest = text[decl_end:]
    m = re.match(r"\s*initial\s+begin\b", rest)
    if not m:
        return None
    # Find matching end
    start = decl_end + m.start()
    depth = 0
    i = decl_end + m.end() - len("begin")
    # scan from 'begin'
    begin_at = text.find("begin", start)
    if begin_at < 0:
        return None
    i = begin_at
    while i < len(text):
        if text.startswith("begin", i) and (i == begin_at or not text[i - 1].isalnum()):
            depth += 1
            i += 5
            continue
        if text.startswith("end", i) and (i + 3 >= len(text) or not (text[i + 3].isalnum() or text[i + 3] == "_")):
            depth -= 1
            i += 3
            if depth == 0:
                return start, i, text[start:i]
            continue
        i += 1
    return None


def _parse_rom_init(init_text: str, name: str) -> Optional[Dict[int, str]]:
    lit: Dict[int, str] = {}
    pat = re.compile(rf"{re.escape(name)}\s*\[\s*(\d+)\s*\]\s*=\s*([^;]+);")
    for m in pat.finditer(init_text):
        lit[int(m.group(1))] = m.group(2).strip()
    return lit or None


def _ternary_rom(width: str, addr_expr: str, table: Dict[int, str]) -> str:
    wbits = _bits(width)
    expr = f"{wbits}'b0"
    for idx in sorted(table.keys(), reverse=True):
        expr = f"((({addr_expr}) == {idx}) ? ({table[idx]}) : ({expr}))"
    return expr


def _rewrite_indexed_uses(text: str, name: str, replacer) -> Tuple[str, int]:
    """Replace name[balanced_idx] via replacer(idx_expr)->str. Exact name match (find)."""
    n = 0
    out_parts: List[str] = []
    i = 0
    while True:
        hit = text.find(name, i)
        if hit < 0:
            out_parts.append(text[i:])
            break
        # Don't match a prefix of a longer token (next char alnum/_/./\)
        after = hit + len(name)
        if after < len(text) and (text[after].isalnum() or text[after] in "._\\"):
            out_parts.append(text[i:after])
            i = after
            continue
        j = after
        while j < len(text) and text[j] in " \t":
            j += 1
        if j >= len(text) or text[j] != "[":
            out_parts.append(text[i:after])
            i = after
            continue
        close = _match_brackets(text, j)
        if close < 0:
            out_parts.append(text[i:after])
            i = after
            continue
        out_parts.append(text[i:hit])
        idx_expr = text[j + 1 : close]
        out_parts.append(replacer(idx_expr))
        n += 1
        i = close + 1
    return "".join(out_parts), n


def scrub_text(text: str, *, large_bit_threshold: int = 512) -> Tuple[str, dict]:
    stats = {
        "arrays_seen": 0,
        "roms_lowered": 0,
        "rams_blackboxed": 0,
        "bits_blackboxed": 0,
        "known_x_signals": [],
        "read_rewrites": 0,
        "write_blocks_removed": 0,
    }

    metas: List[dict] = []
    for m in _RE_ARRAY.finditer(text):
        stats["arrays_seen"] += 1
        name = m.group("name")
        width = m.group("width")
        depth = m.group("depth")
        total_bits = _bits(width) * _bits(depth)
        init = _find_initial_block(text, m.end())
        metas.append(
            {
                "name": name,
                "width": width,
                "depth": depth,
                "total_bits": total_bits,
                "decl_span": (m.start(), m.end()),
                "init_span": (init[0], init[1]) if init else None,
                "init_text": init[2] if init else None,
            }
        )

    # Classify: keep small ROMs for a follow-up Yosys `memory` map; scrub large RAMs only.
    rams: List[dict] = []
    for meta in metas:
        plain = bool(re.fullmatch(r"\w+", meta["name"]))
        if (
            meta["init_text"]
            and plain
            and meta["total_bits"] <= max(large_bit_threshold * 4, 4096)
        ):
            stats["roms_lowered"] += 1  # kept for Yosys; counted as "left for rommap"
            continue
        rams.append(meta)

    out = text
    # Remove RAM decls only (ROM arrays stay for Yosys memory map).
    for meta in sorted(rams, key=lambda r: r["decl_span"][0], reverse=True):
        a, b = meta["decl_span"]
        out = out[:a] + out[b:]

    # RAM → X wire + drop writes
    for ram in rams:
        name = ram["name"]
        width = ram["width"]
        w_bits = _bits(width)
        x_lit = f"{{{w_bits}{{1'bx}}}}"
        safe_id = re.sub(r"[^A-Za-z0-9_]", "_", name.lstrip("\\"))
        wire_name = f"memory_rdata_bb_{safe_id}"[:80]

        # Remove always blocks containing writes to this memory
        always_pat = re.compile(r"always\s*@\s*\([^)]*\)\s*(?:begin\b)?")
        removals: List[Tuple[int, int]] = []
        for am in always_pat.finditer(out):
            window = out[am.start() : am.start() + 1200]
            if name not in window or "<=" not in window:
                continue
            if re.match(r"always\s*@\s*\([^)]*\)\s*begin\b", window):
                end_m = re.search(r"\bend\b", window)
                if not end_m:
                    continue
                end = am.start() + end_m.end()
            else:
                semi = window.find(";")
                if semi < 0:
                    continue
                end = am.start() + semi + 1
            if name in out[am.start() : end] and "<=" in out[am.start() : end]:
                removals.append((am.start(), end))
                stats["write_blocks_removed"] += 1
        for a, b in sorted(removals, key=lambda s: s[0], reverse=True):
            out = out[:a] + "  // memory_blackbox: write dropped\n" + out[b:]

        out, n = _rewrite_indexed_uses(out, name, lambda _idx, w=wire_name: w)
        stats["read_rewrites"] += n

        if wire_name not in stats["known_x_signals"]:
            # Insert before endmodule so we never break Yosys port wire pairings.
            decl = (
                f"\n  // UNINIT_MEMORY blackbox\n"
                f"  wire {width} {wire_name};\n"
                f"  assign {wire_name} = {w_bits}'bx;\n"
            )
            em = re.search(r"^\s*endmodule\b", out, re.M)
            if em:
                out = out[: em.start()] + decl + out[em.start() :]
            else:
                out = out + decl
            stats["known_x_signals"].append(wire_name)

        stats["rams_blackboxed"] += 1
        stats["bits_blackboxed"] += int(ram["total_bits"])

    return out, stats


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--in", dest="inp", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--mark", type=Path, default=None)
    ap.add_argument("--large-bit-threshold", type=int, default=512)
    args = ap.parse_args(argv)

    text = args.inp.read_text(encoding="utf-8", errors="ignore")
    scrubbed, stats = scrub_text(text, large_bit_threshold=args.large_bit_threshold)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(scrubbed, encoding="utf-8")
    print(
        f"[scrub] arrays={stats['arrays_seen']} roms={stats['roms_lowered']} "
        f"rams={stats['rams_blackboxed']} bits_bb={stats['bits_blackboxed']} "
        f"reads={stats['read_rewrites']} writes_rm={stats['write_blocks_removed']} -> {args.out}"
    )

    if args.mark is not None:
        payload: Dict = {}
        if args.mark.exists():
            try:
                payload = json.loads(args.mark.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
        payload["memory_blackbox"] = True
        payload["scrub_stats"] = stats
        known = list(payload.get("known_x_sources") or [])
        existing = {k.get("signal") for k in known if isinstance(k, dict)}
        for sig in stats.get("known_x_signals") or []:
            if sig in existing:
                continue
            known.append(
                {
                    "signal": sig,
                    "category": "UNINIT_MEMORY",
                    "description": "UNKNOWN init — SRAM/memory array blackboxed for OpenROAD",
                }
            )
        if not known:
            known.append(
                {
                    "signal": "memory_rdata_bb",
                    "category": "UNINIT_MEMORY",
                    "description": "UNKNOWN init — memory blackboxed at synth",
                }
            )
        payload["known_x_sources"] = known
        args.mark.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"[scrub] updated mark {args.mark}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
