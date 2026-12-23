#!/usr/bin/env python3
"""Generate an Icarus scan testbench that applies Quaigh full-scan ATPG patterns."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, List


def packed_port_conns(name: str, width: int) -> str:
    return "\n    ".join(f".{name}_b_{i}({name}[{i}])," for i in range(width))


def to_sim_path(path: Path | str) -> str:
    """Normalize host paths for Icarus running under WSL (`/mnt/c/...`)."""
    p = str(path).replace("\\", "/")
    if len(p) >= 3 and p[1] == ":" and p[0].isalpha():
        return f"/mnt/{p[0].lower()}{p[2:]}"
    return p


def load_patterns(path: Path) -> Dict:
    return json.loads(path.read_text(encoding="utf-8"))


def bit_assign(pi_names: List[str], bits: str) -> str:
    lines = []
    for i, name in enumerate(pi_names):
        bit = bits[i]
        if name == "cio_rx_i":
            lines.append(f"    cio_rx_i = 1'b{bit};")
        elif name == "scan_in_1":
            continue
        elif name.startswith("tl_i_b_"):
            lines.append(f"    tl_i[{name.split('_')[-1]}] = 1'b{bit};")
        elif name.startswith("alert_rx_i_b_"):
            lines.append(f"    alert_rx_i[{name.split('_')[-1]}] = 1'b{bit};")
        elif name.startswith("racl_policies_i_b_"):
            lines.append(f"    racl_policies_i[{name.split('_')[-1]}] = 1'b{bit};")
        else:
            raise RuntimeError(f"unhandled PI {name}")
    return "\n".join(lines)


def emit_pattern_tables(patterns: List[str], n_pi: int, n_ff: int) -> str:
    load_rows = []
    pi_rows = []
    for bits in patterns:
        pi = bits[:n_pi]
        ff = bits[n_pi : n_pi + n_ff]
        # First shifted bit must land in the last chain cell.
        load = ff[::-1]
        load_rows.append(f"    {n_ff}'b{load}")
        pi_rows.append(f"    {n_pi}'b{pi}")
    load_init = ",\n".join(load_rows)
    pi_init = ",\n".join(pi_rows)
    return (
        f"  reg [{n_ff - 1}:0] load_mem [0:{len(patterns) - 1}];\n"
        f"  reg [{n_pi - 1}:0] pi_mem [0:{len(patterns) - 1}];\n"
        f"  initial begin\n"
        + "\n".join(f"    load_mem[{i}] = {n_ff}'b{patterns[i][n_pi:n_pi + n_ff][::-1]};" for i in range(len(patterns)))
        + "\n"
        + "\n".join(f"    pi_mem[{i}] = {n_pi}'b{patterns[i][:n_pi]};" for i in range(len(patterns)))
        + "\n  end\n"
    )


def apply_pi_from_mem(pi_names: List[str]) -> str:
    lines = []
    for i, name in enumerate(pi_names):
        if name == "cio_rx_i":
            lines.append(f"      cio_rx_i = pi_mem[pat_i][{i}];")
        elif name == "scan_in_1":
            continue
        elif name.startswith("tl_i_b_"):
            lines.append(f"      tl_i[{name.split('_')[-1]}] = pi_mem[pat_i][{i}];")
        elif name.startswith("alert_rx_i_b_"):
            lines.append(f"      alert_rx_i[{name.split('_')[-1]}] = pi_mem[pat_i][{i}];")
        elif name.startswith("racl_policies_i_b_"):
            lines.append(f"      racl_policies_i[{name.split('_')[-1]}] = pi_mem[pat_i][{i}];")
        else:
            raise RuntimeError(f"unhandled PI {name}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--patterns", type=Path, required=True)
    ap.add_argument("--map", type=Path, required=True)
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--vcd", type=Path, required=True)
    ap.add_argument("--flog", type=Path, required=True)
    ap.add_argument("--tb", type=Path, required=True)
    ap.add_argument("--golden", type=Path, default=None)
    ap.add_argument("--write-golden", type=Path, default=None)
    ap.add_argument("--max-patterns", type=int, default=0)
    ap.add_argument("--dump-pattern", type=int, default=0)
    ap.add_argument(
        "--rx-x",
        action="store_true",
        help="Force cio_rx_i=X on pattern 0 during capture (overrides scenario defaults).",
    )
    ap.add_argument(
        "--no-rx-x",
        action="store_true",
        help="Do not inject cio_rx_i=X even for scenarios that normally do.",
    )
    ap.add_argument(
        "--capture-pulses",
        type=int,
        default=0,
        help="Capture clock pulse count on pattern 0 (0 = scenario default).",
    )
    args = ap.parse_args()

    meta = json.loads(args.map.read_text(encoding="utf-8"))
    pdata = load_patterns(args.patterns)
    patterns = pdata["patterns"]
    if args.max_patterns > 0:
        patterns = patterns[: args.max_patterns]
    n_pi = int(meta["n_pi"])
    n_ff = int(meta["n_ff"])
    pi_names = meta["pi_names"]
    scenario = args.scenario
    vcd = to_sim_path(args.vcd)
    flog = to_sim_path(args.flog)
    golden_path = to_sim_path(args.golden) if args.golden else ""
    write_golden_path = to_sim_path(args.write_golden) if args.write_golden else ""

    # ------------------------------------------------------------------
    # U3 control-experiment matrix (docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:461-494)
    #   u3a_healthy_1cap        : normal RX, 1 capture
    #   u3b_rx_x_1cap           : RX=X, 1 capture
    #   u3c_proto_3cap          : normal RX, 3 captures
    #   u3d_rx_x_3cap           : RX=X, 3 captures (alias of classic u3_rx_x_capture)
    #   u0_3cap_golden          : healthy golden with 3 captures (writes unload stream)
    # ------------------------------------------------------------------
    scenario_defaults = {
        "u0_clean": {"rx_x": False, "capture_pulses": 1},
        "u0_3cap_golden": {"rx_x": False, "capture_pulses": 3},
        "u1_reset_during_shift": {"rx_x": False, "capture_pulses": 1},
        "u2_scan_en_drop": {"rx_x": False, "capture_pulses": 1},
        "u3_rx_x_capture": {"rx_x": True, "capture_pulses": 3},
        "u3a_healthy_1cap": {"rx_x": False, "capture_pulses": 1},
        "u3b_rx_x_1cap": {"rx_x": True, "capture_pulses": 1},
        "u3c_proto_3cap": {"rx_x": False, "capture_pulses": 3},
        "u3d_rx_x_3cap": {"rx_x": True, "capture_pulses": 3},
        "u4_stuck_at": {"rx_x": False, "capture_pulses": 1},
        "u5_incomplete": {"rx_x": False, "capture_pulses": 1},
    }
    defaults = scenario_defaults.get(scenario, {"rx_x": False, "capture_pulses": 1})
    inject_rx_x = bool(defaults["rx_x"])
    if args.rx_x:
        inject_rx_x = True
    if args.no_rx_x:
        inject_rx_x = False
    capture_pulses = int(args.capture_pulses) if args.capture_pulses > 0 else int(defaults["capture_pulses"])
    if capture_pulses < 1:
        capture_pulses = 1

    fault_block = {
        "u0_clean": "",
        "u0_3cap_golden": "",
        "u3a_healthy_1cap": "",
        "u3b_rx_x_1cap": "",
        "u3c_proto_3cap": "",
        "u3d_rx_x_3cap": "",
        "u1_reset_during_shift": """
      if (pat_i == 0 && phase == 2 && shift_i == 20) rst_ni = 1'b0;
      if (pat_i == 0 && phase == 2 && shift_i == 24) rst_ni = 1'b1;
""",
        "u2_scan_en_drop": """
      if (pat_i == 0 && phase == 2 && shift_i == 20) scan_enable_1 = 1'b0;
      if (pat_i == 0 && phase == 2 && shift_i == 22) scan_enable_1 = 1'b1;
""",
        "u3_rx_x_capture": "",
        "u4_stuck_at": """
      if (pat_i == 0 && phase == 2 && shift_i == 0) force dut._4890_.Q = 1'b0;
      if (pat_i == 0 && phase == 2 && shift_i == (N-1)) release dut._4890_.Q;
""",
        "u5_incomplete": "",
    }.get(scenario, "")

    capture_rx = "if (pat_i == 0) cio_rx_i = 1'bx;" if inject_rx_x else ""
    if capture_pulses == 1:
        capture_clk = "@(posedge clk_i);"
    else:
        capture_clk = (
            f"if (pat_i == 0) repeat ({capture_pulses}) @(posedge clk_i); "
            f"else @(posedge clk_i);"
        )
    dump_vars = "$dumpvars(1, dut);\n    $dumpvars(0, clk_i, rst_ni, scan_enable_1, scan_in_1, scan_out_1, cio_rx_i);"
    if scenario == "u5_incomplete":
        dump_vars = "$dumpvars(0, clk_i);"

    compare_block = ""
    golden_decl = ""
    if args.golden:
        golden_decl = f"""
  integer gold_fd;
  integer gold_val;
  initial gold_fd = $fopen("{golden_path}", "r");
"""
        compare_block = """
        if ($fscanf(gold_fd, "%d", gold_val) != 1) gold_val = 0;
        exp_bit = gold_val[0];
"""
    else:
        compare_block = """
        exp_bit = scan_out_1;
"""
        if args.write_golden:
            compare_block += f"""
        $fdisplay(gold_wr, "%0d", scan_out_1);
"""

    tb = f"""`timescale 1ns / 1ps
module tb_uart_scan;
  // Scenario={scenario} rx_x={int(inject_rx_x)} capture_pulses={capture_pulses}
  localparam integer N = {n_ff};
  localparam integer NPAT = {len(patterns)};
  localparam integer NPI = {n_pi};
  localparam integer DUMP_PAT = {args.dump_pattern};
  localparam integer CAPTURE_PULSES = {capture_pulses};
  reg clk_i = 1'b0;
  always #5 clk_i = ~clk_i;

  reg rst_ni = 1'b0;
  reg scan_enable_1 = 1'b0;
  reg scan_in_1 = 1'b0;
  wire scan_out_1;
  reg cio_rx_i = 1'b1;
  reg [108:0] tl_i = 109'b0;
  reg [3:0] alert_rx_i = 4'b0;
  reg [3:0] racl_policies_i = 4'b0;
  wire cio_tx_o, cio_tx_en_o, lsio_trigger_o;
  wire [65:0] tl_o;
  wire [1:0] alert_tx_o;
  wire [36:0] racl_error_o;
  wire intr_tx_watermark_o, intr_tx_empty_o, intr_rx_watermark_o, intr_tx_done_o;
  wire intr_rx_overflow_o, intr_rx_frame_err_o, intr_rx_break_err_o, intr_rx_timeout_o, intr_rx_parity_err_o;

  uart dut (
    .clk_i(clk_i),
    .rst_ni(rst_ni),
    {packed_port_conns("tl_i", 109)}
    {packed_port_conns("tl_o", 66)}
    {packed_port_conns("alert_rx_i", 4)}
    {packed_port_conns("alert_tx_o", 2)}
    {packed_port_conns("racl_policies_i", 4)}
    {packed_port_conns("racl_error_o", 37)}
    .lsio_trigger_o(lsio_trigger_o),
    .cio_rx_i(cio_rx_i),
    .cio_tx_o(cio_tx_o),
    .cio_tx_en_o(cio_tx_en_o),
    .intr_tx_watermark_o(intr_tx_watermark_o),
    .intr_tx_empty_o(intr_tx_empty_o),
    .intr_rx_watermark_o(intr_rx_watermark_o),
    .intr_tx_done_o(intr_tx_done_o),
    .intr_rx_overflow_o(intr_rx_overflow_o),
    .intr_rx_frame_err_o(intr_rx_frame_err_o),
    .intr_rx_break_err_o(intr_rx_break_err_o),
    .intr_rx_timeout_o(intr_rx_timeout_o),
    .intr_rx_parity_err_o(intr_rx_parity_err_o),
    .scan_enable_1(scan_enable_1),
    .scan_in_1(scan_in_1),
    .scan_out_1(scan_out_1)
  );

{emit_pattern_tables(patterns, n_pi, n_ff)}
  integer pat_i;
  integer shift_i;
  integer phase;
  integer mism;
  integer flog_fd;
  integer gold_wr;
  integer cycle;
  integer exp_bit;
  integer unload_i;
{golden_decl}
  initial begin
    mism = 0;
    cycle = 0;
    flog_fd = $fopen("{flog}", "w");
    gold_wr = $fopen("{write_golden_path or "/dev/null"}", "w");
    $dumpfile("{vcd}");
    {dump_vars}
    $dumpoff;

    rst_ni = 1'b0;
    scan_enable_1 = 1'b0;
    repeat (4) @(posedge clk_i);
    @(negedge clk_i);
    rst_ni = 1'b1;

    for (pat_i = 0; pat_i < NPAT; pat_i = pat_i + 1) begin
      if (pat_i == DUMP_PAT) $dumpon;
      scan_enable_1 = 1'b1;
      scan_in_1 = load_mem[pat_i][0];
      phase = 1;
      for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
        @(posedge clk_i);
        cycle = cycle + 1;
        scan_in_1 = ((shift_i + 1) < N) ? load_mem[pat_i][shift_i + 1] : 1'b0;
      end

      @(negedge clk_i);
      scan_enable_1 = 1'b0;
{apply_pi_from_mem(pi_names)}
      {capture_rx}
      phase = 0;
      {capture_clk}
      cycle = cycle + 1;

      @(negedge clk_i);
      scan_enable_1 = 1'b1;
      scan_in_1 = 1'b0;
      phase = 2;
      for (shift_i = 0; shift_i < N; shift_i = shift_i + 1) begin
        {fault_block}
        @(posedge clk_i);
        cycle = cycle + 1;
        #1;
        unload_i = shift_i;
        {compare_block}
        if (scan_out_1 !== exp_bit) begin
          mism = mism + 1;
          if (pat_i == DUMP_PAT) begin
            $fdisplay(flog_fd, "pattern {scenario}, chain chain_0, shift_cycle %0d, expected %0b, got %b",
                      unload_i, exp_bit, scan_out_1);
          end
        end
      end
      if (pat_i == DUMP_PAT) begin
        #1;
        $dumpoff;
      end
    end

    $fclose(flog_fd);
    if (gold_wr) $fclose(gold_wr);
    $display("SCENARIO {scenario} patterns=%0d mismatches=%0d", NPAT, mism);
    $finish;
  end
endmodule
"""
    args.tb.write_text(tb, encoding="utf-8")
    print(
        f"wrote {args.tb} scenario={scenario} patterns={len(patterns)} N={n_ff} "
        f"rx_x={int(inject_rx_x)} capture_pulses={capture_pulses}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
