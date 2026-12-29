"""
End-to-End Tests for `specproof debug <dump_dir>` (`engine/atpg/debug_entrypoint.py` & `specproof_cli.py`):
  1. Zero-flag one-directory run on a bare dump (auto-separates DUT vs TB, reaches L5, emits Web UI + RTL diff)
  2. BYOM CEGAR self-correction on an unregistered wild customer flog dialect (`pipe_table`)
  3. Optional `specproof.yaml` override inside `dump_dir`
  4. Fail-Closed `INPUT_INVALID` when required waveform is missing
  5. CLI subprocess `python specproof_cli.py debug <dump_dir> -o <out>`
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from bug_arena.byom_live_arena import InductiveHeuristicBYOMProposer
from bug_arena.commercial_corpus import rewrite_flog_to_wild_family
from dft_weaver.exporter import DFTWeaverEngine
from dft_weaver.ir import DFTWeaverRecipe, HardwareMutationSpec, OCCControllerConfig
from engine.atpg.debug_entrypoint import run_debug_directory, run_debug_inputs
from pattern_forge.verifier import PatternForgeEngine


class TestSpecProofDebugEntrypoint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_root = Path(
            tempfile.mkdtemp(prefix="_tmp_dbg_entry_", dir=ROOT / "artifacts")
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp_root, ignore_errors=True)

    def _build_bare_occ_dump(self, name: str, *, include_spec: bool = False) -> Path:
        build = self._tmp_root / f"_build_{name}"
        occ = OCCControllerConfig(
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
            module_name=f"dbg_{name}_dut",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            occ_controllers=[occ],
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_occ",
                    kind="OCC_PULSE_TRUNCATION",
                    target_occ_id="occ_fsm",
                )
            ],
        )
        handoff = DFTWeaverEngine.weave_and_export(recipe, build / "handoff")
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=build / "sim",
        )
        dump_dir = self._tmp_root / name
        dump_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(handoff.netlist_path, dump_dir / handoff.netlist_path.name)
        shutil.copy2(handoff.scandef_path, dump_dir / handoff.scandef_path.name)
        shutil.copy2(forge.stil_path, dump_dir / forge.stil_path.name)
        shutil.copy2(forge.vcd_path, dump_dir / forge.vcd_path.name)
        shutil.copy2(forge.flog_path, dump_dir / forge.flog_path.name)
        shutil.copy2(forge.tb_path, dump_dir / forge.tb_path.name)
        if include_spec:
            shutil.copy2(handoff.scan_spec_path, dump_dir / handoff.scan_spec_path.name)
        shutil.rmtree(build, ignore_errors=True)
        return dump_dir

    def test_01_one_directory_zero_flag_l5_and_web_ui(self) -> None:
        dump_dir = self._build_bare_occ_dump("one_dir_l5", include_spec=True)
        before_files = sorted(p.name for p in dump_dir.iterdir())
        out_dir = self._tmp_root / "out_01"

        rep = run_debug_directory(dump_dir, out_dir=out_dir, verify_replay=True)
        self.assertEqual(rep.get("evidence_grade_level"), 5, rep.get("root_cause_summary"))
        self.assertEqual(rep.get("status"), "DIAGNOSED_ROOT_CAUSE")
        self.assertTrue(Path(str(rep.get("html_report_path") or "")).exists())
        # Verify dump_dir remained strictly read-only
        self.assertEqual(sorted(p.name for p in dump_dir.iterdir()), before_files)
        # Verify DUT vs TB separation
        disc = (rep.get("debug_entrypoint") or {}).get("discovered_inputs") or {}
        self.assertIn("dbg_one_dir_l5_dut.v", disc.get("rtl", ""))
        self.assertIn("tb_", disc.get("tb", ""))

    def test_02_byom_cegar_self_correction_on_wild_flog(self) -> None:
        dump_dir = self._build_bare_occ_dump("byom_wild", include_spec=False)
        flog_p = next(dump_dir.glob("*.flog"))
        cnt = rewrite_flog_to_wild_family(flog_p, "pipe_table")
        self.assertGreater(cnt, 0)

        rep = run_debug_directory(
            dump_dir,
            out_dir=self._tmp_root / "out_02",
            use_byom=True,
            byom_adapter=InductiveHeuristicBYOMProposer(),
            verify_replay=False,
        )
        self.assertEqual(rep.get("admission_status"), "INPUT_VALIDATED", rep.get("root_cause_summary"))
        self.assertGreaterEqual((rep.get("debug_entrypoint") or {}).get("cegar_rounds_run", 0), 1)
        self.assertTrue(Path(str(rep.get("html_report_path") or "")).exists())

    def test_03_specproof_yaml_override_honored(self) -> None:
        dump_dir = self._build_bare_occ_dump("yaml_cfg", include_spec=True)
        (dump_dir / "specproof.yaml").write_text(
            "verify_replay: true\n"
            "tag: custom_yaml_tag\n",
            encoding="utf-8",
        )
        out_dir = self._tmp_root / "out_03"
        rep = run_debug_directory(dump_dir, out_dir=out_dir)
        self.assertTrue((rep.get("debug_entrypoint") or {}).get("config_used"))
        self.assertEqual(rep.get("evidence_grade_level"), 5)
        self.assertTrue((out_dir / "atpg_diagnosis_custom_yaml_tag.html").exists())

    def test_04_missing_vcd_fails_closed_cleanly(self) -> None:
        dump_dir = self._tmp_root / "corrupt_no_vcd"
        dump_dir.mkdir(parents=True, exist_ok=True)
        (dump_dir / "tiny.v").write_text("module tiny(input clk, output q); endmodule\n", encoding="utf-8")
        rep = run_debug_directory(dump_dir, out_dir=self._tmp_root / "out_04")
        self.assertEqual(rep.get("status"), "INPUT_INVALID")
        self.assertEqual(rep.get("evidence_grade_level"), 0)
        self.assertTrue(any("waveform" in m for m in rep.get("missing_required_inputs") or []))

    def test_05_cli_debug_subcommand_end_to_end(self) -> None:
        dump_dir = self._build_bare_occ_dump("cli_sub", include_spec=True)
        out_dir = self._tmp_root / "out_05"
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "specproof_cli.py"),
                "debug",
                str(dump_dir),
                "-o",
                str(out_dir),
                "--verify-replay",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("[SpecProof debug]", proc.stdout)
        self.assertIn("[Web UI Report]", proc.stdout)
        self.assertIn("Grade=L5", proc.stdout)

    def _split_into_scattered_dirs(self, name: str) -> dict[str, Path]:
        full = self._build_bare_occ_dump(f"{name}_src", include_spec=True)
        root = self._tmp_root / f"scattered_{name}"
        d_rtl = root / "pnr_netlist"
        d_dft = root / "dft_patterns"
        d_sim = root / "sim_scratch"
        d_tb = root / "tb_env"
        for d in (d_rtl, d_dft, d_sim, d_tb):
            d.mkdir(parents=True, exist_ok=True)
        for p in full.iterdir():
            if p.name.startswith("tb_"):
                shutil.copy2(p, d_tb / p.name)
            elif p.suffix == ".v":
                shutil.copy2(p, d_rtl / p.name)
            elif p.suffix in (".spf", ".scandef", ".json"):
                shutil.copy2(p, d_dft / p.name)
            elif p.suffix in (".vcd", ".flog"):
                shutil.copy2(p, d_sim / p.name)
        shutil.rmtree(full, ignore_errors=True)
        return {"rtl": d_rtl, "dft": d_dft, "sim": d_sim, "tb": d_tb, "root": root}

    def test_06_scattered_multiple_directories_zero_copy_l5(self) -> None:
        dirs = self._split_into_scattered_dirs("multi_dir")
        rep = run_debug_inputs(
            [dirs["rtl"], dirs["dft"], dirs["sim"], dirs["tb"]],
            out_dir=self._tmp_root / "out_06",
            verify_replay=True,
        )
        self.assertEqual(rep.get("evidence_grade_level"), 5, rep.get("root_cause_summary"))
        self.assertEqual(rep.get("status"), "DIAGNOSED_ROOT_CAUSE")
        self.assertTrue(Path(str(rep.get("html_report_path") or "")).exists())

    def test_07_mixed_directory_and_explicit_file_disambiguation(self) -> None:
        dirs = self._split_into_scattered_dirs("disambig")
        # Plant a decoy VCD that sorts alphabetically BEFORE the real VCD
        real_vcd = next(dirs["sim"].glob("*.vcd"))
        (dirs["sim"] / "aaa_decoy.vcd").write_text("$timescale 1ns $end\n$enddefinitions $end\n#0\n", encoding="utf-8")

        # Passing the real VCD explicitly alongside the scattered directories must override the decoy!
        rep = run_debug_inputs(
            [dirs["rtl"], dirs["dft"], dirs["sim"], real_vcd, dirs["tb"]],
            out_dir=self._tmp_root / "out_07",
            verify_replay=True,
        )
        self.assertEqual(rep.get("evidence_grade_level"), 5, rep.get("root_cause_summary"))
        self.assertEqual((rep.get("debug_entrypoint") or {}).get("ambiguous_candidates"), {})
        disc = (rep.get("debug_entrypoint") or {}).get("discovered_inputs") or {}
        self.assertEqual(Path(disc["vcd"]).resolve(), real_vcd.resolve())

    def test_08_direct_specproof_yaml_with_scattered_inputs_cli(self) -> None:
        dirs = self._split_into_scattered_dirs("yaml_cli")
        yaml_p = dirs["root"] / "specproof.yaml"
        yaml_p.write_text(
            "inputs:\n"
            f"  - {dirs['rtl'].name}\n"
            f"  - {dirs['dft'].name}\n"
            f"  - {dirs['sim'].name}\n"
            f"  - {dirs['tb'].name}\n"
            "verify_replay: true\n"
            "tag: scattered_yaml_l5\n",
            encoding="utf-8",
        )
        out_dir = self._tmp_root / "out_08"
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "specproof_cli.py"),
                "debug",
                str(yaml_p),
                "-o",
                str(out_dir),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("Grade=L5", proc.stdout)
        self.assertTrue((out_dir / "atpg_diagnosis_scattered_yaml_l5.html").exists())


if __name__ == "__main__":
    unittest.main()
