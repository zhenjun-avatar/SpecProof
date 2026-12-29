"""
Diagnosis report artifact writer (JSON + Markdown) with provenance stamp (M1/M4).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping, Optional, Union

from engine.atpg.report.html_report import write_html_diagnosis_report
from engine.atpg.runtime_provenance import (
    stamp_report_provenance,
    validate_report_required_fields,
)

PathLike = Union[str, Path]


def write_diagnosis_artifacts(
    output_dir: Path,
    tag: str,
    report: dict,
    *,
    input_paths: Optional[Mapping[str, Optional[PathLike]]] = None,
    reproduce_command: Optional[str] = None,
) -> None:
    stamp_report_provenance(
        report,
        input_paths=input_paths,
        reproduce_command=reproduce_command,
    )
    schema_check = validate_report_required_fields(report)
    report["schema_validation"] = schema_check

    vcd_raw = (input_paths or {}).get("vcd") if input_paths else None
    vcd_path = Path(vcd_raw) if vcd_raw else None
    rtl_raw = (input_paths or {}).get("rtl_or_filelist") if input_paths else None
    netlist_path = Path(rtl_raw) if rtl_raw else None
    try:
        html_path = write_html_diagnosis_report(
            output_dir,
            tag,
            report,
            vcd_path=vcd_path,
            netlist_path=netlist_path,
        )
        report["html_report_path"] = str(html_path)
    except Exception:
        pass

    json_path = output_dir / f"atpg_diagnosis_{tag}.json"
    md_path = output_dir / f"atpg_diagnosis_{tag}.md"
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    fc = report.get("failure_coordinates", {})
    ev = report.get("evidence_verification", {})
    prov = report.get("specproof_provenance") or {}
    md_lines = [
        f"# SpecProof™ ATPG Scan Simulation Diagnosis Report (`{tag}`)",
        "",
        f"- **Module**: `{report.get('module')}`",
        f"- **Vendor Flow**: `{report.get('vendor_tool')}`",
        f"- **Diagnosed Mode**: `{report.get('diagnosed_mode')}`",
        f"- **Admission Status (Phase 6)**: `{report.get('admission_status', 'INPUT_VALIDATED')}` "
        f"(`{report.get('admission_statuses', ['INPUT_VALIDATED'])}`)",
        f"- **Status**: `{report.get('status')}` (Layer-6 Evidence: `{report.get('evidence_status')}`)",
        f"- **Evidence Grade (Phase 11)**: `L{report.get('evidence_grade_level', '?')}` "
        f"`{report.get('evidence_grade', 'n/a')}`",
        f"- **Explanation Coverage (Phase 9)**: `{report.get('explanation_coverage', 'n/a')}` "
        f"(explained=`{report.get('explained_mismatches', 'n/a')}` / "
        f"total=`{report.get('total_mismatches', 'n/a')}`; "
        f"unexplained=`{report.get('unexplained_mismatches', 'n/a')}`; "
        f"new=`{report.get('new_mismatches', 'n/a')}`)",
        f"- **Production Summary**: {report.get('production_summary') or report.get('root_cause_summary')}",
        f"- **Engine**: `{prov.get('engine_semver')}` | **Ruleset**: "
        f"`{prov.get('ruleset_version')}` (`{prov.get('ruleset_hash')}`)",
        f"- **Input hashes**: `{prov.get('input_hashes')}`",
        f"- **Reproduce**: `{prov.get('reproduce_command')}`",
        "",
        "## 1. Spatio-Temporal Failure Coordinates (Primitive P2)",
        "",
        "| Field | Value |",
        "| :--- | :--- |",
        f"| Phase | `{fc.get('phase')}` |",
        f"| Pattern ID | `{fc.get('pattern_id')}` |",
        f"| Chain / Channel | `{fc.get('chain_id')}` |",
        f"| First Fail Cycle | `{fc.get('first_fail_cycle')}` |",
        f"| Broken Cell Index | `{fc.get('broken_cell_index')}` (`{fc.get('broken_cell_rtl_signal')}`) |",
        f"| Expected vs. Simulated | `{fc.get('expected_symbol')}` vs. `{fc.get('simulated_symbol')}` |",
        "",
        "## 2. Deterministic SAT / MaxSAT Root-Cause Summary",
        "",
        f"> {report.get('root_cause_summary')}",
        "",
    ]

    if "shift_broken_analysis" in report:
        sb = report["shift_broken_analysis"]
        md_lines.extend(
            [
                "### Shift Control Cone SAT Proof (Primitive P3)",
                f"- **Violated Pin Type**: `{sb.get('violated_pin_type')}` (`{sb.get('violated_net')}`)",
                f"- **SAT Prime Implicant**: `{sb.get('sat_prime_implicant')}`",
                f"- **Counterfactual SAT Verified**: `{sb.get('counterfactual_verified')}`",
                "- **Causal Propagation Path**:",
            ]
            + [f"  - `{step}`" for step in sb.get("causal_propagation_path", [])]
            + [""]
        )

    if "capture_x_mismatch_analysis" in report:
        cx = report["capture_x_mismatch_analysis"]
        md_lines.extend(
            [
                "### Dual-Rail `{0, 1, X}` Capture X-Origin Proof (Primitive P4)",
                f"- **Affected Scan Cells**: `{cx.get('affected_scan_cells')}`",
                f"- **Provably Masked Innocent X-Sources**: `{cx.get('masked_innocent_x_sources')}`",
                f"- **Alternative Unchosen X-Sources**: `{cx.get('alternative_x_sources', [])}`",
                f"- **Counterfactual X-Bounding Verified**: `{cx.get('counterfactual_verified')}`",
                "- **Active Root X-Generators**:",
            ]
            + [
                f"  - `{r['signal']}` (`{r['category']}`): `{' -> '.join(r.get('propagation_cone_path', []))}`"
                for r in cx.get("root_x_sources", [])
            ]
            + [""]
        )

    if "edt_compression_analysis" in report:
        ed = report["edt_compression_analysis"]
        md_lines.extend(
            [
                "### EDT / DFTMAX Compactor MaxSAT De-Aliasing (Primitive P5)",
                f"- **Failed External Channels**: `{ed.get('failed_external_channels')}`",
                f"- **Evaluated Patterns**: `{ed.get('evaluated_patterns', [])}`",
                "- **Minimum-Cardinality Candidate Internal Chains**:",
            ]
            + [
                f"  - Rank #{c['rank']} (cardinality={c['cardinality']}): "
                f"chains=`{c['internal_chains']}`, cells=`{c['faulty_cells']}`"
                for c in ed.get("maxsat_candidate_internal_chains", [])
            ]
            + [""]
        )

    if ev.get("verification_checklist"):
        md_lines.extend(
            [
                "## 3. Layer-6 Trustworthy Evidence Verification Checklist",
                "",
                "| Check ID | Description | Passed | Detail |",
                "| :--- | :--- | :--- | :--- |",
            ]
            + [
                f"| `{c['step_id']}` | {c['description']} | "
                f"`{'PASS' if c['passed'] else 'FAIL'}` | {c['detail']} |"
                for c in ev.get("verification_checklist", [])
            ]
            + [""]
        )

    md_lines.append("## 4. Actionable DFT / EDA Remediation Patches")
    md_lines.append("")
    for rem in report.get("remediation_actions", []):
        md_lines.extend(
            [
                f"### [{rem['target_tool']}] — {rem['rationale']}",
                "```tcl",
                rem["command_or_patch"],
                "```",
                "",
            ]
        )

    md_path.write_text("\n".join(md_lines), encoding="utf-8")
