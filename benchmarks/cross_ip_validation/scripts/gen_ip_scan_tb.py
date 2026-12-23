#!/usr/bin/env python3
"""Generate Icarus scan-chain integrity TB from Control Inventory (no clk/rst name hardcoding)."""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple


DECL_RE = re.compile(
    r"^\s*(input|output)\s+(?:\[(\d+):(\d+)\]\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*;\s*$",
    re.M,
)


def pattern_bit(i: int) -> int:
    return (i * 3 + 1) & 1


def _sim_path(path: Path) -> str:
    """Normalize dump/flog paths for WSL Icarus when generators run on Windows."""
    s = str(path).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", s)
    if m:
        return f"/mnt/{m.group(1).lower()}/{m.group(2)}"
    return s


def _majority(counter: Counter) -> Optional[str]:
    if not counter:
        return None
    return counter.most_common(1)[0][0]


def _load_json(path: Optional[Path]) -> Optional[dict]:
    if path is None or not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_ports(netlist_text: str) -> Tuple[List[str], List[str]]:
    inputs: List[str] = []
    outputs: List[str] = []
    for m in DECL_RE.finditer(netlist_text):
        kind, msb, _lsb, name = m.group(1), m.group(2), m.group(3), m.group(4)
        if msb is not None:
            continue  # packed ports should already be blasted
        if kind == "input":
            inputs.append(name)
        else:
            outputs.append(name)
    return inputs, outputs


def _chain_order(inventory: dict, chain: dict) -> List[str]:
    order = inventory.get("chain_order")
    if isinstance(order, list) and order:
        return [str(x) for x in order]
    cells = chain.get("cells") or []
    return [str(c["inst"]) for c in cells if isinstance(c, dict) and c.get("inst")]


def _bindings_for(inventory: dict, order: Sequence[str]) -> Dict[str, dict]:
    bindings = inventory.get("bindings") or {}
    out: Dict[str, dict] = {}
    for inst in order:
        b = bindings.get(inst)
        if isinstance(b, dict):
            out[inst] = b
    return out


def _controls_index(inventory: dict) -> Dict[Tuple[str, str], dict]:
    return {
        (str(c["role"]), str(c["net"])): c
        for c in (inventory.get("controls") or [])
        if isinstance(c, dict) and c.get("role") and c.get("net")
    }


def _chain_control_nets(
    order: Sequence[str],
    bindings: Dict[str, dict],
    controls_by_key: Dict[Tuple[str, str], dict],
) -> Dict[str, List[dict]]:
    """Map role → distinct ControlNet dicts that fan out to at least one chain cell."""
    seen: Set[Tuple[str, str]] = set()
    by_role: Dict[str, List[dict]] = {
        "CLOCK": [],
        "ASYNC_RESET": [],
        "ASYNC_SET": [],
        "SCAN_ENABLE": [],
    }
    role_net_attr = {
        "CLOCK": "clk_net",
        "ASYNC_RESET": "rn_net",
        "ASYNC_SET": "sn_net",
        "SCAN_ENABLE": "se_net",
    }
    for inst in order:
        b = bindings.get(inst)
        if not b:
            continue
        for role, attr in role_net_attr.items():
            net = str(b.get(attr) or "")
            if not net:
                continue
            key = (role, net)
            if key in seen:
                continue
            cn = controls_by_key.get(key)
            if cn is None:
                continue
            seen.add(key)
            by_role[role].append(cn)
    return by_role


def _protocol_ports(
    *,
    inventory: dict,
    order: Sequence[str],
    bindings: Dict[str, dict],
    chain_controls: Dict[str, List[dict]],
    spec: Optional[dict],
    inputs: Sequence[str],
    outputs: Sequence[str],
) -> dict:
    """Resolve shift clock / SE / scan ports from inventory (+ Spec endpoints)."""
    clk_ctr: Counter = Counter()
    se_ctr: Counter = Counter()
    for inst in order:
        b = bindings.get(inst)
        if not b:
            continue
        if b.get("clk_net"):
            clk_ctr[str(b["clk_net"])] += 1
        if b.get("se_net"):
            se_ctr[str(b["se_net"])] += 1

    shift_clock = _majority(clk_ctr)
    se_signal = _majority(se_ctr)
    se_active = 1
    se_list = chain_controls.get("SCAN_ENABLE") or []
    if se_list and se_list[0].get("active_val") is not None:
        se_active = int(se_list[0]["active_val"])
    elif se_signal:
        for cn in inventory.get("controls") or []:
            if cn.get("role") == "SCAN_ENABLE" and cn.get("net") == se_signal:
                if cn.get("active_val") is not None:
                    se_active = int(cn["active_val"])
                break

    scan_in = "scan_in_1"
    scan_out = "scan_out_1"
    if spec:
        tp = spec.get("test_protocol") or {}
        if tp.get("shift_clock"):
            shift_clock = str(tp["shift_clock"])
        if tp.get("scan_enable_signal"):
            se_signal = str(tp["scan_enable_signal"])
        if tp.get("scan_enable_active_val") is not None:
            se_active = int(tp["scan_enable_active_val"])
        for ch in spec.get("scan_chains") or []:
            if isinstance(ch, dict):
                if ch.get("scan_in_port"):
                    scan_in = str(ch["scan_in_port"])
                if ch.get("scan_out_port"):
                    scan_out = str(ch["scan_out_port"])
                break

    missing = []
    if not shift_clock or shift_clock not in inputs:
        missing.append(f"shift_clock={shift_clock!r}")
    if not se_signal or se_signal not in inputs:
        missing.append(f"scan_enable={se_signal!r}")
    if scan_in not in inputs:
        missing.append(f"scan_in={scan_in!r}")
    if scan_out not in outputs:
        missing.append(f"scan_out={scan_out!r}")
    if missing:
        raise SystemExit(f"missing required scan ports in netlist: {', '.join(missing)}")

    return {
        "shift_clock": shift_clock,
        "se_signal": se_signal,
        "se_active": se_active,
        "scan_in": scan_in,
        "scan_out": scan_out,
    }


def _async_drive_plan(
    chain_controls: Dict[str, List[dict]],
) -> List[Tuple[str, int, int]]:
    """Return (net, active_val_or_0, safe_shift_val) for chain async controls."""
    rows: List[Tuple[str, int, int]] = []
    seen: Set[str] = set()
    for role in ("ASYNC_RESET", "ASYNC_SET"):
        for cn in chain_controls.get(role) or []:
            net = str(cn["net"])
            if net in seen:
                continue
            seen.add(net)
            active = int(cn["active_val"]) if cn.get("active_val") is not None else 0
            if cn.get("safe_shift_val") is not None:
                safe = int(cn["safe_shift_val"])
            else:
                safe = 1 - active
            rows.append((net, active, safe))
    return rows


def build_drive_plan(
    *,
    ports: dict,
    async_rows: Sequence[Tuple[str, int, int]],
    first_si_bit: int,
    other_inputs: Sequence[str],
) -> dict:
    shift_begin: Dict[str, int] = {
        ports["shift_clock"]: 0,
        ports["se_signal"]: int(ports["se_active"]),
        ports["scan_in"]: int(first_si_bit),
    }
    reg_inits: Dict[str, int] = {
        ports["shift_clock"]: 0,
        ports["se_signal"]: 0 if int(ports["se_active"]) == 1 else 1,
        ports["scan_in"]: int(first_si_bit),
    }
    for net, active, safe in async_rows:
        shift_begin[net] = safe
        reg_inits[net] = active
    for p in other_inputs:
        if p not in shift_begin:
            shift_begin[p] = 0
        if p not in reg_inits:
            reg_inits[p] = 0
    return {
        "schema_version": "1.0.0",
        "shift_begin_values": shift_begin,
        "toggling_clocks": [ports["shift_clock"]],
        "reg_inits": reg_inits,
        "unknown_nets": [],
        "shift_begin_unknown": False,
    }


def emit_tb(
    *,
    top: str,
    n_cells: int,
    bits: Sequence[int],
    inputs: Sequence[str],
    outputs: Sequence[str],
    ports: dict,
    async_rows: Sequence[Tuple[str, int, int]],
    scenario: str,
    vcd: Path,
    flog: Path,
) -> str:
    clk = ports["shift_clock"]
    se = ports["se_signal"]
    se_active = int(ports["se_active"])
    se_inactive = 0 if se_active == 1 else 1
    si = ports["scan_in"]
    so = ports["scan_out"]

    managed: Set[str] = {clk, se, si, so}
    managed.update(net for net, _a, _s in async_rows)

    other_inputs = [p for p in inputs if p not in managed]
    bit_lits = ", ".join(f"1'b{b}" for b in bits)

    # Declarations
    decl_lines: List[str] = [
        f"  reg {clk} = 1'b0;",
        f"  always #5 {clk} = ~{clk};",
    ]
    for net, active, _safe in async_rows:
        decl_lines.append(f"  reg {net} = 1'b{active};")
    decl_lines.append(f"  reg {se} = 1'b{se_inactive};")
    decl_lines.append(f"  reg {si} = 1'b0;")
    decl_lines.append(f"  wire {so};")
    for p in other_inputs:
        decl_lines.append(f"  reg {p} = 1'b0;")
    for p in outputs:
        if p != so:
            decl_lines.append(f"  wire {p};")

    port_conns = [f"    .{p}({p})" for p in list(inputs) + list(outputs)]
    ports_txt = ",\n".join(port_conns)

    dump_sigs = [clk] + [n for n, _a, _s in async_rows] + [se, si, so]
    dump_list = ", ".join(dump_sigs)

    assert_async = "\n".join(f"    {net} = 1'b{active};" for net, active, _s in async_rows)
    release_async = "\n".join(f"    {net} = 1'b{safe};" for net, _a, safe in async_rows)

    vcd_s = _sim_path(vcd)
    flog_s = _sim_path(flog)

    return f"""`timescale 1ns / 1ps
module tb_{top}_scan;
  localparam integer N = {n_cells};
{chr(10).join(decl_lines)}

  {top} dut (
{ports_txt}
  );

  reg [0:N-1] pat;
  integer shift_i;
  integer mism;
  integer flog_fd;
  integer cycle;

  initial begin
    pat = {{{bit_lits}}};
    mism = 0;
    cycle = 0;
    flog_fd = $fopen("{flog_s}", "w");
    $dumpfile("{vcd_s}");
    // Scan-port-only dump for chain integrity (full dut dump is GB-scale at 5k+ cells).
    $dumpvars(0, {dump_list});
    $dumpoff;

{assert_async}
    {se} = 1'b{se_inactive};
    {si} = pat[0];
    repeat (4) @(posedge {clk});
    @(negedge {clk});
{release_async}
    {se} = 1'b{se_active};
    // TP:SHIFT_BEGIN
    $dumpon;

    for (shift_i = 0; shift_i < (2*N); shift_i = shift_i + 1) begin
      @(posedge {clk});
      cycle = cycle + 1;
      {si} = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
      #1;
      if (shift_i >= (N-1) && shift_i < (2*N-1)) begin
        if ({so} !== pat[shift_i-(N-1)]) begin
          mism = mism + 1;
          $fdisplay(flog_fd, "pattern {scenario}, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                    shift_i-(N-1), pat[shift_i-(N-1)], {so});
        end
      end
    end
    $fclose(flog_fd);
    $display("SCENARIO {scenario} mismatches=%0d", mism);
    $finish;
  end
endmodule
"""

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--netlist", type=Path, required=True)
    ap.add_argument("--chain-json", type=Path, required=True)
    ap.add_argument("--inventory", type=Path, required=True, help="control_inventory.json")
    ap.add_argument("--spec", type=Path, default=None, help="Optional atpg_scan_spec.json")
    ap.add_argument("--top", required=True)
    ap.add_argument("--scenario", default="u0_clean")
    ap.add_argument("--vcd", type=Path, required=True)
    ap.add_argument("--flog", type=Path, required=True)
    ap.add_argument("--tb", type=Path, required=True)
    ap.add_argument(
        "--drive-plan",
        type=Path,
        default=None,
        help="Output drive_plan.json (default: alongside --tb)",
    )
    args = ap.parse_args()

    chain = _load_json(args.chain_json)
    inventory = _load_json(args.inventory)
    if chain is None or inventory is None:
        raise SystemExit("chain-json and inventory are required and must be valid JSON")
    spec = _load_json(args.spec)

    n_cells = int(chain["length"])
    bits = [pattern_bit(i) for i in range(n_cells)]
    text = args.netlist.read_text(encoding="utf-8", errors="ignore")
    inputs, outputs = _parse_ports(text)

    order = _chain_order(inventory, chain)
    bindings = _bindings_for(inventory, order)
    controls_by_key = _controls_index(inventory)
    chain_controls = _chain_control_nets(order, bindings, controls_by_key)
    ports = _protocol_ports(
        inventory=inventory,
        order=order,
        bindings=bindings,
        chain_controls=chain_controls,
        spec=spec,
        inputs=inputs,
        outputs=outputs,
    )
    async_rows = _async_drive_plan(chain_controls)

    managed = {ports["shift_clock"], ports["se_signal"], ports["scan_in"], ports["scan_out"]}
    managed.update(n for n, _a, _s in async_rows)
    other_inputs = [p for p in inputs if p not in managed]

    drive_plan = build_drive_plan(
        ports=ports,
        async_rows=async_rows,
        first_si_bit=bits[0] if bits else 0,
        other_inputs=other_inputs,
    )
    drive_plan_path = args.drive_plan or (args.tb.parent / "drive_plan.json")

    tb = emit_tb(
        top=args.top,
        n_cells=n_cells,
        bits=bits,
        inputs=inputs,
        outputs=outputs,
        ports=ports,
        async_rows=async_rows,
        scenario=args.scenario,
        vcd=args.vcd,
        flog=args.flog,
    )
    args.tb.parent.mkdir(parents=True, exist_ok=True)
    args.tb.write_text(tb, encoding="utf-8")
    drive_plan_path.parent.mkdir(parents=True, exist_ok=True)
    drive_plan_path.write_text(json.dumps(drive_plan, indent=2), encoding="utf-8")

    print(
        f"wrote {args.tb} scenario={args.scenario} N={n_cells} "
        f"clk={ports['shift_clock']} se={ports['se_signal']} "
        f"async_released={len(async_rows)} drive_plan={drive_plan_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
