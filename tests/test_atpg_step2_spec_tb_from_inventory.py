"""
Step 2: Spec/TB generators read Control Inventory — no clk_i/rst_ni hardcoding.

Exit criteria (docs/ATPG_CORE_SEAM_FIX_PLAN.md step 2):
  - emit_scan_spec derives protocol/cell controls from inventory
  - gen_ip_scan_tb releases all chain async controls + emits drive_plan.json
  - AES regenerate → Preflight PASS (or WARN-only non-blocking for unchained clocks)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SANITIZE = ROOT / "benchmarks" / "cross_ip_validation" / "scripts" / "sanitize_ip_scan.py"
GEN_TB = ROOT / "benchmarks" / "cross_ip_validation" / "scripts" / "gen_ip_scan_tb.py"

from engine.atpg.control_inventory import ControlInventoryExtractor
from engine.atpg.preflight_gate import PreflightGate, PreflightInputs


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _synth_catalog() -> tuple[dict, Path]:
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


class TestATPGStep2SpecTbFromInventory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tp_step2_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_source_has_no_clk_rst_hardcoding(self) -> None:
        """Step 2 scripts must not hardcode design control port names."""
        forbidden = ("clk_i", "rst_ni", "rst_shadowed_ni")
        for path in (SANITIZE, GEN_TB):
            src = path.read_text(encoding="utf-8")
            for token in forbidden:
                # Allow only in comments / docstrings mentioning the old bug.
                code = "\n".join(
                    ln
                    for ln in src.splitlines()
                    if not ln.lstrip().startswith("#")
                    and '"""' not in ln
                    and "'''" not in ln
                )
                self.assertNotIn(
                    f'"{token}"',
                    code,
                    f"{path.name} still hardcodes {token!r}",
                )
                self.assertNotIn(
                    f"'{token}'",
                    code,
                    f"{path.name} still hardcodes {token!r}",
                )

    def test_emit_scan_spec_uses_per_cell_inventory_nets(self) -> None:
        """Mixed RN/SN nets on chain → Spec protocol + per-cell async fields."""
        sys.path.insert(0, str(SANITIZE.parent))
        import sanitize_ip_scan as san  # type: ignore

        cell_catalog, sem = _synth_catalog()
        sem_path = _write(self.tmp / "cell_semantics.json", json.dumps(sem))
        net = _write(
            self.tmp / "dut.v",
            """
module dut (ck, rst_main, rst_shadow, se, scan_in_1, scan_out_1);
  input ck, rst_main, rst_shadow, se, scan_in_1;
  output scan_out_1;
  TEST_SDFF_R u0 (.CK(ck), .D(scan_in_1), .SI(scan_in_1), .SE(se), .RN(rst_main), .Q(n0));
  TEST_SDFF_S u1 (.CK(ck), .D(n0), .SI(n0), .SE(se), .SN(rst_shadow), .Q(n1));
  TEST_SDFF_R u2 (.CK(ck), .D(n1), .SI(n1), .SE(se), .RN(rst_shadow), .Q(scan_out_1));
endmodule
""",
        )
        inv = ControlInventoryExtractor.extract(
            net,
            top_module="dut",
            cell_catalog=cell_catalog,
            semantics_catalog_path=sem_path,
            semantics_profile="unit_test_profile",
        )
        # Mimic OpenROAD pin names used by sanitize parse_scan_cells path via fake cells map.
        order = ["u0", "u1", "u2"]
        cells = {
            "u0": {"Q": "n0", "cell_type": "TEST_SDFF_R"},
            "u1": {"Q": "n1", "cell_type": "TEST_SDFF_S"},
            "u2": {"Q": "scan_out_1", "cell_type": "TEST_SDFF_R"},
        }
        spec_path = self.tmp / "atpg_scan_spec.json"
        san.emit_scan_spec(spec_path, order, cells, top="dut", inventory=inv)
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        tp = spec["test_protocol"]
        self.assertEqual(tp["shift_clock"], "ck")
        self.assertEqual(tp["scan_enable_signal"], "se")
        self.assertEqual(tp["scan_enable_active_val"], 1)
        self.assertEqual(tp["test_mode_constraints"]["rst_main"], 1)
        self.assertEqual(tp["test_mode_constraints"]["rst_shadow"], 1)

        by_path = {c["cell_path"]: c for c in spec["scan_chains"][0]["cells"]}
        self.assertEqual(by_path["u0"]["async_reset_signal"], "rst_main")
        self.assertEqual(by_path["u0"].get("async_set_signal", ""), "")
        self.assertEqual(by_path["u1"].get("async_reset_signal", ""), "")
        self.assertEqual(by_path["u1"]["async_set_signal"], "rst_shadow")
        self.assertEqual(by_path["u2"]["async_reset_signal"], "rst_shadow")

    def test_gen_tb_releases_all_chain_async_and_writes_drive_plan(self) -> None:
        """TB + drive_plan must release every chain ASYNC_RESET/SET to safe_shift_val."""
        cell_catalog, sem = _synth_catalog()
        sem_path = _write(self.tmp / "cell_semantics.json", json.dumps(sem))
        net = _write(
            self.tmp / "dut_scan_clean.v",
            """
module dut (ck, rst_main, rst_shadow, se, scan_in_1, scan_out_1, unused_i);
  input ck;
  input rst_main;
  input rst_shadow;
  input se;
  input scan_in_1;
  input unused_i;
  output scan_out_1;
  TEST_SDFF_R u0 (.CK(ck), .D(scan_in_1), .SI(scan_in_1), .SE(se), .RN(rst_main), .Q(n0));
  TEST_SDFF_S u1 (.CK(ck), .D(n0), .SI(n0), .SE(se), .SN(rst_shadow), .Q(scan_out_1));
endmodule
""",
        )
        inv = ControlInventoryExtractor.extract(
            net,
            top_module="dut",
            cell_catalog=cell_catalog,
            semantics_catalog_path=sem_path,
            semantics_profile="unit_test_profile",
        )
        order = ["u0", "u1"]
        inv_path = self.tmp / "control_inventory.json"
        payload = inv.to_dict(include_bindings=False)
        payload["chain_order"] = order
        payload["bindings"] = {k: inv.bindings[k].to_dict() for k in order}
        inv_path.write_text(json.dumps(payload), encoding="utf-8")

        chain_path = self.tmp / "scan_chain.json"
        chain_path.write_text(
            json.dumps(
                {
                    "length": 2,
                    "cells": [
                        {"index": 0, "inst": "u0", "cell_type": "TEST_SDFF_R"},
                        {"index": 1, "inst": "u1", "cell_type": "TEST_SDFF_S"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        spec = {
            "schema_version": "1.0.0",
            "module": "dut",
            "test_protocol": {
                "shift_clock": "ck",
                "capture_clock": "ck",
                "scan_enable_signal": "se",
                "scan_enable_active_val": 1,
                "test_mode_constraints": {"rst_main": 1, "rst_shadow": 1},
            },
            "scan_chains": [
                {
                    "chain_id": "chain_0",
                    "scan_in_port": "scan_in_1",
                    "scan_out_port": "scan_out_1",
                    "cells": [
                        {
                            "cell_index": 0,
                            "cell_path": "u0",
                            "rtl_signal": "n0",
                            "clock_domain": "ck",
                            "se_signal": "se",
                            "async_reset_signal": "rst_main",
                            "async_reset_active_val": 0,
                        },
                        {
                            "cell_index": 1,
                            "cell_path": "u1",
                            "rtl_signal": "scan_out_1",
                            "clock_domain": "ck",
                            "se_signal": "se",
                            "async_set_signal": "rst_shadow",
                            "async_set_active_val": 0,
                        },
                    ],
                }
            ],
        }
        spec_path = self.tmp / "atpg_scan_spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")

        tb_path = self.tmp / "sim" / "tb_u0_clean.sv"
        plan_path = self.tmp / "sim" / "drive_plan.json"
        rc = subprocess.run(
            [
                sys.executable,
                str(GEN_TB),
                "--netlist",
                str(net),
                "--chain-json",
                str(chain_path),
                "--inventory",
                str(inv_path),
                "--spec",
                str(spec_path),
                "--top",
                "dut",
                "--vcd",
                str(self.tmp / "sim" / "u0.vcd"),
                "--flog",
                str(self.tmp / "sim" / "u0.flog"),
                "--tb",
                str(tb_path),
                "--drive-plan",
                str(plan_path),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(rc.returncode, 0, rc.stdout + rc.stderr)
        tb = tb_path.read_text(encoding="utf-8")
        self.assertIn("always #5 ck = ~ck;", tb)
        self.assertIn("rst_main = 1'b1;", tb)
        self.assertIn("rst_shadow = 1'b1;", tb)
        self.assertIn("se = 1'b1;", tb)
        self.assertIn("// TP:SHIFT_BEGIN", tb)
        self.assertNotIn("clk_i", tb)
        self.assertNotIn("rst_ni", tb)

        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["toggling_clocks"], ["ck"])
        self.assertEqual(plan["shift_begin_values"]["rst_main"], 1)
        self.assertEqual(plan["shift_begin_values"]["rst_shadow"], 1)
        self.assertEqual(plan["shift_begin_values"]["se"], 1)

        # Preflight with drive_plan must PASS PF2/PF3.
        scandef = _write(
            self.tmp / "dut.scandef",
            """
VERSION 5.8 ;
DESIGN dut ;
SCANCHAINS 1 ;
  - chain_0
    + START PIN scan_in_1
    + ORDERED u0 ( IN SCD ) ( OUT Q )
    + ORDERED u1 ( IN SCD ) ( OUT Q )
    + STOP PIN scan_out_1 ;
END SCANCHAINS
END DESIGN
""",
        )
        report = PreflightGate.run(
            PreflightInputs(
                netlist_path=net,
                top_module="dut",
                scan_spec_json=spec_path,
                scandef_path=scandef,
                tb_path=tb_path,
                drive_plan_json=plan_path,
                stage="all",
                cell_catalog=cell_catalog,
                semantics_catalog_path=sem_path,
                semantics_profile="unit_test_profile",
            )
        )
        by_id = {c.check_id: c for c in report.checks}
        self.assertEqual(by_id["PF2_SPEC_VS_NETLIST_CONTROLS"].status, "PASS", by_id["PF2_SPEC_VS_NETLIST_CONTROLS"].to_dict())
        self.assertEqual(by_id["PF3_TB_CONTROL_DRIVE"].status, "PASS", by_id["PF3_TB_CONTROL_DRIVE"].to_dict())
        self.assertEqual(report.preflight_status, "PREFLIGHT_PASS")
        self.assertEqual(report.exit_code, 0)


class TestATPGStep2AesRegenPreflight(unittest.TestCase):
    """Regenerate AES Spec/TB from existing clean netlist and require Preflight non-FAIL."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.aes_dft = ROOT / "artifacts" / "cross_ip_aes_out" / "dft"
        cls.aes_sim = ROOT / "artifacts" / "cross_ip_aes_out" / "sim"
        cls.netlist = cls.aes_dft / "aes_scan_clean.v"
        cls.skip = not cls.netlist.exists()

    def test_aes_regen_preflight_not_fail(self) -> None:
        if self.skip:
            self.skipTest("AES artifacts missing")

        # Re-emit Spec + inventory from existing clean netlist (already sanitized).
        sys.path.insert(0, str(SANITIZE.parent))
        import sanitize_ip_scan as san  # type: ignore

        text = self.netlist.read_text(encoding="utf-8", errors="ignore")
        cells = san.parse_scan_cells(text)
        scan_out_m = re.search(r"assign\s+scan_out_1\s*=\s*([^;]+);", text)
        scan_out_net = scan_out_m.group(1).strip() if scan_out_m else ""
        order = san.extract_chain(cells, "scan_in_1", scan_out_net)

        inv = ControlInventoryExtractor.extract(
            self.netlist,
            top_module="aes",
            semantics_profile="sky130_hd_v1",
        )
        san.emit_control_inventory_json(self.aes_dft / "control_inventory.json", inv, order)
        san.emit_scan_spec(
            self.aes_dft / "atpg_scan_spec.json",
            order,
            cells,
            top="aes",
            inventory=inv,
        )
        san.emit_chain_json(self.aes_dft / "scan_chain.json", order, cells)

        self.aes_sim.mkdir(parents=True, exist_ok=True)
        tb_path = self.aes_sim / "tb_u0_clean.sv"
        plan_path = self.aes_sim / "drive_plan.json"
        rc = subprocess.run(
            [
                sys.executable,
                str(GEN_TB),
                "--netlist",
                str(self.netlist),
                "--chain-json",
                str(self.aes_dft / "scan_chain.json"),
                "--inventory",
                str(self.aes_dft / "control_inventory.json"),
                "--spec",
                str(self.aes_dft / "atpg_scan_spec.json"),
                "--top",
                "aes",
                "--vcd",
                str(self.aes_sim / "u0_clean.vcd"),
                "--flog",
                str(self.aes_sim / "u0_clean.flog"),
                "--tb",
                str(tb_path),
                "--drive-plan",
                str(plan_path),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(rc.returncode, 0, rc.stdout + rc.stderr)

        tb = tb_path.read_text(encoding="utf-8")
        self.assertIn("rst_shadowed_ni = 1'b1;", tb)
        self.assertIn("rst_ni = 1'b1;", tb)

        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["shift_begin_values"].get("rst_shadowed_ni"), 1)
        self.assertEqual(plan["shift_begin_values"].get("rst_ni"), 1)

        report = PreflightGate.run(
            PreflightInputs(
                netlist_path=self.netlist,
                top_module="aes",
                scan_spec_json=self.aes_dft / "atpg_scan_spec.json",
                scandef_path=self.aes_dft / "aes_scan.scandef",
                tb_path=tb_path,
                drive_plan_json=plan_path,
                stage="all",
                semantics_profile="sky130_hd_v1",
            )
        )
        out = self.aes_dft / "preflight_report.json"
        out.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")

        by_id = {c.check_id: c for c in report.checks}
        self.assertEqual(by_id["PF2_SPEC_VS_NETLIST_CONTROLS"].status, "WARN", by_id["PF2_SPEC_VS_NETLIST_CONTROLS"].to_dict())
        self.assertEqual(by_id["PF3_TB_CONTROL_DRIVE"].status, "PASS", by_id["PF3_TB_CONTROL_DRIVE"].to_dict())
        # Unchained EDN clock domain is WARN-only; non-strict finalize → PREFLIGHT_PASS.
        self.assertEqual(report.preflight_status, "PREFLIGHT_PASS")
        self.assertEqual(report.exit_code, 0)


if __name__ == "__main__":
    unittest.main()
