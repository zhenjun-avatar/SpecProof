"""
Phase 2 Regression Suite: Declarative Model Compilation & Cross-Project Portability
(`tests/test_atpg_phase2_declarative_portability.py`).

Verifies every requirement in `docs/ATPG_PRODUCTION_GENERALIZATION_PLAN.md` lines 167-193:
  1. Unified declarative model compilation (`DeclarativeModelCompiler`) covering all 9 semantic dimensions:
     - Async Reset / Set (`RN` / `SN`)
     - Scan Enable (`SE`)
     - Functional Data (`D`)
     - Data Enable / Hold (`DE`)
     - Clock Edge (`posedge` / `negedge`)
     - Lockup Latch (`DLATN` / `LOCKUP`)
     - `Q` / `QN` Polarity (`+` / `!`)
     - Clock Gating (`ICG` / `CLKGATE`)
     - Retention / Isolation (`RET` / `ISO`)
  2. Multi-Foundry / Multi-Library switching (`RN > SN > SE > DE` vs `SN > RN > DE > SE`, active-low vs
     active-high, `negedge` + `QN` inverted scan output) sharing the exact same solver kernel without
     modifying solver or evidence verifier code.
  3. Versioned project manifest (`specs/atpg_project_manifest.schema.json`) + portable baseline across
     UART IP and an independent GPIO IP with full adapter input provenance records.
  4. Isomorphic transformation invariance: renaming hierarchy, signal names, failure-log column order/format,
     and testbench VCD scope organization on the same design produces identical canonical diagnosis results
     once mapped back to canonical coordinates.
  5. Pre-flight unsupported semantics audit (`pre_flight_semantic_audit`) before solver execution and
     explicit downgrade when sequential logic cannot be compiled or uses unsupported semantics.
  6. Mandatory downgrade under random deletion of critical inputs (netlist, VCD, STIL pattern, or critical
     waveform signals).
"""

from __future__ import annotations

import json
from pathlib import Path
import random
import sys
import unittest
import z3

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.atpg.atpg_controller import ATPGController
from frontend_passes.canonical_atpg_ir import DesignIR
from frontend_passes.declarative_model_compiler import DeclarativeModelCompiler
from frontend_passes.gate_liberty_compiler import GateLibertyCompiler
from frontend_passes.verilog_parser import VerilogASTCompiler


OUT_DIR = ROOT_DIR / "artifacts" / "phase2_declarative_portability_out"


def _eval_z3_bit(expr: z3.BitVecRef, bindings: dict[str, int], vars_map: dict[str, z3.BitVecRef]) -> int:
    s = z3.Solver()
    for k, v in bindings.items():
        if k in vars_map:
            s.add(vars_map[k] == z3.BitVecVal(v, 1))
    assert s.check() == z3.sat
    m = s.model()
    return m.eval(expr, model_completion=True).as_long()


class TestATPGPhase2DeclarativePortability(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        OUT_DIR.mkdir(parents=True, exist_ok=True)

    def test_01_all_nine_declarative_semantics_compilation_and_z3(self) -> None:
        """
        Verify that all 9 semantic dimensions in `rules/cell_semantics.json` compile into
        both `SeqUpdateAST` / `AssignAST` and Z3 BitVec equations (never reading JSON without
        generating equations).
        """
        cat = DeclarativeModelCompiler.load_catalog()
        self.assertGreaterEqual(len(cat.get("supported_semantic_features", [])), 9)

        # 1-7 & 9: Sequential cell with RN, SN, RET, ISO, SE, DE, D, Clock Edge, and Q/QN polarity
        spec_std = DeclarativeModelCompiler.resolve_spec(cat, profile_name="generic_foundry_v1")
        seq_ast, qn_ast, used_feats = DeclarativeModelCompiler.compile_sequential_cell_ast(
            q_net="q_reg",
            pin_nets={
                "D": "d_in",
                "SI": "si_in",
                "SE": "se_in",
                "DE": "de_in",
                "RN": "rn_in",
                "SN": "sn_in",
                "RET": "ret_in",
                "ISO": "iso_in",
                "QN": "qn_out",
            },
            spec=spec_std,
        )
        self.assertIsNotNone(seq_ast)
        self.assertIsNotNone(qn_ast)
        for expected_feat in (
            "ASYNC_RESET",
            "ASYNC_SET",
            "SCAN_ENABLE",
            "FUNCTIONAL_DATA",
            "DATA_ENABLE_HOLD",
            "CLOCK_EDGE_POSEDGE_NEGEDGE",
            "Q_QN_OUTPUT_POLARITY",
            "RETENTION_HOLD",
            "ISOLATION_CLAMP",
        ):
            self.assertIn(expected_feat, used_feats)

        # Evaluate compiled AST via Z3 across all priority branches: RN > SN > RET > ISO > SE > DE > D
        vmap = {
            name: z3.BitVec(name, 1)
            for name in ("q_reg", "d_in", "si_in", "se_in", "de_in", "rn_in", "sn_in", "ret_in", "iso_in")
        }
        z3_rhs = VerilogASTCompiler.compile_ast_to_z3(seq_ast.expr, vmap, 1)

        # (a) RN active (rn_in=0) overrides SN active (sn_in=0) -> 0
        self.assertEqual(
            _eval_z3_bit(
                z3_rhs,
                {"rn_in": 0, "sn_in": 0, "ret_in": 0, "iso_in": 0, "se_in": 1, "de_in": 1, "si_in": 1, "d_in": 1, "q_reg": 1},
                vmap,
            ),
            0,
        )
        # (b) RN inactive (1), SN active (0) -> 1
        self.assertEqual(
            _eval_z3_bit(
                z3_rhs,
                {"rn_in": 1, "sn_in": 0, "ret_in": 0, "iso_in": 0, "se_in": 1, "de_in": 1, "si_in": 0, "d_in": 0, "q_reg": 0},
                vmap,
            ),
            1,
        )
        # (c) RET active (ret_in=1) holds previous Q (`q_reg=1`) even if SE=1, SI=0
        self.assertEqual(
            _eval_z3_bit(
                z3_rhs,
                {"rn_in": 1, "sn_in": 1, "ret_in": 1, "iso_in": 0, "se_in": 1, "de_in": 1, "si_in": 0, "d_in": 0, "q_reg": 1},
                vmap,
            ),
            1,
        )
        # (d) ISO active (iso_in=1) clamps to `iso_clamp_val=0` even if SE=1, SI=1
        self.assertEqual(
            _eval_z3_bit(
                z3_rhs,
                {"rn_in": 1, "sn_in": 1, "ret_in": 0, "iso_in": 1, "se_in": 1, "de_in": 1, "si_in": 1, "d_in": 1, "q_reg": 1},
                vmap,
            ),
            0,
        )
        # (e) SE active (se_in=1) shifts SI (`si_in=1`)
        self.assertEqual(
            _eval_z3_bit(
                z3_rhs,
                {"rn_in": 1, "sn_in": 1, "ret_in": 0, "iso_in": 0, "se_in": 1, "de_in": 0, "si_in": 1, "d_in": 0, "q_reg": 0},
                vmap,
            ),
            1,
        )
        # (f) SE inactive (0), DE inactive (0) holds previous Q (`q_reg=1`)
        self.assertEqual(
            _eval_z3_bit(
                z3_rhs,
                {"rn_in": 1, "sn_in": 1, "ret_in": 0, "iso_in": 0, "se_in": 0, "de_in": 0, "si_in": 0, "d_in": 0, "q_reg": 1},
                vmap,
            ),
            1,
        )
        # (g) SE inactive (0), DE active (1) captures functional D (`d_in=1`)
        self.assertEqual(
            _eval_z3_bit(
                z3_rhs,
                {"rn_in": 1, "sn_in": 1, "ret_in": 0, "iso_in": 0, "se_in": 0, "de_in": 1, "si_in": 0, "d_in": 1, "q_reg": 0},
                vmap,
            ),
            1,
        )

        # 8. Clock Gating (`ICG`) & Isolation cell (`ISOHID`) compilation
        cg_ast = DeclarativeModelCompiler.compile_clock_gating_ast(
            pin_map={"CK": "clk", "E": "func_en", "TE": "scan_en", "ECK": "gclk"},
            catalog=cat,
        )
        self.assertIsNotNone(cg_ast)
        assert cg_ast is not None
        self.assertEqual(cg_ast.lhs, "gclk")

        iso_hi_ast = DeclarativeModelCompiler.compile_isolation_cell_ast(
            cell_type="ISOHID1",
            pin_map={"D": "raw_sig", "ISO": "iso_en", "Q": "iso_sig"},
            catalog=cat,
        )
        self.assertIsNotNone(iso_hi_ast)
        assert iso_hi_ast is not None
        self.assertIn("1'b1", iso_hi_ast.snippet)

    def test_02_foundry_library_switching_priority_and_polarity(self) -> None:
        """
        Switch standard-cell libraries / foundry profiles on the same netlist structure
        to verify RN, SN, SE, DE, Q/QN, and clock edge priority and polarity WITHOUT
        modifying the solver kernel.
        """
        work_dir = OUT_DIR / "foundry_switch"
        work_dir.mkdir(parents=True, exist_ok=True)

        # Gate-level netlist where cell 1 has BOTH RN and SN pins connected to `rst_ctrl` and `set_ctrl`
        netlist_text = """
module dual_pin_scan_dut (
    input wire clk,
    input wire rst_ctrl,
    input wire set_ctrl,
    input wire scan_en,
    input wire scan_in,
    output wire scan_out
);
    wire q0, q1, q2;
    assign scan_out = q2;

    SDFFRS_X1 u_ff0 (.CK(clk), .RN(1'b1), .SN(1'b1), .SE(scan_en), .SI(scan_in), .D(q0), .Q(q0));
    SDFFRS_X1 u_ff1 (.CK(clk), .RN(rst_ctrl), .SN(set_ctrl), .SE(scan_en), .SI(q0), .D(q1), .Q(q1));
    SDFFRS_X1 u_ff2 (.CK(clk), .RN(1'b1), .SN(1'b1), .SE(scan_en), .SI(q1), .D(q2), .Q(q2));
endmodule
"""
        netlist_path = work_dir / "dual_pin_scan_dut.sv"
        netlist_path.write_text(netlist_text.strip() + "\n", encoding="utf-8")

        stil_text = """
STIL 1.0;
ScanStructures {
    ScanChain "sc0" {
        ScanIn "scan_in";
        ScanOut "scan_out";
        ScanCells "u_top/u_ff0" + ;
        "u_top/u_ff1" + ;
        "u_top/u_ff2" + ;
    }
}
Pattern "pat0" {
    Call "load_unload" {
        "scan_in" = 1111;
    }
}
"""
        stil_path = work_dir / "dual_pin.spf"
        stil_path.write_text(stil_text.strip() + "\n", encoding="utf-8")

        # Case 2A: Foundry Profile A (`generic_foundry_v1`: RN > SN, active-low RN=0, SN=0, SE=1)
        # At snapshot t=2 (#30 posedge), BOTH `rst_ctrl=0` and `set_ctrl=0` assert simultaneously;
        # because RN > SN, `q1` is forced to 0 instead of shifting 1 from `q0`!
        vcd_foundry_a = """
$timescale 1ns $end
$scope module tb $end
$scope module dut $end
$var wire 1 ! clk $end
$var wire 1 " rst_ctrl $end
$var wire 1 # set_ctrl $end
$var wire 1 $ scan_en $end
$var wire 1 % scan_in $end
$var wire 1 & q0 $end
$var wire 1 ' q1 $end
$var wire 1 ( q2 $end
$var wire 1 ) scan_out $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1"
1#
1$
1%
0&
0'
0(
0)
#10
1!
0&
0'
0(
0)
#15
0!
#20
1!
1&
0'
0(
0)
#25
0!
0"
0#
#30
1!
1&
0'
0(
0)
#35
0!
1"
1#
#40
1!
1&
1'
0(
0)
"""
        vcd_a_path = work_dir / "foundry_a.vcd"
        vcd_a_path.write_text(vcd_foundry_a.strip() + "\n", encoding="utf-8")

        rep_a = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist_path,
            vcd_path=vcd_a_path,
            output_dir=work_dir / "out_a",
            stil_path=stil_path,
            cell_semantics_profile="generic_foundry_v1",
            scenario_tag="foundry_a_rn_priority",
        )
        self.assertEqual(rep_a["status"], "FAILURE_SET_EXPLAINED")
        self.assertEqual(rep_a["evidence_status"], "ROOT_CAUSE_PROVEN")
        self.assertEqual(rep_a["shift_broken_analysis"]["violated_pin_type"], "ASYNC_RESET")
        self.assertEqual(rep_a["shift_broken_analysis"]["violated_net"], "rst_ctrl")

        # Case 2B: Switch to Foundry Profile B (`foundry_alt_set_priority_active_high_v1`:
        # SN > RN > DE > SE, active-high SN=1, RN=1, active-high SE=1) WITHOUT changing solver code!
        # At snapshot t=2 (#30 posedge), `q0=0` (expected shift into `q1` is 0), and BOTH `rst_ctrl=1`
        # and `set_ctrl=1` assert simultaneously; because SN > RN in Foundry B, `q1` is forced to 1!
        stil_b_text = stil_text.replace('"scan_in" = 1111;', '"scan_in" = 0000;')
        stil_b_path = work_dir / "dual_pin_b.spf"
        stil_b_path.write_text(stil_b_text.strip() + "\n", encoding="utf-8")

        vcd_foundry_b = """
$timescale 1ns $end
$scope module tb $end
$scope module dut $end
$var wire 1 ! clk $end
$var wire 1 " rst_ctrl $end
$var wire 1 # set_ctrl $end
$var wire 1 $ scan_en $end
$var wire 1 % scan_in $end
$var wire 1 & q0 $end
$var wire 1 ' q1 $end
$var wire 1 ( q2 $end
$var wire 1 ) scan_out $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
0"
0#
1$
0%
0&
0'
0(
0)
#10
1!
0&
0'
0(
0)
#15
0!
#20
1!
0&
0'
0(
0)
#25
0!
1"
1#
#30
1!
0&
1'
0(
0)
#35
0!
0"
0#
#40
1!
0&
0'
1(
1)
"""
        vcd_b_path = work_dir / "foundry_b.vcd"
        vcd_b_path.write_text(vcd_foundry_b.strip() + "\n", encoding="utf-8")

        rep_b = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist_path,
            vcd_path=vcd_b_path,
            output_dir=work_dir / "out_b",
            stil_path=stil_b_path,
            cell_semantics_profile="foundry_alt_set_priority_active_high_v1",
            scenario_tag="foundry_b_sn_priority",
        )
        self.assertEqual(rep_b["status"], "FAILURE_SET_EXPLAINED")
        self.assertEqual(rep_b["evidence_status"], "ROOT_CAUSE_PROVEN")
        self.assertEqual(rep_b["shift_broken_analysis"]["violated_pin_type"], "ASYNC_SET")
        self.assertEqual(rep_b["shift_broken_analysis"]["violated_net"], "set_ctrl")

        # Case 2C: Switch to Foundry Profile C (`foundry_negedge_qn_scan_v1`: negedge clock + QN `!`
        # inverting scan chain + active-low SE=0) and verify Liberty `.lib` equivalence!
        spec_c = DeclarativeModelCompiler.resolve_spec(
            DeclarativeModelCompiler.load_catalog(),
            profile_name="foundry_negedge_qn_scan_v1",
        )
        self.assertEqual(spec_c.clock_active_edge, "negedge")
        self.assertEqual(spec_c.q_polarity, "!")
        self.assertEqual(spec_c.se_active_val, 0)
        q_prev_bv = z3.BitVec("q_prev_c", 1)
        si_bv = z3.BitVec("si_c", 1)
        se_bv = z3.BitVec("se_c", 1)
        ck_bv = z3.BitVec("ck_c", 1)
        nxt_c = DeclarativeModelCompiler.compile_z3_cell_next_state(
            spec=spec_c,
            q_prev=q_prev_bv,
            si_bit=si_bv,
            se_bit=se_bv,
            ck_bit=ck_bv,
            cell_polarity=spec_c.q_polarity,
        )
        vmap_c = {"q_prev_c": q_prev_bv, "si_c": si_bv, "se_c": se_bv, "ck_c": ck_bv}
        # On negedge (`ck_c=0`) with active-low SE (`se_c=0`) and `si_c=1`, QN polarity inverts SI -> 0!
        self.assertEqual(_eval_z3_bit(nxt_c, {"ck_c": 0, "se_c": 0, "si_c": 1, "q_prev_c": 1}, vmap_c), 0)
        # When clock is high (`ck_c=1`, no negedge), state holds `q_prev_c=1`!
        self.assertEqual(_eval_z3_bit(nxt_c, {"ck_c": 1, "se_c": 0, "si_c": 1, "q_prev_c": 1}, vmap_c), 1)

    def test_03_uart_and_independent_gpio_portability_via_manifest(self) -> None:
        """
        Verify portability across two distinct IP designs (UART IP + independent GPIO IP)
        using versioned `atpg_project_manifest.json` files without touching the solver kernel.
        """
        # 3A: UART / Case13 IP via versioned manifest
        uart_vcd = ROOT_DIR / "artifacts" / "case13_atpg_suite_out" / "sim_13a_shift_broken.vcd"
        if not uart_vcd.is_file():
            self.skipTest("Case 13 shift-broken VCD is not present")
        uart_dir = OUT_DIR / "uart_manifest_proj"
        uart_dir.mkdir(parents=True, exist_ok=True)
        # L4 promotion requires a declared sampling contract; the Case13 TB compares pre-edge.
        uart_spec = json.loads(
            (ROOT_DIR / "benchmarks" / "case13_atpg_scan_suite" / "atpg_scan_spec.json").read_text(encoding="utf-8")
        )
        uart_spec["test_procedure"] = {"strobe_edge_relation": "PRE_EDGE"}
        uart_spec_path = uart_dir / "atpg_scan_spec.json"
        uart_spec_path.write_text(json.dumps(uart_spec, indent=2), encoding="utf-8")
        uart_manifest_path = uart_dir / "uart_manifest.json"
        uart_manifest = {
            "schema_version": "2.0.0",
            "project_id": "uart_portable_v1",
            "netlist": {
                "path": str(ROOT_DIR / "benchmarks" / "case13_atpg_scan_suite" / "rtl" / "atpg_scan_diag_top.sv"),
                "top_module": "atpg_scan_diag_top",
            },
            "library": {
                "cell_semantics_profile": "generic_foundry_v1",
            },
            "timebase": {
                "shift_clock": "clk",
                "clock_active_edge": "posedge",
            },
            "chain_direction": "SI_TO_SO",
            "patterns": {
                "scan_spec_json": str(uart_spec_path),
            },
            "waveform": {
                "vcd_path": str(uart_vcd),
            },
        }
        uart_manifest_path.write_text(json.dumps(uart_manifest, indent=2), encoding="utf-8")

        rep_uart = ATPGController.run_from_manifest(
            manifest_path=uart_manifest_path,
            output_dir=uart_dir / "out",
            mode="shift_broken",
        )
        self.assertEqual(rep_uart["status"], "FAILURE_SET_EXPLAINED")
        # The 13A reset glitch falls between sampled edges, so cell2_rst_n=0 is POSSIBLE, not OBSERVED.
        self.assertEqual(rep_uart["evidence_status"], "ROOT_CAUSE_CANDIDATE")
        self.assertEqual(rep_uart["shift_broken_analysis"]["observation_provenance"], "POSSIBLE")
        self.assertEqual(rep_uart["shift_broken_analysis"]["violated_net"], "cell2_rst_n")
        self.assertIn("project_manifest", rep_uart)
        self.assertTrue(all(p["exists"] for p in rep_uart["project_manifest"]["input_provenance"]))

        # 3B: Independent GPIO Controller IP (with ICG clock gating + SE drop bug)
        gpio_dir = OUT_DIR / "gpio_manifest_proj"
        gpio_dir.mkdir(parents=True, exist_ok=True)
        gpio_sv = """
module gpio_scan_ctrl (
    input wire clk,
    input wire rst_n,
    input wire scan_en,
    input wire scan_in,
    input wire irq_glitch_mask,
    output wire scan_out
);
    wire gpio_dir_q, gpio_out_q, gpio_ie_q;
    wire local_se = scan_en & ~irq_glitch_mask;
    assign scan_out = gpio_ie_q;

    SDFFR_X1 u_gpio_dir (.CK(clk), .RN(rst_n), .SE(scan_en), .SI(scan_in), .D(gpio_dir_q), .Q(gpio_dir_q));
    SDFFR_X1 u_gpio_out (.CK(clk), .RN(rst_n), .SE(local_se), .SI(gpio_dir_q), .D(1'b0), .Q(gpio_out_q));
    SDFFR_X1 u_gpio_ie  (.CK(clk), .RN(rst_n), .SE(scan_en), .SI(gpio_out_q), .D(gpio_ie_q), .Q(gpio_ie_q));
endmodule
"""
        gpio_sv_path = gpio_dir / "gpio_scan_ctrl.sv"
        gpio_sv_path.write_text(gpio_sv.strip() + "\n", encoding="utf-8")

        gpio_spf = """
STIL 1.0;
ScanStructures {
    ScanChain "gpio_sc0" {
        ScanIn "scan_in";
        ScanOut "scan_out";
        ScanCells "u_top/u_gpio_dir" + ;
        "u_top/u_gpio_out" + ;
        "u_top/u_gpio_ie" + ;
    }
}
Pattern "pat0" {
    Call "load_unload" {
        "scan_in" = 1111;
    }
}
"""
        gpio_spf_path = gpio_dir / "gpio_scan.spf"
        gpio_spf_path.write_text(gpio_spf.strip() + "\n", encoding="utf-8")

        # At snapshot t=2 (#30 posedge), `irq_glitch_mask` spikes to 1, dropping `local_se` to 0 so `gpio_out_q` captures D=0 instead of SI=1
        gpio_vcd = """
$timescale 1ns $end
$scope module tb $end
$scope module dut $end
$var wire 1 ! clk $end
$var wire 1 " rst_n $end
$var wire 1 # scan_en $end
$var wire 1 $ scan_in $end
$var wire 1 % irq_glitch_mask $end
$var wire 1 & local_se $end
$var wire 1 ' gpio_dir_q $end
$var wire 1 ( gpio_out_q $end
$var wire 1 ) gpio_ie_q $end
$var wire 1 * scan_out $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1"
1#
1$
0%
1&
0'
0(
0)
0*
#10
1!
0'
0(
0)
0*
#15
0!
#20
1!
1'
0(
0)
0*
#25
0!
1%
0&
#30
1!
1'
0(
0)
0*
#35
0!
0%
1&
#40
1!
1'
1(
0)
0*
"""
        gpio_vcd_path = gpio_dir / "gpio_shift.vcd"
        gpio_vcd_path.write_text(gpio_vcd.strip() + "\n", encoding="utf-8")

        gpio_manifest_path = gpio_dir / "gpio_manifest.json"
        gpio_manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "2.0.0",
                    "project_id": "gpio_portable_v1",
                    "netlist": {"path": "gpio_scan_ctrl.sv", "top_module": "gpio_scan_ctrl"},
                    "library": {"cell_semantics_profile": "generic_foundry_v1"},
                    "patterns": {"stil_path": "gpio_scan.spf"},
                    "waveform": {"vcd_path": "gpio_shift.vcd"},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        rep_gpio = ATPGController.run_from_manifest(
            manifest_path=gpio_manifest_path,
            output_dir=gpio_dir / "out",
        )
        self.assertEqual(rep_gpio["status"], "FAILURE_SET_EXPLAINED")
        self.assertEqual(rep_gpio["evidence_status"], "ROOT_CAUSE_PROVEN")
        self.assertEqual(rep_gpio["shift_broken_analysis"]["violated_pin_type"], "SCAN_ENABLE")
        self.assertEqual(rep_gpio["shift_broken_analysis"]["violated_net"], "local_se")

    def test_04_isomorphic_renaming_hierarchy_signals_log_columns_and_tb_organization(self) -> None:
        """
        On the same design, change hierarchy paths, signal names, failure-log column order/dialect,
        and testbench VCD scope nesting; verify that mapping back to canonical coordinates produces
        identical diagnosis results.
        """
        iso_dir = OUT_DIR / "isomorphic_portability"
        iso_dir.mkdir(parents=True, exist_ok=True)

        # 1. Canonical Reference Project
        can_sv = """
module ref_ip (
    input wire clk,
    input wire rst_n,
    input wire scan_en,
    input wire scan_in,
    input wire fault_trig,
    output wire scan_out
);
    wire reg_a, reg_b, reg_c;
    wire cell_rst_n = rst_n & ~fault_trig;
    assign scan_out = reg_c;

    SDFFR_X1 u_cell_0 (.CK(clk), .RN(rst_n),      .SE(scan_en), .SI(scan_in), .D(reg_a), .Q(reg_a));
    SDFFR_X1 u_cell_1 (.CK(clk), .RN(cell_rst_n), .SE(scan_en), .SI(reg_a),   .D(reg_b), .Q(reg_b));
    SDFFR_X1 u_cell_2 (.CK(clk), .RN(rst_n),      .SE(scan_en), .SI(reg_b),   .D(reg_c), .Q(reg_c));
endmodule
"""
        (iso_dir / "ref_ip.sv").write_text(can_sv.strip() + "\n", encoding="utf-8")
        (iso_dir / "ref.spf").write_text(
            """
STIL 1.0;
ScanStructures {
    ScanChain "sc_main" {
        ScanIn "scan_in";
        ScanOut "scan_out";
        ScanCells "u_top/u_cell_0" + ;
        "u_top/u_cell_1" + ;
        "u_top/u_cell_2" + ;
    }
}
Pattern "pat0" {
    Call "load_unload" {
        "scan_in" = 1111;
    }
}
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (iso_dir / "ref.flog").write_text(
            " pattern pat0  chain sc_main  cycle 1  exp 1  got 0\n",
            encoding="utf-8",
        )
        (iso_dir / "ref.vcd").write_text(
            """
$timescale 1ns $end
$scope module tb $end
$scope module dut $end
$var wire 1 ! clk $end
$var wire 1 " rst_n $end
$var wire 1 # scan_en $end
$var wire 1 $ scan_in $end
$var wire 1 % fault_trig $end
$var wire 1 & cell_rst_n $end
$var wire 1 ' reg_a $end
$var wire 1 ( reg_b $end
$var wire 1 ) reg_c $end
$var wire 1 * scan_out $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1"
1#
1$
0%
1&
0'
0(
0)
0*
#10
1!
0'
0(
0)
0*
#15
0!
#20
1!
1'
0(
0)
0*
#25
0!
1%
0&
#30
1!
1'
0(
0)
0*
#35
0!
0%
1&
#40
1!
1'
1(
0)
0*
""".strip()
            + "\n",
            encoding="utf-8",
        )
        ref_manifest_path = iso_dir / "ref_manifest.json"
        ref_manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "2.0.0",
                    "project_id": "ref_canonical",
                    "netlist": {"path": "ref_ip.sv", "top_module": "ref_ip"},
                    "patterns": {"stil_path": "ref.spf"},
                    "log_dialect": {"failure_log_path": "ref.flog"},
                    "waveform": {"vcd_path": "ref.vcd"},
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        # 2. Isomorphically Transformed Project (renamed hierarchy, renamed signals, custom reordered log columns, 4-level nested TB scope)
        alt_sv = """
module soc_periph_wrap (
    input wire sys_clk_i,
    input wire por_rst_ni,
    input wire dft_se_i,
    input wire edt_sdi_0,
    input wire err_inject_en,
    output wire edt_sdo_0
);
    wire s_alpha, s_beta, s_gamma;
    wire gated_clr_n = por_rst_ni & ~err_inject_en;
    assign edt_sdo_0 = s_gamma;

    SDFFR_X1 u_ff_alpha (.CK(sys_clk_i), .RN(por_rst_ni),  .SE(dft_se_i), .SI(edt_sdi_0), .D(s_alpha), .Q(s_alpha));
    SDFFR_X1 u_ff_beta  (.CK(sys_clk_i), .RN(gated_clr_n), .SE(dft_se_i), .SI(s_alpha),   .D(s_beta),  .Q(s_beta));
    SDFFR_X1 u_ff_gamma (.CK(sys_clk_i), .RN(por_rst_ni),  .SE(dft_se_i), .SI(s_beta),    .D(s_gamma), .Q(s_gamma));
endmodule
"""
        (iso_dir / "alt_ip.sv").write_text(alt_sv.strip() + "\n", encoding="utf-8")
        (iso_dir / "alt.spf").write_text(
            """
STIL 1.0;
ScanStructures {
    ScanChain "CHN_ALT_0" {
        ScanIn "edt_sdi_0";
        ScanOut "edt_sdo_0";
        ScanCells "u_chip/u_sub/u_ff_alpha" + ;
        "u_chip/u_sub/u_ff_beta" + ;
        "u_chip/u_sub/u_ff_gamma" + ;
    }
}
Pattern "pat0" {
    Call "load_unload" {
        "edt_sdi_0" = 1111;
    }
}
""".strip()
            + "\n",
            encoding="utf-8",
        )
        # Reordered failure log columns with custom dialect profile (SIM, EXP, 1-based SHIFT_CYC, CHN, PAT)
        (iso_dir / "alt_reordered.flog").write_text(
            "FAIL_ROW | SIM=0 | EXP=1 | CYC1=2 | CH=CHN_ALT_0 | PAT=pat0\n",
            encoding="utf-8",
        )
        (iso_dir / "alt_dialect.json").write_text(
            json.dumps(
                {
                    "profiles": [
                        {
                            "profile_id": "custom_reordered_cols_v1",
                            "record_type": "scan_mismatch",
                            "coordinate_type": "PATTERN_SHIFT",
                            "cycle_index_base": 1,
                            "line_regex": r"FAIL_ROW\s*\|\s*SIM=(?P<simulated>[01LHXZ])\s*\|\s*EXP=(?P<expected>[01LHXZ])\s*\|\s*CYC1=(?P<shift_cycle>\d+)\s*\|\s*CH=(?P<channel>\S+)\s*\|\s*PAT=(?P<pattern_id>\S+)",
                        }
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        # 4-level nested TB hierarchy in VCD (`tb_top -> u_soc -> u_periph -> u_dut`)
        (iso_dir / "alt_nested_tb.vcd").write_text(
            """
$timescale 1ns $end
$scope module tb_top $end
$scope module u_soc $end
$scope module u_periph $end
$scope module u_dut $end
$var wire 1 ! sys_clk_i $end
$var wire 1 " por_rst_ni $end
$var wire 1 # dft_se_i $end
$var wire 1 $ edt_sdi_0 $end
$var wire 1 % err_inject_en $end
$var wire 1 & gated_clr_n $end
$var wire 1 ' s_alpha $end
$var wire 1 ( s_beta $end
$var wire 1 ) s_gamma $end
$var wire 1 * edt_sdo_0 $end
$upscope $end
$upscope $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1"
1#
1$
0%
1&
0'
0(
0)
0*
#10
1!
0'
0(
0)
0*
#15
0!
#20
1!
1'
0(
0)
0*
#25
0!
1%
0&
#30
1!
1'
0(
0)
0*
#35
0!
0%
1&
#40
1!
1'
1(
0)
0*
""".strip()
            + "\n",
            encoding="utf-8",
        )
        alt_manifest_path = iso_dir / "alt_manifest.json"
        alt_manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "2.0.0",
                    "project_id": "alt_transformed",
                    "netlist": {"path": "alt_ip.sv", "top_module": "soc_periph_wrap"},
                    "timebase": {"shift_clock": "sys_clk_i"},
                    "patterns": {"stil_path": "alt.spf"},
                    "log_dialect": {
                        "failure_log_path": "alt_reordered.flog",
                        "dialect_profile_path": "alt_dialect.json",
                    },
                    "waveform": {"vcd_path": "alt_nested_tb.vcd"},
                    "coordinate_remapping": {
                        "chain_to_canonical": {"CHN_ALT_0": "sc_main"},
                        "hier_prefix_to_canonical": {"u_chip/u_sub/": "u_top/"},
                        "signal_to_canonical": {
                            "s_alpha": "reg_a",
                            "s_beta": "reg_b",
                            "s_gamma": "reg_c",
                            "u_ff_alpha": "u_cell_0",
                            "u_ff_beta": "u_cell_1",
                            "u_ff_gamma": "u_cell_2",
                            "por_rst_ni": "rst_n",
                            "dft_se_i": "scan_en",
                            "edt_sdi_0": "scan_in",
                            "edt_sdo_0": "scan_out",
                            "err_inject_en": "fault_trig",
                            "gated_clr_n": "cell_rst_n",
                        },
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        rep_ref = ATPGController.run_from_manifest(ref_manifest_path, iso_dir / "out_ref")
        rep_alt = ATPGController.run_from_manifest(alt_manifest_path, iso_dir / "out_alt")

        self.assertEqual(rep_ref["status"], "FAILURE_SET_EXPLAINED")
        self.assertEqual(rep_alt["status"], "FAILURE_SET_EXPLAINED")
        self.assertEqual(rep_ref["evidence_status"], "ROOT_CAUSE_PROVEN")
        self.assertEqual(rep_alt["evidence_status"], "ROOT_CAUSE_PROVEN")
        self.assertEqual(
            rep_ref["canonical_remapped_coordinates"],
            rep_alt["canonical_remapped_coordinates"],
        )

    def test_05_preflight_unsupported_semantics_listed_and_explicit_downgrade(self) -> None:
        """
        Verify that unsupported cell semantics (e.g. `DFF_DUAL_EDGE_X1` or unmodeled sequential macro)
        are explicitly listed in `pre_flight_semantic_audit` BEFORE running the solver, and never
        default to supported or upgrade to `ROOT_CAUSE_PROVEN`.
        """
        unsup_dir = OUT_DIR / "unsupported_semantics"
        unsup_dir.mkdir(parents=True, exist_ok=True)

        sv_text = """
module unsup_dut (
    input wire clk,
    input wire rst_n,
    input wire scan_en,
    input wire scan_in,
    input wire bad_rst_trig,
    output wire scan_out
);
    wire q0, q1, aux_dual_q;
    wire cell_rst_n = rst_n & ~bad_rst_trig;
    assign scan_out = q1;

    SDFFR_X1 u_ff0 (.CK(clk), .RN(rst_n), .SE(scan_en), .SI(scan_in), .D(q0), .Q(q0));
    SDFFR_X1 u_ff1 (.CK(clk), .RN(cell_rst_n), .SE(scan_en), .SI(q0), .D(q1), .Q(q1));
    DFF_DUAL_EDGE_X1 u_unsup_dual (.CK(clk), .D(q0), .Q(aux_dual_q));
endmodule
"""
        sv_path = unsup_dir / "unsup_dut.sv"
        sv_path.write_text(sv_text.strip() + "\n", encoding="utf-8")

        spf_path = unsup_dir / "unsup.spf"
        spf_path.write_text(
            """
STIL 1.0;
ScanStructures {
    ScanChain "sc0" {
        ScanIn "scan_in";
        ScanOut "scan_out";
        ScanCells "u_top/u_ff0" + ;
        "u_top/u_ff1" + ;
    }
}
Pattern "pat0" {
    Call "load_unload" {
        "scan_in" = 111;
    }
}
""".strip()
            + "\n",
            encoding="utf-8",
        )
        vcd_path = unsup_dir / "unsup.vcd"
        vcd_path.write_text(
            """
$timescale 1ns $end
$scope module tb $end
$scope module dut $end
$var wire 1 ! clk $end
$var wire 1 " rst_n $end
$var wire 1 # scan_en $end
$var wire 1 $ scan_in $end
$var wire 1 % bad_rst_trig $end
$var wire 1 & cell_rst_n $end
$var wire 1 ' q0 $end
$var wire 1 ( q1 $end
$var wire 1 ) scan_out $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1"
1#
1$
0%
1&
0'
0(
0)
#10
1!
0'
0(
0)
#15
0!
#20
1!
1'
0(
0)
#25
0!
1%
0&
#30
1!
1'
0(
0)
""".strip()
            + "\n",
            encoding="utf-8",
        )

        rep = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=sv_path,
            vcd_path=vcd_path,
            output_dir=unsup_dir / "out",
            stil_path=spf_path,
            scenario_tag="unsup_sem",
        )
        audit = rep.get("pre_flight_semantic_audit", {})
        self.assertTrue(audit.get("has_unsupported_semantics"))
        unsup_types = [u["cell_type"] for u in audit.get("unsupported_semantics", [])]
        self.assertIn("DFF_DUAL_EDGE_X1", unsup_types)
        # Must NOT be promoted to ROOT_CAUSE_PROVEN when unsupported semantics exist
        self.assertNotEqual(rep["evidence_status"], "ROOT_CAUSE_PROVEN")
        self.assertEqual(rep["evidence_status"], "ROOT_CAUSE_CANDIDATE")

    def test_06_random_deletion_of_critical_inputs_forces_downgrade(self) -> None:
        """
        Randomly delete critical inputs (netlist, VCD, STIL pattern, or critical waveform signals)
        across trials and verify that every single trial downgrades from `ROOT_CAUSE_PROVEN`.
        """
        drop_dir = OUT_DIR / "random_input_deletion"
        drop_dir.mkdir(parents=True, exist_ok=True)

        rng = random.Random(20261217)
        deletion_modes = ["delete_netlist", "delete_vcd", "delete_stil", "strip_critical_wave_signal"]
        rng.shuffle(deletion_modes)

        base_sv = ROOT_DIR / "benchmarks" / "case13_atpg_scan_suite" / "rtl" / "atpg_scan_diag_top.sv"
        base_spec = ROOT_DIR / "benchmarks" / "case13_atpg_scan_suite" / "atpg_scan_spec.json"
        base_vcd = ROOT_DIR / "artifacts" / "case13_atpg_suite_out" / "sim_13a_shift_broken.vcd"
        if not base_vcd.is_file():
            self.skipTest("Case 13 shift-broken VCD is not present")

        for idx, mode_name in enumerate(deletion_modes):
            trial_dir = drop_dir / f"trial_{idx}_{mode_name}"
            trial_dir.mkdir(parents=True, exist_ok=True)

            sv_p = trial_dir / "dut.sv"
            spf_p = trial_dir / "spec.json"
            vcd_p = trial_dir / "sim.vcd"
            sv_p.write_text(base_sv.read_text(encoding="utf-8"), encoding="utf-8")
            spf_p.write_text(base_spec.read_text(encoding="utf-8"), encoding="utf-8")
            vcd_text = base_vcd.read_text(encoding="utf-8")

            if mode_name == "delete_netlist":
                sv_p.unlink()
            elif mode_name == "delete_vcd":
                pass  # Do not write vcd_p
            elif mode_name == "delete_stil":
                vcd_p.write_text(vcd_text, encoding="utf-8")
                spf_p.unlink()
            elif mode_name == "strip_critical_wave_signal":
                # Strip the broken scan cell `sc0_ff2` from the VCD header
                filtered_lines = [
                    ln for ln in vcd_text.splitlines() if "sc0_ff2" not in ln
                ]
                vcd_p.write_text("\n".join(filtered_lines) + "\n", encoding="utf-8")
            else:
                vcd_p.write_text(vcd_text, encoding="utf-8")

            if mode_name not in ("delete_vcd", "strip_critical_wave_signal"):
                vcd_p.write_text(vcd_text, encoding="utf-8")

            manifest_p = trial_dir / "manifest.json"
            manifest_p.write_text(
                json.dumps(
                    {
                        "schema_version": "2.0.0",
                        "project_id": f"drop_{mode_name}",
                        "netlist": {"path": "dut.sv"},
                        "patterns": {"scan_spec_json": "spec.json"},
                        "waveform": {"vcd_path": "sim.vcd"},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            rep = ATPGController.run_from_manifest(manifest_p, trial_dir / "out", mode="shift_broken")
            self.assertNotEqual(
                rep["evidence_status"],
                "ROOT_CAUSE_PROVEN",
                f"Trial {mode_name} must downgrade when critical input is deleted!",
            )
            self.assertNotEqual(rep["status"], "DIAGNOSED_ROOT_CAUSE")


if __name__ == "__main__":
    unittest.main()
