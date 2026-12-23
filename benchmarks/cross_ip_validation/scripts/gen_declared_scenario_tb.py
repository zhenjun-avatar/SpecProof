#!/usr/bin/env python3
"""
Flow 07: Generate load/capture/unload TB for one declared scenario.

Targets come only from scenario_target_resolver (Spec/Inventory/chain).
Fail-closed when target_rule cannot resolve — no pin-name preference tables.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.scenario_target_resolver import resolve_target_rule  # noqa: E402


def _load_gen_ip_scan_tb():
    path = Path(__file__).resolve().parent / "gen_ip_scan_tb.py"
    spec = importlib.util.spec_from_file_location("gen_ip_scan_tb", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sim_path(path: Path) -> str:
    s = str(path).replace("\\", "/")
    import re

    m = re.match(r"^([A-Za-z]):/(.*)$", s)
    if m:
        return f"/mnt/{m.group(1).lower()}/{m.group(2)}"
    return s


def _blind_dump_q_nets(
    *,
    dump_mode: str,
    chain_q_nets: Sequence[str],
    stride: int,
    max_nets: int,
) -> str:
    """
    Observability for blind tests: NEVER consult force_inst / injection site.

    Modes:
      blind_scan_q_nets — all chain Q nets
      blind_scan_q_nets_uniform — every `stride`-th Q (cap at max_nets), start at 0
    """
    nets = [n for n in chain_q_nets if n]
    if not nets:
        raise SystemExit(f"dump_mode={dump_mode!r} requires chain Q nets (chain-json)")
    if dump_mode == "blind_scan_q_nets_uniform":
        stride = max(1, int(stride))
        picked = nets[::stride]
        if max_nets > 0 and len(picked) > max_nets:
            # Keep HEAD/MID/TAIL anchors inside the uniform budget without fault knowledge.
            n = len(nets)
            must = {nets[0], nets[n // 2], nets[n - 1]}
            rest = [q for q in picked if q not in must]
            budget = max(0, max_nets - len(must))
            picked = [q for q in nets if q in must] + rest[:budget]
        nets = picked
    lines: List[str] = []
    chunk = 64
    for i in range(0, len(nets), chunk):
        part = ", ".join(f"dut.{n}" for n in nets[i : i + chunk])
        lines.append(f"    $dumpvars(0, {part});")
    return "\n".join(lines)


def emit_scenario_tb(
    *,
    top: str,
    n_cells: int,
    bits: Sequence[int],
    inputs: Sequence[str],
    outputs: Sequence[str],
    ports: dict,
    async_rows: Sequence[Tuple[str, int, int]],
    scenario_id: str,
    fault_class: str,
    vcd: Path,
    flog: Path,
    x_pin: Optional[str],
    force_inst: Optional[str],
    force_pin: str,
    capture_pulses: int,
    dump_mode: str,
    chain_cell_insts: Optional[Sequence[str]] = None,
    chain_q_nets: Optional[Sequence[str]] = None,
    force_insts: Optional[Sequence[str]] = None,
    inject_at_shift: int = 20,
    inject_width: int = 4,
    dump_stride: int = 8,
    dump_max_nets: int = 256,
    blind_dump: bool = False,
    force_value: int = 1,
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

    decl: List[str] = [
        f"  reg {clk} = 1'b0;",
        f"  always #5 {clk} = ~{clk};",
    ]
    for net, active, _safe in async_rows:
        decl.append(f"  reg {net} = 1'b{active};")
    decl.append(f"  reg {se} = 1'b{se_inactive};")
    decl.append(f"  reg {si} = 1'b0;")
    decl.append(f"  wire {so};")
    for p in other_inputs:
        decl.append(f"  reg {p} = 1'b0;")
    for p in outputs:
        if p != so:
            decl.append(f"  wire {p};")

    port_conns = ",\n".join(f"    .{p}({p})" for p in list(inputs) + list(outputs))
    dump_sigs = [clk] + [n for n, _a, _s in async_rows] + [se, si, so]
    if x_pin and x_pin not in dump_sigs:
        dump_sigs.append(x_pin)
    dump_list = ", ".join(dump_sigs)

    forces = [f for f in (force_insts or ([force_inst] if force_inst else [])) if f]

    # Dump budget (flat Yosys):
    # - Blind modes MUST NOT consult force_inst (no information leak from injection site).
    # - Legacy plus_forced / force-neighborhood anchors remain for non-blind S4 harnesses only.
    if blind_dump or dump_mode.startswith("blind_"):
        mode = dump_mode if dump_mode.startswith("blind_") else "blind_scan_q_nets"
        if mode not in ("blind_scan_q_nets", "blind_scan_q_nets_uniform"):
            mode = "blind_scan_q_nets"
        dump_extra = _blind_dump_q_nets(
            dump_mode=mode,
            chain_q_nets=chain_q_nets or [],
            stride=dump_stride,
            max_nets=dump_max_nets,
        )
    elif dump_mode in (
        "scan_q_nets",
        "scan_q_nets_plus_forced",
        "scan_q_nets_anchors",
        "scan_q_nets_anchors_plus_forced",
    ):
        nets = [n for n in (chain_q_nets or []) if n]
        if not nets:
            raise SystemExit(f"dump_mode={dump_mode!r} requires chain Q nets (chain-json)")
        n = len(nets)
        if "anchors" in dump_mode:
            idxs = {0, n // 2, n - 1}
            # Non-blind legacy: may enlarge dump around forced cells.
            if forces and chain_cell_insts:
                for fi_name in forces:
                    try:
                        fi = list(chain_cell_insts).index(fi_name)
                    except ValueError:
                        continue
                    idxs.update({max(0, fi - 1), fi, min(n - 1, fi + 1)})
            nets = [nets[i] for i in sorted(idxs) if 0 <= i < n]
        lines = []
        chunk = 64
        for i in range(0, len(nets), chunk):
            part = ", ".join(f"dut.{n}" for n in nets[i : i + chunk])
            lines.append(f"    $dumpvars(0, {part});")
        if dump_mode.endswith("_plus_forced") and forces:
            for fi_name in forces:
                lines.append(f"    $dumpvars(1, dut.{fi_name});")
        dump_extra = "\n".join(lines)
    elif dump_mode in ("scan_chain_cells", "scan_chain_cells_plus_forced"):
        insts = list(chain_cell_insts or [])
        for fi_name in forces:
            if fi_name not in insts:
                insts.append(fi_name)
        if not insts:
            raise SystemExit(
                f"dump_mode={dump_mode!r} requires chain cell instances (pass chain-json)"
            )
        dump_extra = "\n".join(f"    $dumpvars(1, dut.{inst});" for inst in insts)
    elif dump_mode == "forced_cell_only":
        if not forces:
            raise SystemExit("forced_cell_only dump requires force_inst")
        dump_extra = "\n".join(f"    $dumpvars(1, dut.{fi_name});" for fi_name in forces)
    elif dump_mode in (
        "dut_l1_plus_scan_and_x_pin",
        "dut_l1_plus_forced_cell",
        "dut_l1",
        "scan_ports_or_dut_l1",
    ):
        dump_extra = "    $dumpvars(1, dut);"
    else:
        dump_extra = ""

    assert_async = "\n".join(f"    {net} = 1'b{active};" for net, active, _s in async_rows)
    release_async = "\n".join(f"    {net} = 1'b{safe};" for net, _a, safe in async_rows)

    inj = max(1, int(inject_at_shift))
    inj_w = max(1, int(inject_width))
    # Default stuck-at-1: stuck-at-0 on HEAD is invisible to shift-invariant when unload SI=0.
    fv = 1 if int(force_value) else 0
    force_lines = "\n".join(f"    force dut.{fi}.{force_pin} = 1'b{fv};" for fi in forces)
    release_lines = "\n".join(f"    release dut.{fi}.{force_pin};" for fi in forces)

    # Shared 2*N flush with optional mid-shift control glitch (reset / SE / clock).
    def _flush_with_glitch(glitch_on: str, glitch_off: str) -> str:
        return f"""
    // SHIFT FLUSH with mid-shift control glitch at shift_i=={inj}..{inj}+{inj_w}-1
    for (shift_i = 0; shift_i < (2*N); shift_i = shift_i + 1) begin
      if (shift_i == {inj}) begin
{glitch_on}
      end
      if (shift_i == {inj + inj_w}) begin
{glitch_off}
      end
      @(posedge {clk});
      cycle = cycle + 1;
      {si} = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
      #1;
      if (shift_i >= (N-1) && shift_i < (2*N-1)) begin
        if ({so} !== pat[shift_i-(N-1)]) begin
          mism = mism + 1;
          $fdisplay(flog_fd, "pattern {scenario_id}, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                    shift_i-(N-1), pat[shift_i-(N-1)], {so});
        end
      end
    end
"""

    # Body by fault class
    if fault_class == "NONE":
        # Chain integrity: continuous 2*N flush (same as gate U0 / gen_ip_scan_tb).
        body = f"""
    // SHIFT FLUSH (load + unload overlapping): 2*N cycles, compare SO to pat
    for (shift_i = 0; shift_i < (2*N); shift_i = shift_i + 1) begin
      @(posedge {clk});
      cycle = cycle + 1;
      {si} = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
      #1;
      if (shift_i >= (N-1) && shift_i < (2*N-1)) begin
        if ({so} !== pat[shift_i-(N-1)]) begin
          mism = mism + 1;
          $fdisplay(flog_fd, "pattern {scenario_id}, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                    shift_i-(N-1), pat[shift_i-(N-1)], {so});
        end
      end
    end
"""
    elif fault_class == "ASYNC_PRIMARY_X_AT_CAPTURE":
        if not x_pin:
            raise SystemExit("ASYNC_PRIMARY_X_AT_CAPTURE requires resolved x_pin")
        body = f"""
    for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
      @(posedge {clk});
      cycle = cycle + 1;
      {si} = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
    end
    @(negedge {clk});
    {se} = 1'b{se_inactive};
    {x_pin} = 1'bx;
    repeat ({max(1, capture_pulses)}) @(posedge {clk});
    @(negedge {clk});
    {se} = 1'b{se_active};
    {si} = 1'b0;
    for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
      @(posedge {clk});
      cycle = cycle + 1;
      #1;
      if ({so} === 1'bx) begin
        mism = mism + 1;
        $fdisplay(flog_fd, "pattern {scenario_id}, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                  shift_i, pat[shift_i], {so});
      end
    end
"""
    elif fault_class == "SCAN_CELL_STUCK_AT":
        if not forces:
            raise SystemExit("SCAN_CELL_STUCK_AT requires resolved force_inst(s)")
        body = f"""
    for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
      @(posedge {clk});
      cycle = cycle + 1;
      {si} = ((shift_i + 1) < N) ? pat[shift_i + 1] : 1'b0;
    end
    @(negedge {clk});
    {se} = 1'b{se_inactive};
    repeat (1) @(posedge {clk});
    @(negedge {clk});
    {se} = 1'b{se_active};
    {si} = 1'b0;
{force_lines}
    for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
      @(posedge {clk});
      cycle = cycle + 1;
      #1;
      if ({so} !== pat[shift_i]) begin
        mism = mism + 1;
        $fdisplay(flog_fd, "pattern {scenario_id}, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                  shift_i, pat[shift_i], {so});
      end
    end
{release_lines}
"""
    elif fault_class == "ASYNC_RESET_DURING_SHIFT":
        if not x_pin:
            raise SystemExit("ASYNC_RESET_DURING_SHIFT requires resolved async reset (x_pin)")
        # active-low async reset assumed for OpenTitan-style *_ni; pulse low then restore high.
        body = _flush_with_glitch(
            glitch_on=f"        {x_pin} = 1'b0;",
            glitch_off=f"        {x_pin} = 1'b1;",
        )
    elif fault_class == "SCAN_ENABLE_DROP_DURING_SHIFT":
        # Drop SE to inactive mid-shift, then restore.
        body = _flush_with_glitch(
            glitch_on=f"        {se} = 1'b{se_inactive};",
            glitch_off=f"        {se} = 1'b{se_active};",
        )
    elif fault_class == "CLOCK_ENABLE_DROP_DURING_SHIFT":
        if not x_pin:
            raise SystemExit(
                "CLOCK_ENABLE_DROP_DURING_SHIFT requires CLOCK_ENABLE target (x_pin)"
            )
        body = _flush_with_glitch(
            glitch_on=f"        {x_pin} = 1'b0;",
            glitch_off=f"        {x_pin} = 1'b1;",
        )
    elif fault_class == "SECONDARY_CLOCK_HOLD_DURING_SHIFT":
        if not x_pin:
            raise SystemExit(
                "SECONDARY_CLOCK_HOLD_DURING_SHIFT requires SECONDARY_CLOCK target (x_pin)"
            )
        # Hold secondary clock low (domain freeze / gating proxy).
        body = _flush_with_glitch(
            glitch_on=f"        {x_pin} = 1'b0;",
            glitch_off=f"        {x_pin} = 1'b0; // keep held; restore not required for hold fault",
        )
    else:
        raise SystemExit(f"unsupported fault_class={fault_class!r} in TB generator")

    vcd_s = _sim_path(vcd)
    flog_s = _sim_path(flog)
    return f"""`timescale 1ns / 1ps
module tb_{top}_scenario;
  // scenario={scenario_id} fault_class={fault_class} x_pin={x_pin or '-'} force={force_inst or '-'}
  localparam integer N = {n_cells};
{chr(10).join(decl)}

  {top} dut (
{port_conns}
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
    $dumpvars(0, {dump_list});
{dump_extra}
    $dumpoff;

{assert_async}
    {se} = 1'b{se_inactive};
    {si} = pat[0];
    repeat (4) @(posedge {clk});
    @(negedge {clk});
{release_async}
    {se} = 1'b{se_active};
    $dumpon;
{body}
    $fclose(flog_fd);
    $display("SCENARIO {scenario_id} mismatches=%0d", mism);
    $finish;
  end
endmodule
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--netlist", type=Path, required=True)
    ap.add_argument("--inventory", type=Path, default=None)
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--chain-json", type=Path, default=None)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--scenario-id", required=True)
    ap.add_argument("--top", required=True)
    ap.add_argument("--vcd", type=Path, required=True)
    ap.add_argument("--flog", type=Path, required=True)
    ap.add_argument("--tb", type=Path, required=True)
    ap.add_argument("--resolve-out", type=Path, default=None)
    args = ap.parse_args()

    gitb = _load_gen_ip_scan_tb()
    man = json.loads(args.manifest.read_text(encoding="utf-8"))
    scenarios = {str(s["id"]): s for s in (man.get("scenarios") or []) if isinstance(s, dict)}
    if args.scenario_id not in scenarios:
        raise SystemExit(f"scenario {args.scenario_id!r} not in manifest")
    sc = scenarios[args.scenario_id]

    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    inventory = (
        json.loads(args.inventory.read_text(encoding="utf-8"))
        if args.inventory and args.inventory.exists()
        else None
    )
    chain_path = args.chain_json
    if chain_path is None:
        cand = args.spec.parent / "scan_chain.json"
        chain_path = cand if cand.exists() else None
    chain = json.loads(chain_path.read_text(encoding="utf-8")) if chain_path else None

    text = args.netlist.read_text(encoding="utf-8", errors="ignore")
    inputs, outputs = gitb._parse_ports(text)

    # Build ports via inventory when present; else Spec protocol only.
    if inventory is not None:
        order = gitb._chain_order(inventory, chain or {"cells": []})
        bindings = gitb._bindings_for(inventory, order)
        controls_by_key = gitb._controls_index(inventory)
        chain_controls = gitb._chain_control_nets(order, bindings, controls_by_key)
        ports = gitb._protocol_ports(
            inventory=inventory,
            order=order,
            bindings=bindings,
            chain_controls=chain_controls,
            spec=spec,
            inputs=inputs,
            outputs=outputs,
        )
        async_rows = gitb._async_drive_plan(chain_controls)
        n_cells = len(order) if order else int((chain or {}).get("length") or 0)
    else:
        tp = spec.get("test_protocol") or {}
        ports = {
            "shift_clock": str(tp.get("shift_clock") or ""),
            "se_signal": str(tp.get("scan_enable_signal") or ""),
            "se_active": int(tp.get("scan_enable_active_val", 1)),
            "scan_in": "scan_in_1",
            "scan_out": "scan_out_1",
        }
        for ch in spec.get("scan_chains") or []:
            if isinstance(ch, dict):
                if ch.get("scan_in_port"):
                    ports["scan_in"] = str(ch["scan_in_port"])
                if ch.get("scan_out_port"):
                    ports["scan_out"] = str(ch["scan_out_port"])
                cells = ch.get("cells") or []
                n_cells = len(cells)
                break
        else:
            n_cells = int((chain or {}).get("length") or 0)
        missing = [k for k, v in ports.items() if k != "se_active" and not v]
        if missing:
            raise SystemExit(f"Spec missing protocol ports: {missing} (provide --inventory)")
        # Drive primary async resets from Spec cell fields if present.
        async_nets = []
        seen = set()
        for ch in spec.get("scan_chains") or []:
            for c in ch.get("cells") or []:
                net = c.get("async_reset_signal")
                if net and net not in seen:
                    seen.add(net)
                    async_nets.append((str(net), 0, 1))
        async_rows = async_nets

    resolved = resolve_target_rule(
        sc.get("target_rule"),
        spec=spec,
        inventory=inventory,
        chain=chain,
        primary_inputs=inputs,
    )
    if not resolved.ok:
        raise SystemExit(f"target_rule fail-closed: {resolved.detail}")

    proto = sc.get("protocol") or {}
    capture_pulses = int(proto.get("capture_pulses") or 1)
    inject_at = int(proto.get("inject_at_shift_cycle") or proto.get("inject_at_shift") or 20)
    inject_width = int(proto.get("inject_width_cycles") or proto.get("inject_width") or 4)
    force_value = int(proto.get("force_value", 1))
    obs = sc.get("observability") or {}
    dump_mode = str(obs.get("dump") or "scan_ports")
    blind_dump = bool(obs.get("blind", False)) or dump_mode.startswith("blind_")
    dump_stride = int(obs.get("stride") or 8)
    dump_max_nets = int(obs.get("max_nets") or 256)

    bits = [gitb.pattern_bit(i) for i in range(n_cells)]
    chain_insts: List[str] = []
    chain_qs: List[str] = []
    if chain and isinstance(chain.get("cells"), list):
        for c in chain["cells"]:
            if not isinstance(c, dict):
                continue
            if c.get("inst"):
                chain_insts.append(str(c["inst"]))
            if c.get("q"):
                chain_qs.append(str(c["q"]))
    if not chain_insts or not chain_qs:
        for ch in spec.get("scan_chains") or []:
            if not isinstance(ch, dict):
                continue
            for c in ch.get("cells") or []:
                if not isinstance(c, dict):
                    continue
                inst = c.get("instance") or c.get("inst")
                if inst:
                    chain_insts.append(str(inst))
                qn = c.get("q") or c.get("q_net") or c.get("rtl_signal")
                if qn:
                    chain_qs.append(str(qn))
    force_list = list(resolved.force_insts) if resolved.force_insts else (
        [resolved.force_inst] if resolved.force_inst else []
    )
    tb = emit_scenario_tb(
        top=args.top,
        n_cells=n_cells,
        bits=bits,
        inputs=inputs,
        outputs=outputs,
        ports=ports,
        async_rows=async_rows,
        scenario_id=str(sc["id"]),
        fault_class=str(sc.get("fault_class") or "NONE"),
        vcd=args.vcd,
        flog=args.flog,
        x_pin=resolved.x_pin,
        force_inst=resolved.force_inst,
        force_pin=resolved.force_pin,
        capture_pulses=capture_pulses,
        dump_mode=dump_mode,
        chain_cell_insts=chain_insts,
        chain_q_nets=chain_qs,
        force_insts=force_list,
        inject_at_shift=inject_at,
        inject_width=inject_width,
        dump_stride=dump_stride,
        dump_max_nets=dump_max_nets,
        blind_dump=blind_dump,
        force_value=force_value,
    )
    args.tb.parent.mkdir(parents=True, exist_ok=True)
    args.tb.write_text(tb, encoding="utf-8")
    if args.resolve_out:
        args.resolve_out.parent.mkdir(parents=True, exist_ok=True)
        payload = resolved.to_dict()
        payload["blind_dump"] = blind_dump
        payload["dump_mode"] = dump_mode
        args.resolve_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(
        f"wrote {args.tb} scenario={sc['id']} N={n_cells} "
        f"x_pin={resolved.x_pin} force={force_list or resolved.force_inst} "
        f"blind_dump={blind_dump} detail={resolved.detail}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
