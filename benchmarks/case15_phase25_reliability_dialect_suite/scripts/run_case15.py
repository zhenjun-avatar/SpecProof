#!/usr/bin/env python3
"""
Case 15 — Complete Phase 2.5 Six-Layer Architecture Reliability, Generality & Evidence Suite
(`benchmarks/case15_phase25_reliability_dialect_suite/scripts/run_case15.py`).

Verifies all 10 architectural & reliability requirements (`15A`..`15J`) from
`docs/ATPG_ARCHITECTURE_RELIABILITY_UNIVERSALITY.md`:
  1.  [15A] Multi-Pattern Capture Expectation Isolation (`TimelineIR`)
  2.  [15B] Multi-Pattern EDT Compactor Syndrome Isolation (`EDTCompactorMaxSATSolver`)
  3.  [15C] Out-of-Range `shift_cycle` Rejection (`OnDemandWaveSlicer`)
  4.  [15D] Declarative Dialect Profiles & STIL `SignalGroups` Unpacking (`ATPGFormatAdapters`)
  5.  [15E] Structural Pin-Role Taint Propagation & Unresolved Cell Tracking (`GateLibertyCompiler`)
  6.  [15F] Layer-6 Evidence Verification & Premature `DIAGNOSED_ROOT_CAUSE` Guard (`EvidenceVerifier`)
  7.  [15G] Modular `rules/` Hierarchy & 5-Tier Rule Provenance / Override Tracking (`RuleCatalogLoader`)
  8.  [15H] In-Cone Unresolved Blackbox Automatic Evidence Downgrade vs. Out-of-Cone Immunity
  9.  [15I] True Streaming `center_cycle` Pre-Window Skipping & Early File Termination (`OnDemandWaveSlicer`)
  10. [15J] Tiered On-Demand Replay Verification (`--verify-replay` -> `VERIFIED_BY_REPLAY`)
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.edt_compactor_maxsat import EDTCompactorMaxSATSolver
from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator
from frontend_passes.atpg_format_adapters import (
    ATPGFormatAdapters,
    CanonicalPatternVector,
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
    FailureLogRecord,
)
from frontend_passes.gate_liberty_compiler import GateLibertyCompiler
from frontend_passes.rule_catalog_loader import RuleCatalogLoader


def test_15a_multi_pattern_capture_isolation() -> bool:
    ir = CanonicalScanIR(module="top")
    ir.scan_chains["sc0"] = CanonicalScanChain(
        chain_id="sc0",
        scan_in_port="si0",
        scan_out_port="so0",
        cells=[
            CanonicalScanCell(chain_id="sc0", cell_index=i, cell_path=f"u_ff{i}", rtl_signal=f"ff{i}")
            for i in range(4)
        ],
    )
    ir.patterns = [
        CanonicalPatternVector(
            pattern_id="pat_1",
            phase="CAPTURE_STROBE",
            expected_unload_vectors={"sc0": "LLLL"},
        ),
        CanonicalPatternVector(
            pattern_id="pat_2",
            phase="CAPTURE_STROBE",
            expected_unload_vectors={"sc0": "HHHH"},
        ),
    ]
    multi_map = ShiftDivergenceLocator.build_multi_pattern_expected_capture_map(ir)
    pat1_vals = [multi_map[("pat_1", "sc0", i)] for i in range(4)]
    pat2_vals = [multi_map[("pat_2", "sc0", i)] for i in range(4)]
    return pat1_vals == [0, 0, 0, 0] and pat2_vals == [1, 1, 1, 1]


def test_15b_edt_multi_pattern_no_pollution() -> bool:
    ir = CanonicalScanIR(module="top")
    ir.compression_network = {
        "enabled": True,
        "compactor_type": "XOR_SPACE_COMPACTOR",
        "external_channels": [
            {"ext_channel_id": "X", "scan_out_signal": "X", "internal_chain_taps": ["A", "B"]},
            {"ext_channel_id": "Y", "scan_out_signal": "Y", "internal_chain_taps": ["B", "C"]},
        ],
    }
    syndromes = [
        {"pattern_id": "pat_1", "ext_channel_id": "X", "shift_cycle": 1, "expected_symbol": "L", "simulated_symbol": "H"},
        {"pattern_id": "pat_2", "ext_channel_id": "Y", "shift_cycle": 1, "expected_symbol": "L", "simulated_symbol": "H"},
    ]
    res = EDTCompactorMaxSATSolver.solve_edt_decompression(ir, syndromes)
    if not res.solved or not res.candidates:
        return False
    top = res.candidates[0]
    return top.internal_chains == ["A", "C"] and top.cardinality == 2


def test_15c_out_of_range_shift_cycle_rejected() -> bool:
    ir = CanonicalScanIR(module="top")
    ir.scan_chains["sc0"] = CanonicalScanChain(
        chain_id="sc0",
        scan_in_port="si0",
        scan_out_port="so0",
        cells=[
            CanonicalScanCell(chain_id="sc0", cell_index=i, cell_path=f"u_ff{i}", rtl_signal=f"ff{i}")
            for i in range(4)
        ],
    )
    recs = [
        FailureLogRecord("p0", "sc0", 0, "L", "H"),
        FailureLogRecord("p0", "sc0", 1, "L", "H"),
        FailureLogRecord("p0", "sc0", 4, "L", "H"),
        FailureLogRecord("p0", "sc0", 99, "L", "H"),
    ]
    entries, target_cells = OnDemandWaveSlicer.map_failure_log_to_scan_cells(ir, recs)
    return (
        entries[0].mapping_status == "MAPPED_OK"
        and entries[0].mapped_cell_index == 3
        and entries[1].mapping_status == "MAPPED_OK"
        and entries[1].mapped_cell_index == 2
        and entries[2].mapping_status == "OUT_OF_RANGE_SHIFT_CYCLE"
        and entries[2].mapped_cell_index == -1
        and entries[3].mapping_status == "OUT_OF_RANGE_SHIFT_CYCLE"
        and entries[3].mapped_cell_index == -1
        and len(target_cells) == 2
    )


def test_15d_declarative_dialects_and_signal_groups(out_dir: Path) -> bool:
    flog_path = out_dir / "multi_vendor_test.flog"
    flog_path.write_text(
        "# Mixed dialect + suspicious unmatched line test\n"
        "FAIL_PAT=pat_tessent | CH=sc_0 | SHIFT_CYCLE=2 | EXP=H | OBS=L\n"
        "*E,SCNFAIL pat=pat_modus chain=sc_0 bit=1 exp=0 act=1\n"
        "FAIL | P=1024 | OUT=sc_0 | BIT=3 | EXP=1 | OBS=X\n"
        "ERROR_CUSTOM_UNPARSED_MISMATCH_LINE_XYZ\n",
        encoding="utf-8",
    )
    recs, val_rep = ATPGFormatAdapters.parse_failure_log_with_validation(flog_path)

    stil_path = out_dir / "signal_groups_test.spf"
    stil_path.write_text(
        'SignalGroups {\n'
        '  "ALL_SI" = \'si_sc0 + si_sc1\';\n'
        '}\n'
        'ScanStructures {\n'
        '  ScanChain "sc0" { ScanIn "si_sc0"; ScanOut "so_sc0"; ScanCells { "u_top/ff0" +; } }\n'
        '  ScanChain "sc1" { ScanIn "si_sc1"; ScanOut "so_sc1"; ScanCells { "u_top/ff1" +; } }\n'
        '}\n'
        'Pattern "pat_sg" {\n'
        '  Call "load_unload" {\n'
        '    "ALL_SI" = 10;\n'
        '  }\n'
        '}\n',
        encoding="utf-8",
    )
    ir = ATPGFormatAdapters.load_canonical_ir(stil_path=stil_path)

    return (
        len(recs) == 3
        and len(val_rep.unmatched_suspicious_lines) == 1
        and ir.signal_groups.get("ALL_SI") == ["si_sc0", "si_sc1"]
        and bool(ir.patterns)
        and ir.patterns[0].shift_in_vectors.get("sc0") == "1"
        and ir.patterns[0].shift_in_vectors.get("sc1") == "0"
    )


def test_15e_pin_role_taint_and_unresolved_cells(out_dir: Path) -> bool:
    v_path = out_dir / "taint_and_mystery_gate.v"
    v_path.write_text(
        """module taint_and_mystery_gate (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  output wire scan_out_0
);
  wire se_buf_1, se_inv_2, rst_inv_1, mystery_net;
  BUF_X1 u_b1 ( .A(scan_en), .Y(se_buf_1) );
  INV_X1 u_i1 ( .A(se_buf_1), .Y(se_inv_2) );
  INV_X1 u_r1 ( .A(rst_n), .Y(rst_inv_1) );
  VENDOR_UNKNOWN_MACRO_X9 u_unk ( .IN_A(se_buf_1), .OUT_Q(mystery_net) );
  SDFFRPQ_X1 u_ff0 ( .CK(clk), .RN(rst_n), .SE(se_buf_1), .SI(scan_in_0), .D(mystery_net), .Q(scan_out_0) );
endmodule
""",
        encoding="utf-8",
    )
    _, meta = GateLibertyCompiler.compile_gate_netlist(v_path)
    design_ir = meta["__design_ir__"]
    roles = design_ir.tainted_pin_roles
    return (
        "se_buf_1" in roles
        and roles["se_buf_1"].role == "SCAN_ENABLE"
        and roles["se_buf_1"].active_val == 1
        and "se_inv_2" in roles
        and roles["se_inv_2"].role == "SCAN_ENABLE"
        and roles["se_inv_2"].inversion_parity == 1
        and roles["se_inv_2"].active_val == 0
        and "rst_inv_1" in roles
        and roles["rst_inv_1"].role == "ASYNC_RESET"
        and roles["rst_inv_1"].active_val == 1
        and len(design_ir.unresolved_cells) == 1
        and design_ir.unresolved_cells[0].cell_type == "VENDOR_UNKNOWN_MACRO_X9"
    )


def test_15f_evidence_verifier_and_no_premature_root_cause(out_dir: Path) -> bool:
    rtl_path = out_dir / "ev_test_top.sv"
    rtl_path.write_text(
        """module ev_test_top (
  input logic clk,
  input logic rst_n,
  input logic scan_en,
  input logic scan_in_0,
  input logic sram_a_x,
  input logic sram_b_x,
  input logic analog_masked_x,
  input logic analog_en,
  output logic scan_out_0
);
  logic ff0, ff1;
  logic comb_d;
  assign comb_d = sram_a_x ^ sram_b_x ^ (analog_masked_x & analog_en);
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      ff0 <= 1'b0;
      ff1 <= 1'b0;
    end else begin
      ff0 <= scan_en ? scan_in_0 : 1'b0;
      ff1 <= scan_en ? ff0 : comb_d;
    end
  end
  assign scan_out_0 = ff1;
endmodule
""",
        encoding="utf-8",
    )

    empty_vcd = out_dir / "empty.vcd"
    empty_vcd.write_text("$enddefinitions $end\n", encoding="utf-8")
    rep_empty = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_path,
        vcd_path=empty_vcd,
        output_dir=out_dir,
        scenario_tag="15f_empty_vcd",
    )
    ok_empty = rep_empty.get("status") == "INSUFFICIENT_EVIDENCE"

    unexplained_vcd = out_dir / "unexplained_shift.vcd"
    unexplained_vcd.write_text(
        "$scope module tb $end\n"
        "$scope module dut $end\n"
        "$var wire 1 ! clk $end\n"
        "$var wire 1 # rst_n $end\n"
        "$var wire 1 $ scan_en $end\n"
        "$var wire 1 % scan_in_0 $end\n"
        "$var wire 1 & ff0 $end\n"
        "$var wire 1 ' ff1 $end\n"
        "$upscope $end\n"
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n0!\n1#\n1$\n1%\n0&\n0'\n"
        "#5\n1!\n1&\n0'\n"
        "#10\n0!\n"
        "#15\n1!\n1&\n0'\n"
        "#20\n0!\n",
        encoding="utf-8",
    )
    rep_unexp = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_path,
        vcd_path=unexplained_vcd,
        output_dir=out_dir,
        scenario_tag="15f_unexplained_shift",
    )
    ok_unexp = (
        rep_unexp.get("status") in ("DIVERGENCE_LOCATED", "BEHAVIOR_VIOLATION_PROVEN")
        and rep_unexp.get("evidence_status") in ("DIVERGENCE_LOCATED", "BEHAVIOR_VIOLATION_PROVEN")
    )

    ambig_vcd = out_dir / "ambig_capture_x.vcd"
    ambig_vcd.write_text(
        "$scope module tb $end\n"
        "$scope module dut $end\n"
        "$var wire 1 ! clk $end\n"
        "$var wire 1 # rst_n $end\n"
        "$var wire 1 $ scan_en $end\n"
        "$var wire 1 % scan_in_0 $end\n"
        "$var wire 1 ( sram_a_x $end\n"
        "$var wire 1 ) sram_b_x $end\n"
        "$var wire 1 * analog_masked_x $end\n"
        "$var wire 1 + analog_en $end\n"
        "$var wire 1 & ff0 $end\n"
        "$var wire 1 ' ff1 $end\n"
        "$upscope $end\n"
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n0!\n1#\n1$\n1%\n0(\n0)\n0*\n0+\n0&\n0'\n"
        "#5\n1!\n1&\n0'\n"
        "#10\n0!\n0$\nx(\nx)\nx*\n0+\n"
        "#15\n1!\n0&\nx'\n"
        "#20\n0!\n",
        encoding="utf-8",
    )
    rep_ambig = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_path,
        vcd_path=ambig_vcd,
        output_dir=out_dir,
        scenario_tag="15f_ambig_capture_x",
        mode="capture_x",
    )
    cx = rep_ambig.get("capture_x_mismatch_analysis", {})
    ok_ambig = (
        rep_ambig.get("status") == "AMBIGUOUS"
        and rep_ambig.get("evidence_status") == "AMBIGUOUS"
        and "analog_masked_x" in cx.get("masked_innocent_x_sources", [])
        and len(cx.get("alternative_x_sources", [])) == 1
    )

    return ok_empty and ok_unexp and ok_ambig


def test_15g_modular_rules_and_5tier_provenance(out_dir: Path) -> bool:
    proj_override = out_dir / "customer_project_rules.json"
    proj_override.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "catalog_id": "customer_proj_override_v1",
                "precedence_tier": "project",
                "remediation_templates": {
                    "ASYNC_RESET_GLITCH_DURING_SHIFT": {
                        "rtl_fix_template": "// PROJECT_CUSTOM_CLAMP: {violated_net}"
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    merged, prov = RuleCatalogLoader.load_merged_rules(project_override_paths=[proj_override])
    sig = merged["dft_violation_signatures"]["ASYNC_RESET_GLITCH_DURING_SHIFT"]
    prov_entry = prov.rule_provenance.get("remediation_templates.ASYNC_RESET_GLITCH_DURING_SHIFT")
    return (
        sig.get("rtl_fix_template") == "// PROJECT_CUSTOM_CLAMP: {violated_net}"
        and prov_entry is not None
        and prov_entry.active_tier == "project"
        and prov_entry.active_catalog_id == "customer_proj_override_v1"
        and len(prov_entry.overridden_sources) >= 1
    )


def test_15h_in_cone_vs_out_of_cone_blackbox_downgrade(out_dir: Path) -> bool:
    # 1. In-cone blackbox: `CUSTOM_RST_CTRL_X9 u_unk_in_cone` drives `cell1_rst_n` directly!
    #    Even if `cell1_rst_n` glitches to 0 in VCD, the fan-in cone contains an unmodeled blackbox,
    #    so EvidenceVerifier MUST downgrade from ROOT_CAUSE_PROVEN to ROOT_CAUSE_CANDIDATE!
    in_cone_v = out_dir / "in_cone_blackbox.v"
    in_cone_v.write_text(
        """module in_cone_blackbox (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire mystery_ctrl_in,
  output wire scan_out_0
);
  wire q_ff0, q_ff1, cell1_rst_n;
  CUSTOM_RST_CTRL_X9 u_unk_in_cone ( .A(mystery_ctrl_in), .Y(cell1_rst_n) );
  SDFFRPQ_X1 u_ff0 ( .CK(clk), .RN(rst_n), .SE(scan_en), .SI(scan_in_0), .D(1'b0), .Q(q_ff0) );
  SDFFRPQ_X1 u_ff1 ( .CK(clk), .RN(cell1_rst_n), .SE(scan_en), .SI(q_ff0), .D(1'b0), .Q(q_ff1) );
  BUF_X1 u_so ( .A(q_ff1), .Y(scan_out_0) );
endmodule
""",
        encoding="utf-8",
    )
    bb_vcd = out_dir / "in_cone_bb.vcd"
    bb_vcd.write_text(
        "$scope module tb $end\n"
        "$scope module dut $end\n"
        "$var wire 1 ! clk $end\n"
        "$var wire 1 # rst_n $end\n"
        "$var wire 1 $ scan_en $end\n"
        "$var wire 1 % scan_in_0 $end\n"
        "$var wire 1 ( cell1_rst_n $end\n"
        "$var wire 1 & q_ff0 $end\n"
        "$var wire 1 ' q_ff1 $end\n"
        "$upscope $end\n"
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n0!\n1#\n1$\n1%\n1(\n0&\n0'\n"
        "#5\n1!\n1&\n0'\n"
        "#10\n0!\n0(\n"
        "#15\n1!\n1&\n0'\n"
        "#20\n0!\n",
        encoding="utf-8",
    )
    rep_in_cone = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=in_cone_v,
        vcd_path=bb_vcd,
        output_dir=out_dir,
        scenario_tag="15h_in_cone_bb",
    )
    v7_items = [
        c
        for c in rep_in_cone.get("evidence_verification", {}).get("verification_checklist", [])
        if c["step_id"] == "V7_NO_UNRESOLVED_BLACKBOX_IN_CONE"
    ]
    ok_in_cone_downgraded = (
        rep_in_cone.get("evidence_status") == "ROOT_CAUSE_CANDIDATE"
        and rep_in_cone.get("status") == "ROOT_CAUSE_CANDIDATE"
        and bool(v7_items)
        and v7_items[0]["passed"] is False
    )

    # 2. Out-of-cone blackbox: `CUSTOM_UNRELATED_MACRO_X9` is outside the failing cone,
    #    while `cell1_rst_n` is driven by a known `INV_X1` gate! Must still achieve `ROOT_CAUSE_PROVEN`!
    out_cone_v = out_dir / "out_of_cone_blackbox.v"
    out_cone_v.write_text(
        """module out_of_cone_blackbox (
  input wire clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in_0,
  input wire glitch_in,
  output wire scan_out_0
);
  wire q_ff0, q_ff1, cell1_rst_n, unrelated_bb_out;
  INV_X1 u_known_inv ( .A(glitch_in), .Y(cell1_rst_n) );
  CUSTOM_UNRELATED_MACRO_X9 u_unk_out_cone ( .A(scan_in_0), .Y(unrelated_bb_out) );
  SDFFRPQ_X1 u_ff0 ( .CK(clk), .RN(rst_n), .SE(scan_en), .SI(scan_in_0), .D(1'b0), .Q(q_ff0) );
  SDFFRPQ_X1 u_ff1 ( .CK(clk), .RN(cell1_rst_n), .SE(scan_en), .SI(q_ff0), .D(unrelated_bb_out), .Q(q_ff1) );
  BUF_X1 u_so ( .A(q_ff1), .Y(scan_out_0) );
endmodule
""",
        encoding="utf-8",
    )
    out_bb_vcd = out_dir / "out_cone_bb.vcd"
    out_bb_vcd.write_text(
        "$scope module tb $end\n"
        "$scope module dut $end\n"
        "$var wire 1 ! clk $end\n"
        "$var wire 1 # rst_n $end\n"
        "$var wire 1 $ scan_en $end\n"
        "$var wire 1 % scan_in_0 $end\n"
        "$var wire 1 ) glitch_in $end\n"
        "$var wire 1 ( cell1_rst_n $end\n"
        "$var wire 1 & q_ff0 $end\n"
        "$var wire 1 ' q_ff1 $end\n"
        "$upscope $end\n"
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n0!\n1#\n1$\n1%\n0)\n1(\n0&\n0'\n"
        "#5\n1!\n1&\n0'\n"
        "#10\n0!\n1)\n0(\n"
        "#15\n1!\n1&\n0'\n"
        "#20\n0!\n",
        encoding="utf-8",
    )
    rep_out_cone = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=out_cone_v,
        vcd_path=out_bb_vcd,
        output_dir=out_dir,
        scenario_tag="15h_out_cone_bb",
    )
    ok_out_cone_proven = (
        rep_out_cone.get("evidence_status") == "ROOT_CAUSE_PROVEN"
        and rep_out_cone.get("status") == "DIAGNOSED_ROOT_CAUSE"
    )

    return ok_in_cone_downgraded and ok_out_cone_proven


def test_15i_streaming_center_cycle_window_and_early_stop(out_dir: Path) -> bool:
    long_vcd = out_dir / "long_100cycles.vcd"
    lines = [
        "$scope module tb $end",
        "$scope module dut $end",
        "$var wire 1 ! clk $end",
        "$var wire 1 # sig_a $end",
        "$upscope $end",
        "$upscope $end",
        "$enddefinitions $end",
        "#0\n0!\n0#",
    ]
    for cyc in range(100):
        t_rise = cyc * 10 + 5
        t_fall = cyc * 10 + 10
        v_bit = cyc & 1
        lines.append(f"#{t_rise}\n1!\n{v_bit}#")
        lines.append(f"#{t_fall}\n0!")
    long_vcd.write_text("\n".join(lines) + "\n", encoding="utf-8")

    val_snaps, _, metrics = OnDemandWaveSlicer.stream_vcd_window_for_coi(
        vcd_path=long_vcd,
        coi_whitelist={"clk", "sig_a"},
        center_cycle=40,
        window_radius=3,
    )
    return (
        metrics.window_start_cycle == 37
        and metrics.skipped_pre_window_cycles == 37
        and len(val_snaps) == 7
        and metrics.early_terminated_after_window is True
    )


def test_15j_on_demand_replay_verification(out_dir: Path) -> bool:
    case13_dir = ROOT / "benchmarks" / "case13_atpg_scan_suite"
    rtl_path = case13_dir / "rtl" / "atpg_scan_diag_top.sv"
    spec_path = case13_dir / "atpg_scan_spec.json"
    vcd_13a = ROOT / "artifacts" / "case13_atpg_suite_out" / "sim_13a_shift_broken.vcd"

    rep_replay = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_path,
        vcd_path=vcd_13a,
        output_dir=out_dir,
        scan_spec_json=spec_path,
        verify_replay=True,
        scenario_tag="15j_shift_replay",
    )
    rv = rep_replay.get("replay_verification", {})
    return (
        rep_replay.get("status") == "DIAGNOSED_ROOT_CAUSE"
        and rep_replay.get("evidence_status") == "VERIFIED_BY_REPLAY"
        and rv.get("replay_passed") is True
        and Path(rv.get("ucli_force_script_path", "")).exists()
        and Path(rv.get("micro_cone_tb_path", "")).exists()
    )


def main() -> int:
    out_dir = ROOT / "artifacts" / "case15_phase25_reliability_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    r_15a = test_15a_multi_pattern_capture_isolation()
    r_15b = test_15b_edt_multi_pattern_no_pollution()
    r_15c = test_15c_out_of_range_shift_cycle_rejected()
    r_15d = test_15d_declarative_dialects_and_signal_groups(out_dir)
    r_15e = test_15e_pin_role_taint_and_unresolved_cells(out_dir)
    r_15f = test_15f_evidence_verifier_and_no_premature_root_cause(out_dir)
    r_15g = test_15g_modular_rules_and_5tier_provenance(out_dir)
    r_15h = test_15h_in_cone_vs_out_of_cone_blackbox_downgrade(out_dir)
    r_15i = test_15i_streaming_center_cycle_window_and_early_stop(out_dir)
    r_15j = test_15j_on_demand_replay_verification(out_dir)

    print("=" * 96)
    print("[Case 15] Complete Phase 2.5 Six-Layer Architecture Reliability, Generality & Evidence Suite")
    print("=" * 96)
    print(f"  [15A Multi-Pattern Capture Isolation]      : {'PASS' if r_15a else 'FAIL'}")
    print(f"  [15B Multi-Pattern EDT De-Aliasing]        : {'PASS' if r_15b else 'FAIL'}")
    print(f"  [15C Out-of-Range Shift Cycle Guard]       : {'PASS' if r_15c else 'FAIL'}")
    print(f"  [15D Declarative Dialects & STIL Bus]      : {'PASS' if r_15d else 'FAIL'}")
    print(f"  [15E Pin-Role Taint & Unresolved Cell]     : {'PASS' if r_15e else 'FAIL'}")
    print(f"  [15F Layer-6 Evidence & Status Guard]      : {'PASS' if r_15f else 'FAIL'}")
    print(f"  [15G Modular Rules & 5-Tier Provenance]    : {'PASS' if r_15g else 'FAIL'}")
    print(f"  [15H In-Cone vs Out-of-Cone Blackbox Guard]: {'PASS' if r_15h else 'FAIL'}")
    print(f"  [15I Streaming center_cycle & Early Break] : {'PASS' if r_15i else 'FAIL'}")
    print(f"  [15J On-Demand Replay (VERIFIED_BY_REPLAY)]: {'PASS' if r_15j else 'FAIL'}")
    print("=" * 96)

    if all([r_15a, r_15b, r_15c, r_15d, r_15e, r_15f, r_15g, r_15h, r_15i, r_15j]):
        print("[Case 15] PASS — All 10 Phase 2.5 Reliability & Architecture Upgrades Verified (100% Complete)!")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
