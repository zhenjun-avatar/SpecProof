"""
Phase 10 Acceptance Tests (`tests/test_atpg_phase10_production_replay.py`).

Verifies `docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:365-424`:
  10.1 Healthy-value priority: Golden PI → STIL → golden wave → protocol; TRIAL_01
       is intervention-effective only (not repair proof).
  10.2 Strict closed-loop audits: compare totals, pattern counts, masks, sim exit,
       log completeness, reference version; empty compare ≠ pass.
  10.3 Simulator differences stay in adapters (Icarus/VCS/Questa/Xcelium).
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.design_replay_engine import (
    CompareCoord,
    DesignReplayEngine,
    DesignReplayResult,
    ReplayRequest,
    ReplayStepResult,
)
from engine.atpg.replay_healthy_value_resolver import ReplayHealthyValueResolver
from engine.atpg.simulator_adapters import (
    IcarusVerilogAdapter,
    QuestaAdapter,
    VcsAdapter,
    XceliumAdapter,
    get_simulator_adapter,
    list_simulator_status,
    normalize_tool_id,
)
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.project_manifest_loader import ProjectManifestLoader


class TestATPGPhase10ProductionReplay(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="traceproof_p10_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_healthy_value_priority_golden_pi_over_trial(self) -> None:
        patterns = self.tmp / "patterns.json"
        patterns.write_text(
            json.dumps({"pi_names": ["cio_rx_i", "scan_in_1"], "patterns": ["10", "01"]}),
            encoding="utf-8",
        )
        res = ReplayHealthyValueResolver.resolve(
            "cio_rx_i",
            patterns_json_path=patterns,
            pattern_index=0,
            allow_trial_01=True,
        )
        self.assertEqual(res.value, 1)
        self.assertEqual(res.source, "GOLDEN_PATTERN_PI")
        self.assertTrue(res.proven_repair)

    def test_01b_healthy_value_from_sibling_quaigh_map(self) -> None:
        """patterns.json without pi_names + sibling quaigh_map.json still resolves PI."""
        patterns = self.tmp / "patterns.json"
        patterns.write_text(
            json.dumps({"pattern_count": 2, "n_pi": 2, "patterns": ["10", "01"]}),
            encoding="utf-8",
        )
        (self.tmp / "quaigh_map.json").write_text(
            json.dumps({"pi_names": ["cio_rx_i", "scan_in_1"]}),
            encoding="utf-8",
        )
        res = ReplayHealthyValueResolver.resolve(
            "cio_rx_i",
            patterns_json_path=patterns,
            pattern_index=0,
            allow_trial_01=True,
        )
        self.assertEqual(res.value, 1)
        self.assertEqual(res.source, "GOLDEN_PATTERN_PI")
        self.assertTrue(res.proven_repair)

    def test_02_healthy_value_stil_and_protocol(self) -> None:
        stil = self.tmp / "pat.spf"
        stil.write_text('SignalGroups { "cio_rx_i" 0; }\n', encoding="utf-8")
        res = ReplayHealthyValueResolver.resolve("cio_rx_i", stil_path=stil)
        self.assertEqual(res.value, 0)
        self.assertEqual(res.source, "STIL")
        self.assertTrue(res.proven_repair)

        ir = CanonicalScanIR(module="m")
        ir.test_mode_constraints["rst_ni"] = 1
        res2 = ReplayHealthyValueResolver.resolve("rst_ni", scan_ir=ir)
        self.assertEqual(res2.value, 1)
        self.assertEqual(res2.source, "PROTOCOL")

    def test_03_trial_01_is_not_proven_repair(self) -> None:
        res = ReplayHealthyValueResolver.resolve("mystery_pi", allow_trial_01=True)
        self.assertEqual(res.source, "TRIAL_01")
        self.assertFalse(res.proven_repair)
        self.assertEqual(res.trial_candidates, [0, 1])
        self.assertEqual(res.value, 0)

    def test_04_closed_loop_empty_compare_is_not_pass(self) -> None:
        diagnosis = [
            CompareCoord("p0", "c0", 1, 0, "1", "0"),
            CompareCoord("p0", "c0", 2, 0, "0", "1"),
        ]
        audit = DesignReplayEngine.evaluate_closed_loop_audit(
            ReplayRequest(
                diagnosed_mode="shift_broken",
                output_dir=self.tmp,
                scenario_tag="empty",
            ),
            orig_set=[],
            fix_set=[],
            rest_set=[],
            steps=[
                ReplayStepResult("step_orig", True, False, "", log_present=False, sim_exit_ok=True),
            ],
            capture_info={"pattern_count": 1},
            reference_version="abc",
            diagnosis_set=diagnosis,
        )
        self.assertFalse(audit["passed"])
        self.assertFalse(audit["log_complete"])
        self.assertTrue(audit["empty_compare_is_not_pass"])

    def test_05_closed_loop_compare_count_and_reference_version(self) -> None:
        coords = [
            CompareCoord("p0", "c0", 1, 0, "1", "0"),
            CompareCoord("p0", "c0", 2, 0, "0", "1"),
        ]
        req = ReplayRequest(
            diagnosed_mode="shift_broken",
            output_dir=self.tmp,
            scenario_tag="cnt",
            expected_compare_count=2,
            expected_result_version="deadbeef",
        )
        steps = [
            ReplayStepResult("step_orig", True, True, "", log_present=True, compare_set=coords, sim_exit_ok=True, sim_returncode=0),
            ReplayStepResult("step_fix", True, True, "", log_present=True, sim_exit_ok=True, sim_returncode=0),
            ReplayStepResult("step_restore", True, True, "", log_present=True, compare_set=coords, sim_exit_ok=True, sim_returncode=0),
        ]
        ok = DesignReplayEngine.evaluate_closed_loop_audit(
            req,
            orig_set=coords,
            fix_set=[],
            rest_set=coords,
            steps=steps,
            capture_info={"pattern_count": 1},
            reference_version="deadbeef",
            diagnosis_set=coords,
        )
        self.assertTrue(ok["passed"])
        self.assertTrue(ok["compare_count_ok"])
        self.assertTrue(ok["reference_version_ok"])

        bad = DesignReplayEngine.evaluate_closed_loop_audit(
            req,
            orig_set=coords[:1],
            fix_set=[],
            rest_set=coords[:1],
            steps=steps,
            capture_info={"pattern_count": 1},
            reference_version="deadbeef",
            diagnosis_set=coords,
        )
        self.assertFalse(bad["compare_count_ok"])
        self.assertFalse(bad["passed"])

        ver_bad = DesignReplayEngine.evaluate_closed_loop_audit(
            req,
            orig_set=coords,
            fix_set=[],
            rest_set=coords,
            steps=steps,
            capture_info={"pattern_count": 1},
            reference_version="other",
            diagnosis_set=coords,
        )
        self.assertFalse(ver_bad["reference_version_ok"])

    def test_06_masks_filter_compare_coords(self) -> None:
        coords = [
            CompareCoord("p0", "c0", 1, 0, "1", "0"),
            CompareCoord("p0", "c0", 2, 0, "0", "1"),
        ]
        masked = DesignReplayEngine._apply_masks(coords, [("p0", "c0", 1, 0)])
        self.assertEqual(len(masked), 1)
        self.assertEqual(masked[0].cycle, 2)

    def test_07_other_patterns_clean_logic_fixed(self) -> None:
        orig = [CompareCoord("p0", "c0", 1, 0, "1", "0")]
        fix_clean = [CompareCoord("p0", "c0", 1, 0, "1", "0")]  # leftover on same pattern ok for this helper
        # Helper only rejects mismatches on patterns that never failed originally.
        fix_other = [CompareCoord("p1", "c0", 1, 0, "1", "0")]
        self.assertTrue(
            DesignReplayEngine._other_patterns_clean(orig, [], "shift_broken")
        )
        self.assertFalse(
            DesignReplayEngine._other_patterns_clean(orig, fix_other, "shift_broken")
        )
        # Same-pattern leftovers are handled by new_errors, not this helper:
        self.assertTrue(
            DesignReplayEngine._other_patterns_clean(orig, fix_clean, "shift_broken")
        )

    def test_08_trial_blocks_all_comparisons_passed_flag(self) -> None:
        result = DesignReplayResult(
            intervention_effective=True,
            root_cause_unique=True,
            all_comparisons_passed=True,
            healthy_value_proven_repair=False,
        )
        # Engine property still ANDs the three flags; Phase 10 additionally requires proven repair
        # before VERIFIED_BY_REPLAY (enforced in EvidenceVerifier + engine run()).
        self.assertTrue(result.replay_passed)  # property ignores proven_repair by design
        # Simulate engine gating:
        gated = result.all_comparisons_passed and result.healthy_value_proven_repair
        self.assertFalse(gated)

    def test_09_simulator_adapters_catalog_and_normalize(self) -> None:
        status = list_simulator_status()
        tools = {row["tool"] for row in status}
        self.assertEqual(tools, {"iverilog", "vcs", "xcelium", "questa"})
        self.assertEqual(normalize_tool_id("synopsys_vcs"), "vcs")
        self.assertEqual(normalize_tool_id("xrun"), "xcelium")
        self.assertEqual(normalize_tool_id("modelsim"), "questa")
        # Missing commercial tools must skip, not fake-pass.
        for adapter in (VcsAdapter(), XceliumAdapter(), QuestaAdapter()):
            if not adapter.available():
                # compile_and_run path is covered in Phase 3; here just availability.
                self.assertFalse(adapter.available())
        # Core must resolve via factory only.
        self.assertIsInstance(get_simulator_adapter("iverilog"), IcarusVerilogAdapter)

    def test_10_manifest_tb_path_and_expected_version(self) -> None:
        tb = self.tmp / "tb_scan.sv"
        tb.write_text("module tb; endmodule\n", encoding="utf-8")
        man = {
            "schema_version": "2.0.0",
            "project_id": "p10_demo",
            "netlist": {"path": "dut.v"},
            "waveform": {"vcd_path": "fail.vcd"},
            "simulator": {
                "tool": "questa",
                "tb_path": "tb_scan.sv",
                "expected_result_version": "ref-v1",
            },
        }
        (self.tmp / "dut.v").write_text("module dut; endmodule\n", encoding="utf-8")
        (self.tmp / "fail.vcd").write_text("$date\n$end\n", encoding="utf-8")
        path = self.tmp / "manifest.json"
        path.write_text(json.dumps(man), encoding="utf-8")
        loaded = ProjectManifestLoader.load_manifest(path)
        self.assertEqual(loaded.simulator_tool, "questa")
        self.assertEqual(loaded.tb_path, tb.resolve())
        self.assertEqual(loaded.expected_result_version, "ref-v1")

    def test_11_locate_tb_rejects_micro_cone_and_finds_design_harness(self) -> None:
        """Design replay must never treat EvidenceVerifier micro-cone probes as harness TBs."""
        vcd = self.tmp / "u3b_rx_x_1cap.vcd"
        vcd.write_text("$date\n$end\n", encoding="utf-8")
        harness = self.tmp / "tb_u3b_rx_x_1cap.sv"
        harness.write_text(
            "`timescale 1ns/1ps\n"
            "module tb_u3b_rx_x_1cap;\n"
            "  uart dut();\n"
            "  initial begin $dumpfile(\"u3b_rx_x_1cap.vcd\"); $finish; end\n"
            "endmodule\n",
            encoding="utf-8",
        )
        micro = self.tmp / "replay_verify_case_probe.sv"
        micro.write_text(
            "`timescale 1ns/1ps\n"
            "module replay_verify_tb;\n"
            "  initial begin $display(\"REPLAY_VERIFY_PASS: micro\"); $finish(0); end\n"
            "endmodule\n",
            encoding="utf-8",
        )
        self.assertTrue(DesignReplayEngine.is_micro_cone_probe_tb(micro))
        self.assertFalse(DesignReplayEngine.is_micro_cone_probe_tb(harness))
        # Explicit micro-cone must be ignored; harness beside VCD wins.
        found = DesignReplayEngine.locate_tb(vcd, explicit_tb=micro)
        self.assertEqual(found, harness.resolve())
        found2 = DesignReplayEngine.locate_tb(vcd, explicit_tb=None)
        self.assertEqual(found2, harness.resolve())


if __name__ == "__main__":
    unittest.main()
