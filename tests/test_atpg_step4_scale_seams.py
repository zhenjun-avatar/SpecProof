"""
Step 4: Liberty→catalog compile, L1 screen, memory blackbox Spec admission.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from engine.atpg.l1_screen import L1Screen
from frontend_passes.liberty_catalog_compiler import compile_catalog_from_liberty, write_catalog


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


_MINI_LIB = """
library (mini) {
  cell (MINI_SDFF_X1) {
    ff (IQ,IQN) {
      next_state : "D";
      clocked_on : "CK";
      clear : "!RN";
    }
    pin (CK) { direction : input; }
    pin (D) { direction : input; }
    pin (RN) { direction : input; }
    pin (SI) { direction : input; signal_type : test_scan_in; }
    pin (SE) { direction : input; signal_type : test_scan_enable; }
    pin (Q) { direction : output; function : "IQ"; }
  }
  cell (MINI_INV_X1) {
    pin (A) { direction : input; }
    pin (Y) { direction : output; function : "!A"; }
  }
}
"""


class TestATPGStep4ScaleSeams(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tp_step4_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_liberty_catalog_compiler_emits_scan_and_combo(self) -> None:
        lib = _write(self.tmp / "mini.lib", _MINI_LIB)
        cat = compile_catalog_from_liberty(lib, catalog_id="unit_mini")
        self.assertGreaterEqual(len(cat["scan_cell_primitives"]), 1)
        self.assertIn("MINI_INV_X1", cat["combinational_cell_types"])
        prim = cat["scan_cell_primitives"][0]
        self.assertIn("module_regex", prim)
        self.assertIn("SI", prim["ports"])
        self.assertIn("SE", prim["ports"])
        out = write_catalog(cat, self.tmp / "out_catalog.json")
        self.assertTrue(out.exists())

    def test_inventory_skips_known_combinational_types(self) -> None:
        from engine.atpg.control_inventory import ControlInventoryExtractor

        net = _write(
            self.tmp / "combo.v",
            "module top(a, y, clk, se, si, so);\n"
            "  input a, clk, se, si; output y, so;\n"
            "  MINI_INV_X1 u_inv (.A(a), .Y(y));\n"
            "  sky130_fd_sc_hd__sdfxtp_1 u0 (.CLK(clk), .D(si), .SCD(si), .SCE(se), .Q(so));\n"
            "endmodule\n",
        )
        catalog = {
            "schema_version": "1.0.0",
            "catalog_id": "unit",
            "scan_cell_primitives": [
                {
                    "family": "sdf",
                    "module_regex": "^sky130_fd_sc_hd__sdf.*$",
                    "ports": {
                        "SI": ["SCD", "SI"],
                        "SE": ["SCE", "SE"],
                        "CK": ["CLK", "CK"],
                        "Q": ["Q"],
                        "D": ["D"],
                    },
                }
            ],
            "combinational_cell_types": ["MINI_INV_X1"],
        }
        inv = ControlInventoryExtractor.extract(
            net, top_module="top", cell_catalog=catalog
        )
        unresolved = {u.cell_type for u in inv.unresolved_cell_types}
        self.assertNotIn("MINI_INV_X1", unresolved)
        self.assertEqual(inv.sequential_cell_count, 1)

    def test_liberty_merge_keeps_hand_families(self) -> None:
        lib = _write(self.tmp / "mini.lib", _MINI_LIB)
        hand = {
            "schema_version": "1.0.0",
            "catalog_id": "hand",
            "precedence_tier": "foundry",
            "scan_cell_primitives": [
                {
                    "family": "hand_keep",
                    "module_regex": "^HAND_KEEP_.*$",
                    "ports": {"CK": ["CK"], "Q": ["Q"]},
                }
            ],
        }
        cat = compile_catalog_from_liberty(lib, merge_with=hand)
        families = [p["family"] for p in cat["scan_cell_primitives"]]
        self.assertIn("hand_keep", families)

    def test_l1_blocks_oversized_without_memory_blackbox(self) -> None:
        net = _write(
            self.tmp / "big.v",
            "module top(clk, se, si, so);\n"
            "  input clk, se, si; output so;\n"
            "  sky130_fd_sc_hd__sdfxtp_1 u0 (.CLK(clk), .D(si), .SCD(si), .SCE(se), .Q(so));\n"
            "endmodule\n",
        )
        # Force tiny budgets so even 1 cell / small file trips when we set bytes low... 
        # Use max_scan_cells=0 to force scale fail.
        rep = L1Screen.run(
            netlist_path=net,
            top_module="top",
            semantics_profile="sky130_hd_v1",
            max_scan_cells=0,
            max_netlist_bytes=10**12,
            allow_memory_blackbox=False,
        )
        self.assertEqual(rep.status, "FAIL")
        self.assertTrue(rep.blocking)
        self.assertEqual(rep.admission_status, "RESOURCE_LIMIT")

    def test_l1_passes_when_spec_admits_memory_blackbox(self) -> None:
        net = _write(
            self.tmp / "bb.v",
            "module top(clk, se, si, so);\n"
            "  input clk, se, si; output so;\n"
            "  sky130_fd_sc_hd__sdfxtp_1 u0 (.CLK(clk), .D(si), .SCD(si), .SCE(se), .Q(so));\n"
            "endmodule\n",
        )
        spec = {
            "memory_blackbox": True,
            "known_x_sources": [
                {"signal": "memory_rdata_bb", "category": "UNINIT_MEMORY", "description": "UNKNOWN init"}
            ],
            "scan_chains": [{"cells": [{"cell_path": "u0"}]}],
        }
        spec_path = _write(self.tmp / "spec.json", json.dumps(spec))
        rep = L1Screen.run(
            netlist_path=net,
            top_module="top",
            scan_spec_json=spec_path,
            semantics_profile="sky130_hd_v1",
            max_scan_cells=0,  # would fail without blackbox admission
            allow_memory_blackbox=None,  # derive from Spec
        )
        self.assertIn(rep.status, ("PASS", "WARN"), rep.to_dict())
        self.assertFalse(rep.blocking)

    def test_l1_aes_fast_path(self) -> None:
        net = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "aes_scan_clean.v"
        spec = ROOT / "artifacts" / "cross_ip_aes_out" / "dft" / "atpg_scan_spec.json"
        if not net.exists():
            self.skipTest("AES netlist missing")
        t0 = time.perf_counter()
        rep = L1Screen.run(
            netlist_path=net,
            top_module="aes",
            scan_spec_json=spec if spec.exists() else None,
            semantics_profile="sky130_hd_v1",
        )
        elapsed = time.perf_counter() - t0
        self.assertIn(rep.status, ("PASS", "WARN"), rep.to_dict())
        self.assertFalse(rep.blocking)
        # Inventory screen must be far cheaper than full GateLiberty compile (~100s+).
        self.assertLess(elapsed, 30.0, f"L1 too slow: {elapsed}s")
        self.assertLess(rep.elapsed_seconds, 30.0)

    def test_l1_sram_blocks_without_blackbox(self) -> None:
        net = ROOT / "artifacts" / "cross_ip_sram_ctrl_out" / "dft" / "sram_ctrl_scan_clean.v"
        if not net.exists():
            self.skipTest("SRAM netlist missing")
        # Artifact is now the MEMORY_BLACKBOX=1 netlist (~1k cells). Force a tight
        # budget with blackbox denied to assert fail-closed scale gating.
        rep = L1Screen.run(
            netlist_path=net,
            top_module="sram_ctrl",
            semantics_profile="sky130_hd_v1",
            max_scan_cells=500,
            allow_memory_blackbox=False,
        )
        self.assertEqual(rep.status, "FAIL", rep.to_dict())
        self.assertTrue(rep.blocking)
        self.assertEqual(rep.admission_status, "RESOURCE_LIMIT")

    def test_controller_l1_fail_closed_skips_full_parse(self) -> None:
        from engine.atpg.atpg_controller import ATPGController

        net = _write(
            self.tmp / "huge_hint.v",
            "module top(clk, se, si, so);\n"
            "  input clk, se, si; output so;\n"
            "  sky130_fd_sc_hd__sdfxtp_1 u0 (.CLK(clk), .D(si), .SCD(si), .SCE(se), .Q(so));\n"
            "endmodule\n",
        )
        vcd = _write(self.tmp / "empty.vcd", "$timescale 1ns $end\n")
        out = self.tmp / "diag_out"
        rep = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=net,
            vcd_path=vcd,
            output_dir=out,
            scenario_tag="l1_block",
            verify_replay=False,
            l1_max_scan_cells=0,
            skip_l1_screen=False,
        )
        self.assertEqual(rep.get("status"), "INSUFFICIENT_EVIDENCE")
        self.assertIn("l1_screen", rep)
        self.assertTrue((rep.get("l1_screen") or {}).get("blocking"))


if __name__ == "__main__":
    unittest.main()
