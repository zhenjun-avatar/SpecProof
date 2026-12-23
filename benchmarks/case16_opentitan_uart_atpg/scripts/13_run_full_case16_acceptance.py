#!/usr/bin/env python3
"""
Full Case16 acceptance: re-diagnose key scenarios with the current engine and
score object/time/path/coverage/repair against independent physical truth.

Scenarios:
  S4: u0_clean, u3_rx_x_capture, u4_stuck_at
  Control: u3b_rx_x_1cap (protocol-aligned Capture-X; optional --replay)
  Extended: u1_reset_during_shift, u2_scan_en_drop (with --extended)

Usage:
  python benchmarks/case16_opentitan_uart_atpg/scripts/13_run_full_case16_acceptance.py
  python .../13_run_full_case16_acceptance.py --replay
  python .../13_run_full_case16_acceptance.py --extended
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.generalization_acceptance import (
    GeneralizationAcceptanceEvaluator,
    PhysicalTruthProfile,
    case16_u0_clean_truth,
    case16_u3_protocol_mismatch_truth,
    case16_u3b_physical_truth,
    case16_u4_stuck_at_truth,
)

OUT_ART = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
RUN_OUT = ROOT / "artifacts" / "case16_full_acceptance_out"
DFT = OUT_ART / "dft"
SIM = OUT_ART / "sim"
SIM_U3 = OUT_ART / "sim_u3_control"
LIB = OUT_ART / "sky130_fd_sc_hd__tt_025C_1v80.lib"
GOLDEN = SIM / "u0_clean.vcd"


def _common_kwargs(out_dir: Path, tag: str, *, verify_replay: bool) -> dict:
    return dict(
        verilog_or_filelist=DFT / "uart_scan_clean.v",
        output_dir=out_dir,
        stil_path=DFT / "uart_scan.spf",
        scandef_path=DFT / "uart_scan.scandef",
        liberty_path=LIB if LIB.exists() else None,
        scan_spec_json=DFT / "atpg_scan_spec.json",
        golden_vcd_path=GOLDEN if GOLDEN.exists() else None,
        verify_replay=verify_replay,
        scenario_tag=tag,
    )


def _manifest_status_ok(report: dict, expected: dict) -> List[str]:
    notes: List[str] = []
    status = str(report.get("status") or "")
    grade = str(report.get("evidence_grade") or "")
    level = report.get("evidence_grade_level")
    allow = expected.get("status_in") or []
    forbid = expected.get("forbid_status") or []
    if allow and status not in allow:
        notes.append(f"STATUS_NOT_IN={status} allow={allow}")
    if status in forbid:
        notes.append(f"FORBIDDEN_STATUS={status}")
    eg_in = expected.get("evidence_grade_in") or []
    if eg_in and grade and grade not in eg_in:
        notes.append(f"GRADE_NOT_IN={grade} allow={eg_in}")
    if "evidence_grade_level" in expected and level is not None:
        if int(level) != int(expected["evidence_grade_level"]):
            notes.append(f"GRADE_LEVEL={level}!= {expected['evidence_grade_level']}")
    if "evidence_grade_level_min" in expected and level is not None:
        if int(level) < int(expected["evidence_grade_level_min"]):
            notes.append(f"GRADE_LEVEL_LOW={level}")
    if "evidence_grade_level_max" in expected and level is not None:
        if int(level) > int(expected["evidence_grade_level_max"]):
            notes.append(f"GRADE_LEVEL_HIGH={level}")
    return notes


def _annotate_from_report(report: dict) -> None:
    """Fill acceptance_annotations from mapped coords when present."""
    ann = dict(report.get("acceptance_annotations") or {})
    fc = report.get("failure_coordinates") or {}
    ucc = fc.get("unified_compare_coordinate") or {}
    if isinstance(ucc, dict):
        if "scan_cell_index" in ucc and "mapped_cell_index" not in ann:
            ann["mapped_cell_index"] = ucc.get("scan_cell_index")
        if "shift_cycle" in ucc and "shift_cycle" not in ann:
            ann["shift_cycle"] = ucc.get("shift_cycle")
    if fc.get("broken_cell_index", -1) >= 0 and "mapped_cell_index" not in ann:
        ann["mapped_cell_index"] = fc.get("broken_cell_index")
    if fc.get("first_fail_cycle", -1) >= 0 and "shift_cycle" not in ann:
        ann["shift_cycle"] = fc.get("first_fail_cycle")
    # Prefer compare-point proofs / inverse mappings for unload shift
    for p in (report.get("intervention_plan") or {}).get("compare_point_proofs") or []:
        if isinstance(p, dict) and p.get("mapped_cell_index", -1) >= 0:
            ann.setdefault("mapped_cell_index", p["mapped_cell_index"])
            if p.get("shift_cycle", -1) >= 0:
                ann.setdefault("shift_cycle", p["shift_cycle"])
            break
    for m in (report.get("on_demand_slicing_metrics") or {}).get("static_inverse_mappings") or []:
        if isinstance(m, dict) and m.get("scan_cell_index", -1) >= 0:
            ann.setdefault("mapped_cell_index", m.get("scan_cell_index"))
            if m.get("shift_cycle", -1) >= 0:
                ann.setdefault("shift_cycle", m.get("shift_cycle"))
            break
    report["acceptance_annotations"] = ann


SCENARIOS: List[Dict[str, Any]] = [
    {
        "id": "u0_clean",
        "s4": True,
        "vcd": SIM / "u0_clean.vcd",
        "flog": SIM / "u0_clean.flog",
        "tb": SIM / "tb_u0_clean.sv",
        "truth": case16_u0_clean_truth,
        "manifest_expected": {
            "status_in": ["NO_FAILURE_DETECTED"],
            "forbid_status": [
                "DIAGNOSED_ROOT_CAUSE",
                "FAILURE_SET_EXPLAINED",
                "LOCAL_CAUSE_PROVEN",
            ],
        },
        "verify_replay": False,
    },
    {
        "id": "u3_rx_x_capture",
        "s4": True,
        "vcd": SIM / "u3_rx_x_capture.vcd",
        "flog": SIM / "u3_rx_x_capture.flog",
        "tb": SIM / "tb_u3_rx_x_capture.sv",
        "truth": case16_u3_protocol_mismatch_truth,
        "manifest_expected": {
            "status_in": ["LOCAL_CAUSE_PROVEN"],
            "evidence_grade_in": ["LOCAL_CAUSE_PROVEN"],
            "evidence_grade_level": 3,
            "forbid_status": ["DIAGNOSED_ROOT_CAUSE"],
        },
        "verify_replay": False,
    },
    {
        "id": "u4_stuck_at",
        "s4": True,
        "vcd": SIM / "u4_stuck_at.vcd",
        "flog": SIM / "u4_stuck_at.flog",
        "tb": SIM / "tb_u4_stuck_at.sv",
        "truth": case16_u4_stuck_at_truth,
        "manifest_expected": {
            "status_in": [
                "LOCAL_CAUSE_PROVEN",
                "COMPONENT_VIOLATION_PROVEN",
                "BEHAVIOR_VIOLATION_PROVEN",
            ],
            "evidence_grade_level_min": 2,
            "evidence_grade_level_max": 3,
            "forbid_status": ["DIAGNOSED_ROOT_CAUSE"],
        },
        "verify_replay": False,
    },
    {
        "id": "u3b_rx_x_1cap",
        "s4": False,
        "control": True,
        "vcd": SIM_U3 / "u3b_rx_x_1cap.vcd",
        "flog": SIM_U3 / "u3b_rx_x_1cap.flog",
        "tb": SIM_U3 / "tb_u3b_rx_x_1cap.sv",
        "golden": SIM / "u0_clean.vcd",
        "truth": case16_u3b_physical_truth,
        "manifest_expected": {
            # Protocol-aligned Capture-X: may reach L3–L4; L5 only with full replay.
            "forbid_status": [],
            "evidence_grade_level_min": 1,
        },
        "verify_replay": True,  # overridden by --replay flag default True for u3b
    },
]

EXTENDED: List[Dict[str, Any]] = [
    {
        "id": "u1_reset_during_shift",
        "s4": False,
        "vcd": SIM / "u1_reset_during_shift.vcd",
        "flog": SIM / "u1_reset_during_shift.flog",
        "tb": SIM / "tb_u1_reset_during_shift.sv",
        "truth": None,
        "manifest_expected": {
            "forbid_status": ["NO_FAILURE_DETECTED"],
        },
        "verify_replay": False,
    },
    {
        "id": "u2_scan_en_drop",
        "s4": False,
        "vcd": SIM / "u2_scan_en_drop.vcd",
        "flog": SIM / "u2_scan_en_drop.flog",
        "tb": SIM / "tb_u2_scan_en_drop.sv",
        "truth": None,
        "manifest_expected": {
            "forbid_status": ["NO_FAILURE_DETECTED"],
        },
        "verify_replay": False,
    },
]


def run_one(
    scen: dict,
    *,
    force_replay: Optional[bool],
    evaluator: GeneralizationAcceptanceEvaluator,
) -> dict:
    sid = scen["id"]
    vcd: Path = scen["vcd"]
    flog: Path = scen["flog"]
    if not vcd.exists():
        return {"id": sid, "ok": False, "error": f"missing vcd {vcd}"}

    out_dir = RUN_OUT / sid
    out_dir.mkdir(parents=True, exist_ok=True)
    do_replay = bool(scen.get("verify_replay"))
    if force_replay is not None and sid == "u3b_rx_x_1cap":
        do_replay = force_replay
    elif force_replay is False:
        do_replay = False

    kw = _common_kwargs(out_dir, f"full_{sid}", verify_replay=do_replay)
    if scen.get("golden"):
        kw["golden_vcd_path"] = scen["golden"]
    tb = scen.get("tb")
    if tb and Path(tb).exists():
        kw["design_tb_path"] = Path(tb)

    t0 = time.perf_counter()
    err = None
    report: dict = {}
    try:
        report = ATPGController.run_atpg_diagnosis(
            vcd_path=vcd,
            failure_log_path=flog if flog.exists() and flog.stat().st_size > 0 else None,
            **kw,
        )
    except Exception as exc:  # noqa: BLE001 — acceptance harness must continue
        err = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    elapsed = time.perf_counter() - t0

    if report:
        _annotate_from_report(report)
        # Persist annotated copy
        rep_path = out_dir / f"atpg_diagnosis_full_{sid}.json"
        # Controller already wrote a report; keep annotated sidecar
        (out_dir / f"acceptance_annotated_{sid}.json").write_text(
            json.dumps(
                {
                    k: report.get(k)
                    for k in (
                        "status",
                        "evidence_status",
                        "evidence_grade",
                        "evidence_grade_level",
                        "diagnosed_mode",
                        "admission_status",
                        "admission_statuses",
                        "sampling_policy",
                        "causal_ir",
                        "capture_x_mismatch_analysis",
                        "shift_broken_analysis",
                        "explanation_coverage",
                        "unexplained_mismatches",
                        "total_mismatches",
                        "intervention_plan",
                        "replay_verification",
                        "hypothesis_competition",
                        "diagnosis_state",
                        "failure_coordinates",
                        "acceptance_annotations",
                        "root_cause_summary",
                    )
                    if k in report
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        _ = rep_path

    manifest_notes = _manifest_status_ok(report, scen.get("manifest_expected") or {})
    truth_fn: Optional[Callable[[], PhysicalTruthProfile]] = scen.get("truth")
    verdict = None
    if truth_fn is not None and report:
        truth = truth_fn()
        flog_n = None
        if flog.exists() and flog.stat().st_size > 0:
            flog_n = sum(1 for line in flog.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip())
        verdict = evaluator.evaluate(report, truth, flog_mismatch_count=flog_n)

    # Soft pass: for status-only profiles, truth.ok; for u3b require dims not FAIL on object/time when roots present
    phys_ok = bool(verdict.ok) if verdict is not None else None
    manifest_ok = not manifest_notes
    overall = (phys_ok is not False) and manifest_ok and err is None
    if phys_ok is False:
        overall = False

    return {
        "id": sid,
        "s4": bool(scen.get("s4")),
        "control": bool(scen.get("control")),
        "ok": overall,
        "manifest_ok": manifest_ok,
        "manifest_notes": manifest_notes,
        "physical_ok": phys_ok,
        "physical_verdict": verdict.to_dict() if verdict is not None else None,
        "elapsed_s": round(elapsed, 2),
        "verify_replay": do_replay,
        "error": err,
        "status": report.get("status"),
        "evidence_grade": report.get("evidence_grade"),
        "evidence_grade_level": report.get("evidence_grade_level"),
        "evidence_status": report.get("evidence_status"),
        "diagnosed_mode": report.get("diagnosed_mode"),
        "admission_statuses": report.get("admission_statuses"),
        "unexplained_mismatches": report.get("unexplained_mismatches"),
        "explanation_coverage": report.get("explanation_coverage"),
        "sampling_policy": report.get("sampling_policy"),
        "causal_ir_status": (report.get("causal_ir") or {}).get("status")
        if isinstance(report.get("causal_ir"), dict)
        else None,
        "terminal_origins": (report.get("causal_ir") or {}).get("terminal_origins")
        if isinstance(report.get("causal_ir"), dict)
        else None,
        "mapped_cell": (report.get("acceptance_annotations") or {}).get("mapped_cell_index"),
        "shift_cycle": (report.get("acceptance_annotations") or {}).get("shift_cycle"),
        "intervention_scope": (report.get("intervention_plan") or {}).get("full_unmasked_compare_scope"),
        "replay_passed": (report.get("replay_verification") or {}).get("replay_passed"),
        "root_cause_summary": (report.get("root_cause_summary") or "")[:240],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Full Case16 acceptance runner")
    ap.add_argument("--extended", action="store_true", help="Also run u1/u2")
    ap.add_argument(
        "--replay",
        action="store_true",
        default=True,
        help="Enable verify_replay for u3b (default on)",
    )
    ap.add_argument("--no-replay", action="store_true", help="Disable verify_replay")
    ap.add_argument(
        "--only",
        action="append",
        default=[],
        help="Only run these scenario ids (repeatable)",
    )
    args = ap.parse_args()
    force_replay = False if args.no_replay else True

    missing = []
    for p in (DFT / "uart_scan_clean.v", DFT / "atpg_scan_spec.json", LIB):
        if not p.exists():
            missing.append(str(p))
    if missing:
        print("MISSING_ARTIFACTS:", *missing, sep="\n  ")
        return 2

    RUN_OUT.mkdir(parents=True, exist_ok=True)
    scenarios = list(SCENARIOS)
    if args.extended:
        scenarios.extend(EXTENDED)
    if args.only:
        want = set(args.only)
        scenarios = [s for s in scenarios if s["id"] in want]

    evaluator = GeneralizationAcceptanceEvaluator()
    results: List[dict] = []
    print(f"[case16-full] out={RUN_OUT} replay_u3b={force_replay} n={len(scenarios)}")
    for scen in scenarios:
        print(f"\n[case16-full] === {scen['id']} ===", flush=True)
        rec = run_one(scen, force_replay=force_replay, evaluator=evaluator)
        results.append(rec)
        print(
            f"[case16-full] {rec['id']}: ok={rec['ok']} status={rec.get('status')} "
            f"grade={rec.get('evidence_grade')} L{rec.get('evidence_grade_level')} "
            f"phys={rec.get('physical_ok')} cell={rec.get('mapped_cell')} "
            f"origins={rec.get('terminal_origins')} {rec.get('elapsed_s')}s",
            flush=True,
        )
        if rec.get("manifest_notes"):
            print(f"  manifest: {rec['manifest_notes']}", flush=True)
        if rec.get("physical_verdict") and not rec.get("physical_ok"):
            dims = (rec["physical_verdict"] or {}).get("dimensions") or {}
            fails = {k: v for k, v in dims.items() if v.get("status") == "FAIL"}
            print(f"  physical FAIL dims={fails} notes={rec['physical_verdict'].get('notes')}", flush=True)
        if rec.get("error"):
            print(f"  error: {rec['error']}", flush=True)

    s4 = [r for r in results if r.get("s4")]
    summary = {
        "schema_version": "1.0.0",
        "runner": "13_run_full_case16_acceptance",
        "out_dir": str(RUN_OUT),
        "s4_pass": all(r.get("ok") for r in s4) if s4 else False,
        "s4_results": {r["id"]: r.get("ok") for r in s4},
        "all_pass": all(r.get("ok") for r in results) if results else False,
        "results": results,
    }
    out_json = RUN_OUT / "case16_full_acceptance_summary.json"
    out_json.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    # Markdown brief
    lines = [
        "# Case16 Full Acceptance",
        "",
        f"- S4 pass: **{summary['s4_pass']}**",
        f"- All pass: **{summary['all_pass']}**",
        "",
        "| Scenario | OK | Status | Grade | L | Phys | Cell | Origins | s |",
        "|---|:---:|---|---|---:|:---:|---:|---|---:|",
    ]
    for r in results:
        lines.append(
            f"| {r['id']} | {r.get('ok')} | {r.get('status')} | {r.get('evidence_grade')} | "
            f"{r.get('evidence_grade_level')} | {r.get('physical_ok')} | {r.get('mapped_cell')} | "
            f"`{r.get('terminal_origins')}` | {r.get('elapsed_s')} |"
        )
    md = RUN_OUT / "case16_full_acceptance_summary.md"
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n[case16-full] wrote {out_json}")
    print(f"[case16-full] wrote {md}")
    print(f"[case16-full] S4_PASS={summary['s4_pass']} ALL_PASS={summary['all_pass']}")
    return 0 if summary["s4_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
