"""
Step 1a-1 tests: Control Inventory extractor + sky130 sedff catalog coverage.

Covers design docs/ATPG_STEP1_PREFLIGHT_GATE_DESIGN.md §9 T1/T8/T9/T10/T11/T12
and regression R1–R3 inventory summaries against §2.2 measured facts.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from engine.atpg.control_inventory import ControlInventoryExtractor


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _synth_catalog_with_polarity(
    *, rn: int | None, sn: int | None, se: int | None = 1
) -> tuple[dict, dict]:
    """Minimal catalog + semantics dict for unit tests (no project hard-coded names)."""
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
            },
            {
                "family": "test_sedff",
                "module_regex": r"^TEST_SEDFF.*$",
                "ports": {
                    "SI": ["SI"],
                    "SE": ["SE"],
                    "D": ["D"],
                    "DE": ["DE"],
                    "CK": ["CK"],
                    "Q": ["Q"],
                },
            },
        ],
    }
    prof: dict = {"profile_id": "unit_test_profile"}
    if rn is not None:
        prof["rn_active_val"] = rn
    if sn is not None:
        prof["sn_active_val"] = sn
    if se is not None:
        prof["se_active_val"] = se
    sem = {"schema_version": "1.0.0", "foundry_profiles": {"unit_test_profile": prof}}
    return cell_catalog, sem


class TestATPGStep1ControlInventory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tp_step1a1_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _sem_path(self, sem: dict) -> Path:
        p = self.tmp / "cell_semantics.json"
        p.write_text(json.dumps(sem), encoding="utf-8")
        return p

    # ------------------------------------------------------------------
    # T1
    # ------------------------------------------------------------------
    def test_t1_mixed_sdff_sedff_multi_reset_inventory(self) -> None:
        """T1: small netlist with SDFF/SEDFF and multiple reset nets → roles/counts/polarity."""
        cell_catalog, sem = _synth_catalog_with_polarity(rn=0, sn=0, se=1)
        net = _write(
            self.tmp / "top.v",
            """
module top (clk_main, rst_a, rst_b, se, si, so);
  input clk_main;
  input rst_a;
  input rst_b;
  input se;
  input si;
  output so;
  TEST_SDFF_R u0 (.CK(clk_main), .D(si), .SI(si), .SE(se), .RN(rst_a), .Q(n0));
  TEST_SDFF_S u1 (.CK(clk_main), .D(n0), .SI(n0), .SE(se), .SN(rst_b), .Q(n1));
  TEST_SEDFF_1 u2 (.CK(clk_main), .D(n1), .SI(n1), .SE(se), .DE(1'b1), .Q(so));
endmodule
""".strip(),
        )
        inv = ControlInventoryExtractor.extract(
            net,
            top_module="top",
            cell_catalog=cell_catalog,
            semantics_catalog_path=self._sem_path(sem),
            semantics_profile="unit_test_profile",
        )
        self.assertEqual(inv.sequential_cell_count, 3)
        self.assertEqual(inv.top_module, "top")

        by = {(c.net, c.role): c for c in inv.controls}
        self.assertIn(("clk_main", "CLOCK"), by)
        self.assertEqual(by[("clk_main", "CLOCK")].fanout_cells, 3)
        self.assertIsNone(by[("clk_main", "CLOCK")].active_val)
        self.assertIsNone(by[("clk_main", "CLOCK")].safe_shift_val)

        self.assertEqual(by[("rst_a", "ASYNC_RESET")].fanout_cells, 1)
        self.assertEqual(by[("rst_a", "ASYNC_RESET")].active_val, 0)
        self.assertEqual(by[("rst_a", "ASYNC_RESET")].safe_shift_val, 1)
        self.assertTrue(by[("rst_a", "ASYNC_RESET")].is_top_port)

        self.assertEqual(by[("rst_b", "ASYNC_SET")].fanout_cells, 1)
        self.assertEqual(by[("rst_b", "ASYNC_SET")].active_val, 0)
        self.assertEqual(by[("rst_b", "ASYNC_SET")].safe_shift_val, 1)

        self.assertEqual(by[("se", "SCAN_ENABLE")].fanout_cells, 3)
        self.assertEqual(by[("se", "SCAN_ENABLE")].active_val, 1)
        self.assertEqual(by[("se", "SCAN_ENABLE")].safe_shift_val, 1)

        self.assertEqual(inv.bindings["u2"].rn_net, "")
        self.assertEqual(inv.bindings["u2"].sn_net, "")
        self.assertEqual(inv.bindings["u2"].family, "test_sedff")
        self.assertEqual(len(inv.unbound_sequential), 0)

    # ------------------------------------------------------------------
    # T8
    # ------------------------------------------------------------------
    def test_t8_active_high_reset_safe_shift_val(self) -> None:
        """T8: active-high reset → safe_shift_val = 0."""
        cell_catalog, sem = _synth_catalog_with_polarity(rn=1, sn=1, se=1)
        net = _write(
            self.tmp / "ah.v",
            """
module ah (ck, rst, se, si, so);
  input ck; input rst; input se; input si; output so;
  TEST_SDFF_R u0 (.CK(ck), .D(si), .SI(si), .SE(se), .RN(rst), .Q(so));
endmodule
""".strip(),
        )
        inv = ControlInventoryExtractor.extract(
            net,
            cell_catalog=cell_catalog,
            semantics_catalog_path=self._sem_path(sem),
            semantics_profile="unit_test_profile",
        )
        cn = next(c for c in inv.controls if c.role == "ASYNC_RESET")
        self.assertEqual(cn.active_val, 1)
        self.assertEqual(cn.safe_shift_val, 0)

    # ------------------------------------------------------------------
    # T9
    # ------------------------------------------------------------------
    def test_t9_missing_polarity_is_null_not_default_low(self) -> None:
        """T9: no polarity in profile → active_val/safe_shift_val stay null."""
        cell_catalog, _ = _synth_catalog_with_polarity(rn=0, sn=0)
        # Profile exists but intentionally omits rn/sn/se keys.
        sem = {
            "schema_version": "1.0.0",
            "foundry_profiles": {"empty_polarity": {"profile_id": "empty_polarity"}},
        }
        net = _write(
            self.tmp / "np.v",
            """
module np (ck, rst, se, si, so);
  input ck; input rst; input se; input si; output so;
  TEST_SDFF_R u0 (.CK(ck), .D(si), .SI(si), .SE(se), .RN(rst), .Q(so));
endmodule
""".strip(),
        )
        inv = ControlInventoryExtractor.extract(
            net,
            cell_catalog=cell_catalog,
            semantics_catalog_path=self._sem_path(sem),
            semantics_profile="empty_polarity",
        )
        rst = next(c for c in inv.controls if c.role == "ASYNC_RESET")
        se = next(c for c in inv.controls if c.role == "SCAN_ENABLE")
        self.assertIsNone(rst.active_val)
        self.assertIsNone(rst.safe_shift_val)
        self.assertIsNone(se.active_val)
        self.assertIsNone(se.safe_shift_val)

        # No profile at all → same UNKNOWN behavior
        inv2 = ControlInventoryExtractor.extract(net, cell_catalog=cell_catalog)
        rst2 = next(c for c in inv2.controls if c.role == "ASYNC_RESET")
        self.assertIsNone(rst2.active_val)
        self.assertIsNone(rst2.safe_shift_val)

    # ------------------------------------------------------------------
    # T10
    # ------------------------------------------------------------------
    def test_t10_isomorphic_rename_invariant(self) -> None:
        """T10: renaming all ports keeps role structure and fanouts identical."""
        cell_catalog, sem = _synth_catalog_with_polarity(rn=0, sn=0, se=1)
        sem_path = self._sem_path(sem)

        def _run(names: dict) -> dict:
            text = f"""
module top ({names['ck']}, {names['rst']}, {names['se']}, {names['si']}, {names['so']});
  input {names['ck']};
  input {names['rst']};
  input {names['se']};
  input {names['si']};
  output {names['so']};
  TEST_SDFF_R u0 (.CK({names['ck']}), .D({names['si']}), .SI({names['si']}), .SE({names['se']}), .RN({names['rst']}), .Q({names['so']}));
endmodule
""".strip()
            inv = ControlInventoryExtractor.extract(
                _write(self.tmp / f"{names['ck']}.v", text),
                cell_catalog=cell_catalog,
                semantics_catalog_path=sem_path,
                semantics_profile="unit_test_profile",
            )
            return {
                "seq": inv.sequential_cell_count,
                "roles": sorted((c.role, c.fanout_cells, c.active_val, c.safe_shift_val) for c in inv.controls),
            }

        a = _run({"ck": "clk_a", "rst": "rst_a", "se": "se_a", "si": "si_a", "so": "so_a"})
        b = _run({"ck": "ck_main", "rst": "rstn_x", "se": "scan_en_x", "si": "si_x", "so": "so_x"})
        self.assertEqual(a, b)

    # ------------------------------------------------------------------
    # T11
    # ------------------------------------------------------------------
    def test_t11_missing_netlist_and_zero_matches(self) -> None:
        """T11: missing file raises; zero catalog hits yields empty bindings + warning."""
        with self.assertRaises(FileNotFoundError):
            ControlInventoryExtractor.extract(self.tmp / "nope.v")

        cell_catalog, _ = _synth_catalog_with_polarity(rn=0, sn=0)
        net = _write(
            self.tmp / "combo_only.v",
            """
module combo_only (a, y);
  input a; output y;
  AND2_X1 u0 (.A(a), .Y(y));
endmodule
""".strip(),
        )
        inv = ControlInventoryExtractor.extract(net, cell_catalog=cell_catalog)
        self.assertEqual(inv.sequential_cell_count, 0)
        self.assertEqual(len(inv.bindings), 0)
        self.assertTrue(any("No catalog-matched" in w for w in inv.warnings))
        # AND2 has no catalog CK alias → not suspected_sequential
        unresolved = {u.cell_type: u for u in inv.unresolved_cell_types}
        self.assertIn("AND2_X1", unresolved)
        self.assertFalse(unresolved["AND2_X1"].suspected_sequential)

        # Suspected sequential: unmatched type but has a catalog CK-role pin name
        net2 = _write(
            self.tmp / "mystery_ff.v",
            """
module mystery_ff (ck, d, q);
  input ck; input d; output q;
  MYSTERY_FF u0 (.CK(ck), .D(d), .Q(q));
endmodule
""".strip(),
        )
        inv2 = ControlInventoryExtractor.extract(net2, cell_catalog=cell_catalog)
        u = next(x for x in inv2.unresolved_cell_types if x.cell_type == "MYSTERY_FF")
        self.assertTrue(u.suspected_sequential)

    # ------------------------------------------------------------------
    # T12
    # ------------------------------------------------------------------
    def test_t12_source_has_no_hardcoded_pin_or_clock_names(self) -> None:
        """T12: control_inventory.py must not embed design/pin literals."""
        src = (ROOT / "engine" / "atpg" / "control_inventory.py").read_text(encoding="utf-8")
        forbidden = [
            "clk_i",
            "rst_ni",
            "RESET_B",
            "SET_B",
            "scan_enable_1",
            'if design_name',
            '== "aes"',
            "== 'aes'",
        ]
        for token in forbidden:
            self.assertNotIn(token, src, f"forbidden token {token!r} found in control_inventory.py")

    # ------------------------------------------------------------------
    # Catalog merge: sedff family present
    # ------------------------------------------------------------------
    def test_catalog_sedff_family_merged(self) -> None:
        from frontend_passes.rule_catalog_loader import RuleCatalogLoader

        merged, prov = RuleCatalogLoader.load_merged_rules()
        families = {p.get("family") for p in merged.get("scan_cell_primitives") or []}
        self.assertIn("foundry_sky130_tsmc_sdff", families)
        self.assertIn("foundry_sky130_sedff", families)
        self.assertIn(
            "scan_cell_primitives.foundry_sky130_sedff",
            prov.rule_provenance,
        )

    # ------------------------------------------------------------------
    # R1–R3 regression (skip if artifacts missing)
    # ------------------------------------------------------------------
    def _extract_real(self, netlist: Path, top: str):
        if not netlist.exists():
            self.skipTest(f"artifact missing: {netlist}")
        return ControlInventoryExtractor.extract(
            netlist,
            top_module=top,
            semantics_profile="sky130_hd_v1",
        )

    def test_r1_uart_inventory_matches_measured_facts(self) -> None:
        inv = self._extract_real(
            ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "dft" / "uart_scan_clean.v",
            "uart",
        )
        self.assertEqual(inv.sequential_cell_count, 1087)
        self.assertLess(inv.extraction_seconds, 5.0)

        clocks = [c for c in inv.controls if c.role == "CLOCK"]
        self.assertEqual(len(clocks), 1)
        self.assertEqual(clocks[0].fanout_cells, 1087)

        resets = [c for c in inv.controls if c.role == "ASYNC_RESET"]
        sets = [c for c in inv.controls if c.role == "ASYNC_SET"]
        self.assertEqual(sum(c.fanout_cells for c in resets), 289)
        self.assertEqual(sum(c.fanout_cells for c in sets), 30)
        # All async controls share the same net on UART (name-agnostic check via single-net property)
        self.assertEqual(len({c.net for c in resets + sets}), 1)
        self.assertEqual(len(inv.unbound_sequential), 0)

        # sedfxtp cells are matched (no RN/SN) — 768 of them
        sedf_n = sum(1 for b in inv.bindings.values() if "sedf" in b.cell_type)
        self.assertEqual(sedf_n, 768)

    def test_r2_spi_host_inventory(self) -> None:
        inv = self._extract_real(
            ROOT / "artifacts" / "cross_ip_spi_host_out" / "dft" / "spi_host_scan_clean.v",
            "spi_host",
        )
        self.assertEqual(inv.sequential_cell_count, 5439)
        clocks = [c for c in inv.controls if c.role == "CLOCK"]
        self.assertEqual(len(clocks), 1)
        self.assertEqual(clocks[0].fanout_cells, 5439)
        self.assertEqual(len(inv.unbound_sequential), 0)
        self.assertEqual(len({c.net for c in inv.controls if c.role in ("ASYNC_RESET", "ASYNC_SET")}), 1)

    def test_r3_i2c_inventory(self) -> None:
        inv = self._extract_real(
            ROOT / "artifacts" / "cross_ip_i2c_out" / "dft" / "i2c_scan_clean.v",
            "i2c",
        )
        self.assertEqual(inv.sequential_cell_count, 7094)
        clocks = [c for c in inv.controls if c.role == "CLOCK"]
        self.assertEqual(len(clocks), 1)
        self.assertEqual(clocks[0].fanout_cells, 7094)
        self.assertEqual(len(inv.unbound_sequential), 0)
        self.assertEqual(len({c.net for c in inv.controls if c.role in ("ASYNC_RESET", "ASYNC_SET")}), 1)


if __name__ == "__main__":
    unittest.main()
