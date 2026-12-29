"""
One-Command CLI for Tier 6 Reliable Evaluation Suite (`scripts/run_tier6_live_eval.py`).

Modes:
  1. `--mode offline`      : Hermetic CI (Layer 1 Grader Mutation Gate + Layer 2 Multi-Round
                             CEGAR Protocol Verification across 5 wild log dialects + corrupt trap).
  2. `--mode live-byom`    : Layer 3 Real LLM API Benchmark (reads `OPENAI_API_KEY`/`OPENAI_BASE_URL`
                             /`BYOM_MODEL` or `ANTHROPIC_API_KEY`/`ANTHROPIC_MODEL`, runs real APIs
                             with IP pseudonymization and writes JSON + Markdown leaderboard).
  3. `--mode prepare-host` : Layer 4 Stages isolated read-only `customer_dump/` workspaces for
                             Claude Code / Cursor / Antigravity acceptance runs.
  4. `--mode grade-host`   : Layer 4 Externally grades a Host-Agent submission (read-only SHA-256,
                             kernel provenance, anti-grade-inflation, structured root-cause match).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bug_arena.byom_live_arena import (
    AnthropicBYOMAdapter,
    BYOMModelAdapter,
    FlakyMultiRoundBYOMProposer,
    HallucinatingBYOMProposer,
    InductiveHeuristicBYOMProposer,
    LiveBYOMTier6Runner,
    OpenAICompatibleBYOMAdapter,
)
from bug_arena.commercial_corpus import CommercialCorpusRegistry
from bug_arena.host_agent_acceptance import (
    HostAgentAcceptanceHarness,
    HostAgentGraderMutationGate,
)
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor


def _run_offline(out_dir: Path, external_corpus: Path | None) -> int:
    adapters: list[BYOMModelAdapter] = [
        InductiveHeuristicBYOMProposer(),
        FlakyMultiRoundBYOMProposer(),
        HallucinatingBYOMProposer(),
    ]
    scorecards, json_p, md_p = LiveBYOMTier6Runner.run_leaderboard(
        adapters=adapters,
        out_dir=out_dir / "tier6a_offline",
        include_unsolvable=True,
        external_corpus_root=external_corpus,
        max_rounds=4,
    )

    # Also run Layer 1 Host-Agent Grader Mutation Gate (8 cheating mutants)
    sample = CommercialCorpusRegistry.materialize_sample(
        "modus_xcelium_icg_xstorm", out_dir / "tier6b_mutation_corpus"
    )
    ws = HostAgentAcceptanceHarness.prepare_workspace(
        sample=sample,
        workspace_root=out_dir / "tier6b_mutation_ws",
        audit_root=out_dir / "tier6b_mutation_audit",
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
    mut_report = HostAgentGraderMutationGate.run_mutation_audit(
        valid_workspace=ws,
        valid_report=diag,
        scratch_dir=out_dir / "tier6b_mutation_runs",
    )
    mut_path = out_dir / "tier6b_grader_mutation_audit.json"
    mut_path.write_text(json.dumps(mut_report, indent=2), encoding="utf-8")

    print(f"[Tier 6 Offline] Leaderboard Markdown: {md_p}")
    print(f"[Tier 6 Offline] Leaderboard JSON:     {json_p}")
    print(
        f"[Tier 6B Mutation Gate] Killed {mut_report['killed_mutants']}/{mut_report['total_mutants']} "
        f"(all_killed={mut_report['all_killed']})"
    )
    ok = mut_report["all_killed"] and all(sc.false_accept_count == 0 for sc in scorecards)
    return 0 if ok else 1


def _run_live_byom(out_dir: Path, external_corpus: Path | None) -> int:
    adapters: list[BYOMModelAdapter] = []
    if os.environ.get("OPENAI_API_KEY"):
        adapters.append(
            OpenAICompatibleBYOMAdapter(
                model=os.environ.get("BYOM_MODEL", "gpt-4o-mini"),
                base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                api_key=os.environ["OPENAI_API_KEY"],
                sanitize_ip=True,
            )
        )
    if os.environ.get("ANTHROPIC_API_KEY"):
        adapters.append(
            AnthropicBYOMAdapter(
                model=os.environ.get("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest"),
                api_key=os.environ["ANTHROPIC_API_KEY"],
                sanitize_ip=True,
            )
        )
    if not adapters:
        print(
            "ERROR: No live LLM credentials found. Set OPENAI_API_KEY (and optional OPENAI_BASE_URL/BYOM_MODEL) "
            "or ANTHROPIC_API_KEY before running --mode live-byom.",
            file=sys.stderr,
        )
        return 2

    scorecards, json_p, md_p = LiveBYOMTier6Runner.run_leaderboard(
        adapters=adapters,
        out_dir=out_dir / "tier6a_live_byom",
        include_unsolvable=True,
        external_corpus_root=external_corpus,
        max_rounds=4,
    )
    print(f"[Tier 6A Live BYOM] Leaderboard Markdown: {md_p}")
    print(f"[Tier 6A Live BYOM] Leaderboard JSON:     {json_p}")
    for sc in scorecards:
        print(
            f"  - {sc.model_id}: pass@1={sc.pass_at_1*100:.1f}%, pass@k={sc.pass_at_k*100:.1f}%, "
            f"false_accepts={sc.false_accept_count}, taxonomy={sc.failure_taxonomy}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SpecProof Tier 6 Reliable Evaluation Runner")
    parser.add_argument(
        "--mode",
        choices=["offline", "live-byom", "prepare-host", "grade-host"],
        default="offline",
    )
    parser.add_argument("--out-dir", type=Path, default=ROOT / "artifacts" / "tier6_eval")
    parser.add_argument("--external-corpus", type=Path, default=None)
    parser.add_argument("--sample-id", type=str, default="modus_xcelium_icg_xstorm")
    parser.add_argument("--audit-baseline", type=Path, default=None)
    parser.add_argument("--sealed-truth", type=Path, default=None)
    parser.add_argument("--customer-dump", type=Path, default=None)
    parser.add_argument("--agent-output", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.mode == "offline":
        return _run_offline(args.out_dir, args.external_corpus)
    if args.mode == "live-byom":
        return _run_live_byom(args.out_dir, args.external_corpus)
    if args.mode == "prepare-host":
        sample = CommercialCorpusRegistry.materialize_sample(args.sample_id, args.out_dir / "corpus")
        ws = HostAgentAcceptanceHarness.prepare_workspace(
            sample=sample,
            workspace_root=args.out_dir / "host_workspace",
            audit_root=args.out_dir / "sealed_audit",
        )
        print(json.dumps({
            "sample_id": ws.sample_id,
            "customer_dump_dir": str(ws.customer_dump_dir),
            "agent_output_dir": str(ws.agent_output_dir),
            "prompt_path": str(ws.prompt_path),
            "audit_baseline_path": str(ws.audit_baseline_path),
            "sealed_truth_path": str(ws.sealed_truth_path),
        }, indent=2))
        return 0
    if args.mode == "grade-host":
        verdict = HostAgentAcceptanceHarness.grade_submission(
            audit_baseline_path=args.audit_baseline,
            sealed_truth_path=args.sealed_truth,
            customer_dump_dir=args.customer_dump,
            agent_output_dir=args.agent_output,
        )
        print(json.dumps(verdict.to_dict(), indent=2))
        return 0 if verdict.passed else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
