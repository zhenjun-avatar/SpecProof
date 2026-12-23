"""Headless agent runner: discovery, BYOM dialect slot, redaction, fail-closed intake."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "atpg_m1_minimal"

CUSTOM_REGEX = (
    r"MISMATCH_CUST\s*::\s*w#(?P<pattern_id>\S+)\s*::\s*"
    r"pin_so=(?P<channel>\S+)\s*::\s*s_idx=(?P<shift_cycle>-?\d+)\s*::\s*"
    r"ref_v=(?P<expected>[01LHXZ])\s*::\s*cur_v=(?P<simulated>[01LHXZ])"
)


class _MockLLMHandler(BaseHTTPRequestHandler):
    requests: List[Dict[str, Any]] = []

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw)
        self.requests.append(body)
        user = body["messages"][1]["content"]
        payload = json.loads(user)
        slot = payload.get("slot")
        if slot == "dialect":
            content = {
                "schema_version": "1.0.0",
                "catalog_id": "mock_runtime",
                "precedence_tier": "runtime",
                "profiles": [
                    {
                        "profile_id": "customer_vcs_custom_v1",
                        "vendor_family": "Custom",
                        "record_type": "scan_mismatch",
                        "coordinate_type": "PATTERN_SHIFT",
                        "cycle_index_base": 0,
                        "line_regex": CUSTOM_REGEX,
                    }
                ],
            }
        elif slot == "discovery":
            content = {}
            for item in payload.get("files") or []:
                name = item.get("name")
                suffix = item.get("suffix")
                if suffix in {".v", ".sv"}:
                    content["rtl"] = name
                elif suffix == ".vcd":
                    content["vcd"] = name
                elif suffix in {".flog", ".log"}:
                    content["flog"] = name
        else:
            content = {"shift_clock": "clk", "scan_enable_signal": "scan_en", "scan_enable_active_val": 1}
        resp = {
            "choices": [
                {"message": {"role": "assistant", "content": json.dumps(content)}}
            ]
        }
        data = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _start_mock_llm() -> ThreadingHTTPServer:
    _MockLLMHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockLLMHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _copy_fixture_dump(dest: Path, *, custom_flog: bool = False) -> None:
    (dest / "rtl").mkdir(parents=True)
    (dest / "sim").mkdir(parents=True)
    shutil.copy2(FIXTURE / "rtl" / "tiny_scan.v", dest / "rtl" / "tiny_scan.v")
    shutil.copy2(FIXTURE / "sim" / "empty.vcd", dest / "sim" / "fail.vcd")
    shutil.copy2(FIXTURE / "good_spec.json", dest / "atpg_scan_spec.json")
    if custom_flog:
        lines = [f"Chronologic VCS banner line {i}: compiling module..." for i in range(8)]
        lines.append("MISMATCH_CUST :: w#0 :: pin_so=so :: s_idx=1 :: ref_v=1 :: cur_v=0")
        (dest / "fail.flog").write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestHeadlessAgentRunner(unittest.TestCase):
    def test_cli_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "specproof_cli.py"), "agent-run", "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--dump-dir", proc.stdout)
        self.assertIn("--no-llm", proc.stdout)
        self.assertIn("--intake-only", proc.stdout)

    def test_discovery_classifies_fixture_dump(self) -> None:
        from engine.atpg.intake.dump_discover import classify_dump_dir

        with tempfile.TemporaryDirectory(prefix="agent_dump_") as td:
            dump = Path(td) / "dump"
            dump.mkdir()
            _copy_fixture_dump(dump)
            report = classify_dump_dir(dump)
            self.assertEqual(report["chosen"]["rtl"], "rtl/tiny_scan.v")
            self.assertEqual(report["chosen"]["vcd"], "sim/fail.vcd")
            self.assertEqual(report["missing_required"], [])

    def test_no_llm_intake_on_known_dump(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent_intake_") as td:
            dump = Path(td) / "dump"
            out = Path(td) / "out"
            dump.mkdir()
            _copy_fixture_dump(dump)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "specproof_cli.py"),
                    "agent-run",
                    "--dump-dir",
                    str(dump),
                    "-o",
                    str(out),
                    "--tag",
                    "fixture",
                    "--no-llm",
                    "--intake-only",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            bundle = json.loads((out / "bundle.json").read_text(encoding="utf-8"))
            self.assertTrue(Path(bundle["rtl"]).is_file())
            self.assertTrue(Path(bundle["vcd"]).is_file())
            self.assertTrue((out / "atpg_scan_spec.json").is_file())
            self.assertTrue((out / "admission.json").is_file())
            admission = json.loads((out / "admission.json").read_text(encoding="utf-8"))
            self.assertEqual(admission["status"], "PASS")
            self.assertFalse((out / "audit" / "llm_audit.jsonl").exists())

    def test_no_llm_full_run_writes_diagnosis_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent_full_") as td:
            dump = Path(td) / "dump"
            out = Path(td) / "out"
            dump.mkdir()
            _copy_fixture_dump(dump)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "specproof_cli.py"),
                    "agent-run",
                    "--dump-dir",
                    str(dump),
                    "-o",
                    str(out),
                    "--tag",
                    "full",
                    "--no-llm",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads((out / "agent_run_full.json").read_text(encoding="utf-8"))
            self.assertTrue(Path(report["diagnosis_report"]).is_file())
            self.assertTrue(report.get("status"))

    def test_empty_flog_does_not_require_llm(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent_empty_flog_") as td:
            dump = Path(td) / "dump"
            out = Path(td) / "out"
            dump.mkdir()
            _copy_fixture_dump(dump)
            (dump / "fail.flog").write_text("", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "specproof_cli.py"),
                    "agent-run",
                    "--dump-dir",
                    str(dump),
                    "-o",
                    str(out),
                    "--no-llm",
                    "--intake-only",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            sample = json.loads((out / "dialect_sample.json").read_text(encoding="utf-8"))
            self.assertEqual(sample["status"], "DIALECT_VERIFIED")

    def test_unknown_dialect_without_llm_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent_nolm_") as td:
            dump = Path(td) / "dump"
            out = Path(td) / "out"
            dump.mkdir()
            _copy_fixture_dump(dump, custom_flog=True)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "specproof_cli.py"),
                    "agent-run",
                    "--dump-dir",
                    str(dump),
                    "-o",
                    str(out),
                    "--no-llm",
                    "--intake-only",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            report = json.loads((out / "agent_run_agent_run.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "LLM_REQUIRED")

    def test_byom_dialect_slot_and_redaction_audit(self) -> None:
        server = _start_mock_llm()
        try:
            host, port = server.server_address[:2]
            with tempfile.TemporaryDirectory(prefix="agent_byom_") as td:
                dump = Path(td) / "dump"
                out = Path(td) / "out"
                dump.mkdir()
                _copy_fixture_dump(dump, custom_flog=True)
                env = os.environ.copy()
                env["SPECPROOF_LLM_BASE_URL"] = f"http://{host}:{port}"
                env["SPECPROOF_LLM_MODEL"] = "mock-json"
                env.pop("SPECPROOF_LLM_API_KEY", None)
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "specproof_cli.py"),
                        "agent-run",
                        "--dump-dir",
                        str(dump),
                        "-o",
                        str(out),
                        "--tag",
                        "byom",
                        "--intake-only",
                    ],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                sample = json.loads((out / "dialect_sample.json").read_text(encoding="utf-8"))
                self.assertEqual(sample["status"], "DIALECT_VERIFIED")
                audit = (out / "audit" / "llm_audit.jsonl").read_text(encoding="utf-8")
                self.assertIn('"slot": "dialect"', audit)
                self.assertNotIn("always @(posedge clk", audit)
                self.assertNotIn("q0 <= si", audit)
                self.assertTrue(_MockLLMHandler.requests)
                sent = json.dumps(_MockLLMHandler.requests)
                self.assertNotIn("always @(posedge clk", sent)
                self.assertNotIn("$enddefinitions", sent)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
