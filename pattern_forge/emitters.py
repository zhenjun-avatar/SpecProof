"""
Stage 4: Single-Source-of-Truth (SSOT) Multi-Format Pattern Emitters (`pattern_forge/emitters.py`).

Deterministically compiles `WaveTableIR` into:
  1. Full IEEE 1450.0 / 1450.1 STIL (`.spf` / `.stil`) with `Signals`, `SignalGroups`,
     `ScanStructures`, `Procedures`, and multi-pattern `Pattern` blocks.
  2. Commercial WGL (`.wgl`) waveform & vector tables (usable by `ATPGAuxAdapters`).
  3. Self-checking IEEE 1364 / 1800 Verilog Testbench (`tb_*.sv`) supporting:
     - Multi-clock, OCC slow/fast burst clocks, EDT pipelines, 1500/SSN controls
     - Real-time cycle strobe comparators emitting vendor-dialect `.flog` lines
       (`synopsys_tmax_vcs_flog`, `siemens_tessent_flog`, `cadence_modus_xcelium_flog`,
        `siemens_tessent_ssn_core_flog`)
     - Configurable waveform observability (`FULL`, `PASS1_BOUNDARY_ONLY`, `BLIND_UNIFORM_Q`)
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

from frontend_passes.atpg_format_adapters import CanonicalScanIR
from pattern_forge.ir import DynamicFaultStimulusSpec, LiftedPatternWave, WaveTableIR


class MultiFormatPatternEmitter:
    """Emits synchronized STIL, WGL, and self-checking Verilog Testbenches from `WaveTableIR`."""

    @staticmethod
    def _compress_stil_rle(bitstream: str, *, min_run: int = 8) -> str:
        """Encode runs of >= `min_run` identical symbols using IEEE 1450 `\\r<N> <char>` RLE."""
        if not bitstream or len(bitstream) < min_run:
            return bitstream
        out: List[str] = []
        idx = 0
        n = len(bitstream)
        while idx < n:
            ch = bitstream[idx]
            run = 1
            while idx + run < n and bitstream[idx + run] == ch:
                run += 1
            if run >= min_run:
                out.append(f"\\r{run} {ch} ")
            else:
                out.append(ch * run)
            idx += run
        return "".join(out).strip()

    @classmethod
    def emit_stil(cls, ir: CanonicalScanIR, wavetable: WaveTableIR, out_path: Path) -> Path:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        in_sigs: List[str] = [
            wavetable.shift_clock,
            wavetable.async_reset_signal,
            wavetable.scan_enable_signal,
        ]
        out_sigs: List[str] = []
        si_ports: List[str] = []
        so_ports: List[str] = []
        pi_ports: List[str] = []
        clk_ports: List[str] = [wavetable.shift_clock]
        if wavetable.capture_clock and wavetable.capture_clock not in clk_ports:
            clk_ports.append(wavetable.capture_clock)

        if wavetable.patterns:
            p0 = wavetable.patterns[0]
            for s in p0.scan_in_streams.keys():
                if s and s not in si_ports:
                    si_ports.append(s)
                if s and s not in in_sigs:
                    in_sigs.append(s)
            for s in list(p0.pi_stimulus.keys()) + list(p0.control_pins.keys()):
                if s and s not in pi_ports:
                    pi_ports.append(s)
                if s and s not in in_sigs:
                    in_sigs.append(s)
            for s in p0.scan_out_streams.keys():
                if s and s not in so_ports:
                    so_ports.append(s)
                if s and s not in out_sigs:
                    out_sigs.append(s)

        comp = getattr(ir, "compression_network", {}) or {}
        comp_enabled = bool(comp.get("enabled", False))
        xmask_ports: List[str] = []
        if comp_enabled:
            for ec in comp.get("external_channels", []) or []:
                for msig in (ec.get("mask_enable_signals") or {}).values():
                    if msig and msig not in xmask_ports:
                        xmask_ports.append(str(msig))

        max_cap_pulses = max((p.capture_pulses for p in wavetable.patterns), default=0)

        lines: List[str] = [
            "STIL 1.0 { Design 2005; }",
            f'Header {{ Title "PatternForge Industrial SSOT STIL for {wavetable.module_name}"; Source "SpecProof PatternForge"; }}',
            "Signals {",
        ]
        for s in in_sigs:
            lines.append(f'  "{s}" In;')
        for s in out_sigs:
            lines.append(f'  "{s}" Out;')
        lines.append("}")

        # Industrial SignalGroups
        def _grp_expr(names: List[str]) -> str:
            return " + ".join(f'"{n}"' for n in names) if names else '""'

        lines.append("SignalGroups {")
        lines.append(f'  "_clk" = \'{_grp_expr(clk_ports)}\';')
        if si_ports:
            lines.append(f'  "_si" = \'{_grp_expr(si_ports)}\';')
        if so_ports:
            lines.append(f'  "_so" = \'{_grp_expr(so_ports)}\';')
        if pi_ports:
            lines.append(f'  "_pi" = \'{_grp_expr(pi_ports)}\';')
        if out_sigs:
            lines.append(f'  "_po" = \'{_grp_expr(out_sigs)}\';')
        lines.append("}")

        # Industrial Multi-WaveformTable Timing (RZ clock + NRZ inputs + pre-clock strobe)
        lines.extend(
            [
                "Timing {",
                '  WaveformTable "_shift_WFT_" {',
                "    Period '100ns';",
                "    Waveforms {",
                '      "_clk" { P { \'0ns\' D; \'45ns\' U; \'55ns\' D; } 0 { \'0ns\' D; } 1 { \'0ns\' U; } }',
            ]
        )
        if si_ports:
            lines.append('      "_si" { 01 { \'0ns\' D/U; } }')
        if so_ports:
            lines.append('      "_so" { LHX { \'0ns\' X; \'40ns\' L/H/X; } }')
        if pi_ports:
            lines.append('      "_pi" { 01X { \'0ns\' D/U/N; } }')
        lines.extend(
            [
                "    }",
                "  }",
                '  WaveformTable "_capture_WFT_" {',
                "    Period '50ns';",
                "    Waveforms {",
                '      "_clk" { P { \'0ns\' D; \'20ns\' U; \'30ns\' D; } 0 { \'0ns\' D; } }',
            ]
        )
        if pi_ports:
            lines.append('      "_pi" { 01X { \'0ns\' D/U/N; } }')
        lines.extend(
            [
                "    }",
                "  }",
                "}",
            ]
        )

        lines.append("ScanStructures {")
        for cid, ch in ir.scan_chains.items():
            lines.extend(
                [
                    f'  ScanChain "{cid}" {{',
                    f"    ScanLength {len(ch.cells)};",
                    f'    ScanIn "{ch.scan_in_port}";',
                    f'    ScanOut "{ch.scan_out_port}";',
                    "    ScanCells {",
                ]
            )
            for c in ch.cells:
                lines.append(f'      "{c.cell_path}" {c.polarity} ; // RTL={c.rtl_signal} BIT={c.reg_bit}')
            lines.extend(["    }", "  }"])
        lines.append("}")

        # Industrial Procedures: load_unload + multiclock_capture
        lines.extend(
            [
                "Procedures {",
                '  "load_unload" {',
                '    W "_shift_WFT_";',
                f'    V {{ "{wavetable.scan_enable_signal}"=1; "{wavetable.async_reset_signal}"=1; }}',
                "    Shift {",
                f'      V {{ "{wavetable.shift_clock}"=P; '
                + (
                    ' "_si"=#; "_so"=#;'
                    if (si_ports and so_ports)
                    else ""
                )
                + " }",
                "    }",
                "  }",
            ]
        )
        if max_cap_pulses > 0:
            lines.extend(
                [
                    '  "multiclock_capture" {',
                    '    W "_capture_WFT_";',
                    f'    V {{ "{wavetable.scan_enable_signal}"=0; }}',
                ]
            )
            for _ in range(max_cap_pulses):
                lines.append(f'    V {{ "{wavetable.capture_clock}"=P; }}')
            lines.append("  }")
        lines.append("}")

        # Optional EDT X-mask MacroDefs
        if comp_enabled and xmask_ports:
            mask_assigns = "; ".join(f'"{m}"=#' for m in xmask_ports)
            lines.extend(
                [
                    "MacroDefs {",
                    '  "edt_xmask_config" {',
                    '    W "_shift_WFT_";',
                    f"    V {{ {mask_assigns}; }}",
                    "  }",
                    "}",
                ]
            )

        pat_names = ", ".join(f'"{p.pattern_id}"' for p in wavetable.patterns)
        lines.append(f'PatternBurst "{wavetable.module_name}_burst" {{ PatList {{ {pat_names}; }} }}')

        for pat in wavetable.patterns:
            lines.append(f'Pattern "{pat.pattern_id}" {{')
            lines.append('  W "_shift_WFT_";')
            if comp_enabled and xmask_ports:
                m_vec = "; ".join(
                    f'"{m}"={int(pat.control_pins.get(m, 1))}' for m in xmask_ports
                )
                lines.append(f'  Macro "edt_xmask_config" {{ {m_vec}; }}')

            call_assigns = [f'"{wavetable.scan_enable_signal}"=1']
            for si_port, stream in pat.scan_in_streams.items():
                call_assigns.append(f'"{si_port}"={cls._compress_stil_rle(stream)}')
            for so_port, stream in pat.scan_out_streams.items():
                call_assigns.append(f'"{so_port}"={cls._compress_stil_rle(stream)}')
            lines.append(f'  Call "load_unload" {{ {"; ".join(call_assigns)}; }}')

            if pat.capture_pulses > 0:
                cap_assigns = [f'"{wavetable.scan_enable_signal}"=0']
                for pi_sig, pi_val in pat.pi_stimulus.items():
                    cap_assigns.append(f'"{pi_sig}"={pi_val}')
                lines.append(f'  Call "multiclock_capture" {{ {"; ".join(cap_assigns)}; }}')
            lines.append("}")
        lines.append("")

        out_path.write_text("\n".join(lines), encoding="utf-8")
        return out_path

    @classmethod
    def emit_wgl(cls, ir: CanonicalScanIR, wavetable: WaveTableIR, out_path: Path) -> Path:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        lines: List[str] = [
            f"# PatternForge SSOT WGL for {wavetable.module_name}",
            f"waveform {wavetable.module_name}",
        ]
        for cid, ch in ir.scan_chains.items():
            lines.append(f"  scanchain {cid} : {ch.scan_in_port} .. {ch.scan_out_port} ;")
        for pat in wavetable.patterns:
            lines.append(f"  # pattern {pat.pattern_id}")
            for cyc in range(pat.shift_cycles):
                si_vals = "".join(stream[cyc] for stream in pat.scan_in_streams.values())
                so_vals = "".join(stream[cyc] for stream in pat.scan_out_streams.values())
                lines.append(f"  vector (shift_{pat.pattern_id}_{cyc}) := [ {si_vals} : {so_vals} ] ;")
            for cap_i in range(pat.capture_pulses):
                lines.append(f"  vector (capture_{pat.pattern_id}_{cap_i}) := [ 1 : X ] ;")
        lines.append("end")
        lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        return out_path

    @classmethod
    def emit_verilog_testbench(
        cls,
        *,
        ir: CanonicalScanIR,
        wavetable: WaveTableIR,
        netlist_ports: List[str],
        out_tb_path: Path,
        vcd_out_path: Path,
        flog_out_path: Path,
        stimulus_fault: Optional[DynamicFaultStimulusSpec] = None,
    ) -> Path:
        out_tb_path = Path(out_tb_path)
        out_tb_path.parent.mkdir(parents=True, exist_ok=True)
        stim = stimulus_fault or DynamicFaultStimulusSpec()

        # Classify ports into inputs and outputs based on wavetable + stateful shell outputs
        out_ports = set(wavetable.all_output_ports or [])
        if wavetable.patterns:
            out_ports.update(wavetable.patterns[0].scan_out_streams.keys())
        for p in netlist_ports:
            if p in ("wso_bypass", "ijtag_so") or p.startswith("ssn_bus_out_"):
                out_ports.add(p)
        in_ports = [p for p in netlist_ports if p not in out_ports]

        max_shift_cycles = max((int(p.shift_cycles) for p in wavetable.patterns), default=0)
        n_patterns = max(1, len(wavetable.patterns))
        lines: List[str] = [
            "`timescale 1ns / 1ps",
            f"module tb_{wavetable.module_name};",
            f"  localparam integer N = {max_shift_cycles};",
            f"  localparam integer NPAT = {n_patterns};",
        ]
        for p in in_ports:
            lines.append(f"  reg {p};")
        for p in out_ports:
            lines.append(f"  wire {p};")

        lines.append("  integer flog_fd;")
        lines.append("  integer total_mismatches;")
        lines.append(f"  {wavetable.module_name} dut (")
        port_conns = [f"    .{p}({p})" for p in netlist_ports]
        lines.append(",\n".join(port_conns))
        lines.append("  );")

        # Determine OCC fast/slow clocks if present
        occ_list = getattr(ir, "clock_controllers", []) or []
        occ_slow_clks = [str(o.get("slow_clock_net", "")) for o in occ_list if o.get("slow_clock_net")]
        occ_fast_clks = [str(o.get("fast_clock_net", "")) for o in occ_list if o.get("fast_clock_net")]
        has_stateful_occ = any(bool(o.get("use_stateful_fsm", False)) for o in occ_list if isinstance(o, dict))

        # Helper task for pulsing shift clocks
        shift_clks = [wavetable.shift_clock]
        cg = getattr(ir, "clock_gating", {}) or {}
        if cg.get("ungated_clock") and cg["ungated_clock"] in in_ports and cg["ungated_clock"] not in shift_clks:
            shift_clks.append(str(cg["ungated_clock"]))
        for c in getattr(ir, "scan_chains", {}).values():
            for cell in c.cells:
                dom = cell.clock_domain
                if dom in in_ports and dom not in shift_clks:
                    shift_clks.append(dom)
        for sc in occ_slow_clks:
            if sc in in_ports and sc not in shift_clks:
                shift_clks.append(sc)

        lines.append("  task pulse_shift_clk;")
        lines.append("    begin")
        lines.append("      #5;")
        skew_clk = (
            stim.target_signal
            if stim.kind == "SECONDARY_CLOCK_SKEW" and stim.target_signal
            else ""
        )
        for sc in shift_clks:
            if (
                stim.kind == "SECONDARY_CLOCK_HOLD"
                and stim.target_signal
                and sc == stim.target_signal
            ):
                lines.append(f"      {sc} = 1'b0; // dynamic fault: secondary clock held low")
            elif skew_clk and sc == skew_clk:
                continue
            else:
                lines.append(f"      {sc} = 1'b1;")
        if skew_clk and skew_clk in in_ports:
            lines.append("      #3; // secondary clock launch skew")
            lines.append(f"      {skew_clk} = 1'b1;")
            lines.append("      #2;")
        else:
            lines.append("      #5;")
        for sc in shift_clks:
            lines.append(f"      {sc} = 1'b0;")
        lines.append("    end")
        lines.append("  endtask")

        # Helper task for pulsing capture clocks (including ATE shift clock strobe + OCC fast clock)
        cap_clks: List[str] = []
        for clk_c in list(shift_clks) + list(occ_fast_clks):
            if clk_c in in_ports and clk_c not in cap_clks:
                cap_clks.append(clk_c)
        lines.append("  task pulse_capture_clk;")
        lines.append("    begin")
        lines.append("      #5;")
        for cc in cap_clks:
            if cc in in_ports:
                lines.append(f"      {cc} = 1'b1;")
        lines.append("      #5;")
        for cc in cap_clks:
            if cc in in_ports:
                lines.append(f"      {cc} = 1'b0;")
        lines.append("    end")
        lines.append("  endtask")

        if has_stateful_occ and occ_fast_clks:
            lines.append("  task pulse_occ_fast_only;")
            lines.append("    begin")
            lines.append("      #5;")
            for fc in occ_fast_clks:
                if fc in in_ports:
                    lines.append(f"      {fc} = 1'b1;")
            lines.append("      #5;")
            for fc in occ_fast_clks:
                if fc in in_ports:
                    lines.append(f"      {fc} = 1'b0;")
            lines.append("    end")
            lines.append("  endtask")

        # Use relative filenames when TB, VCD, and flog sit in the same directory so
        # `vvp` works identically on native Windows and inside WSL (for SKY130 gate sims).
        if vcd_out_path.resolve().parent == out_tb_path.resolve().parent:
            vcd_posix = vcd_out_path.name
        else:
            vcd_posix = str(vcd_out_path.resolve()).replace("\\", "/")
        if flog_out_path.resolve().parent == out_tb_path.resolve().parent:
            flog_posix = flog_out_path.name
        else:
            flog_posix = str(flog_out_path.resolve()).replace("\\", "/")

        total_scan_cells = sum(
            len(ch.cells) for ch in getattr(ir, "scan_chains", {}).values()
        )

        lines.append("  initial begin")
        lines.append(f'    $dumpfile("{vcd_posix}");')
        if stim.observability_mode == "PASS1_BOUNDARY_ONLY":
            # Only dump top-level TB ports (no internal `dut.*` scan cell or OCC nets)
            port_vars = ", ".join(netlist_ports)
            lines.append(f"    $dumpvars(1, {port_vars});")
        elif total_scan_cells > 64:
            # Large real gate-level netlist: dump wrapper boundary + scan cell Q nets
            # instead of full combinational cone to avoid VCD explosion.
            lines.append("    $dumpvars(1, dut);")
            q_refs: List[str] = []
            seen_q = set()
            for ch in getattr(ir, "scan_chains", {}).values():
                for cell in ch.cells:
                    sig = str(getattr(cell, "rtl_signal", "") or "").strip()
                    if not sig:
                        continue
                    cpath = str(getattr(cell, "cell_path", "") or "")
                    prefix = "dut.u_core." if cpath.startswith("u_core/") else "dut."
                    ref = f"{prefix}{sig}"
                    if ref not in seen_q:
                        seen_q.add(ref)
                        q_refs.append(ref)
            for idx in range(0, len(q_refs), 32):
                chunk = ", ".join(q_refs[idx : idx + 32])
                lines.append(f"    $dumpvars(0, {chunk});")
        else:
            lines.append("    $dumpvars(0, dut);")

        lines.append(f'    flog_fd = $fopen("{flog_posix}", "w");')
        lines.append("    total_mismatches = 0;")

        # Initialize all inputs
        for p in in_ports:
            lines.append(f"    {p} = 1'b0;")
        rst_sig = wavetable.async_reset_signal
        if rst_sig in in_ports:
            lines.append(f"    {rst_sig} = 1'b0;")
            lines.append("    #10;")
            lines.append(f"    {rst_sig} = 1'b1;")
            lines.append("    #5;")

        for pat_idx, pat in enumerate(wavetable.patterns):
            lines.append(f"    // === Pattern {pat.pattern_id} ===")
            for ctrl_sig, ctrl_val in pat.control_pins.items():
                if ctrl_sig in in_ports:
                    if (
                        stim.kind == "OCC_CONDITION_DEASSERT"
                        and stim.target_signal == ctrl_sig
                    ):
                        lines.append(f"    {ctrl_sig} = 1'b0;")
                    else:
                        lines.append(f"    {ctrl_sig} = 1'b{int(ctrl_val)};")

            for pi_sig, pi_val in pat.pi_stimulus.items():
                if pi_sig in in_ports:
                    lines.append(f"    {pi_sig} = 1'b{pi_val};")

            # Shift Load
            lines.append(f"    {wavetable.scan_enable_signal} = 1'b1;")
            for cyc in range(pat.shift_cycles):
                for si_port, stream in pat.scan_in_streams.items():
                    if si_port in in_ports:
                        bit_c = stream[cyc] if cyc < len(stream) else "0"
                        lines.append(f"    {si_port} = 1'b{bit_c};")

                if stim.kind == "SCAN_ENABLE_DROP_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    lines.append(f"    {wavetable.scan_enable_signal} = 1'b0;")
                elif stim.kind == "ASYNC_RESET_GLITCH_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    lines.append(f"    {rst_sig} = 1'b0;")

                lines.append("    pulse_shift_clk();")

                if stim.kind == "SCAN_ENABLE_DROP_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    lines.append(f"    {wavetable.scan_enable_signal} = 1'b1;")
                elif stim.kind == "ASYNC_RESET_GLITCH_DURING_SHIFT" and cyc == stim.glitch_shift_cycle:
                    lines.append(f"    {rst_sig} = 1'b1;")

            # Capture Phase
            lines.append(f"    {wavetable.scan_enable_signal} = 1'b0;")
            if stim.kind == "PRIMARY_INPUT_X_AT_CAPTURE" and stim.target_signal in in_ports:
                lines.append(f"    {stim.target_signal} = 1'bx;")
            if has_stateful_occ and occ_fast_clks and pat.capture_pulses > 0:
                lines.append("    // Stateful OCC 2-stage SE synchronizer warmup")
                lines.append("    pulse_occ_fast_only();")
                lines.append("    pulse_occ_fast_only();")

            for cap_i in range(pat.capture_pulses):
                if cap_i == 1 and pat.pi_second_frame_stimulus:
                    for pi_sig, pi_val in pat.pi_second_frame_stimulus.items():
                        if pi_sig in in_ports:
                            lines.append(f"    {pi_sig} = 1'b{pi_val};")
                lines.append("    pulse_capture_clk();")

            # Shift Unload & Strobe Compare
            lines.append(f"    {wavetable.scan_enable_signal} = 1'b1;")
            if has_stateful_occ and occ_fast_clks:
                lines.append("    // Resynchronize stateful OCC SE=1 & reset pulse counter for next pattern")
                lines.append("    pulse_occ_fast_only();")
                lines.append("    pulse_occ_fast_only();")
                lines.append("    pulse_occ_fast_only();")
            for cyc in range(pat.shift_cycles):
                for si_port, stream in pat.scan_in_streams.items():
                    if si_port in in_ports:
                        bit_c = stream[cyc] if cyc < len(stream) else "0"
                        lines.append(f"    {si_port} = 1'b{bit_c};")

                lines.append("    #2; // pre-clock strobe")
                for ch_id, so_port in pat.channel_id_to_port.items():
                    exp_stream = pat.scan_out_streams.get(so_port, "")
                    exp_ch = exp_stream[cyc] if cyc < len(exp_stream) else "X"
                    if exp_ch in ("L", "H"):
                        exp_bit = "1'b1" if exp_ch == "H" else "1'b0"
                        flog_stmt = cls._format_flog_verilog_fwrite(
                            dialect=stim.flog_dialect_profile,
                            pattern_id=pat.pattern_id,
                            channel=ch_id,
                            shift_cycle=cyc,
                            expected_char=exp_ch,
                            so_port=so_port,
                        )
                        lines.extend(
                            [
                                f"    if ({so_port} !== {exp_bit}) begin",
                                "      total_mismatches = total_mismatches + 1;",
                                f"      {flog_stmt}",
                                "    end",
                            ]
                        )
                lines.append("    pulse_shift_clk();")

        lines.extend(
            [
                "    $fclose(flog_fd);",
                f'    $display("SCENARIO {stim.scenario_id} mismatches=%0d", total_mismatches);',
                "    $finish;",
                "  end",
                "endmodule",
                "",
            ]
        )
        out_tb_path.write_text("\n".join(lines), encoding="utf-8")
        return out_tb_path

    @staticmethod
    def _format_flog_verilog_fwrite(
        *,
        dialect: str,
        pattern_id: str,
        channel: str,
        shift_cycle: int,
        expected_char: str,
        so_port: str,
    ) -> str:
        obs_expr = f'({so_port} === 1\'b1) ? "H" : (({so_port} === 1\'b0) ? "L" : "X")'
        if dialect == "siemens_tessent_flog":
            return (
                f'$fwrite(flog_fd, "FAIL_PAT={pattern_id} | CH={channel} | '
                f'SHIFT_CYCLE={shift_cycle} | EXP={expected_char} | OBS=%s\\n", {obs_expr});'
            )
        if dialect == "cadence_modus_xcelium_flog":
            return (
                f'$fwrite(flog_fd, "*E,SCNFAIL pat={pattern_id} ch={channel} '
                f'cycle={shift_cycle} exp={expected_char} obs=%s\\n", {obs_expr});'
            )
        if dialect == "siemens_tessent_ssn_core_flog":
            return (
                f'$fwrite(flog_fd, "SSN_FAIL | PAT={pattern_id} | CH={channel} | '
                f'PACKET_CYCLE={shift_cycle} | EXP={expected_char} | OBS=%s\\n", {obs_expr});'
            )
        return (
            f'$fwrite(flog_fd, "pattern {pattern_id} chain {channel} '
            f'shift_cycle {shift_cycle} expected {expected_char} got %s\\n", {obs_expr});'
        )

    @classmethod
    def emit_parallel_load_testbench(
        cls,
        *,
        ir: CanonicalScanIR,
        cubes: List[object],
        netlist_ports: List[str],
        out_tb_path: Path,
        vcd_out_path: Path,
        flog_out_path: Path,
        dialect: str = "synopsys_tmax_vcs_flog",
    ) -> Path:
        """
        Emit a production-style Parallel Scan Load testbench (`+tmax_parallel` / Tessent
        parallel load): deposits `load_bits` directly into scan-cell registers, fires
        capture pulses, and strobes scan-cell Q directly — paired with serial-shift TBs
        to produce `Parallel-Pass / Serial-Fail` differential debug bundles.
        """
        out_tb_path = Path(out_tb_path)
        out_tb_path.parent.mkdir(parents=True, exist_ok=True)
        out_ports = {ch.scan_out_port for ch in ir.scan_chains.values() if ch.scan_out_port}
        in_ports = [p for p in netlist_ports if p not in out_ports]

        vcd_name = vcd_out_path.name if vcd_out_path.resolve().parent == out_tb_path.resolve().parent else str(vcd_out_path.resolve()).replace("\\", "/")
        flog_name = flog_out_path.name if flog_out_path.resolve().parent == out_tb_path.resolve().parent else str(flog_out_path.resolve()).replace("\\", "/")

        lines: List[str] = [
            "`timescale 1ns / 1ps",
            f"// PatternForge Parallel-Load Differential Testbench for {ir.module}",
            f"module tb_{ir.module}_parallel;",
        ]
        for p in in_ports:
            lines.append(f"  reg {p};")
        for p in sorted(out_ports):
            lines.append(f"  wire {p};")
        lines.extend(
            [
                "  integer flog_fd;",
                "  integer total_mismatches;",
                f"  {ir.module} dut (",
                ",\n".join(f"    .{p}({p})" for p in netlist_ports),
                "  );",
                "  initial begin",
                f'    $dumpfile("{vcd_name}");',
                "    $dumpvars(0, dut);",
                f'    flog_fd = $fopen("{flog_name}", "w");',
                "    total_mismatches = 0;",
            ]
        )
        for p in in_ports:
            lines.append(f"    {p} = 1'b0;")
        if "rst_ni" in in_ports:
            lines.extend(["    rst_ni = 1'b0;", "    #10;", "    rst_ni = 1'b1;", "    #5;"])

        clk = ir.capture_clock or ir.shift_clock or "clk_i"
        se = ir.scan_enable_signal or "scan_enable_1"
        for cube in cubes:
            pid = str(getattr(cube, "pattern_id", "pat_0"))
            load_bits = getattr(cube, "load_bits", {}) or {}
            exp_unload = getattr(cube, "expected_unload_bits", {}) or {}
            pi_stim = getattr(cube, "pi_stimulus", {}) or {}
            cap_p = int(getattr(cube, "capture_pulses", 1) or 0)
            lines.append(f"    // === Parallel Load Pattern {pid} ===")
            if se in in_ports:
                lines.append(f"    {se} = 1'b0;")
            for pi_k, pi_v in pi_stim.items():
                if pi_k in in_ports:
                    lines.append(f"    {pi_k} = 1'b{pi_v};")
            # Parallel deposit into flop Q registers
            for cid, ch in ir.scan_chains.items():
                vec = load_bits.get(cid, [])
                for c in ch.cells:
                    bit_v = "1" if (c.cell_index < len(vec) and vec[c.cell_index] in ("1", "H")) else "0"
                    lines.append(f"    force dut.{c.rtl_signal} = 1'b{bit_v};")
            lines.append("    #2;")
            for cid, ch in ir.scan_chains.items():
                for c in ch.cells:
                    lines.append(f"    release dut.{c.rtl_signal};")
            for _ in range(cap_p):
                if clk in in_ports:
                    lines.extend([f"    #5; {clk} = 1'b1;", f"    #5; {clk} = 1'b0;"])
            lines.append("    #2; // Parallel direct Q strobe")
            for cid, ch in ir.scan_chains.items():
                evec = exp_unload.get(cid, [])
                n_c = len(ch.cells)
                for c in ch.cells:
                    if c.cell_index < len(evec) and evec[c.cell_index] in ("L", "H"):
                        ech = evec[c.cell_index]
                        ebit = "1'b1" if ech == "H" else "1'b0"
                        cyc = n_c - 1 - c.cell_index
                        fw = cls._format_flog_verilog_fwrite(
                            dialect=dialect,
                            pattern_id=pid,
                            channel=cid,
                            shift_cycle=cyc,
                            expected_char=ech,
                            so_port=f"dut.{c.rtl_signal}",
                        )
                        lines.extend(
                            [
                                f"    if (dut.{c.rtl_signal} !== {ebit}) begin",
                                "      total_mismatches = total_mismatches + 1;",
                                f"      {fw}",
                                "    end",
                            ]
                        )
        lines.extend(
            [
                "    $fclose(flog_fd);",
                '    $display("SCENARIO parallel_load mismatches=%0d", total_mismatches);',
                "    $finish;",
                "  end",
                "endmodule",
                "",
            ]
        )
        out_tb_path.write_text("\n".join(lines), encoding="utf-8")
        return out_tb_path
