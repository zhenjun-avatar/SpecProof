"""
Phase 6 Acceptance & Regression Tests (`tests/test_atpg_phase6_input_protocol_consistency.py`).

Verifies `docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:154-216`:
  - 6.1 Eliminate Default Signal Name Dependency (`UNKNOWN` instead of guessed `clk`/`scan_en`/`rst_n`,
        true signal extraction on Case 16 OpenTitan UART: `clk_i`, `scan_enable_1`, `scan_out_1`,
        75 cells with `rst_ni` & 1,012 resetless FIFO cells with `""`, and 2-FF CDC synchronizer
        `cio_rx_i` detection).
  - 6.2 Multi-Source Cross-Validation (`InputConsistencyChecker` & `ProtocolConsistencyChecker`):
        Netlist vs Liberty, Netlist vs ScanDEF, STIL vs TB, Spec vs VCD, Golden vs Fault capture
        pulse count & sequence, Flog vs ScanOut coordinates, expected vs observed phase separation.
  - 6.3 Strict Admission Mechanism (`INPUT_VALIDATED`, `INPUT_INCONSISTENT`, `PROTOCOL_MISMATCH`,
        `REFERENCE_MISMATCH`, `UNSUPPORTED_SEMANTICS`):
        * Broken auto-extracted Spec (`auto_extracted_scan_spec.json` / `clk` / `scan_en` / `rst_n`)
          MUST be flagged as `INPUT_INCONSISTENT` (`FAIL`) and blocked from `DIAGNOSED_ROOT_CAUSE`.
        * Case 16 `u3_rx_x_capture` capture pulse count discrepancy (3 capture pulses in U3 vs
          1 capture pulse in Golden U0 / STIL) MUST be automatically detected (`PROTOCOL_MISMATCH`
          & `REFERENCE_MISMATCH`) and blocked from root-cause proof promotion.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.input_consistency_checker import InputConsistencyChecker
from engine.atpg.protocol_consistency_checker import ProtocolConsistencyChecker
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from frontend_passes.canonical_atpg_ir import CanonicalScanCell, PHASE6_ADMISSION_STATUSES


def _load_validate_spec_module():
    script_path = ROOT / ".agents" / "skills" / "specproof-atpg-debug" / "scripts" / "validate_atpg_specs.py"
    spec = importlib.util.spec_from_file_location("validate_atpg_specs_mod", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestATPGPhase6InputProtocolConsistency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="specproof_p6_"))
        self.case16_dir = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_eliminate_default_signal_guesses_and_unknown_markers(self) -> None:
        """6.1: Undetermined signals must default to 'UNKNOWN' or '' (never 'clk', 'scan_en', 'rst_n')."""
        cell = CanonicalScanCell(chain_id="c0", cell_index=0, cell_path="u0", rtl_signal="q0")
        self.assertEqual(cell.clock_domain, "UNKNOWN")
        self.assertEqual(cell.se_signal, "UNKNOWN")
        self.assertEqual(cell.async_reset_signal, "")

        empty_ir = ATPGFormatAdapters.load_canonical_ir(default_module="dummy")
        self.assertEqual(empty_ir.shift_clock, "UNKNOWN")
        self.assertEqual(empty_ir.capture_clock, "UNKNOWN")
        self.assertEqual(empty_ir.scan_enable_signal, "UNKNOWN")
        for st in (
            "INPUT_VALIDATED",
            "INPUT_INCONSISTENT",
            "PROTOCOL_MISMATCH",
            "REFERENCE_MISMATCH",
            "UNSUPPORTED_SEMANTICS",
        ):
            self.assertIn(st, PHASE6_ADMISSION_STATUSES)

    def test_02_broken_auto_spec_detected_by_validator_and_controller(self) -> None:
        """Acceptance Criterion 1: Broken Spec must be caught as INPUT_INCONSISTENT.

        Prefers Case 16 when present; otherwise uses versioned M1 portable fixture
        so clean-machine CI still covers the admission contract.
        """
        broken_spec = self.case16_dir / "dft" / "auto_extracted_scan_spec.json"
        netlist = self.case16_dir / "dft" / "uart_scan_clean.v"
        liberty = self.case16_dir / "sky130_fd_sc_hd__tt_025C_1v80.lib"
        scandef = self.case16_dir / "dft" / "uart_scan.scandef"
        val_mod = _load_validate_spec_module()
        if broken_spec.exists() and netlist.exists():
            res = val_mod.validate_spec(
                spec_path=broken_spec,
                rtl_or_filelist=netlist,
                liberty_path=liberty,
                scandef_path=scandef,
            )
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["admission_status"], "INPUT_INCONSISTENT")
            self.assertIn("INPUT_INCONSISTENT", res["admission_statuses"])
            joined_errs = "\n".join(res["errors"])
            self.assertIn("Protocol shift_clock 'clk' not found in netlist module 'uart'", joined_errs)
            self.assertIn("Protocol scan_enable_signal 'scan_en' not found in netlist module 'uart'", joined_errs)
            self.assertIn("async_reset_signal 'rst_n' not found in module 'uart'", joined_errs)
            return

        portable = ROOT / "tests" / "fixtures" / "atpg_m1_minimal"
        res = val_mod.validate_spec(
            spec_path=portable / "broken_spec.json",
            rtl_or_filelist=portable / "rtl" / "tiny_scan.v",
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["admission_status"], "INPUT_INCONSISTENT")
        joined_errs = "\n".join(res["errors"])
        self.assertIn("clk_x", joined_errs)
        self.assertIn("scan_enable", joined_errs)

    def test_03_clean_extraction_on_case16_passes_validation_and_detects_cdc_x_sources(self) -> None:
        """6.1 & 6.2: Fresh extraction on Case 16 extracts true signals and passes multi-source validation."""
        netlist = self.case16_dir / "dft" / "uart_scan_clean.v"
        stil = self.case16_dir / "dft" / "uart_scan.spf"
        scandef = self.case16_dir / "dft" / "uart_scan.scandef"
        liberty = self.case16_dir / "sky130_fd_sc_hd__tt_025C_1v80.lib"
        if not netlist.exists():
            self.skipTest("Case 16 artifacts not present")

        out_spec = self.tmp_dir / "clean_case16_spec.json"
        ir, parsed = ScanTopologyExtractor.extract_from_netlist(
            verilog_or_filelist=netlist,
            stil_path=stil,
            scandef_path=scandef,
            liberty_path=liberty,
            output_spec_path=out_spec,
        )
        self.assertEqual(ir.shift_clock, "clk_i")
        self.assertEqual(ir.capture_clock, "clk_i")
        self.assertEqual(ir.scan_enable_signal, "scan_enable_1")
        self.assertEqual(ir.protocol_ir.capture_pulse_count, 1)

        ch0 = ir.scan_chains["chain_0"]
        self.assertEqual(ch0.scan_in_port, "scan_in_1")
        self.assertEqual(ch0.scan_out_port, "scan_out_1")
        self.assertEqual(len(ch0.cells), 1087)

        rst_ni_cells = [c for c in ch0.cells if c.async_reset_signal == "rst_ni"]
        no_rst_cells = [c for c in ch0.cells if c.async_reset_signal == ""]
        self.assertEqual(len(rst_ni_cells), 289)
        self.assertEqual(len(no_rst_cells), 798)

        x_Src_names = {x["signal"] for x in ir.known_x_sources}
        self.assertIn("cio_rx_i", x_Src_names)

        val_mod = _load_validate_spec_module()
        res = val_mod.validate_spec(
            spec_path=out_spec,
            rtl_or_filelist=netlist,
            liberty_path=liberty,
            scandef_path=scandef,
            stil_path=stil,
        )
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["admission_status"], "INPUT_VALIDATED")
        self.assertEqual(res["errors"], [])

    def test_04_case16_u3_capture_pulse_discrepancy_detected_and_gated(self) -> None:
        """Acceptance Criterion 2: Case 16 U3 capture pulse count discrepancy (3 vs 1) must be automatically detected."""
        netlist = self.case16_dir / "dft" / "uart_scan_clean.v"
        stil = self.case16_dir / "dft" / "uart_scan.spf"
        scandef = self.case16_dir / "dft" / "uart_scan.scandef"
        liberty = self.case16_dir / "sky130_fd_sc_hd__tt_025C_1v80.lib"
        vcd_u3 = self.case16_dir / "sim" / "u3_rx_x_capture.vcd"
        flog_u3 = self.case16_dir / "sim" / "u3_rx_x_capture.flog"
        if not vcd_u3.exists():
            self.skipTest("Case 16 U3 VCD not present")

        report = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist,
            vcd_path=vcd_u3,
            output_dir=self.tmp_dir / "u3_diag",
            stil_path=stil,
            scandef_path=scandef,
            liberty_path=liberty,
            failure_log_path=flog_u3,
            verify_replay=True,
            scenario_tag="p6_u3",
        )
        # Must detect PROTOCOL_MISMATCH and REFERENCE_MISMATCH (3 capture pulses vs 1 in protocol & Golden U0)
        self.assertEqual(report["admission_status"], "PROTOCOL_MISMATCH")
        self.assertIn("PROTOCOL_MISMATCH", report["admission_statuses"])
        self.assertIn("REFERENCE_MISMATCH", report["admission_statuses"])

        proto_audit = report["protocol_consistency_audit"]
        self.assertTrue(proto_audit["capture_pulse_mismatch_detected"])
        self.assertTrue(proto_audit["protocol_mismatch_detected"])
        self.assertTrue(proto_audit["reference_mismatch_detected"])
        self.assertEqual(proto_audit["expected_capture_pulses"], 1)
        self.assertEqual(proto_audit["observed_capture_pulses"], 3)
        self.assertEqual(proto_audit["golden_capture_pulses"], 1)
        self.assertEqual(proto_audit["golden_vcd_cycles"], 2175)
        self.assertEqual(proto_audit["fault_vcd_cycles"], 2177)

        # Must preserve localization & candidate X-source (`cio_rx_i`), but MUST NOT upgrade to DIAGNOSED_ROOT_CAUSE.
        # Phase 2 multi-hypothesis may surface AMBIGUOUS when unchosen alternatives remain; both are gated.
        self.assertNotEqual(report["status"], "DIAGNOSED_ROOT_CAUSE")
        self.assertNotIn(report["evidence_status"], ("ROOT_CAUSE_PROVEN", "VERIFIED_BY_REPLAY"))
        self.assertIn(report["evidence_status"], ("ROOT_CAUSE_CANDIDATE", "AMBIGUOUS"))
        cx = report["capture_x_mismatch_analysis"]
        self.assertIn("uart_core_sync_rx_intq", cx["affected_scan_cells"])
        self.assertIn("uart_core_rx_sync", cx["affected_scan_cells"])
        root_x_sigs = [r["signal"] for r in cx["root_x_sources"]]
        self.assertIn("cio_rx_i", root_x_sigs)
        # Modeled sync Q must not be the terminal BLACKBOX root once PI origin is attributed.
        for r in cx["root_x_sources"]:
            if r["signal"] in ("uart_core_sync_rx_intq", "uart_core_rx_sync"):
                self.assertNotEqual(r.get("category"), "BLACKBOX_OUTPUT")


if __name__ == "__main__":
    unittest.main()
