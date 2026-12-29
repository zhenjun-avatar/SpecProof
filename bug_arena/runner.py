"""
Arena Suite Runner (`bug_arena/runner.py`).

Executes end-to-end Bug Arena scenarios:
  1. Materializes isolated `dump/` and `truth/` folders via `ArenaCaseMaterializer`.
  2. Invokes `SpecProof` (`ATPGController.run_atpg_diagnosis`) in strict black-box mode
     pointing ONLY to `dump/bundle.json` (never touching `truth/`).
  3. Runs `OracleComparator.evaluate` to audit the diagnosis report against `truth/ground_truth.json`.
  4. If the scenario supports Two-Pass Recapture (`supports_pass2_recapture=True`), automatically
     executes Pass-2 diagnosis on `dump_pass2/` and verifies grade promotion / boundary resolution.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from bug_arena.catalog import filter_scenarios
from bug_arena.catalog.matrix import LEGAL_INJECTORS_BY_TOPOLOGY
from bug_arena.generator import ArenaCaseMaterializer
from bug_arena.models import (
    ArenaScenarioSpec,
    ArenaSuiteReport,
    MaterializedArenaCase,
    OracleVerdict,
)
from bug_arena.oracle import OracleComparator
from engine.atpg.atpg_controller import ATPGController
from engine.atpg.io.diagnosis_bundle import load_diagnosis_bundle


class ArenaSuiteRunner:
    """Reusable orchestrator for running Bug Arena suites and catching diagnosis bugs."""

    @classmethod
    def run_single_case(
        cls,
        mat: MaterializedArenaCase,
        diag_out_root: Path,
    ) -> OracleVerdict:
        diag_dir = Path(diag_out_root) / mat.scenario_id / "diag_pass1"
        diag_dir.mkdir(parents=True, exist_ok=True)

        # Black-box invocation: load ONLY from `dump/bundle.json`
        bundle = load_diagnosis_bundle(mat.bundle_json_path)
        rep_pass1 = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=bundle.rtl_or_filelist,
            vcd_path=bundle.vcd_path,
            output_dir=diag_dir,
            scan_spec_json=bundle.scan_spec,
            stil_path=bundle.stil,
            wgl_path=bundle.wgl,
            scandef_path=bundle.scandef,
            tcd_report_path=bundle.tcd,
            failure_log_path=bundle.flog,
            design_tb_path=bundle.tb,
            sdf_path=bundle.sdf,
            liberty_path=bundle.liberty,
            mode=bundle.mode or "auto",
            verify_replay=bool(bundle.verify_replay),
            scenario_tag=mat.scenario_id,
        )

        verdict = OracleComparator.evaluate(rep_pass1, mat.ground_truth, is_pass2=False)

        if mat.ground_truth.supports_pass2_recapture and mat.pass2_bundle_json_path:
            diag_p2_dir = Path(diag_out_root) / mat.scenario_id / "diag_pass2"
            diag_p2_dir.mkdir(parents=True, exist_ok=True)
            bundle_p2 = load_diagnosis_bundle(mat.pass2_bundle_json_path)
            rep_pass2 = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=bundle_p2.rtl_or_filelist,
                vcd_path=bundle_p2.vcd_path,
                output_dir=diag_p2_dir,
                scan_spec_json=bundle_p2.scan_spec,
                stil_path=bundle_p2.stil,
                wgl_path=bundle_p2.wgl,
                scandef_path=bundle_p2.scandef,
                tcd_report_path=bundle_p2.tcd,
                failure_log_path=bundle_p2.flog,
                design_tb_path=bundle_p2.tb,
                sdf_path=bundle_p2.sdf,
                liberty_path=bundle_p2.liberty,
                mode=bundle_p2.mode or "auto",
                verify_replay=bool(bundle_p2.verify_replay),
                scenario_tag=f"{mat.scenario_id}_PASS2",
            )
            v_p2 = OracleComparator.evaluate(rep_pass2, mat.ground_truth, is_pass2=True)
            verdict.pass2_verdict = v_p2
            if not v_p2.passed:
                verdict.passed = False
                for ft in v_p2.failure_tags:
                    verdict.failure_tags.append(f"PASS2:{ft}")

        return verdict

    @classmethod
    def run_suite(
        cls,
        out_root: Path,
        *,
        scenarios: Optional[Sequence[ArenaScenarioSpec]] = None,
        filter_expr: Optional[str] = None,
        tier: Optional[str] = None,
    ) -> ArenaSuiteReport:
        out_root = Path(out_root)
        cases_dir = out_root / "cases"
        diag_dir = out_root / "diagnoses"
        cases_dir.mkdir(parents=True, exist_ok=True)
        diag_dir.mkdir(parents=True, exist_ok=True)

        if scenarios is not None:
            target_list = list(scenarios)
        else:
            target_list = filter_scenarios(filter_expr, tier=tier or "smoke")
        verdicts: List[OracleVerdict] = []
        caught_bugs: List[Dict[str, object]] = []

        for spec in target_list:
            mat = ArenaCaseMaterializer.materialize_case(spec, cases_dir, run_simulation=True)
            v = cls.run_single_case(mat, diag_dir)
            verdicts.append(v)
            if not v.passed:
                caught_bugs.append(
                    {
                        "scenario_id": spec.scenario_id,
                        "failure_tags": list(v.failure_tags),
                        "observed_status": v.observed_status,
                        "observed_grade": v.observed_grade,
                    }
                )

        passed_cnt = sum(1 for v in verdicts if v.passed)
        suite_rep = ArenaSuiteReport(
            total_scenarios=len(verdicts),
            passed_scenarios=passed_cnt,
            failed_scenarios=len(verdicts) - passed_cnt,
            verdicts=verdicts,
            caught_engine_bugs=caught_bugs,
        )

        summary_json = out_root / "arena_suite_report.json"
        summary_json.write_text(json.dumps(suite_rep.to_dict(), indent=2), encoding="utf-8")

        summary_md = out_root / "arena_suite_report.md"
        summary_md.write_text(cls._format_markdown_report(suite_rep), encoding="utf-8")
        heatmap = cls._build_heatmap(target_list, verdicts)
        (out_root / "matrix_heatmap.json").write_text(
            json.dumps(heatmap, indent=2), encoding="utf-8"
        )
        from bug_arena.matrix_web import write_matrix_html

        write_matrix_html(
            out_root,
            tier=tier or "smoke",
            suite_dir=out_root,
            scenarios=target_list,
            suite_rep=suite_rep,
        )
        return suite_rep

    @staticmethod
    def _build_heatmap(
        scenarios: Sequence[ArenaScenarioSpec],
        verdicts: Sequence[OracleVerdict],
    ) -> Dict[str, object]:
        by_id = {s.scenario_id: s for s in scenarios}
        cells: Dict[str, Dict[str, List[str]]] = {
            topo: {inj: [] for inj in sorted(injs)}
            for topo, injs in LEGAL_INJECTORS_BY_TOPOLOGY.items()
        }
        passed_ids = {v.scenario_id.replace("_PASS2", "") for v in verdicts if v.passed}
        for spec in scenarios:
            bucket = cells.setdefault(spec.topology_preset, {})
            bucket.setdefault(spec.fault_injector_id, [])
            mark = spec.scenario_id if spec.scenario_id in passed_ids else f"{spec.scenario_id}:FAIL"
            if spec.scenario_id in by_id:
                bucket[spec.fault_injector_id].append(mark)
        return {
            "topologies": list(LEGAL_INJECTORS_BY_TOPOLOGY.keys()),
            "cells": cells,
        }

    @staticmethod
    def _format_markdown_report(rep: ArenaSuiteReport) -> str:
        lines = [
            "# Bug Arena Production Differential Audit Report",
            "",
            f"- **Total Scenarios**: {rep.total_scenarios}",
            f"- **Passed**: {rep.passed_scenarios}",
            f"- **Failed (Caught Bugs)**: {rep.failed_scenarios}",
            "",
            "| Scenario ID | Verdict | Observed Mode | Grade | Pass-2 | Failure Tags |",
            "|---|---|---|---|---|---|",
        ]
        for v in rep.verdicts:
            p2_str = (
                f"{'PASS' if v.pass2_verdict.passed else 'FAIL'} ({v.pass2_verdict.observed_grade})"
                if v.pass2_verdict
                else "-"
            )
            lines.append(
                f"| `{v.scenario_id}` | {'PASS' if v.passed else 'FAIL'} | "
                f"`{v.observed_mode}` | `L{v.observed_grade_level} ({v.observed_grade})` | "
                f"{p2_str} | {', '.join(v.failure_tags) or 'NONE'} |"
            )
        lines.append("")
        return "\n".join(lines)
