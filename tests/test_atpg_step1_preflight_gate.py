"""
Step 1a-2 tests: Preflight Gate PF1 / PF2 / PF4 + AES reconciliation (R4 / R6).

Design: docs/ATPG_STEP1_PREFLIGHT_GATE_DESIGN.md §9 T2/T5/T6 and §8 R4/R6.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from engine.atpg.control_inventory import ControlInventoryExtractor
from engine.atpg.preflight_gate import PreflightGate, PreflightInputs


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _catalog_and_sem():
    cell_catalog = {
        "schema_version": "1.0.0",
        "scan_cell_primitives": [
            {
                "family": "test_sdff_rs",
                "module_regex": r"^TEST_SDFF.*$",
                "ports": {
                    "SI": ["SI"],
                    "SE": ["SE"],
                    "D": ["D"],
                    "CK": ["CK"],
                    "Q": ["Q"],
                    "RN": ["RN"],
                    "SN": ["SN"],
                },
            }
        ],
    }
    sem = {
        "schema_version": "1.0.0",
        "foundry_profiles": {
            "unit_test_profile": {
                "profile_id": "unit_test_profile",
                "rn_active_val": 0,
                "sn_active_val": 0,
                "se_active_val": 1,
            }
        },
    }
    return cell_catalog, sem


class TestATPGStep1PreflightGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tp_step1a2_"))
        self.cell_catalog, sem = _catalog_and_sem()
        self.sem_path = self.tmp / "cell_semantics.json"
        self.sem_path.write_text(json.dumps(sem), encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, **kwargs):
        base = dict(
            cell_catalog=self.cell_catalog,
            semantics_catalog_path=self.sem_path,
            semantics_profile="unit_test_profile",
            stage="spec",
        )
        base.update(kwargs)
        return PreflightGate.run(PreflightInputs(**base))

    def _check(self, report, check_id: str):
        for c in report.checks:
            if c.check_id == check_id:
                return c
        self.fail(f"missing check {check_id}")

    # ------------------------------------------------------------------
    # T2
    # ------------------------------------------------------------------
    def test_t2_spec_rst_mismatch_grouped(self) -> None:
        """T2: Spec claims rst_a; netlist SN pin is rst_shadow → PF2 FAIL + grouped summary."""
        net = _write(
            self.tmp / "dut.v",
            """
module dut (ck, rst_a, rst_shadow, se, si, so);
  input ck; input rst_a; input rst_shadow; input se; input si; output so;
  TEST_SDFF_S u_sh (.CK(ck), .D(si), .SI(si), .SE(se), .SN(rst_shadow), .Q(so));
endmodule
""".strip(),
        )
        spec = {
            "schema_version": "1.0.0",
            "module": "dut",
            "test_protocol": {
                "shift_clock": "ck",
                "capture_clock": "ck",
                "scan_enable_signal": "se",
                "scan_enable_active_val": 1,
                "test_mode_constraints": {"rst_a": 1},
            },
            "scan_chains": [
                {
                    "chain_id": "chain_0",
                    "scan_in_port": "si",
                    "scan_out_port": "so",
                    "cells": [
                        {
                            "cell_index": 0,
                            "cell_path": "u_sh",
                            "rtl_signal": "so",
                            "clock_domain": "ck",
                            "se_signal": "se",
                            "async_reset_signal": "rst_a",
                            "async_reset_active_val": 0,
                        }
                    ],
                }
            ],
        }
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        scandef = _write(
            self.tmp / "x.scandef",
            "SCANCHAINS 1 ;\n  - chain_0\n    + START PIN si\n    + STOP PIN so ;\n",
        )
        report = self._run(
            netlist_path=net,
            top_module="dut",
            scan_spec_json=spec_path,
            scandef_path=scandef,
        )
        self.assertEqual(report.preflight_status, "PREFLIGHT_FAIL")
        self.assertEqual(report.exit_code, 2)
        self.assertIn("INPUT_INCONSISTENT", report.admission_statuses)
        pf2 = self._check(report, "PF2_SPEC_VS_NETLIST_CONTROLS")
        self.assertEqual(pf2.status, "FAIL")
        groups = [g for g in pf2.groups if g.get("kind") == "field_mismatch"]
        self.assertTrue(groups)
        g0 = groups[0]
        self.assertEqual(g0["field"], "async_reset_signal")
        self.assertEqual(g0["spec"], "rst_a")
        self.assertEqual(g0["netlist"], "rst_shadow")
        self.assertEqual(g0["cells"], 1)

    # ------------------------------------------------------------------
    # T5
    # ------------------------------------------------------------------
    def test_t5_unchained_other_clock_is_warn_not_spec_conflict(self) -> None:
        """T5: other-clock cell without SE is WARN domain note, not async_reset mismatch."""
        net = _write(
            self.tmp / "multi.v",
            """
module multi (ck, ck_oth, rst, se, si, so);
  input ck;
  input ck_oth;
  input rst;
  input se;
  input si;
  output so;
  TEST_SDFF_R u0 (.CK(ck), .D(si), .SI(si), .SE(se), .RN(rst), .Q(n0));
  TEST_SDFF_R u_oth (.CK(ck_oth), .D(n0), .SI(n0), .SE(1'b0), .RN(rst), .Q(so));
endmodule
""".strip(),
        )
        # SE tied to const → se_net treated as absent → unbound; still has clock ck_oth
        spec = {
            "module": "multi",
            "test_protocol": {
                "shift_clock": "ck",
                "capture_clock": "ck",
                "scan_enable_signal": "se",
                "test_mode_constraints": {"rst": 1},
            },
            "scan_chains": [
                {
                    "chain_id": "chain_0",
                    "scan_in_port": "si",
                    "scan_out_port": "so",
                    "cells": [
                        {
                            "cell_index": 0,
                            "cell_path": "u0",
                            "rtl_signal": "n0",
                            "clock_domain": "ck",
                            "se_signal": "se",
                            "async_reset_signal": "rst",
                            "async_reset_active_val": 0,
                        }
                    ],
                }
            ],
        }
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        scandef = _write(
            self.tmp / "x.scandef",
            "SCANCHAINS 1 ;\n  - chain_0\n    + START PIN si\n    + STOP PIN so ;\n",
        )
        report = self._run(
            netlist_path=net,
            top_module="multi",
            scan_spec_json=spec_path,
            scandef_path=scandef,
        )
        pf2 = self._check(report, "PF2_SPEC_VS_NETLIST_CONTROLS")
        # No async_reset field_mismatch expected for u_oth (not in Spec chain)
        mismatches = [
            g
            for g in pf2.groups
            if g.get("kind") == "field_mismatch" and g.get("field") == "async_reset_signal"
        ]
        self.assertEqual(mismatches, [])
        unchained = [
            g for g in pf2.groups if g.get("kind") == "UNCHAINED_OTHER_CLOCK_DOMAIN"
        ]
        self.assertEqual(len(unchained), 1)
        self.assertEqual(unchained[0]["clock"], "ck_oth")
        self.assertEqual(unchained[0]["cells"], 1)
        # Non-strict: WARN does not fail the gate
        self.assertEqual(report.preflight_status, "PREFLIGHT_PASS")
        self.assertEqual(pf2.status, "WARN")

    # ------------------------------------------------------------------
    # T6
    # ------------------------------------------------------------------
    def test_t6_suspected_sequential_unsupported_semantics(self) -> None:
        """T6: catalog-unmatched type with CK-role pin → UNSUPPORTED_SEMANTICS WARN."""
        net = _write(
            self.tmp / "mix.v",
            """
module mix (ck, rst, se, si, so);
  input ck; input rst; input se; input si; output so;
  TEST_SDFF_R u0 (.CK(ck), .D(si), .SI(si), .SE(se), .RN(rst), .Q(n0));
  MYSTERY_FF u1 (.CK(ck), .D(n0), .Q(so));
  AND2_X1 u2 (.A(si), .Y(w0));
endmodule
""".strip(),
        )
        spec = {
            "module": "mix",
            "test_protocol": {
                "shift_clock": "ck",
                "capture_clock": "ck",
                "scan_enable_signal": "se",
                "test_mode_constraints": {},
            },
            "scan_chains": [
                {
                    "chain_id": "c0",
                    "scan_in_port": "si",
                    "scan_out_port": "so",
                    "cells": [
                        {
                            "cell_index": 0,
                            "cell_path": "u0",
                            "rtl_signal": "n0",
                            "clock_domain": "ck",
                            "se_signal": "se",
                            "async_reset_signal": "rst",
                            "async_reset_active_val": 0,
                        }
                    ],
                }
            ],
        }
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        scandef = _write(
            self.tmp / "x.scandef",
            "SCANCHAINS 1 ;\n  - c0\n    + START PIN si\n    + STOP PIN so ;\n",
        )
        report = self._run(
            netlist_path=net,
            top_module="mix",
            scan_spec_json=spec_path,
            scandef_path=scandef,
        )
        pf1 = self._check(report, "PF1_INVENTORY_ESTABLISHED")
        self.assertEqual(pf1.status, "WARN")
        self.assertEqual(pf1.admission_status, "UNSUPPORTED_SEMANTICS")
        sus = pf1.groups[0]["types"]
        self.assertTrue(any(t["cell_type"] == "MYSTERY_FF" and t["suspected_sequential"] for t in sus))
        self.assertFalse(any(t["cell_type"] == "AND2_X1" for t in sus))

    def test_t12_preflight_source_has_no_hardcoded_names(self) -> None:
        import re

        src = (ROOT / "engine" / "atpg" / "preflight_gate.py").read_text(encoding="utf-8")
        for pat in (
            r"\bclk_i\b",
            r"\brst_ni\b",
            r"\bRESET_B\b",
            r"\bSET_B\b",
            r"\bscan_enable_1\b",
            r'==\s*["\']aes["\']',
        ):
            self.assertIsNone(re.search(pat, src), pat)

    # ------------------------------------------------------------------
    # T3 / T4 / T7 — PF3 TB drive
    # ------------------------------------------------------------------
    def _pf3_fixture(self, *, release_shadow: bool, weird_drive: str | None = None):
        """Minimal netlist+spec+TB: one set-flop on rst_shadow, one clock."""
        net = _write(
            self.tmp / "dut.v",
            """
module dut (ck, rst_main, rst_shadow, se, si, so);
  input ck;
  input rst_main;
  input rst_shadow;
  input se;
  input si;
  output so;
  TEST_SDFF_S u0 (.CK(ck), .D(si), .SI(si), .SE(se), .SN(rst_shadow), .Q(so));
endmodule
""".strip(),
        )
        spec = {
            "module": "dut",
            "test_protocol": {
                "shift_clock": "ck",
                "capture_clock": "ck",
                "scan_enable_signal": "se",
                "test_mode_constraints": {"rst_main": 1},
            },
            "scan_chains": [
                {
                    "chain_id": "c0",
                    "scan_in_port": "si",
                    "scan_out_port": "so",
                    "cells": [
                        {
                            "cell_index": 0,
                            "cell_path": "u0",
                            "rtl_signal": "so",
                            "clock_domain": "ck",
                            "se_signal": "se",
                            "async_reset_signal": "rst_shadow",
                            "async_reset_active_val": 0,
                        }
                    ],
                }
            ],
        }
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        scandef = _write(
            self.tmp / "x.scandef",
            "SCANCHAINS 1 ;\n  - c0\n    + START PIN si\n    + STOP PIN so ;\n",
        )

        if weird_drive == "force":
            shadow_drive = "    force rst_shadow = 1'b1;\n"
            release_line = ""
        elif weird_drive == "random":
            shadow_drive = "    rst_shadow = $random;\n"
            release_line = ""
        elif weird_drive == "expr":
            shadow_drive = "    rst_shadow = rst_main & 1'b1;\n"
            release_line = ""
        elif release_shadow:
            shadow_drive = ""
            release_line = "    rst_shadow = 1'b1;\n"
        else:
            shadow_drive = ""
            release_line = ""

        tb = _write(
            self.tmp / "tb.sv",
            f"""
`timescale 1ns/1ps
module tb_dut;
  reg ck = 1'b0;
  always #5 ck = ~ck;
  reg rst_main = 1'b0;
  reg rst_shadow = 1'b0;
  reg se = 1'b0;
  reg si = 1'b0;
  wire so;
  dut dut(.ck(ck), .rst_main(rst_main), .rst_shadow(rst_shadow), .se(se), .si(si), .so(so));
  initial begin
    rst_main = 1'b0;
    se = 1'b0;
{shadow_drive}    rst_main = 1'b1;
{release_line}    se = 1'b1;
    repeat (4) @(posedge ck);
    $finish;
  end
endmodule
""".strip(),
        )
        return net, spec_path, scandef, tb

    def test_t3_tb_holds_async_set_active_during_shift(self) -> None:
        """T3: rst_shadow stays 0 (active) into Shift → PF3 FAIL / PROTOCOL_MISMATCH."""
        net, spec_path, scandef, tb = self._pf3_fixture(release_shadow=False)
        report = self._run(
            netlist_path=net,
            top_module="dut",
            scan_spec_json=spec_path,
            scandef_path=scandef,
            tb_path=tb,
            stage="all",
        )
        pf3 = self._check(report, "PF3_TB_CONTROL_DRIVE")
        self.assertEqual(pf3.status, "FAIL")
        self.assertEqual(pf3.admission_status, "PROTOCOL_MISMATCH")
        viol = next(g for g in pf3.groups if g.get("kind") == "drive_violations")
        self.assertTrue(
            any(
                i["net"] == "rst_shadow" and i["reason"] == "async_control_active_during_shift"
                for i in viol["items"]
            )
        )
        self.assertEqual(report.preflight_status, "PREFLIGHT_FAIL")

    def test_t4_tb_releases_async_set_before_shift(self) -> None:
        """T4: rst_shadow driven to safe 1 before SE active → PF3 PASS."""
        net, spec_path, scandef, tb = self._pf3_fixture(release_shadow=True)
        report = self._run(
            netlist_path=net,
            top_module="dut",
            scan_spec_json=spec_path,
            scandef_path=scandef,
            tb_path=tb,
            stage="tb",
        )
        pf3 = self._check(report, "PF3_TB_CONTROL_DRIVE")
        self.assertEqual(pf3.status, "PASS", pf3.to_dict())
        self.assertEqual(report.preflight_status, "PREFLIGHT_PASS")

    def test_t7_non_literal_drive_is_partial_not_pass(self) -> None:
        """T7: force / $random / expression → UNKNOWN → PREFLIGHT_PARTIAL."""
        for kind in ("force", "random", "expr"):
            with self.subTest(kind=kind):
                net, spec_path, scandef, tb = self._pf3_fixture(
                    release_shadow=False, weird_drive=kind
                )
                report = self._run(
                    netlist_path=net,
                    top_module="dut",
                    scan_spec_json=spec_path,
                    scandef_path=scandef,
                    tb_path=tb,
                    stage="tb",
                )
                pf3 = self._check(report, "PF3_TB_CONTROL_DRIVE")
                self.assertEqual(pf3.status, "UNKNOWN", pf3.to_dict())
                self.assertEqual(report.preflight_status, "PREFLIGHT_PARTIAL")
                self.assertEqual(report.exit_code, 3)

    def test_pf3_drive_plan_overrides_tb(self) -> None:
        """drive_plan_json is authoritative when both TB and plan are present."""
        net, spec_path, scandef, tb = self._pf3_fixture(release_shadow=False)
        plan = {
            "schema_version": "1.0.0",
            "shift_begin_values": {
                "ck": 0,
                "rst_main": 1,
                "rst_shadow": 1,
                "se": 1,
                "si": 0,
            },
            "toggling_clocks": ["ck"],
            "reg_inits": {"rst_shadow": 0},
        }
        plan_path = self.tmp / "drive_plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        report = self._run(
            netlist_path=net,
            top_module="dut",
            scan_spec_json=spec_path,
            scandef_path=scandef,
            tb_path=tb,
            drive_plan_json=plan_path,
            stage="tb",
        )
        pf3 = self._check(report, "PF3_TB_CONTROL_DRIVE")
        self.assertEqual(pf3.status, "PASS", pf3.to_dict())
        src = next(g for g in pf3.groups if g.get("kind") == "drive_source")
        self.assertEqual(src["source"], "drive_plan")

    # ------------------------------------------------------------------
    # R4 / R6 AES
    # ------------------------------------------------------------------
    def test_r4_r6_aes_spec_aligned_after_step2(self) -> None:
        """R4/R6 post-Step-2: inventory-driven Spec clears 31 shadow mismatches; 4 EDN unchained remain WARN."""
        netlist = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "aes_scan_clean.v"
        spec_path = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "atpg_scan_spec.json"
        scandef = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "aes_scan.scandef"
        if not netlist.exists() or not spec_path.exists():
            self.skipTest("AES cross-IP artifacts not present")

        report = PreflightGate.run(
            PreflightInputs(
                netlist_path=netlist,
                top_module="aes",
                scan_spec_json=spec_path,
                scandef_path=scandef if scandef.exists() else None,
                stage="spec",
                semantics_profile="sky130_hd_v1",
            )
        )
        # Unchained other-clock domains are WARN (non-strict → PREFLIGHT_PASS).
        self.assertEqual(report.preflight_status, "PREFLIGHT_PASS")
        self.assertEqual(report.exit_code, 0)
        self.assertLess(report.elapsed_seconds, 5.0)

        pf2 = self._check(report, "PF2_SPEC_VS_NETLIST_CONTROLS")
        self.assertEqual(pf2.status, "WARN", pf2.to_dict())
        shadow_groups = [
            g
            for g in pf2.groups
            if g.get("kind") == "field_mismatch"
            and g.get("field") == "async_reset_signal"
            and g.get("netlist") == "rst_shadowed_ni"
        ]
        self.assertEqual(shadow_groups, [])

        unchained = [
            g for g in pf2.groups if g.get("kind") == "UNCHAINED_OTHER_CLOCK_DOMAIN"
        ]
        self.assertEqual(len(unchained), 1)
        self.assertEqual(unchained[0]["cells"], 4)

        # R6: conflict leaf set is empty once Spec matches inventory.
        inv = ControlInventoryExtractor.extract(
            netlist, top_module="aes", semantics_profile="sky130_hd_v1"
        )
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        leaves = PreflightGate.collect_async_reset_conflict_leaves(inv, spec)
        self.assertEqual(len(leaves), 0)

    def test_r4_aes_pf3_shadow_reset_released_after_step2(self) -> None:
        """Post-Step-2 AES TB/drive_plan releases rst_shadowed_ni before Shift → PF3 PASS."""
        netlist = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "aes_scan_clean.v"
        spec_path = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "atpg_scan_spec.json"
        tb_path = ROOT / "artifacts" / "cross_ip_aes_out" / "sim" / "tb_u0_clean.sv"
        plan_path = ROOT / "artifacts" / "cross_ip_aes_out" / "sim" / "drive_plan.json"
        if not netlist.exists() or not tb_path.exists():
            self.skipTest("AES TB artifacts not present")

        report = PreflightGate.run(
            PreflightInputs(
                netlist_path=netlist,
                top_module="aes",
                scan_spec_json=spec_path if spec_path.exists() else None,
                tb_path=tb_path,
                drive_plan_json=plan_path if plan_path.exists() else None,
                stage="tb",
                semantics_profile="sky130_hd_v1",
            )
        )
        pf3 = self._check(report, "PF3_TB_CONTROL_DRIVE")
        self.assertEqual(pf3.status, "PASS", pf3.to_dict())
        self.assertNotEqual(report.preflight_status, "PREFLIGHT_FAIL")
        self.assertLess(report.elapsed_seconds, 5.0)
        plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.exists() else {}
        if plan:
            self.assertEqual(plan.get("shift_begin_values", {}).get("rst_shadowed_ni"), 1)

    def test_r1_uart_pf3_no_false_fail(self) -> None:
        """UART U0 TB releases reset before SE → PF3 PASS (no false positive)."""
        netlist = (
            ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "dft" / "uart_scan_clean.v"
        )
        spec_path = (
            ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "dft" / "atpg_scan_spec.json"
        )
        tb_path = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "sim" / "tb_u0_clean.sv"
        if not netlist.exists() or not tb_path.exists():
            self.skipTest("Case16 UART artifacts not present")

        report = PreflightGate.run(
            PreflightInputs(
                netlist_path=netlist,
                top_module="uart",
                scan_spec_json=spec_path if spec_path.exists() else None,
                tb_path=tb_path,
                stage="tb",
                semantics_profile="sky130_hd_v1",
            )
        )
        pf3 = self._check(report, "PF3_TB_CONTROL_DRIVE")
        self.assertEqual(pf3.status, "PASS", pf3.to_dict())
        self.assertEqual(report.preflight_status, "PREFLIGHT_PASS")


if __name__ == "__main__":
    unittest.main()
