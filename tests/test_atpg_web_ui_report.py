"""
Tests for SpecProof ATPG Self-Contained Web UI Report & Interactive VCD Waveform Viewer
(`engine/atpg/report/html_report.py`).
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from dft_weaver.exporter import DFTWeaverEngine
from dft_weaver.ir import DFTWeaverRecipe, HardwareMutationSpec, OCCControllerConfig
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.report.html_report import extract_vcd_waveform_for_ui
from pattern_forge.verifier import PatternForgeEngine


class TestATPGWebUIReport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_root = Path(
            tempfile.mkdtemp(prefix="_tmp_web_ui_", dir=ROOT / "artifacts")
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp_root, ignore_errors=True)

    def test_01_extract_vcd_waveform_for_ui_transitions_and_priority(self) -> None:
        vcd = self._tmp_root / "mini.vcd"
        vcd.write_text(
            "$timescale 1ns $end\n"
            "$scope module tb $end\n"
            "$scope module dut $end\n"
            "$var wire 1 ! clk_i $end\n"
            "$var wire 1 \" occ_clk_out $end\n"
            "$var reg 4 # bus_q [3:0] $end\n"
            "$upscope $end\n"
            "$upscope $end\n"
            "$enddefinitions $end\n"
            "#0\n0!\n0\"\nb0000 #\n"
            "#10\n1!\nx\"\nb1010 #\n"
            "#20\n0!\n0\"\nb1111 #\n",
            encoding="utf-8",
        )
        wf = extract_vcd_waveform_for_ui(
            vcd,
            priority_signals=["occ_clk_out", "clk_i"],
            highlighted_signals={"occ_clk_out"},
        )
        self.assertTrue(wf["available"])
        self.assertEqual(wf["timescale"], "1ns")
        self.assertEqual(wf["end_time"], 20)
        self.assertEqual(wf["signals"][0]["name"], "occ_clk_out")
        self.assertTrue(wf["signals"][0]["highlighted"])
        self.assertEqual(wf["signals"][0]["transitions"], [[0, "0"], [10, "X"], [20, "0"]])
        bus = next(s for s in wf["signals"] if s["name"] == "bus_q")
        self.assertEqual(bus["width"], 4)
        self.assertEqual(bus["transitions"][-1], [20, "1111"])

    def test_02_end_to_end_atpg_diagnosis_emits_html_with_orig_and_replay_fix_waveforms(self) -> None:
        work = self._tmp_root / "e2e_occ_ui"
        occ_spec = OCCControllerConfig(
            occ_id="occ_fsm",
            clock_domain="clk_i",
            fast_clock_pin="pll_fast_clk",
            slow_clock_pin="clk_i",
            scan_enable_pin="scan_enable_1",
            clock_out_net="occ_clk_out",
            expected_capture_pulses=1,
            condition_signals=["pll_lock_i"],
            use_stateful_fsm=True,
        )
        recipe = DFTWeaverRecipe(
            module_name="web_ui_occ_dut",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            occ_controllers=[occ_spec],
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_occ_ui",
                    kind="OCC_PULSE_TRUNCATION",
                    target_occ_id="occ_fsm",
                )
            ],
        )
        handoff = DFTWeaverEngine.weave_and_export(recipe, work / "handoff")
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=work / "sim",
        )
        diag = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=handoff.netlist_path,
            vcd_path=forge.vcd_path,
            output_dir=work / "diag",
            scan_spec_json=handoff.scan_spec_path,
            stil_path=forge.stil_path,
            failure_log_path=forge.flog_path,
            design_tb_path=forge.tb_path,
            verify_replay=True,
            scenario_tag="occ_ui_e2e",
        )
        self.assertEqual(diag.get("evidence_grade_level"), 5)
        html_p = Path(str(diag.get("html_report_path") or ""))
        self.assertTrue(html_p.exists(), "atpg_diagnosis_*.html was not generated")

        html_txt = html_p.read_text(encoding="utf-8")
        # Offline zero-CDN check
        self.assertNotIn("https://", html_txt)
        self.assertNotIn("http://", html_txt)
        self.assertIn("canvas id=\"waveCanvas\"", html_txt)

        # Extract embedded DATA JSON and verify both original & replay-fix waveforms are populated
        m = re.search(r"const DATA = (\{.*?\});\n", html_txt, flags=re.S)
        self.assertIsNotNone(m, "Embedded DATA JSON not found in HTML")
        data = json.loads(m.group(1))
        self.assertEqual(data["evidence_grade_level"], 5)
        self.assertTrue(data["waveforms"]["orig"]["available"])
        self.assertGreater(len(data["waveforms"]["orig"]["signals"]), 0)
        self.assertTrue(data["waveforms"]["fix"]["available"])
        self.assertTrue(
            any(s["name"] == "occ_clk_out" and s["highlighted"] for s in data["waveforms"]["orig"]["signals"])
        )
        fg = data.get("fix_guidance") or {}
        self.assertIn("occ_clk_out", fg.get("title", ""))
        self.assertGreaterEqual(len(fg.get("steps") or []), 2)
        self.assertIn("force", fg.get("verified_fix_snippet", ""))
        rtl_p = fg.get("rtl_patch") or {}
        self.assertTrue(rtl_p.get("available"), rtl_p)
        self.assertEqual(rtl_p.get("target_net"), "occ_clk_out")
        self.assertIsInstance(rtl_p.get("line"), int)
        self.assertIn("-  assign occ_clk_out", rtl_p.get("unified_diff", ""))
        self.assertIn("+  assign occ_clk_out", rtl_p.get("unified_diff", ""))
        self.assertIn("pll_fast_clk", rtl_p.get("after_line", ""))


if __name__ == "__main__":
    unittest.main()
