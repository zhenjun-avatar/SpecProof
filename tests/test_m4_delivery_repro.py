"""M4 subset: delivery IDs + report input hashes / reproduce command."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "atpg_m1_minimal"


class TestM4DeliveryRepro(unittest.TestCase):
    def test_rules_package_resolves(self) -> None:
        from engine.atpg.runtime_provenance import (
            engine_semver,
            load_ruleset_manifest,
            resolve_rules_dir,
            ruleset_hash,
            ruleset_version,
        )

        rules_dir = resolve_rules_dir()
        self.assertTrue((rules_dir / "runtime_policy.json").is_file())
        self.assertTrue((rules_dir / "RULESET_MANIFEST.json").is_file())
        man = load_ruleset_manifest()
        self.assertEqual(man.get("ruleset_id"), "specproof_rules_v1")
        self.assertEqual(ruleset_version(), "0.1.0")
        self.assertEqual(engine_semver(), "0.1.0")
        self.assertEqual(len(ruleset_hash()), 16)

    def test_input_hashes_and_reproduce_command(self) -> None:
        from engine.atpg.runtime_provenance import (
            build_atpg_reproduce_command,
            collect_input_hashes,
            stamp_report_provenance,
        )

        paths = {
            "rtl_or_filelist": FIXTURE / "rtl" / "tiny_scan.v",
            "vcd": FIXTURE / "sim" / "empty.vcd",
            "scan_spec": FIXTURE / "good_spec.json",
        }
        hashes = collect_input_hashes(paths)
        self.assertIn("rtl_or_filelist", hashes)
        self.assertIn("vcd", hashes)
        self.assertEqual(len(hashes["vcd"]), 64)

        cmd = build_atpg_reproduce_command(
            input_paths=paths,
            output_dir=FIXTURE / "out",
            scenario_tag="m4_smoke",
            mode="shift_broken",
        )
        self.assertIn("specproof atpg-diagnose", cmd)
        self.assertIn("--rtl", cmd)
        self.assertIn("--vcd", cmd)
        self.assertIn("--tag m4_smoke", cmd)
        self.assertIn("--mode shift_broken", cmd)

        rep = {
            "schema_version": "1.0.0",
            "status": "NO_FAILURE_DETECTED",
            "evidence_status": "NO_FAILURE_DETECTED",
            "diagnosed_mode": "shift_broken",
            "module": "tiny_scan",
            "failure_coordinates": {},
            "root_cause_summary": "m4",
            "evidence_verification": {},
            "remediation_actions": [],
        }
        stamp_report_provenance(rep, input_paths=paths, reproduce_command=cmd)
        prov = rep["specproof_provenance"]
        self.assertEqual(prov["ruleset_version"], "0.1.0")
        self.assertEqual(prov["input_hashes"]["vcd"], hashes["vcd"])
        self.assertEqual(prov["reproduce_command"], cmd)

    def test_artifact_writer_embeds_repro(self) -> None:
        from engine.atpg.report.artifact_writer import write_diagnosis_artifacts

        paths = {
            "rtl_or_filelist": FIXTURE / "rtl" / "tiny_scan.v",
            "vcd": FIXTURE / "sim" / "empty.vcd",
        }
        report = {
            "schema_version": "1.0.0",
            "status": "NO_FAILURE_DETECTED",
            "evidence_status": "NO_FAILURE_DETECTED",
            "diagnosed_mode": "shift_broken",
            "module": "tiny_scan",
            "failure_coordinates": {},
            "root_cause_summary": "m4 writer",
            "evidence_verification": {},
            "remediation_actions": [],
        }
        with tempfile.TemporaryDirectory(prefix="m4_art_") as td:
            out = Path(td)
            write_diagnosis_artifacts(
                out,
                "m4",
                report,
                input_paths=paths,
                reproduce_command="specproof atpg-diagnose --help",
            )
            data = json.loads((out / "atpg_diagnosis_m4.json").read_text(encoding="utf-8"))
            prov = data["specproof_provenance"]
            self.assertIn("input_hashes", prov)
            self.assertEqual(prov["reproduce_command"], "specproof atpg-diagnose --help")
            md = (out / "atpg_diagnosis_m4.md").read_text(encoding="utf-8")
            self.assertIn("Reproduce", md)

    def test_build_delivery_script_prints_ids(self) -> None:
        import subprocess
        import sys

        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "build_delivery.py")],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        info = json.loads(proc.stdout)
        self.assertEqual(info["engine_semver"], "0.1.0")
        self.assertEqual(info["ruleset_version"], "0.1.0")
        self.assertTrue(info["ruleset_hash"])


if __name__ == "__main__":
    unittest.main()
