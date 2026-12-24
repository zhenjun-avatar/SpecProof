"""M1: Skill / CLI command smoke — catch arg drift (--spec vs --scan-spec, --bundle)."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / ".agents" / "skills"
DEBUG_SKILL = SKILL_ROOT / "specproof-atpg-debug"
ONBOARD_SKILL = SKILL_ROOT / "traceproof-atpg-onboard"
VALIDATE = DEBUG_SKILL / "scripts" / "validate_atpg_specs.py"
SAMPLE = DEBUG_SKILL / "scripts" / "sample_unknown_dialect.py"
FIXTURE = ROOT / "tests" / "fixtures" / "atpg_m1_minimal"
MIRROR_ROOTS = (
    ROOT / ".cursor" / "skills",
    ROOT / ".claude" / "skills",
)
SKILL_NAMES = ("specproof-atpg-debug", "traceproof-atpg-onboard")


def _skill_files(skill_dir: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        files[path.relative_to(skill_dir).as_posix()] = path.read_bytes()
    return files


class TestM1SkillSmoke(unittest.TestCase):
    def test_validate_script_accepts_spec_flag(self) -> None:
        self.assertTrue(VALIDATE.exists())
        proc = subprocess.run(
            [sys.executable, str(VALIDATE), "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--spec", proc.stdout)
        self.assertNotIn("--scan-spec", proc.stdout)

    def test_sample_dialect_help(self) -> None:
        self.assertTrue(SAMPLE.exists())
        proc = subprocess.run(
            [sys.executable, str(SAMPLE), "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--flog", proc.stdout)

    def test_cli_atpg_diagnose_accepts_bundle(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "specproof_cli.py"), "atpg-diagnose", "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--bundle", proc.stdout)

    def test_debug_and_onboard_skills_exist(self) -> None:
        debug = DEBUG_SKILL / "SKILL.md"
        onboard = ONBOARD_SKILL / "SKILL.md"
        self.assertTrue(debug.exists())
        self.assertTrue(onboard.exists())
        dbg = debug.read_text(encoding="utf-8")
        self.assertNotIn("traceproof-atpg-onboard", dbg)
        self.assertNotIn("Cross-IP", dbg)
        self.assertNotIn("Case20", dbg)
        self.assertNotIn("engine/atpg/", dbg)
        self.assertIn("--bundle", dbg)
        self.assertNotIn("run_ip_gate_through_u0", dbg)
        self.assertIn("specproof-sample-dialect", dbg)
        self.assertIn("specproof-install-agent-skill --check", dbg)
        self.assertIn("scripts/*.py", dbg)
        self.assertTrue((DEBUG_SKILL / "VERSION").is_file())
        onb = onboard.read_text(encoding="utf-8")
        self.assertIn("run_xip_declared_flow", onb)
        self.assertIn("qualification/", onb)

    def test_skill_mirrors_match_canonical_tree(self) -> None:
        for name in SKILL_NAMES:
            canonical = _skill_files(SKILL_ROOT / name)
            self.assertTrue(canonical, name)
            for mirror_root in MIRROR_ROOTS:
                mirrored = _skill_files(mirror_root / name)
                self.assertEqual(mirrored, canonical, f"{mirror_root / name} drifted from .agents/skills/{name}")

    def test_fixture_bundle_loads(self) -> None:
        from engine.atpg.io.diagnosis_bundle import load_diagnosis_bundle

        b = load_diagnosis_bundle(FIXTURE / "bundle.json")
        self.assertEqual(b.bundle_id, "atpg_m1_minimal")
        self.assertTrue(b.rtl_or_filelist.exists())
        self.assertTrue(b.vcd_path.exists())

    def test_sample_dialect_deep_suspicious_and_custom_synthesis_loop(self) -> None:
        import json
        import tempfile

        with tempfile.TemporaryDirectory(prefix="skill_dialect_") as td:
            tdir = Path(td)
            flog = tdir / "vcs_customer.log"
            # 20 banner lines so default --sample-lines=12 would miss the mismatch without suspicious scan
            banner = [f"Chronologic VCS banner line {i}: compiling module..." for i in range(20)]
            banner.append("MISMATCH_CUST :: w#0 :: pin_so=so :: s_idx=1 :: ref_v=1 :: cur_v=0")
            flog.write_text("\n".join(banner) + "\n", encoding="utf-8")

            # Step 0 first pass: builtin dialects do not match custom format -> DIALECT_NEEDS_REFINEMENT
            p1 = subprocess.run(
                [
                    sys.executable,
                    str(SAMPLE),
                    "--flog",
                    str(flog),
                    "--scan-spec",
                    str(FIXTURE / "good_spec.json"),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(p1.returncode, 1)
            out1 = json.loads(p1.stdout)
            self.assertEqual(out1["status"], "DIALECT_NEEDS_REFINEMENT")
            self.assertEqual(len(out1["suspicious_sample_lines"]), 1)
            self.assertIn("MISMATCH_CUST :: w#0", out1["suspicious_sample_lines"][0]["text"])

            # Agent synthesizes custom dialect profile from suspicious_sample_lines
            custom_dialect = tdir / "custom_dialect.json"
            custom_dialect.write_text(
                json.dumps(
                    {
                        "profiles": [
                            {
                                "profile_id": "customer_vcs_custom_v1",
                                "vendor_family": "Custom",
                                "record_type": "scan_mismatch",
                                "coordinate_type": "PATTERN_SHIFT",
                                "cycle_index_base": 0,
                                "line_regex": (
                                    r"MISMATCH_CUST\s*::\s*w#(?P<pattern_id>\S+)\s*::\s*"
                                    r"pin_so=(?P<channel>\S+)\s*::\s*s_idx=(?P<shift_cycle>-?\d+)\s*::\s*"
                                    r"ref_v=(?P<expected>[01LHXZ])\s*::\s*cur_v=(?P<simulated>[01LHXZ])"
                                ),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            # Step 0 second pass with synthesized profile -> DIALECT_VERIFIED + mapped to cell 0
            p2 = subprocess.run(
                [
                    sys.executable,
                    str(SAMPLE),
                    "--flog",
                    str(flog),
                    "--scan-spec",
                    str(FIXTURE / "good_spec.json"),
                    "--dialect-profile",
                    str(custom_dialect),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            out2 = json.loads(p2.stdout)
            self.assertEqual(out2["status"], "DIALECT_VERIFIED")
            self.assertEqual(out2["dialect_validation"]["profile_id"], "customer_vcs_custom_v1")
            self.assertEqual(out2["dialect_validation"]["matched_records"], 1)
            self.assertEqual(out2["static_inverse_mappings"][0]["mapped_cell_index"], 0)

            # Step 2 validate_atpg_specs.py also honors --flog and --dialect-profile in IC5
            p3 = subprocess.run(
                [
                    sys.executable,
                    str(VALIDATE),
                    "--rtl",
                    str(FIXTURE / "rtl" / "tiny_scan.v"),
                    "--spec",
                    str(FIXTURE / "good_spec.json"),
                    "--flog",
                    str(flog),
                    "--dialect-profile",
                    str(custom_dialect),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            out3 = json.loads(p3.stdout)
            self.assertEqual(out3["status"], "PASS")
            ic5 = [
                c
                for c in out3["input_consistency"]["checks"]
                if c["check_id"] == "IC5_FLOG_VS_SCANOUT_COORDINATES"
            ][0]
            self.assertIn("flog_records=1", ic5["detail"])

    def test_bundle_supports_fsdb_tcd_and_hierarchy_prefix(self) -> None:
        import json
        import tempfile
        from engine.atpg.io.diagnosis_bundle import load_diagnosis_bundle
        from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer

        with tempfile.TemporaryDirectory(prefix="skill_bundle_") as td:
            tdir = Path(td)
            fsdb = tdir / "wave.fsdb"
            fsdb.write_text("dummy_fsdb", encoding="utf-8")
            tcd = tdir / "cells.tcd"
            tcd.write_text('scan_cell(0, "ch0", "u0/ff0", "q0", "+", "clk");\n', encoding="utf-8")
            bpath = tdir / "bundle_fsdb.json"
            bpath.write_text(
                json.dumps(
                    {
                        "bundle_id": "tessent_fsdb_intake",
                        "rtl": str(FIXTURE / "rtl" / "tiny_scan.v"),
                        "fsdb": str(fsdb),
                        "tcd": str(tcd),
                        "tb_hierarchy_prefix": "top_tb.u_soc.u_dut",
                    }
                ),
                encoding="utf-8",
            )
            b = load_diagnosis_bundle(bpath)
            self.assertEqual(b.bundle_id, "tessent_fsdb_intake")
            self.assertEqual(b.fsdb_path, fsdb.resolve())
            self.assertEqual(b.tcd, tcd.resolve())
            self.assertEqual(b.tb_hierarchy_prefix, "top_tb.u_soc.u_dut")

            _, _, metrics = OnDemandWaveSlicer.stream_vcd_window_for_coi(
                vcd_path=FIXTURE / "sim" / "empty.vcd",
                coi_whitelist={"clk", "scan_en"},
                tb_hierarchy_prefix=b.tb_hierarchy_prefix,
            )
            self.assertIn("-s /top_tb/u_soc/u_dut/clk", metrics.fsdb_extract_cmd)
            self.assertNotIn("/tb/dut/", metrics.fsdb_extract_cmd)


if __name__ == "__main__":
    unittest.main()
