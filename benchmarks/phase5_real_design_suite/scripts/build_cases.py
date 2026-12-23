#!/usr/bin/env python3
"""Generate Phase 5 Case 17-24 RTL, scan specs, SDF, and simulation testbenches."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[3]
SUITE = Path(__file__).resolve().parents[1]


def _cell(idx: int, sig: str, chain: str, clk: str = "clk", se: str = "scan_en", rst: str = "rst_n") -> Dict[str, object]:
    return {
        "cell_index": idx,
        "cell_path": f"u_top/{sig}_reg",
        "rtl_signal": sig,
        "reg_bit": 0,
        "polarity": "+",
        "clock_domain": clk,
        "se_signal": se,
        "async_reset_signal": rst,
        "async_reset_active_val": 0,
    }


def _spec(module: str, chains: List[Dict[str, object]], clk: str = "clk", se: str = "scan_en", extra: Dict[str, object] | None = None) -> Dict[str, object]:
    spec: Dict[str, object] = {
        "schema_version": "1.0.0",
        "module": module,
        "vendor_tool": "Generic_IEEE1450",
        "test_protocol": {
            "shift_clock": clk,
            "capture_clock": clk,
            "scan_enable_signal": se,
            "scan_enable_active_val": 1,
            "test_mode_constraints": {"test_mode": 1} if extra and extra.get("test_mode") else {},
        },
        "scan_chains": chains,
        "compression_network": {"enabled": False},
        "known_x_sources": [],
    }
    if extra:
        spec.update({k: v for k, v in extra.items() if k != "test_mode"})
    return spec


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tb_shift(
    tb_mod: str,
    dut_mod: str,
    ports: str,
    dump_vcd: Path,
    n_cells: int,
    inject: str,
    clk: str = "clk",
    rst: str = "rst_n",
    se: str = "scan_en",
    si: str = "scan_in",
    extra_decls: str = "",
    extra_init: str = "",
) -> str:
    vcd = dump_vcd.as_posix()
    return f"""`timescale 1ns / 1ps
module {tb_mod};
  logic {clk} = 0;
  always #5 {clk} = ~{clk};
  logic {rst} = 1, {se} = 1, {si} = 1;
  logic scan_out;
  {extra_decls}
  {dut_mod} dut ({ports});
  initial begin
    $dumpfile("{vcd}");
    $dumpvars(0, {tb_mod});
    {rst} = 0; {extra_init}
    #2; {rst} = 1;
    repeat ({n_cells}) begin
      @(posedge {clk}); #1;
    end
    {inject}
    @(posedge {clk}); #1;
    @(posedge {clk}); #1;
    $finish;
  end
endmodule
"""


def build_case17(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 17 GPIO: independent project, renamed ports, GPIO dir/out/irq control.
module gpio_ctrl_top (
    input  logic gpio_clk,
    input  logic gpio_rst_n,
    input  logic gpio_scan_en,
    input  logic gpio_scan_in,
    input  logic gpio_test_mode,
    input  logic irq_mask,
    output logic gpio_scan_out,
    output logic gpio_dir,
    output logic gpio_out
);
  logic dir_q, out_q, ie_q, irq_q;
  logic gpio_cell_rst_n;
  assign gpio_cell_rst_n = gpio_rst_n & ~(irq_mask & ~gpio_test_mode);
  assign gpio_scan_out = irq_q;
  assign gpio_dir = dir_q;
  assign gpio_out = out_q;
  always_ff @(posedge gpio_clk or negedge gpio_rst_n) begin
    if (!gpio_rst_n) begin
      dir_q <= 1'b0;
      ie_q <= 1'b0;
      irq_q <= 1'b0;
    end else begin
      dir_q <= gpio_scan_en ? gpio_scan_in : dir_q;
      ie_q  <= gpio_scan_en ? out_q : ie_q;
      irq_q <= gpio_scan_en ? ie_q : irq_q;
    end
  end
  always_ff @(posedge gpio_clk or negedge gpio_cell_rst_n) begin
    if (!gpio_cell_rst_n) begin
      out_q <= 1'b0;
    end else begin
      out_q <= gpio_scan_en ? dir_q : out_q;
    end
  end
endmodule
"""
    spec = _spec(
        "gpio_ctrl_top",
        [{
            "chain_id": "gpio_chain",
            "scan_in_port": "gpio_scan_in",
            "scan_out_port": "gpio_scan_out",
            "cells": [
                _cell(0, "dir_q", "gpio_chain", "gpio_clk", "gpio_scan_en", "gpio_rst_n"),
                _cell(1, "out_q", "gpio_chain", "gpio_clk", "gpio_scan_en", "gpio_cell_rst_n"),
                _cell(2, "ie_q", "gpio_chain", "gpio_clk", "gpio_scan_en", "gpio_rst_n"),
                _cell(3, "irq_q", "gpio_chain", "gpio_clk", "gpio_scan_en", "gpio_rst_n"),
            ],
        }],
        clk="gpio_clk",
        se="gpio_scan_en",
        extra={"test_mode": True},
    )
    spec["test_protocol"]["test_mode_constraints"] = {"gpio_test_mode": 1}
    _write(out / "rtl" / "gpio_ctrl_top.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))


def build_case18(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 18 SPI_HOST: sys/spi clocks and integrated clock gate.
module spi_host_scan (
    input  logic clk_sys,
    input  logic clk_spi,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic spi_clk_en,
    output logic scan_out
);
  logic gclk;
  logic c0, c1, c2, c3;
  assign gclk = clk_spi & spi_clk_en;
  assign scan_out = c3;
  always_ff @(posedge gclk or negedge rst_n) begin
    if (!rst_n) begin
      c0 <= 1'b0;
      c1 <= 1'b0;
      c2 <= 1'b0;
      c3 <= 1'b0;
    end else begin
      c0 <= scan_en ? scan_in : c0;
      c1 <= scan_en ? c0 : c1;
      c2 <= scan_en ? c1 : c2;
      c3 <= scan_en ? c2 : c3;
    end
  end
endmodule
"""
    spec = _spec(
        "spi_host_scan",
        [{
            "chain_id": "spi_chain",
            "scan_in_port": "scan_in",
            "scan_out_port": "scan_out",
            "cells": [
                _cell(0, "c0", "spi_chain", "gclk"),
                _cell(1, "c1", "spi_chain", "gclk"),
                _cell(2, "c2", "spi_chain", "gclk"),
                _cell(3, "c3", "spi_chain", "gclk"),
            ],
        }],
        clk="clk_spi",
    )
    spec["test_protocol"]["shift_clock"] = "clk_spi"
    spec["test_protocol"]["capture_clock"] = "clk_spi"
    spec["clock_gating"] = {
        "gated_clock": "gclk",
        "ungated_clock": "clk_spi",
        "enable": "spi_clk_en",
    }
    _write(out / "rtl" / "spi_host_scan.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))


def build_case19(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 19 I2C: FSM state flops, async SDA, capture X propagation.
module i2c_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic sda_i,
    input  logic i2c_rx_en,
    output logic scan_out
);
  logic st0, st1, rx_q, so_q;
  logic rx_d;
  assign rx_d = i2c_rx_en ? sda_i : 1'b0;
  assign scan_out = so_q;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      st0 <= 1'b0;
      st1 <= 1'b0;
      rx_q <= 1'b0;
      so_q <= 1'b0;
    end else begin
      st0  <= scan_en ? scan_in : (st0 ^ st1);
      st1  <= scan_en ? st0 : st0;
      rx_q <= scan_en ? st1 : rx_d;
      so_q <= scan_en ? rx_q : rx_q;
    end
  end
endmodule
"""
    spec = _spec(
        "i2c_scan_top",
        [{
            "chain_id": "i2c_chain",
            "scan_in_port": "scan_in",
            "scan_out_port": "scan_out",
            "cells": [
                _cell(0, "st0", "i2c_chain"),
                _cell(1, "st1", "i2c_chain"),
                _cell(2, "rx_q", "i2c_chain"),
                _cell(3, "so_q", "i2c_chain"),
            ],
        }],
        extra={"known_x_sources": [{"signal": "sda_i", "category": "CDC_METASTABLE", "description": "I2C SDA async pad"}]},
    )
    spec["known_x_sources"] = [{"signal": "sda_i", "category": "CDC_METASTABLE", "description": "I2C SDA async pad"}]
    _write(out / "rtl" / "i2c_scan_top.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))


def build_case20(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 20 AES: deep combinational cone plus scan chain.
module aes_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic test_mode,
    input  logic key_valid,
    input  logic [7:0] aes_byte,
    output logic scan_out
);
  logic q0, q1, q2, q3, q4, q5, q6, q7;
  logic aes_cell_rst_n;
  logic [7:0] sbox, mix;
  assign aes_cell_rst_n = rst_n & ~(key_valid & ~test_mode);
  assign sbox = {aes_byte[6:0], aes_byte[7]} ^ 8'h63;
  assign mix  = sbox ^ {sbox[6:0], sbox[7]} ^ {sbox[5:0], sbox[7:6]} ^ {sbox[4:0], sbox[7:5]};
  assign scan_out = q7;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q0 <= 1'b0;
      q1 <= 1'b0;
      q2 <= 1'b0;
      q3 <= 1'b0;
      q5 <= 1'b0;
      q6 <= 1'b0;
      q7 <= 1'b0;
    end else begin
      q0 <= scan_en ? scan_in : mix[0];
      q1 <= scan_en ? q0 : mix[1];
      q2 <= scan_en ? q1 : mix[2];
      q3 <= scan_en ? q2 : mix[3];
      q5 <= scan_en ? q4 : mix[5];
      q6 <= scan_en ? q5 : mix[6];
      q7 <= scan_en ? q6 : mix[7];
    end
  end
  always_ff @(posedge clk or negedge aes_cell_rst_n) begin
    if (!aes_cell_rst_n) begin
      q4 <= 1'b0;
    end else begin
      q4 <= scan_en ? q3 : mix[4];
    end
  end
endmodule
"""
    cells = []
    for i in range(8):
        rst = "aes_cell_rst_n" if i == 4 else "rst_n"
        cells.append(_cell(i, f"q{i}", "aes_chain", rst=rst))
    spec = _spec(
        "aes_scan_top",
        [{"chain_id": "aes_chain", "scan_in_port": "scan_in", "scan_out_port": "scan_out", "cells": cells}],
        extra={"test_mode": True},
    )
    spec["test_protocol"]["test_mode_constraints"] = {"test_mode": 1}
    _write(out / "rtl" / "aes_scan_top.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))


def build_case21(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 21 SRAM controller: memory, blackbox macro, uninitialized read X.
module sram_macro (
    input  logic clk,
    input  logic re,
    output logic rdata
);
  // Intentionally empty blackbox body: simulation leaves rdata undriven/X unless TB drives it.
endmodule

module sram_ctrl_scan (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    input  logic sram_init_done,
    input  logic sram_re,
    input  logic sram_rdata_bb,
    output logic scan_out
);
  logic a, b, c, d;
  logic cap_d;
  assign cap_d = sram_rdata_bb;
  assign scan_out = d;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      a <= 1'b0;
      b <= 1'b0;
      c <= 1'b0;
      d <= 1'b0;
    end else begin
      a <= scan_en ? scan_in : a;
      b <= scan_en ? a : b;
      c <= scan_en ? b : cap_d;
      d <= scan_en ? c : c;
    end
  end
endmodule
"""
    spec = _spec(
        "sram_ctrl_scan",
        [{
            "chain_id": "sram_chain",
            "scan_in_port": "scan_in",
            "scan_out_port": "scan_out",
            "cells": [_cell(0, "a", "sram_chain"), _cell(1, "b", "sram_chain"), _cell(2, "c", "sram_chain"), _cell(3, "d", "sram_chain")],
        }],
    )
    spec["known_x_sources"] = [{"signal": "sram_rdata_bb", "category": "UNINIT_MEMORY", "description": "SRAM blackbox read data"}]
    _write(out / "rtl" / "sram_ctrl_scan.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))


def build_case22(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 22 Multi-IP: hierarchical GPIO + SPI, two chains, two clocks.
module gpio_slice (
    input logic clk, input logic rst_n, input logic scan_en, input logic scan_in,
    input logic irq_mask, input logic test_mode, output logic scan_out
);
  logic d0, d1;
  logic cell_rst_n;
  assign cell_rst_n = rst_n & ~(irq_mask & ~test_mode);
  assign scan_out = d1;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      d0 <= 1'b0;
    end else begin
      d0 <= scan_en ? scan_in : d0;
    end
  end
  always_ff @(posedge clk or negedge cell_rst_n) begin
    if (!cell_rst_n) begin
      d1 <= 1'b0;
    end else begin
      d1 <= scan_en ? d0 : d1;
    end
  end
endmodule

module spi_slice (
    input logic clk, input logic rst_n, input logic scan_en, input logic scan_in, output logic scan_out
);
  logic s0, s1;
  assign scan_out = s1;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      s0 <= 1'b0;
      s1 <= 1'b0;
    end else begin
      s0 <= scan_en ? scan_in : s0;
      s1 <= scan_en ? s0 : s1;
    end
  end
endmodule

module multi_ip_top (
    input  logic clk_a,
    input  logic clk_b,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in_0,
    input  logic scan_in_1,
    input  logic irq_mask,
    input  logic test_mode,
    output logic scan_out_0,
    output logic scan_out_1
);
  gpio_slice u_gpio (.clk(clk_a), .rst_n(rst_n), .scan_en(scan_en), .scan_in(scan_in_0),
                     .irq_mask(irq_mask), .test_mode(test_mode), .scan_out(scan_out_0));
  spi_slice  u_spi  (.clk(clk_b), .rst_n(rst_n), .scan_en(scan_en), .scan_in(scan_in_1),
                     .scan_out(scan_out_1));
endmodule
"""
    spec = _spec(
        "multi_ip_top",
        [
            {
                "chain_id": "chain_gpio",
                "scan_in_port": "scan_in_0",
                "scan_out_port": "scan_out_0",
                "cells": [
                    {**_cell(0, "d0", "chain_gpio", "clk_a"), "cell_path": "u_gpio/d0_reg"},
                    {**_cell(1, "d1", "chain_gpio", "clk_a", rst="cell_rst_n"), "cell_path": "u_gpio/d1_reg"},
                ],
            },
            {
                "chain_id": "chain_spi",
                "scan_in_port": "scan_in_1",
                "scan_out_port": "scan_out_1",
                "cells": [
                    {**_cell(0, "s0", "chain_spi", "clk_b"), "cell_path": "u_spi/s0_reg"},
                    {**_cell(1, "s1", "chain_spi", "clk_b"), "cell_path": "u_spi/s1_reg"},
                ],
            },
        ],
        clk="clk_a",
        extra={"test_mode": True},
    )
    spec["test_protocol"]["test_mode_constraints"] = {"test_mode": 1}
    spec["test_protocol"]["shift_clock"] = "clk_a"
    spec["test_protocol"]["capture_clock"] = "clk_a"
    _write(out / "rtl" / "multi_ip_top.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))


def build_case23(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 23 compressed scan: 4 internal chains, 2 XOR channels, per-chain X-mask.
module compressed_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic edt_si_0,
    input  logic edt_si_1,
    input  logic xmask_c2,
    output logic edt_so_ch0,
    output logic edt_so_ch1
);
  logic c0a, c0b, c1a, c1b, c2a, c2b, c3a, c3b;
  logic c2b_obs;
  assign c2b_obs = xmask_c2 ? 1'b0 : c2b;
  assign edt_so_ch0 = c0b ^ c2b_obs;
  assign edt_so_ch1 = c1b ^ c2b_obs ^ c3b;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      c0a <= 1'b0;
      c0b <= 1'b0;
      c1a <= 1'b0;
      c1b <= 1'b0;
      c2a <= 1'b0;
      c2b <= 1'b0;
      c3a <= 1'b0;
      c3b <= 1'b0;
    end else begin
      c0a <= scan_en ? edt_si_0 : 1'b0;
      c0b <= scan_en ? c0a : 1'b0;
      c1a <= scan_en ? edt_si_1 : 1'b0;
      c1b <= scan_en ? c1a : 1'b0;
      c2a <= scan_en ? edt_si_0 : 1'b1;
      c2b <= scan_en ? c2a : 1'b1;
      c3a <= scan_en ? edt_si_1 : 1'b0;
      c3b <= scan_en ? c3a : 1'b0;
    end
  end
endmodule
"""
    def ichain(cid: str, a: str, b: str) -> Dict[str, object]:
        return {
            "chain_id": cid,
            "scan_in_port": "edt_si_0" if cid in ("int_c0", "int_c2") else "edt_si_1",
            "scan_out_port": b,
            "is_internal_compressed_chain": True,
            "cells": [_cell(0, a, cid), _cell(1, b, cid)],
        }
    spec = _spec(
        "compressed_scan_top",
        [ichain("int_c0", "c0a", "c0b"), ichain("int_c1", "c1a", "c1b"), ichain("int_c2", "c2a", "c2b"), ichain("int_c3", "c3a", "c3b")],
    )
    spec["compression_network"] = {
        "enabled": True,
        "compactor_type": "XOR_SPACE_COMPACTOR",
        "xmask_signals": {"int_c2": "xmask_c2"},
        "external_channels": [
            {"ext_channel_id": "edt_so_ch0", "scan_out_signal": "edt_so_ch0", "internal_chain_taps": ["int_c0", "int_c2"]},
            {"ext_channel_id": "edt_so_ch1", "scan_out_signal": "edt_so_ch1", "internal_chain_taps": ["int_c1", "int_c2", "int_c3"]},
        ],
    }
    _write(out / "rtl" / "compressed_scan_top.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))
    _write(
        out / "sim_edt.flog",
        "pattern pat_edt_0, channel edt_so_ch0, shift_cycle 1, expected L, got H\n"
        "pattern pat_edt_0, channel edt_so_ch1, shift_cycle 1, expected L, got H\n",
    )


def build_case24(out: Path) -> None:
    rtl = """`timescale 1ns / 1ps
// Case 24 timing simulation scan target.
module timing_scan_top (
    input  logic clk,
    input  logic rst_n,
    input  logic scan_en,
    input  logic scan_in,
    output logic scan_out
);
  logic t0, t1, t2;
  assign scan_out = t2;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      t0 <= 1'b0;
      t1 <= 1'b0;
      t2 <= 1'b0;
    end else begin
      t0 <= scan_en ? scan_in : t0;
      t1 <= scan_en ? t0 : t1;
      t2 <= scan_en ? t1 : t2;
    end
  end
endmodule
"""
    spec = _spec(
        "timing_scan_top",
        [{
            "chain_id": "tm_chain",
            "scan_in_port": "scan_in",
            "scan_out_port": "scan_out",
            "cells": [_cell(0, "t0", "tm_chain"), _cell(1, "t1", "tm_chain"), _cell(2, "t2", "tm_chain")],
        }],
    )
    sdf = """(DELAYFILE
  (SDFVERSION "3.0")
  (CELL
    (CELLTYPE "timing_scan_top")
    (INSTANCE u_top/t1_reg)
    (TIMINGCHECK
      (SETUP scan_in (posedge clk) (1.5:1.5:1.5))
      (HOLD scan_in (posedge clk) (0.4:0.4:0.4))
      (RECOVERY rst_n (posedge clk) (0.8:0.8:0.8))
    )
  )
)
"""
    timing_log = "SETUP violation instance=u_top/t1_reg time=26.0 required=1.5 observed=0.2\n"
    _write(out / "rtl" / "timing_scan_top.sv", rtl)
    _write(out / "atpg_scan_spec.json", json.dumps(spec, indent=2))
    _write(out / "timing_scan_top.sdf", sdf)
    _write(out / "timing_scan_top.timing.log", timing_log)


def write_testbenches(paths: Dict[str, Path], vcd_root: Path) -> None:
    """Write deterministic iverilog TBs next to each generated case.

    `$dumpfile` paths are relative to SUITE; run vvp with cwd=SUITE.
    """
    vcd_root.mkdir(parents=True, exist_ok=True)
    vcd_root = vcd_root.resolve().relative_to(SUITE)

    c17 = paths["case17_gpio"]
    _write(
        c17 / "tb" / "tb_gpio_shift.sv",
        f"""`timescale 1ns/1ps
module tb_gpio_shift;
  logic gpio_clk=0; always #5 gpio_clk=~gpio_clk;
  logic gpio_rst_n=1, gpio_scan_en=1, gpio_scan_in=1, gpio_test_mode=0, irq_mask=0;
  logic gpio_scan_out, gpio_dir, gpio_out;
  logic [255:0] bulk_payload;
  gpio_ctrl_top dut(.*);
  always @(posedge gpio_clk) bulk_payload <= {{bulk_payload[254:0], gpio_scan_in}};
  initial begin
    $dumpfile("{(vcd_root / 'case17_gpio_shift.vcd').as_posix()}");
    $dumpvars(0, tb_gpio_shift);
    gpio_rst_n=0; #2; gpio_rst_n=1;
    @(posedge gpio_clk); #1;
    @(posedge gpio_clk); #1;
    irq_mask=1;
    @(posedge gpio_clk); #1;
    irq_mask=0;
    @(posedge gpio_clk); #1;
    $finish;
  end
endmodule
""",
    )
    _write(
        c17 / "tb" / "tb_gpio_clean.sv",
        f"""`timescale 1ns/1ps
module tb_gpio_clean;
  logic gpio_clk=0; always #5 gpio_clk=~gpio_clk;
  logic gpio_rst_n=1, gpio_scan_en=1, gpio_scan_in=1, gpio_test_mode=1, irq_mask=0;
  logic gpio_scan_out, gpio_dir, gpio_out;
  gpio_ctrl_top dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case17_gpio_clean.vcd').as_posix()}");
    $dumpvars(0, tb_gpio_clean);
    gpio_rst_n=0; #2; gpio_rst_n=1;
    repeat (4) begin @(posedge gpio_clk); #1; end
    $finish;
  end
endmodule
""",
    )

    c18 = paths["case18_spi_host"]
    _write(
        c18 / "tb" / "tb_spi_gate.sv",
        f"""`timescale 1ns/1ps
module tb_spi_gate;
  logic clk_sys=0, clk_spi=0;
  always #5 clk_sys=~clk_sys;
  always #5 clk_spi=~clk_spi;
  logic rst_n=1, scan_en=1, scan_in=1, spi_clk_en=1;
  logic scan_out;
  spi_host_scan dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case18_spi_gate.vcd').as_posix()}");
    $dumpvars(0, tb_spi_gate);
    rst_n=0; #2; rst_n=1;
    @(posedge clk_spi); #1;
    @(posedge clk_spi); #1;
    spi_clk_en=0; scan_in=0;
    @(posedge clk_spi); #1;
    spi_clk_en=1;
    @(posedge clk_spi); #1;
    $finish;
  end
endmodule
""",
    )

    c19 = paths["case19_i2c"]
    _write(
        c19 / "tb" / "tb_i2c_cap.sv",
        f"""`timescale 1ns/1ps
module tb_i2c_cap;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1, i2c_rx_en=0;
  logic sda_i=0;
  logic scan_out;
  i2c_scan_top dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case19_i2c_cap.vcd').as_posix()}");
    $dumpvars(0, tb_i2c_cap);
    rst_n=0; #2; rst_n=1;
    repeat (4) begin @(posedge clk); #1; end
    scan_en=0; i2c_rx_en=1; sda_i=1'bx;
    @(posedge clk); #1;
    $finish;
  end
endmodule
""",
    )

    c20 = paths["case20_aes"]
    _write(
        c20 / "tb" / "tb_aes_shift.sv",
        f"""`timescale 1ns/1ps
module tb_aes_shift;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1, test_mode=0, key_valid=0;
  logic [7:0] aes_byte=8'h3c;
  logic scan_out;
  aes_scan_top dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case20_aes_shift.vcd').as_posix()}");
    $dumpvars(0, tb_aes_shift);
    rst_n=0; #2; rst_n=1;
    repeat (4) begin @(posedge clk); #1; end
    key_valid=1;
    @(posedge clk); #1;
    key_valid=0;
    @(posedge clk); #1;
    $finish;
  end
endmodule
""",
    )

    c21 = paths["case21_sram_ctrl"]
    _write(
        c21 / "tb" / "tb_sram_cap.sv",
        f"""`timescale 1ns/1ps
module tb_sram_cap;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1, sram_init_done=0, sram_re=1;
  logic sram_rdata_bb;
  logic scan_out;
  sram_macro u_mem(.clk(clk), .re(sram_re), .rdata(sram_rdata_bb));
  sram_ctrl_scan dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case21_sram_cap.vcd').as_posix()}");
    $dumpvars(0, tb_sram_cap);
    rst_n=0; #2; rst_n=1;
    repeat (4) begin @(posedge clk); #1; end
    scan_en=0; sram_init_done=0;
    @(posedge clk); #1;
    $finish;
  end
endmodule
""",
    )

    c22 = paths["case22_multi_ip"]
    _write(
        c22 / "tb" / "tb_multi_shift.sv",
        f"""`timescale 1ns/1ps
module tb_multi_shift;
  logic clk_a=0, clk_b=0;
  always #5 clk_a=~clk_a;
  always #7 clk_b=~clk_b;
  logic rst_n=1, scan_en=1, scan_in_0=1, scan_in_1=1, irq_mask=0, test_mode=0;
  logic scan_out_0, scan_out_1;
  multi_ip_top dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case22_multi_shift.vcd').as_posix()}");
    $dumpvars(0, tb_multi_shift);
    rst_n=0; #2; rst_n=1;
    @(posedge clk_a); #1;
    irq_mask=1;
    @(posedge clk_a); #1;
    irq_mask=0;
    @(posedge clk_a); #1;
    $finish;
  end
endmodule
""",
    )

    c23 = paths["case23_compressed_scan"]
    _write(
        c23 / "tb" / "tb_edt_shift.sv",
        f"""`timescale 1ns/1ps
module tb_edt_shift;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, edt_si_0=1, edt_si_1=1, xmask_c2=0;
  logic edt_so_ch0, edt_so_ch1;
  compressed_scan_top dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case23_edt_shift.vcd').as_posix()}");
    $dumpvars(0, tb_edt_shift);
    rst_n=0; #2; rst_n=1;
    scan_en=0;
    @(posedge clk); #1;
    scan_en=1;
    @(posedge clk); #1;
    @(posedge clk); #1;
    $finish;
  end
endmodule
""",
    )

    c24 = paths["case24_timing_sim"]
    _write(
        c24 / "tb" / "tb_timing_shift.sv",
        f"""`timescale 1ns/1ps
module tb_timing_shift;
  logic clk=0; always #5 clk=~clk;
  logic rst_n=1, scan_en=1, scan_in=1;
  logic scan_out;
  timing_scan_top dut(.*);
  initial begin
    $dumpfile("{(vcd_root / 'case24_timing_shift.vcd').as_posix()}");
    $dumpvars(0, tb_timing_shift);
    rst_n=0; #2; rst_n=1;
    @(posedge clk); #1;
    force dut.t1 = 1'b0;
    @(posedge clk); #1;
    @(posedge clk); #1;
    $finish;
  end
endmodule
""",
    )


def build_all() -> Dict[str, Path]:
    mapping = {
        "case17_gpio": build_case17,
        "case18_spi_host": build_case18,
        "case19_i2c": build_case19,
        "case20_aes": build_case20,
        "case21_sram_ctrl": build_case21,
        "case22_multi_ip": build_case22,
        "case23_compressed_scan": build_case23,
        "case24_timing_sim": build_case24,
    }
    paths = {}
    for name, fn in mapping.items():
        dest = SUITE / name
        fn(dest)
        paths[name] = dest
    write_testbenches(paths, SUITE / "waveforms")
    return paths


if __name__ == "__main__":
    built = build_all()
    print(json.dumps({k: str(v) for k, v in built.items()}, indent=2))
