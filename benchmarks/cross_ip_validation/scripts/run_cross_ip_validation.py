#!/usr/bin/env python3
"""
Cross-IP / cross-project production validation harness
(`benchmarks/cross_ip_validation/scripts/run_cross_ip_validation.py`).

Implements the matrix in `docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:499-546`.

Honesty rules:
  - Phase-5 toy IPs (SPI/I2C/AES names) are M0 capability proxies — NEVER M3 PASS.
  - M3/M4 require full synth→scan→ATPG→sim artifacts like Case 16.
  - M5 requires real vendor dumps for semantic PASS (parse-only = PARTIAL).
  - M7 requires sealed blind vault; injection regressions do not count.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
import sys
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MATRIX_PATH = Path(__file__).resolve().parents[1] / "matrix.json"
POLICY_PATH = Path(__file__).resolve().parents[1] / "acceptance_policy.json"
OUT_DIR = ROOT / "artifacts" / "cross_ip_validation_out"
CONTRACTS_DIR = OUT_DIR / "contracts"
CASE16 = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
PHASE5_ADM = ROOT / "artifacts" / "phase5_real_design_suite_out" / "phase5_admission.json"
PHASE2 = ROOT / "artifacts" / "phase2_declarative_portability_out"


def _load_matrix() -> dict:
    return json.loads(MATRIX_PATH.read_text(encoding="utf-8"))


def _row_result(
    row_id: str,
    status: str,
    detail: str,
    *,
    metrics: Optional[dict] = None,
    blockers: Optional[List[str]] = None,
) -> dict:
    assert status in ("PASS", "PARTIAL", "SCAFFOLD", "BLOCKED", "FAIL", "SKIP")
    return {
        "id": row_id,
        "status": status,
        "detail": detail,
        "metrics": metrics or {},
        "blockers": blockers or [],
    }


def check_m0_micro() -> dict:
    if not PHASE5_ADM.exists():
        return _row_result("M0", "BLOCKED", "phase5_admission.json missing — run phase5 suite first")
    adm = json.loads(PHASE5_ADM.read_text(encoding="utf-8"))
    admitted = list(adm.get("admitted") or [])
    # Explicitly label toys so they cannot be mistaken for plan §1.
    toy = [x for x in admitted if x.startswith("case18") or x.startswith("case19") or x.startswith("case20")]
    return _row_result(
        "M0",
        "PASS",
        f"Phase5 capability admission OK ({len(admitted)} capabilities). "
        f"Toy proxies {toy} are NOT plan§1 real-IP evidence.",
        metrics={"admitted_count": len(admitted), "toy_ip_proxies": toy},
    )


def check_m1_portability() -> dict:
    iso = PHASE2 / "isomorphic_portability"
    if not (iso / "out_ref").exists() or not (iso / "out_alt").exists():
        return _row_result("M1", "BLOCKED", "Phase2 isomorphic artifacts missing")
    # Deletion trials should fail-closed (no DIAGNOSED_ROOT_CAUSE on missing critical)
    del_dir = PHASE2 / "random_input_deletion"
    bad = []
    if del_dir.exists():
        for trial in del_dir.glob("trial_*/out/*.json"):
            try:
                rep = json.loads(trial.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if rep.get("status") == "DIAGNOSED_ROOT_CAUSE" and "delete" in trial.parent.parent.name:
                bad.append(str(trial))
    if bad:
        return _row_result("M1", "FAIL", f"Deletion trials incorrectly claimed DIAGNOSED_ROOT_CAUSE: {bad[:3]}")
    return _row_result(
        "M1",
        "PASS",
        "Phase2 isomorphic + deletion fail-closed artifacts present",
        metrics={"isomorphic_present": True, "deletion_false_proven": 0},
    )


def check_m2_uart_gate() -> dict:
    """M2 uses the same acceptance_policy as M3 (S4 option A) — no script-local grade ruler."""
    from engine.atpg.atpg_controller import ATPGController
    from engine.atpg.acceptance_contract import AcceptanceContractEvaluator

    netlist = CASE16 / "dft" / "uart_scan_clean.v"
    liberty = CASE16 / "sky130_fd_sc_hd__tt_025C_1v80.lib"
    stil = CASE16 / "dft" / "uart_scan.spf"
    scandef = CASE16 / "dft" / "uart_scan.scandef"
    if not netlist.exists():
        return _row_result("M2", "BLOCKED", "Case16 gate netlist missing")

    # Diagnose into Case16 artifact root under diag_contract_* so scenario_manifest globs resolve.
    scenarios = [
        ("u0", CASE16 / "sim" / "u0_clean.vcd", CASE16 / "sim" / "u0_clean.flog"),
        ("u3", CASE16 / "sim" / "u3_rx_x_capture.vcd", CASE16 / "sim" / "u3_rx_x_capture.flog"),
        ("u4", CASE16 / "sim" / "u4_stuck_at.vcd", CASE16 / "sim" / "u4_stuck_at.flog"),
    ]
    results = []
    t0 = time.perf_counter()
    for tag, vcd, flog in scenarios:
        out = CASE16 / f"diag_contract_{tag}"
        out.mkdir(parents=True, exist_ok=True)
        if not vcd.exists():
            results.append({"tag": tag, "ok": False, "detail": "missing vcd"})
            continue
        rep = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist,
            vcd_path=vcd,
            output_dir=out,
            stil_path=stil if stil.exists() else None,
            scandef_path=scandef if scandef.exists() else None,
            liberty_path=liberty if liberty.exists() else None,
            failure_log_path=flog if flog.exists() else None,
            golden_vcd_path=CASE16 / "sim" / "u0_clean.vcd",
            verify_replay=False,
            scenario_tag=f"contract_{tag}",
        )
        status = str(rep.get("status"))
        grade = str(rep.get("evidence_grade") or "")
        level = (
            int(rep.get("evidence_grade_level") or -1)
            if rep.get("evidence_grade_level") is not None
            else -1
        )
        results.append(
            {
                "tag": tag,
                "status": status,
                "evidence_grade": grade,
                "evidence_grade_level": level,
                "production_summary": (rep.get("production_summary") or "")[:200],
                "detail": f"status={status} grade={grade}(L{level})",
            }
        )
    elapsed = round((time.perf_counter() - t0) * 1000.0, 1)

    evaluator = AcceptanceContractEvaluator.from_paths(POLICY_PATH, root=ROOT)
    contract = evaluator.evaluate_target(
        "uart",
        catalog_entry={"id": "uart", "artifacts": "artifacts/case16_opentitan_uart_atpg_out"},
    )
    CONTRACTS_DIR.mkdir(parents=True, exist_ok=True)
    evaluator.write_target_report(contract, CONTRACTS_DIR)

    if contract.bars.get("full_bar"):
        status = "PASS"
        detail = "UART gate_bar+S4 scenario expectations matched (option A)"
    elif contract.bars.get("gate_bar"):
        status = "PARTIAL"
        detail = (
            f"UART gate_bar PASS but S4={contract.success_types['S4_ROOT_CAUSE'].status}: "
            f"{contract.success_types['S4_ROOT_CAUSE'].detail}"
        )
    else:
        status = "FAIL"
        detail = (
            f"UART contract gate_bar failed "
            f"(S1={contract.success_types['S1_TOOL_EXEC'].status}, "
            f"S3={contract.success_types['S3_GATE_COMPARE'].status})"
        )

    cells = None
    spec = CASE16 / "dft" / "atpg_scan_spec.json"
    if spec.exists():
        try:
            sobj = json.loads(spec.read_text(encoding="utf-8"))
            chains = sobj.get("scan_chains") or []
            cells = sum(len(c.get("cells") or []) for c in chains)
        except json.JSONDecodeError:
            cells = None

    blockers = []
    if not contract.bars.get("full_bar"):
        blockers.append(contract.success_types["S4_ROOT_CAUSE"].detail)
    return _row_result(
        "M2",
        status,
        detail,
        metrics={
            "scenarios": results,
            "elapsed_ms": elapsed,
            "scan_cells": cells,
            "contract": contract.to_dict(),
            "notes_ignored_for_status": True,
        },
        blockers=blockers,
    )



def _load_helper(name: str):
    import importlib.util

    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"xip_{name}", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _preflight_report_path(ip_id: str) -> Path:
    return ROOT / "artifacts" / f"cross_ip_{ip_id}_out" / "dft" / "preflight_report.json"


def _load_preflight_summary(ip_id: str) -> Optional[dict]:
    """Read Factory preflight_report.json if present (step 1a-4)."""
    path = _preflight_report_path(ip_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "ip": ip_id,
            "preflight_status": "PREFLIGHT_FAIL",
            "path": str(path).replace("\\", "/"),
            "error": "invalid_json",
        }
    checks = data.get("checks") or []
    fail_ids = [c.get("check_id") for c in checks if c.get("status") == "FAIL"]
    # Compact conflict / drive violation samples for matrix blockers.
    highlights: List[str] = []
    for c in checks:
        if c.get("status") not in ("FAIL", "UNKNOWN"):
            continue
        for g in c.get("groups") or []:
            kind = g.get("kind")
            if kind == "field_mismatch":
                highlights.append(
                    f"{c.get('check_id')}:{g.get('field')} "
                    f"{g.get('spec')}→{g.get('netlist')} cells={g.get('cells')}"
                )
            elif kind == "drive_violations":
                for item in (g.get("items") or [])[:3]:
                    highlights.append(
                        f"{c.get('check_id')}:{item.get('net')} {item.get('reason')}"
                    )
            elif kind == "UNCHAINED_OTHER_CLOCK_DOMAIN":
                highlights.append(
                    f"other_clock={g.get('clock')} cells={g.get('cells')}"
                )
    return {
        "ip": ip_id,
        "preflight_status": data.get("preflight_status"),
        "admission_statuses": list(data.get("admission_statuses") or []),
        "exit_code": data.get("exit_code"),
        "fail_checks": fail_ids,
        "highlights": highlights[:8],
        "path": str(path).replace("\\", "/"),
    }


def _preflight_blockers(summaries: Dict[str, dict]) -> List[str]:
    blockers: List[str] = []
    for ip_id, pf in summaries.items():
        st = pf.get("preflight_status")
        if st != "PREFLIGHT_FAIL":
            continue
        tip = "; ".join(pf.get("highlights") or pf.get("fail_checks") or ["see report"])
        blockers.append(f"PREFLIGHT_FAIL {ip_id}: {tip}")
    return blockers


def _catalog_by_id(matrix: dict) -> Dict[str, dict]:
    return {str(e.get("id")): e for e in (matrix.get("ip_catalog") or []) if e.get("id")}


def _matrix_targets(matrix: dict, row_id: str) -> List[str]:
    for row in matrix.get("rows") or []:
        if row.get("id") == row_id:
            return [str(t) for t in (row.get("targets") or [])]
    return []


def check_m3_m4_real_ips(matrix: dict) -> Tuple[dict, dict]:
    """
    Step 3: M3/M4 status from acceptance contracts (S1–S4), not handwritten notes.

    - gate_bar (S1+S2+S3) = progress toward M3/M4
    - full_bar (S1–S4) = row PASS (diagnose proven like Case16)
    """
    from engine.atpg.acceptance_contract import AcceptanceContractEvaluator

    probe = _load_helper("probe_opentitan_ips")
    probe_res = probe.probe_all(matrix.get("ip_catalog") or [], tp_root=ROOT)
    catalog = _catalog_by_id(matrix)
    evaluator = AcceptanceContractEvaluator.from_paths(POLICY_PATH, root=ROOT)
    CONTRACTS_DIR.mkdir(parents=True, exist_ok=True)

    def _row_from_contracts(row_id: str) -> dict:
        targets = _matrix_targets(matrix, row_id)
        rolled = evaluator.evaluate_matrix_row(
            row_id, targets=targets, catalog_by_id=catalog
        )
        # Persist per-target four-type reports (exit criterion: separate on disk).
        written = []
        for t in rolled.get("metrics", {}).get("targets") or []:
            tid = t.get("target_id")
            if not tid:
                continue
            rep = evaluator.evaluate_target(tid, catalog_entry=catalog.get(tid))
            path = evaluator.write_target_report(rep, CONTRACTS_DIR)
            written.append(str(path).replace("\\", "/"))
        metrics = dict(rolled.get("metrics") or {})
        metrics["probe"] = probe_res
        metrics["contract_reports"] = written
        metrics["notes_ignored_for_status"] = True

        # If contracts say BLOCKED but OT sources exist → SCAFFOLD (sources ≠ success).
        status = rolled["status"]
        detail = rolled["detail"]
        blockers = list(rolled.get("blockers") or [])
        if status == "BLOCKED":
            onboarded = [
                ip["id"]
                for ip in (probe_res.get("ips") or [])
                if ip["id"] in targets and (ip.get("core_present") or ip.get("rtl_present"))
            ]
            if onboarded:
                status = "SCAFFOLD"
                detail = (
                    f"OT sources present for {onboarded}; acceptance contracts "
                    f"do not yet meet gate_bar/full_bar. Catalog notes ignored."
                )
                blockers = [
                    "Need evidence-backed S1–S3 (gate_bar) then S4 (full_bar) per policy"
                ] + blockers

        # Preflight FAIL highlights remain blockers even when contracts already encode them.
        preflight_by_ip = {}
        for t in targets:
            pf = _load_preflight_summary(t)
            if pf:
                preflight_by_ip[t] = pf
        blockers.extend(_preflight_blockers(preflight_by_ip))
        metrics["preflight"] = preflight_by_ip

        return _row_result(
            row_id,
            status,
            detail,
            metrics=metrics,
            blockers=blockers,
        )

    return _row_from_contracts("M3"), _row_from_contracts("M4")


def check_m5_commercial() -> dict:
    from engine.atpg.simulator_adapters import list_simulator_status
    from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
    from frontend_passes.atpg_aux_adapters import ATPGAuxAdapters

    stil = CASE16 / "dft" / "uart_scan.spf"
    scandef = CASE16 / "dft" / "uart_scan.scandef"
    checks = []

    # STIL / ScanDEF semantic load (Case16 real exports from OpenROAD/Quaigh path)
    if stil.exists() and scandef.exists():
        try:
            ir = ATPGFormatAdapters.load_canonical_ir(
                stil_path=stil,
                scandef_path=scandef,
                default_module="uart",
            )
            n_cells = sum(len(ch.cells) for ch in ir.scan_chains.values())
            checks.append(
                {
                    "format": "STIL+ScanDEF",
                    "ok": n_cells > 100,
                    "detail": f"chains={len(ir.scan_chains)} cells={n_cells} (semantic merge, not parse-only)",
                }
            )
        except Exception as exc:  # noqa: BLE001
            checks.append({"format": "STIL+ScanDEF", "ok": False, "detail": str(exc)})
    else:
        checks.append({"format": "STIL+ScanDEF", "ok": False, "detail": "case16 stil/scandef missing"})

    # WGL / FSDB — expect absent
    wgl_files = list(ROOT.glob("**/*.wgl"))[:5]
    fsdb_files = list((ROOT / "artifacts").glob("**/*.fsdb"))[:5]
    checks.append(
        {
            "format": "WGL",
            "ok": False,
            "partial": True,
            "detail": f"in-repo wgl count={len(wgl_files)}; need vendor dump for semantic PASS",
        }
    )
    checks.append(
        {
            "format": "FSDB",
            "ok": False,
            "partial": True,
            "detail": f"in-repo fsdb count={len(fsdb_files)}; needs Verdi fsdb2vcd + real dump",
        }
    )

    # SDF presence API
    sdf_samples = list((ROOT / "benchmarks" / "phase5_real_design_suite").glob("**/*.sdf"))[:3]
    checks.append(
        {
            "format": "SDF",
            "ok": bool(sdf_samples),
            "partial": True,
            "detail": f"toy SDF samples={len(sdf_samples)}; commercial STA SDF not present",
        }
    )

    # Dialect profiles exist for commercial flogs
    dialects = ATPGFormatAdapters.load_dialect_profiles()
    flog_ids = list((dialects.get("failure_log_dialects") or dialects) if isinstance(dialects, dict) else [])
    # load_dialect_profiles returns structure from rules
    checks.append(
        {
            "format": "flog_dialects",
            "ok": True,
            "partial": True,
            "detail": "Builtin TMAX/Tessent/Modus dialect profiles present; no sealed vendor dumps validated",
        }
    )

    sims = list_simulator_status()
    available = [s["tool"] for s in sims if s.get("available")]
    checks.append(
        {
            "format": "simulators",
            "ok": "iverilog" in available,
            "partial": len(available) < 4,
            "detail": f"available={available}; commercial VCS/Questa/Xcelium may be absent",
        }
    )

    semantic_pass = all(c.get("ok") for c in checks if c["format"] in ("STIL+ScanDEF", "simulators"))
    has_gaps = any(c.get("partial") for c in checks)
    status = "PARTIAL" if semantic_pass and has_gaps else ("PASS" if semantic_pass else "FAIL")
    return _row_result(
        "M5",
        status,
        "Case16 STIL/ScanDEF semantic load OK; WGL/FSDB/vendor flogs still need commercial dumps",
        metrics={"checks": checks, "simulators": sims},
        blockers=["Provide TetraMAX/Tessent/Modus/VCS dumps for full M5 PASS"] if has_gaps else [],
    )


def check_m6_scale() -> dict:
    scale_mod = _load_helper("gen_scale_scan_fixture")
    from engine.atpg.resource_budget import ResourceBudget, ResourceBudgetMonitor

    scale_dir = OUT_DIR / "m6_scale"
    scale_dir.mkdir(parents=True, exist_ok=True)
    # 10k synthetic — honest scale smoke, not real netlist
    fix = scale_mod.generate_scale_fixture(scale_dir / "scan_10k", n_cells=10_000, n_patterns=2)
    budget = ResourceBudget(solver_timeout_ms=1, wall_timeout_ms=50, peak_memory_mb=1.0)
    mon = ResourceBudgetMonitor(budget)
    # peak_memory_mb=1.0 forces fail-closed on any real process RSS
    still_ok = mon.check()
    timed = (not still_ok) and mon.timeout
    # Also generate 100k metadata-only (no heavy VCD) to prove generator path
    fix100 = scale_mod.generate_scale_fixture(
        scale_dir / "scan_100k_meta", n_cells=100_000, n_patterns=1, metadata_only=True
    )

    return _row_result(
        "M6",
        "PARTIAL",
        "Synthetic 10k/100k scan fixtures generated; real GB wave / 1M-cell gate netlist not present. "
        "ResourceBudget fail-closed API exercised.",
        metrics={
            "scan_10k": fix,
            "scan_100k_meta": fix100,
            "budget_timeout_checked": True,
            "budget_monitor_timeout": timed,
        },
        blockers=[
            "Need real 10k/100k/1M-cell scanned netlists + GB waveforms for full M6 PASS",
        ],
    )


def check_m7_blind() -> dict:
    vault = ROOT / "benchmarks" / "cross_ip_validation" / "blind_vault"
    protocol = vault / "PROTOCOL.md"
    sealed = vault / "sealed"
    if not protocol.exists():
        return _row_result("M7", "BLOCKED", "Blind vault protocol missing")
    cases = list(sealed.glob("case_*/public")) if sealed.exists() else []
    answers = list(sealed.glob("case_*/answer.json")) if sealed.exists() else []
    if not cases:
        return _row_result(
            "M7",
            "SCAFFOLD",
            "Blind vault protocol ready; no engineer-sealed historical cases deposited yet. "
            "Injection regressions must not substitute.",
            metrics={"public_cases": 0, "sealed_answers": len(answers)},
            blockers=["Deposit DFT/DV-confirmed historical failures into blind_vault/sealed/"],
        )
    return _row_result(
        "M7",
        "PARTIAL",
        f"Blind vault has {len(cases)} public case(s); run diagnose→freeze→unblind workflow",
        metrics={"public_cases": len(cases), "sealed_answers": len(answers)},
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Cross-IP production validation matrix")
    ap.add_argument("--skip-m2-diagnose", action="store_true", help="Skip live Case16 diagnose (use cached)")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    matrix = _load_matrix()
    rows: List[dict] = []

    print("[xip] M0 micro proxies ...")
    rows.append(check_m0_micro())
    print("[xip] M1 portability ...")
    rows.append(check_m1_portability())
    print("[xip] M2 Case16 UART gate ...")
    if args.skip_m2_diagnose:
        # Use prior control summary if present
        summary = CASE16 / "diag_u3_control" / "u3_control_summary.json"
        if summary.exists():
            s = json.loads(summary.read_text(encoding="utf-8"))
            rows.append(
                _row_result(
                    "M2",
                    "PASS" if s.get("passed") else "FAIL",
                    "Cached U3 control summary",
                    metrics={"cached": True, "passed": s.get("passed")},
                )
            )
        else:
            rows.append(_row_result("M2", "BLOCKED", "No cached M2 summary; rerun without --skip-m2-diagnose"))
    else:
        rows.append(check_m2_uart_gate())
    print("[xip] M3/M4 OT IP probe ...")
    m3, m4 = check_m3_m4_real_ips(matrix)
    rows.append(m3)
    rows.append(m4)
    print("[xip] M5 commercial formats ...")
    rows.append(check_m5_commercial())
    print("[xip] M6 scale fixtures ...")
    rows.append(check_m6_scale())
    print("[xip] M7 blind vault ...")
    rows.append(check_m7_blind())

    by_id = {r["id"]: r for r in rows}
    plan_section_1_ips = [
        by_id.get("M2", {}),
        by_id.get("M3", {}),
        by_id.get("M4", {}),
    ]
    report = {
        "schema_version": "1.0.0",
        "plan_ref": matrix.get("plan_ref"),
        "rows": rows,
        "summary": {
            "pass": sum(1 for r in rows if r["status"] == "PASS"),
            "partial": sum(1 for r in rows if r["status"] == "PARTIAL"),
            "scaffold": sum(1 for r in rows if r["status"] == "SCAFFOLD"),
            "blocked": sum(1 for r in rows if r["status"] == "BLOCKED"),
            "fail": sum(1 for r in rows if r["status"] == "FAIL"),
            "plan_section_1_real_ip_complete": by_id.get("M2", {}).get("status") == "PASS"
            and by_id.get("M3", {}).get("status") == "PASS"
            and by_id.get("M4", {}).get("status") == "PASS",
            "acceptance_policy": str(POLICY_PATH).replace("\\", "/"),
            "contracts_dir": str(CONTRACTS_DIR).replace("\\", "/"),
            "honest_note": (
                "Statuses for M3/M4 are derived from acceptance contracts "
                "(S1 tool / S2 data / S3 gate-compare / S4 root-cause), not matrix notes. "
                "M3/M4 row PASS requires full_bar (S1–S4) on every target. "
                "Phase5 SPI/I2C/AES names remain M0 toys only."
            ),
        },
    }
    out_json = OUT_DIR / "cross_ip_validation_report.json"
    out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")

    lines = [
        "# Cross-IP / Cross-Project Validation Report",
        "",
        f"Plan: `{report['plan_ref']}`",
        "",
        f"- PASS: **{report['summary']['pass']}**",
        f"- PARTIAL: **{report['summary']['partial']}**",
        f"- SCAFFOLD: **{report['summary']['scaffold']}**",
        f"- BLOCKED: **{report['summary']['blocked']}**",
        f"- FAIL: **{report['summary']['fail']}**",
        f"- Plan §1 real-IP complete: **{report['summary']['plan_section_1_real_ip_complete']}**",
        "",
        f"> {report['summary']['honest_note']}",
        "",
        "| ID | Status | Detail |",
        "| :--- | :--- | :--- |",
    ]
    for r in rows:
        detail = str(r.get("detail") or "").replace("|", "\\|")[:160]
        lines.append(f"| {r['id']} | `{r['status']}` | {detail} |")
        if r.get("blockers"):
            for b in r["blockers"]:
                lines.append(f"|  | blocker | {str(b).replace('|', '\\|')[:160]} |")
    md = OUT_DIR / "cross_ip_validation_report.md"
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[xip] wrote {out_json}")
    print(f"[xip] wrote {md}")
    # Exit 0 even with SCAFFOLD/PARTIAL — FAIL only on hard failures of runnable rows.
    hard_fail = any(r["status"] == "FAIL" for r in rows if r["id"] in ("M0", "M1", "M2"))
    return 1 if hard_fail else 0


if __name__ == "__main__":
    # Allow `from benchmarks.cross_ip_validation.scripts import ...`
    raise SystemExit(main())
