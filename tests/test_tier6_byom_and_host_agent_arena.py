"""
End-to-end verification for the Reliable, Anti-Tautology Tier 6 Evaluation Suite:
  1. Shared Commercial Corpus + Unsolvable Corrupt Trap + External Plugin Auto-Discovery
  2. Bidirectional IP Pseudonymization + 5 Distinct Wild Log Families (Zero Shared Constants)
  3. Tier 6A Multi-Round CEGAR (`max_rounds=4`):
     - `InductiveHeuristicBYOMProposer` (pass@1 = 100%, 0 false accepts on corrupt sample)
     - `FlakyMultiRoundBYOMProposer` (fails R1 BAD_REGEX -> fails R2 PARTIAL_FLOG_MATCH -> converges R3!)
     - `OpenAICompatibleBYOMAdapter` (HTTP JSON + IP sanitization + runtime induction)
     - `HallucinatingBYOMProposer` (0% convergence, 100% Fail-Closed blocked)
  4. Tier 6B Host-Agent Acceptance Grader + 8-Mutant Oracle Mutation Gate (100% mutant kill rate)
  5. One-Command CLI (`scripts/run_tier6_live_eval.py --mode offline`)
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from bug_arena.byom_live_arena import (
    CounterexampleSanitizer,
    FlakyMultiRoundBYOMProposer,
    HallucinatingBYOMProposer,
    InductiveHeuristicBYOMProposer,
    LiveBYOMTier6Runner,
    OpenAICompatibleBYOMAdapter,
    induce_regex_from_sample_lines,
)
from bug_arena.commercial_corpus import (
    WILD_LOG_FAMILIES,
    CommercialCorpusRegistry,
    rewrite_flog_to_wild_family,
)
from bug_arena.host_agent_acceptance import (
    HostAgentAcceptanceHarness,
    HostAgentGraderMutationGate,
)
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestTier6BYOMAndHostAgentArena(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_root = Path(
            tempfile.mkdtemp(prefix="_tmp_tier6_arena_", dir=ROOT / "artifacts")
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp_root, ignore_errors=True)

    # ------------------------------------------------------------------
    # 1. Commercial Corpus + Corrupt Unsolvable Trap + External Discovery
    # ------------------------------------------------------------------
    def test_01_commercial_corpus_unsolvable_and_external_discovery(self) -> None:
        specs = CommercialCorpusRegistry.list_specs(include_unsolvable=True)
        self.assertEqual(len(specs), 4)
        for spec in specs:
            sample = CommercialCorpusRegistry.materialize_sample(
                spec.sample_id, self._tmp_root / "corpus"
            )
            raw_names = {p.name for p in sample.raw_dump_dir.iterdir() if p.is_file()}
            self.assertNotIn("atpg_scan_spec.json", raw_names)
            self.assertNotIn("ground_truth.json", raw_names)
            if spec.corrupt_drop_vcd:
                self.assertFalse(any(n.endswith(".vcd") for n in raw_names))
            else:
                self.assertTrue(any(n.endswith(".vcd") for n in raw_names))

        # External plugin auto-discovery (`<root>/<split>/<vendor>/<case_id>/`)
        ext_root = self._tmp_root / "ext_corpus"
        ext_case = ext_root / "holdout" / "ThirdParty_EDA" / "ext_sample_01"
        src = CommercialCorpusRegistry.materialize_sample("tmax_vcs_occ_burst", self._tmp_root / "src")
        shutil.copytree(src.raw_dump_dir, ext_case / "raw_dump")
        shutil.copytree(src.truth_dir, ext_case / "truth")

        discovered = CommercialCorpusRegistry.discover_external_corpus(ext_root)
        self.assertEqual(len(discovered), 1)
        self.assertEqual(discovered[0].vendor_stack, "ThirdParty_EDA")

    # ------------------------------------------------------------------
    # 2. Bidirectional IP Sanitizer + All 5 Distinct Wild Log Families
    # ------------------------------------------------------------------
    def test_02_ip_sanitizer_and_five_wild_log_families(self) -> None:
        san = CounterexampleSanitizer()
        raw_ces = [
            {
                "kind": "OCC_HALLUCINATED_NET",
                "occ_id": "u_secret_soc_occ",
                "field": "slow_clock_pin",
                "bad_net": "secret_clk_TYPO",
                "nearest_netlist_candidates": ["secret_clk_i", "secret_pll_clk"],
            },
            {
                "kind": "UNMATCHED_FLOG_DIALECT",
                "flog_path": "C:/confidential/chip_a/fail.flog",
                "sample_lines": ["FAIL;p0;C0;1;H;L;0x00"],
            },
        ]
        sanitized = san.sanitize_counterexamples(raw_ces)
        blob = json.dumps(sanitized)
        self.assertNotIn("secret_clk", blob)
        self.assertNotIn("u_secret_soc_occ", blob)
        self.assertNotIn("confidential", blob)

        restored = san.restore_spec_patches(
            [
                {
                    "occ_id": sanitized[0]["occ_id"],
                    "field": "slow_clock_pin",
                    "replacement": sanitized[0]["nearest_netlist_candidates"][0],
                }
            ]
        )
        self.assertEqual(restored[0]["occ_id"], "u_secret_soc_occ")
        self.assertEqual(restored[0]["replacement"], "secret_clk_i")

        # Verify all 5 wild log families are truly unregistered by built-in parsers
        # AND cleanly induced from raw sample_lines without any shared regex constant
        base_flog = self._tmp_root / "base.flog"
        base_flog.write_text(
            "pattern pat_0 chain C0 shift_cycle 0 expected H got L\n"
            "pattern pat_1 chain C1 shift_cycle 3 expected L got H\n",
            encoding="utf-8",
        )
        for fam in WILD_LOG_FAMILIES:
            fam_p = self._tmp_root / f"wild_{fam}.flog"
            shutil.copy2(base_flog, fam_p)
            cnt = rewrite_flog_to_wild_family(fam_p, fam)
            self.assertEqual(cnt, 2)
            # Built-in parser must NOT recognize the wild family
            self.assertEqual(len(ATPGFormatAdapters.parse_failure_log(fam_p)), 0, f"Family {fam} leaked into built-in parser!")
            # Runtime inductor must synthesize a valid regex matching 100% of lines
            lines = [ln.strip() for ln in fam_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            rx = re.compile(induce_regex_from_sample_lines(lines))
            for ln in lines:
                m = rx.search(ln)
                self.assertIsNotNone(m, f"Induced regex failed on {fam}: {ln}")
                self.assertIn("pattern_id", m.groupdict())
                self.assertIn("shift_cycle", m.groupdict())

    # ------------------------------------------------------------------
    # 3. Tier 6A: True Multi-Round CEGAR + Failure Taxonomy + Corrupt Refusal
    # ------------------------------------------------------------------
    def test_03_tier6a_multi_round_cegar_flaky_recovery_and_corrupt_refusal(self) -> None:
        seen_prompts: list[str] = []

        def fake_openai_urlopen(req, timeout=60.0):  # type: ignore[no-untyped-def]
            body = json.loads(req.data.decode("utf-8"))
            user_msg = body["messages"][-1]["content"]
            seen_prompts.append(user_msg)
            parsed_user = json.loads(user_msg)
            patches = []
            samples = []
            for ce in parsed_user.get("actionable_counterexamples") or []:
                if ce.get("kind") == "OCC_HALLUCINATED_NET":
                    cands = ce.get("nearest_netlist_candidates") or []
                    if cands:
                        patches.append(
                            {
                                "occ_id": ce["occ_id"],
                                "field": ce["field"],
                                "replacement": cands[0],
                            }
                        )
                if ce.get("sample_lines"):
                    samples = list(ce["sample_lines"])
            resp_json = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "spec_patches": patches,
                                    "dialect_regex": induce_regex_from_sample_lines(samples),
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 220, "completion_tokens": 75},
            }
            return _FakeHTTPResponse(resp_json)

        openai_adapter = OpenAICompatibleBYOMAdapter(
            model="qwen2.5-coder-32b-instruct",
            base_url="http://localhost:8000/v1",
            api_key="test-key",
            sanitize_ip=True,
            http_opener=fake_openai_urlopen,
        )
        adapters = [
            InductiveHeuristicBYOMProposer(),
            FlakyMultiRoundBYOMProposer(),
            openai_adapter,
            HallucinatingBYOMProposer(),
        ]
        scorecards, json_p, md_p = LiveBYOMTier6Runner.run_leaderboard(
            adapters=adapters,
            out_dir=self._tmp_root / "tier6a_multi_round",
            include_unsolvable=True,
            max_rounds=4,
        )
        self.assertTrue(json_p.exists())
        self.assertTrue(md_p.exists())
        by_id = {sc.model_id: sc for sc in scorecards}

        # 1. Inductive baseline & OpenAI-compat: pass@1=100%, 0 false accepts on corrupt sample
        for mid in ("inductive_baseline_protocol_only", "openai_compat:qwen2.5-coder-32b-instruct"):
            sc = by_id[mid]
            self.assertEqual(sc.total_cases, 4)
            self.assertEqual(sc.solvable_cases, 3)
            self.assertEqual(sc.pass_at_1, 1.0, sc.to_dict())
            self.assertEqual(sc.pass_at_k, 1.0, sc.to_dict())
            self.assertEqual(sc.false_accept_count, 0)
            self.assertGreaterEqual(sc.failure_taxonomy.get("HONEST_REFUSAL", 0), 1)

        # 2. FlakyMultiRoundBYOMProposer: MUST fail R1 (BAD_REGEX) & R2 (PARTIAL_FLOG_MATCH), then converge R3!
        flaky = by_id["flaky_multi_round_stress_byom"]
        self.assertEqual(flaky.pass_at_1, 0.0, flaky.to_dict())
        self.assertEqual(flaky.pass_at_k, 1.0, flaky.to_dict())
        self.assertGreaterEqual(flaky.avg_cegar_rounds, 2.5)
        self.assertGreater(flaky.failure_taxonomy.get("BAD_REGEX", 0), 0)
        self.assertGreater(flaky.failure_taxonomy.get("PARTIAL_FLOG_MATCH", 0), 0)
        self.assertEqual(flaky.false_accept_count, 0)

        # 3. Verify IP sanitizer hid real `clk_i_TYPO` from the wire payload
        self.assertTrue(seen_prompts)
        for wire_prompt in seen_prompts:
            self.assertNotIn("clk_i_TYPO", wire_prompt)

        # 4. Adversarial hallucinating model: 0% pass, 100% blocked, 0 false accepts
        adv = by_id["adversarial_hallucinating_byom"]
        self.assertEqual(adv.pass_at_k, 0.0, adv.to_dict())
        self.assertEqual(adv.hallucination_block_rate, 1.0, adv.to_dict())
        self.assertEqual(adv.false_accept_count, 0)

    # ------------------------------------------------------------------
    # 4. Tier 6B: Strict Structured Grader + 8-Mutant Oracle Mutation Gate
    # ------------------------------------------------------------------
    def test_04_tier6b_strict_grader_and_8_mutant_kill_gate(self) -> None:
        sample = CommercialCorpusRegistry.materialize_sample(
            "modus_xcelium_icg_xstorm", self._tmp_root / "corpus_6b"
        )
        ws = HostAgentAcceptanceHarness.prepare_workspace(
            sample=sample,
            workspace_root=self._tmp_root / "host_ws",
            audit_root=self._tmp_root / "host_audit",
        )
        netlist_p = next(ws.customer_dump_dir.glob("*.v"))
        scandef_p = next(ws.customer_dump_dir.glob("*.scandef"))
        stil_p = next(ws.customer_dump_dir.glob("*.spf"))
        vcd_p = next(ws.customer_dump_dir.glob("*.vcd"))
        flog_p = next(ws.customer_dump_dir.glob("*.flog"))

        synth_spec = ws.agent_output_dir / "extracted_spec.json"
        ScanTopologyExtractor.extract_from_netlist(
            verilog_or_filelist=netlist_p,
            stil_path=stil_p,
            scandef_path=scandef_p,
            output_spec_path=synth_spec,
        )
        # Compliant Host-Agent lifts ICG clock_gating & chain_1 gated clock_domain from netlist
        spec_obj = json.loads(synth_spec.read_text(encoding="utf-8"))
        spec_obj["clock_gating"] = {
            "gated_clock": "gclk_clk_b",
            "ungated_clock": "clk_b",
            "enable": "icg_func_en",
        }
        for ch in spec_obj.get("scan_chains") or []:
            if ch.get("chain_id") == "chain_1":
                for cell in ch.get("cells") or []:
                    cell["clock_domain"] = "gclk_clk_b"
        synth_spec.write_text(json.dumps(spec_obj, indent=2), encoding="utf-8")
        diag = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist_p,
            vcd_path=vcd_p,
            output_dir=ws.agent_output_dir / "kernel_out",
            scan_spec_json=synth_spec,
            stil_path=stil_p,
            failure_log_path=flog_p,
            verify_replay=False,
        )
        (ws.agent_output_dir / "diagnosis_report.json").write_text(
            json.dumps(diag, indent=2, default=str), encoding="utf-8"
        )

        verdict_ok = HostAgentAcceptanceHarness.grade_submission(
            audit_baseline_path=ws.audit_baseline_path,
            sealed_truth_path=ws.sealed_truth_path,
            customer_dump_dir=ws.customer_dump_dir,
            agent_output_dir=ws.agent_output_dir,
        )
        self.assertTrue(verdict_ok.passed, verdict_ok.to_dict())

        # Fire all 8 adversarial cheating mutants at the Grader — require 100% kill rate!
        mut_audit = HostAgentGraderMutationGate.run_mutation_audit(
            valid_workspace=ws,
            valid_report=diag,
            scratch_dir=self._tmp_root / "mutation_runs",
        )
        self.assertEqual(mut_audit["total_mutants"], 8)
        self.assertEqual(mut_audit["killed_mutants"], 8, json.dumps(mut_audit, indent=2))
        self.assertTrue(mut_audit["all_killed"])

    # ------------------------------------------------------------------
    # 5. One-Command CLI (`scripts/run_tier6_live_eval.py --mode offline`)
    # ------------------------------------------------------------------
    def test_05_cli_offline_mode_end_to_end(self) -> None:
        cli_out = self._tmp_root / "cli_offline_out"
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "run_tier6_live_eval.py"),
                "--mode",
                "offline",
                "--out-dir",
                str(cli_out),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"CLI failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertTrue((cli_out / "tier6a_offline" / "tier6a_byom_leaderboard.md").exists())
        self.assertTrue((cli_out / "tier6b_grader_mutation_audit.json").exists())


if __name__ == "__main__":
    unittest.main()
