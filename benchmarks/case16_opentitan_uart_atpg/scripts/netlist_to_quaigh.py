#!/usr/bin/env python3
"""Convert the Case 16 SKY130 scan netlist into a Quaigh combinational BENCH model."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Dict, List, Tuple


CELL_HDR_RE = re.compile(r'\bcell\s*\(\s*"?([A-Za-z0-9_]+)"?\s*\)\s*\{')
PIN_HDR_RE = re.compile(r'\bpin\s*\(\s*"?([A-Za-z0-9_]+)"?\s*\)\s*\{')
FUNC_RE = re.compile(r'\bfunction\s*:\s*"([^"]+)"\s*;')
INST_RE = re.compile(
    r"(sky130_fd_sc_hd__[A-Za-z0-9_]+)\s+(\S+)\s*\((.*?)\)\s*;",
    re.S,
)
PIN_RE = re.compile(r"\.([A-Za-z0-9_]+)\s*\(\s*([^)]+?)\s*\)")
DECL_RE = re.compile(
    r"^\s*(input|output|wire)\s+(?:\[(\d+):(\d+)\]\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*;\s*$",
    re.M,
)
ASSIGN_RE = re.compile(r"^\s*assign\s+(\S+)\s*=\s*([^;]+);", re.M)
SCAN_CELLS = {
    "sky130_fd_sc_hd__sdfrbp_1",
    "sky130_fd_sc_hd__sdfsbp_2",
    "sky130_fd_sc_hd__sedfxtp_1",
}
TIED_INPUTS = {
    "clk_i": None,
    "rst_ni": "1",
    "scan_enable_1": "0",
}


def extract_braced(text: str, brace_pos: int) -> str:
    depth = 0
    for i, ch in enumerate(text[brace_pos:], brace_pos):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[brace_pos : i + 1]
    raise ValueError("unbalanced braces in Liberty file")


def parse_liberty(path: Path) -> Dict[str, Dict[str, str]]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    cells: Dict[str, Dict[str, str]] = {}
    for m in CELL_HDR_RE.finditer(text):
        body = extract_braced(text, m.end() - 1)
        funcs: Dict[str, str] = {}
        for pm in PIN_HDR_RE.finditer(body):
            pbody = extract_braced(body, pm.end() - 1)
            fm = FUNC_RE.search(pbody)
            if fm:
                funcs[pm.group(1)] = fm.group(1).strip()
        cells[m.group(1)] = funcs
    return cells


class BenchBuilder:
    def __init__(self) -> None:
        self.inputs: List[str] = []
        self.outputs: List[str] = []
        self.gates: List[str] = []
        self._n = 0
        self.defined = {"gnd", "vdd"}

    def add_input(self, name: str) -> str:
        if name not in self.inputs:
            self.inputs.append(name)
            self.defined.add(name)
        return name

    def add_output(self, name: str) -> None:
        if name not in self.outputs:
            self.outputs.append(name)

    def new_net(self, prefix: str = "n") -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    def emit(self, dst: str, expr: str) -> str:
        self.gates.append(f"{dst} = {expr}")
        self.defined.add(dst)
        return dst

    def buf(self, src: str, dst: str | None = None) -> str:
        dst = dst or self.new_net("b")
        return self.emit(dst, f"BUF({src})")

    def inv(self, src: str) -> str:
        return self.emit(self.new_net("i"), f"NOT({src})")

    def op(self, kind: str, args: List[str]) -> str:
        if len(args) == 1 and kind in {"AND", "OR"}:
            return args[0]
        return self.emit(self.new_net(kind.lower()), f"{kind}({', '.join(args)})")


class LibExprCompiler:
    def __init__(self, builder: BenchBuilder, pin_to_net: Dict[str, str]) -> None:
        self.b = builder
        self.pin_to_net = pin_to_net
        self.s = ""
        self.i = 0

    def compile(self, expr: str) -> str:
        self.s = expr.strip()
        self.i = 0
        net = self.parse_or()
        self.skip()
        if self.i != len(self.s):
            raise ValueError(f"unparsed Liberty expr tail: {self.s[self.i:]} in {expr}")
        return net

    def skip(self) -> None:
        while self.i < len(self.s) and self.s[self.i].isspace():
            self.i += 1

    def parse_or(self) -> str:
        args = [self.parse_and()]
        while True:
            self.skip()
            if self.i < len(self.s) and self.s[self.i] in "|+":
                self.i += 1
                args.append(self.parse_and())
            else:
                break
        return self.b.op("OR", args)

    def parse_and(self) -> str:
        args = [self.parse_unary()]
        while True:
            self.skip()
            if self.i < len(self.s) and self.s[self.i] in "&*":
                self.i += 1
                args.append(self.parse_unary())
            else:
                break
        return self.b.op("AND", args)

    def parse_unary(self) -> str:
        self.skip()
        if self.i < len(self.s) and self.s[self.i] == "!":
            self.i += 1
            return self.b.inv(self.parse_unary())
        net = self.parse_primary()
        self.skip()
        while self.i < len(self.s) and self.s[self.i] == "'":
            self.i += 1
            net = self.b.inv(net)
            self.skip()
        return net

    def parse_primary(self) -> str:
        self.skip()
        if self.i < len(self.s) and self.s[self.i] == "(":
            self.i += 1
            net = self.parse_or()
            self.skip()
            if self.i >= len(self.s) or self.s[self.i] != ")":
                raise ValueError(f"missing ')' in Liberty expr {self.s}")
            self.i += 1
            return net
        if self.s.startswith("0", self.i) and (self.i + 1 == len(self.s) or not self.s[self.i + 1].isalnum()):
            self.i += 1
            return "gnd"
        if self.s.startswith("1", self.i) and (self.i + 1 == len(self.s) or not self.s[self.i + 1].isalnum()):
            self.i += 1
            return "vdd"
        m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", self.s[self.i :])
        if not m:
            raise ValueError(f"bad Liberty token at {self.s[self.i:]} in {self.s}")
        tok = m.group(0)
        self.i += len(tok)
        if tok not in self.pin_to_net:
            raise KeyError(f"Liberty pin {tok} missing in instance map {self.pin_to_net}")
        return self.pin_to_net[tok]


def net_or_const(raw: str, builder: BenchBuilder) -> str:
    s = raw.strip()
    if s in {"1'b0", "1'h0", "1'b0"}:
        return "gnd"
    if s in {"1'b1", "1'h1"}:
        return "vdd"
    if s in TIED_INPUTS:
        tied = TIED_INPUTS[s]
        if tied == "0":
            return "gnd"
        if tied == "1":
            return "vdd"
    return s


def parse_ports(text: str) -> Tuple[List[str], List[str]]:
    inputs: List[str] = []
    outputs: List[str] = []
    for m in DECL_RE.finditer(text):
        kind, name = m.group(1), m.group(4)
        if kind == "input":
            inputs.append(name)
        elif kind == "output":
            outputs.append(name)
    return inputs, outputs


def convert(
    netlist: Path,
    liberty: Path,
    chain_json: Path,
    out_bench: Path,
    out_map: Path,
) -> None:
    text = netlist.read_text(encoding="utf-8", errors="ignore")
    lib = parse_liberty(liberty)
    chain = json.loads(chain_json.read_text(encoding="utf-8"))
    builder = BenchBuilder()
    pi_names, po_names = parse_ports(text)

    for pi in pi_names:
        if pi in TIED_INPUTS:
            continue
        builder.add_input(pi)

    flop_q: List[str] = []
    flop_inst: List[str] = []
    for cell in chain["cells"]:
        q = cell["q"]
        flop_q.append(q)
        flop_inst.append(cell["inst"])
        builder.add_input(q)

    for m in ASSIGN_RE.finditer(text):
        dst, src = m.group(1).strip(), net_or_const(m.group(2), builder)
        builder.buf(src, dst)

    scan_pins: Dict[str, Dict[str, str]] = {}
    ns_by_inst: Dict[str, str] = {}
    used_cells = set()
    for m in INST_RE.finditer(text):
        cell_type, inst, body = m.group(1), m.group(2), m.group(3)
        used_cells.add(cell_type)
        pins = {p: net_or_const(n, builder) for p, n in PIN_RE.findall(body)}
        if cell_type in SCAN_CELLS:
            q = pins["Q"]
            d = pins["D"]
            scd = pins["SCD"]
            sce = pins["SCE"]
            n_sce = builder.inv(sce)
            func_d = builder.op("AND", [d, n_sce])
            scan_d = builder.op("AND", [scd, sce])
            muxed = builder.op("OR", [func_d, scan_d])
            if cell_type == "sky130_fd_sc_hd__sedfxtp_1":
                de = pins["DE"]
                n_de = builder.inv(de)
                hold = builder.op("AND", [q, n_de, n_sce])
                load = builder.op("AND", [d, de, n_sce])
                ns = builder.op("OR", [load, hold, scan_d])
            elif cell_type == "sky130_fd_sc_hd__sdfrbp_1":
                rst_n = pins["RESET_B"]
                ns = builder.op("AND", [muxed, rst_n])
            elif cell_type == "sky130_fd_sc_hd__sdfsbp_2":
                set_n = pins["SET_B"]
                n_set = builder.inv(set_n)
                ns = builder.op("OR", [builder.op("AND", [muxed, set_n]), n_set])
            else:
                raise RuntimeError(cell_type)
            ns_name = f"ns_{inst}"
            builder.buf(ns, ns_name)
            ns_by_inst[inst] = ns_name
            scan_pins[inst] = pins
            continue

        funcs = lib.get(cell_type)
        if not funcs:
            raise RuntimeError(f"no Liberty functions for {cell_type}")
        compiler_pins = dict(pins)
        for out_pin, expr in funcs.items():
            if out_pin not in pins:
                continue
            net = LibExprCompiler(builder, compiler_pins).compile(expr)
            builder.buf(net, pins[out_pin])

    missing = [c for c in used_cells if c not in SCAN_CELLS and c not in lib]
    if missing:
        raise RuntimeError(f"Liberty missing cells: {missing}")

    ns_names = [ns_by_inst[inst] for inst in flop_inst]
    for po in po_names:
        if po == "scan_out_1":
            continue
        if po not in builder.defined:
            builder.buf("gnd", po)
        builder.add_output(po)
    for ns in ns_names:
        builder.add_output(ns)

    undefined = []
    for line in builder.gates:
        rhs = line.split("=", 1)[1]
        for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", rhs):
            if tok in {"BUF", "NOT", "AND", "OR", "NAND", "NOR", "XOR", "XNOR"}:
                continue
            if tok not in builder.defined:
                undefined.append(tok)
    if undefined:
        raise RuntimeError(f"undefined BENCH nets sample={sorted(set(undefined))[:12]}")

    lines = ["# Case 16 OpenTitan UART full-scan combinational model", ""]
    lines += [f"INPUT({n})" for n in builder.inputs]
    lines.append("")
    lines += [f"OUTPUT({n})" for n in builder.outputs]
    lines.append("")
    lines += builder.gates
    lines.append("")
    out_bench.write_text("\n".join(lines), encoding="utf-8")

    payload = {
        "pi_names": [n for n in builder.inputs if n not in flop_q],
        "flop_q_names": flop_q,
        "flop_insts": flop_inst,
        "flop_ns_names": ns_names,
        "po_names": [n for n in builder.outputs if n not in ns_names],
        "tied_inputs": {k: v for k, v in TIED_INPUTS.items() if v is not None},
        "n_pi": len([n for n in builder.inputs if n not in flop_q]),
        "n_ff": len(flop_q),
        "bench": str(out_bench),
    }
    # Preserve BENCH input order: original PIs first, then flop Qs in chain order.
    payload["bench_inputs"] = builder.inputs
    out_map.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(
        f"wrote {out_bench} inputs={len(builder.inputs)} "
        f"outputs={len(builder.outputs)} gates={len(builder.gates)} flops={len(flop_q)}"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--netlist", type=Path, required=True)
    ap.add_argument("--liberty", type=Path, required=True)
    ap.add_argument("--chain-json", type=Path, required=True)
    ap.add_argument("--bench", type=Path, required=True)
    ap.add_argument("--map", type=Path, required=True)
    args = ap.parse_args()
    args.bench.parent.mkdir(parents=True, exist_ok=True)
    convert(args.netlist, args.liberty, args.chain_json, args.bench, args.map)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
