#!/usr/bin/env python3
"""
Standalone CLI for Engine 3: `BugArena` (`python -m bug_arena.cli`).

Commands:
  1. `list-scenarios` -> Lists all builtin `D x F x P` production bug scenarios.
  2. `generate`       -> Materializes isolated `dump/` and `truth/` folders for one or more scenarios.
  3. `verify`         -> Audits an existing SpecProof diagnosis JSON against a `ground_truth.json`.
  4. `run-suite`      -> Runs end-to-end synthesis + black-box SpecProof diagnosis + 6D Oracle audit.
  5. `list-matrix`    -> Prints D x F coverage for a tier.
  6. `show-matrix`    -> Writes a self-contained HTML heatmap and optionally serves it.
"""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path

from bug_arena.catalog import (
    SEED_ARENA_SCENARIOS,
    get_scenario_by_id,
    scenarios_for_tier,
)
from bug_arena.catalog.matrix import LEGAL_INJECTORS_BY_TOPOLOGY, coverage_pairs
from bug_arena.generator import ArenaCaseMaterializer
from bug_arena.matrix_web import default_suite_dir, serve_matrix_dir, write_matrix_html
from bug_arena.models import GroundTruthContract
from bug_arena.oracle import OracleComparator
from bug_arena.recursive_explorer import ArenaRecursiveExplorer
from bug_arena.runner import ArenaSuiteRunner


def threading_event_wait(httpd) -> None:
    stopper = threading.Event()
    stopper.wait()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="bug-arena",
        description="Engine 3: Production Bug Arena & Automated Differential Oracle Judge",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    # 1. list-scenarios
    list_p = sub.add_parser("list-scenarios", help="List registered Bug Arena scenarios")
    list_p.add_argument("--tier", default="full", choices=["smoke", "prod", "full", "real_gate", "stress", "timing"])

    # 2. generate
    gen_p = sub.add_parser("generate", help="Materialize isolated dump/ and truth/ directories")
    gen_p.add_argument("--scenario", required=True, help="Scenario ID or 'all'")
    gen_p.add_argument("--tier", default="full", choices=["smoke", "prod", "full", "real_gate", "stress", "timing"])
    gen_p.add_argument("-o", "--out-dir", type=Path, required=True, help="Output root directory")

    # 3. verify
    ver_p = sub.add_parser("verify", help="Verify a diagnosis report JSON against ground_truth.json")
    ver_p.add_argument("--truth", type=Path, required=True, help="Path to truth/ground_truth.json")
    ver_p.add_argument("--report", type=Path, required=True, help="Path to SpecProof diagnosis JSON")

    # 4. run-suite
    run_p = sub.add_parser("run-suite", help="Materialize, diagnose, and run 6D/7D Oracle audit")
    run_p.add_argument("--filter", default="all", help="Filter by scenario ID substring or tag")
    run_p.add_argument("--tier", default="smoke", choices=["smoke", "prod", "full", "real_gate", "stress", "timing"])
    run_p.add_argument("-o", "--out-dir", type=Path, required=True, help="Output root directory")

    mx_p = sub.add_parser("list-matrix", help="Print D x F coverage matrix for a tier")
    mx_p.add_argument("--tier", default="prod", choices=["smoke", "prod", "full"])

    web_p = sub.add_parser("show-matrix", help="Write and optionally serve the matrix HTML heatmap")
    web_p.add_argument("--tier", default="full", choices=["smoke", "prod", "full"])
    web_p.add_argument("--suite-dir", type=Path, default=None, help="Suite output dir with arena_suite_report.json")
    web_p.add_argument("-o", "--out-dir", type=Path, default=None, help="Directory for matrix_view.html")
    web_p.add_argument("--serve", action="store_true", help="Serve the HTML on localhost")
    web_p.add_argument("--port", type=int, default=8765)

    exp_p = sub.add_parser(
        "explore",
        help="Run feedback-guided recursive Arena <-> SpecProof exploration + self-driving recapture + shrinker",
    )
    exp_p.add_argument("--generations", type=int, default=2, help="Number of evolutionary generations")
    exp_p.add_argument("--children", type=int, default=4, help="Mutated children per generation")
    exp_p.add_argument("-o", "--out-dir", type=Path, required=True, help="Output directory for capability_frontier report")

    sc_p = sub.add_parser(
        "scorecard",
        help="Run the 6-invariant SpecProof Proof Scorecard (shrunk corpus, ladders, metamorphic, O(|COI|) scale)",
    )
    sc_p.add_argument("-o", "--out-dir", type=Path, required=True, help="Output directory for specproof_scorecard.json/.md")

    args = ap.parse_args(argv)

    if args.cmd == "scorecard":
        from bug_arena.proof_scorecard import SpecProofScorecardGenerator

        summary = SpecProofScorecardGenerator.generate(args.out_dir)
        print(json.dumps(summary, indent=2))
        return 0 if summary["p0_hallucination_count"] == 0 and summary["pass_rate"] == 1.0 else 1

    if args.cmd == "explore":
        frontier = ArenaRecursiveExplorer.run_exploration(
            args.out_dir,
            generations=args.generations,
            children_per_gen=args.children,
        )
        print(json.dumps({k: v for k, v in frontier.items() if k != "all_specimens"}, indent=2))
        return 0

    if args.cmd == "list-scenarios":
        rows = [
            {
                "scenario_id": s.scenario_id,
                "topology_preset": s.topology_preset,
                "fault_injector_id": s.fault_injector_id,
                "perturbation_id": s.perturbation_id,
                "time_frames": s.time_frames,
                "tags": s.tags,
                "description": s.description,
            }
            for s in scenarios_for_tier(SEED_ARENA_SCENARIOS, args.tier)
        ]
        print(json.dumps(rows, indent=2))
        return 0

    if args.cmd == "list-matrix":
        pool = scenarios_for_tier(SEED_ARENA_SCENARIOS, args.tier)
        covered = coverage_pairs(pool)
        rows = []
        for topo, injectors in LEGAL_INJECTORS_BY_TOPOLOGY.items():
            for inj in sorted(injectors):
                hits = [
                    s.scenario_id
                    for s in pool
                    if s.topology_preset == topo and s.fault_injector_id == inj
                ]
                rows.append(
                    {
                        "topology_preset": topo,
                        "fault_injector_id": inj,
                        "covered": (topo, inj) in covered,
                        "scenario_ids": hits,
                    }
                )
        print(json.dumps({"tier": args.tier, "cells": rows}, indent=2))
        return 0

    if args.cmd == "show-matrix":
        suite_dir = args.suite_dir
        if suite_dir is None:
            candidate = default_suite_dir(args.tier)
            suite_dir = candidate if candidate.exists() else None
        out_dir = args.out_dir or suite_dir or Path("artifacts") / f"arena_matrix_{args.tier}"
        html_path = write_matrix_html(out_dir, tier=args.tier, suite_dir=suite_dir)
        payload = {"html": str(html_path.resolve()), "tier": args.tier, "suite_dir": str(suite_dir) if suite_dir else ""}
        if args.serve:
            httpd = serve_matrix_dir(html_path.parent, port=args.port)
            host, bound = httpd.server_address[:2]
            payload["url"] = f"http://{host}:{bound}/{html_path.name}"
            print(json.dumps(payload, indent=2))
            try:
                threading_event_wait(httpd)
            except KeyboardInterrupt:
                httpd.shutdown()
            return 0
        print(json.dumps(payload, indent=2))
        return 0

    if args.cmd == "generate":
        targets = (
            list(scenarios_for_tier(SEED_ARENA_SCENARIOS, args.tier))
            if args.scenario.lower() == "all"
            else [get_scenario_by_id(args.scenario)]
        )
        out_list = []
        for sp in targets:
            mat = ArenaCaseMaterializer.materialize_case(sp, args.out_dir, run_simulation=True)
            out_list.append(
                {
                    "scenario_id": mat.scenario_id,
                    "dump_dir": str(mat.dump_dir),
                    "bundle_json": str(mat.bundle_json_path),
                    "ground_truth_json": str(mat.ground_truth_path),
                }
            )
        print(json.dumps(out_list, indent=2))
        return 0

    if args.cmd == "verify":
        truth = GroundTruthContract.from_dict(
            json.loads(Path(args.truth).read_text(encoding="utf-8"))
        )
        rep = json.loads(Path(args.report).read_text(encoding="utf-8"))
        verdict = OracleComparator.evaluate(rep, truth)
        print(json.dumps(verdict.to_dict(), indent=2))
        return 0 if verdict.passed else 1

    if args.cmd == "run-suite":
        suite_rep = ArenaSuiteRunner.run_suite(
            args.out_dir, filter_expr=args.filter, tier=args.tier
        )
        print(json.dumps(suite_rep.to_dict(), indent=2))
        return 0 if suite_rep.failed_scenarios == 0 else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
