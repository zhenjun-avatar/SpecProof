#!/usr/bin/env python3
"""
Case 20 — Production Scan Debug Pack runner (Skill-aligned).

Steps (traceproof-atpg-debug):
  0/2) validate_atpg_specs on sram_ctrl netlist + Spec + sample flog
  3)   ATPGController diagnose for each scenario in scenario_manifest.json
  4)   Phase 11 grade vs declared expected (S4 option A for counts_toward_s4)

Does not source WSL env or artifacts/_*.sh.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


ROOT = Path(__file__).resolve().parents[3]
CASE = ROOT / "benchmarks" / "case20_production_scan_debug"
MANIFEST = CASE / "scenario_manifest.json"
DEFAULT_DUT = ROOT / "artifacts" / "cross_ip_sram_ctrl_out"
OUT_DEFAULT = ROOT / "artifacts" / "case20_production_scan_debug_out"
SKILL_VALIDATE = ROOT / ".cursor" / "skills" / "traceproof-atpg-debug" / "scripts" / "validate_atpg_specs.py"
SKILL_SAMPLE = ROOT / ".cursor" / "skills" / "traceproof-atpg-debug" / "scripts" / "sample_unknown_dialect.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.atpg_controller import ATPGController  # noqa: E402
from engine.atpg.acceptance_contract import AcceptanceContractEvaluator  # noqa: E402


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _find_netlist(dft: Path) -> Path:
    hits = list(dft.glob("*_scan_clean.v"))
    if not hits:
        raise SystemExit(f"no *_scan_clean.v under {dft}")
    return hits[0]


def _find_liberty() -> Optional[Path]:
    env = os.environ.get("TRACEPROOF_SKY130_LIB") or os.environ.get("SKY130_LIB")
    if env and Path(env).exists():
        return Path(env)
    for cand in (
        ROOT / "artifacts" / "case16_opentitan_uart_atpg_out" / "sky130_fd_sc_hd__tt_025C_1v80.lib",
        DEFAULT_DUT / "sky130_fd_sc_hd__tt_025C_1v80.lib",
    ):
        if cand.exists():
            return cand
    return None


def _find_scandef(dft: Path) -> Optional[Path]:
    hits = sorted(dft.glob("*_scan.scandef"))
    return hits[0] if hits else None


def _run_validate(netlist: Path, spec: Path, flog: Optional[Path], liberty: Optional[Path]) -> Dict[str, Any]:
    if not SKILL_VALIDATE.exists():
        return {"ok": False, "detail": f"missing {SKILL_VALIDATE}"}
    cmd = [
        sys.executable,
        str(SKILL_VALIDATE),
        "--rtl",
        str(netlist),
        "--spec",
        str(spec),
    ]
    if liberty:
        cmd.extend(["--liberty", str(liberty)])
    if flog and flog.exists():
        cmd.extend(["--flog", str(flog)])
    scandef = _find_scandef(spec.parent)
    if scandef:
        cmd.extend(["--scandef", str(scandef)])
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout_tail": (proc.stdout or "")[-2000:],
        "stderr_tail": (proc.stderr or "")[-2000:],
    }


def _run_sample_dialect(flog: Path) -> Dict[str, Any]:
    if not SKILL_SAMPLE.exists() or not flog.exists():
        return {"ok": False, "skipped": True}
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, str(SKILL_SAMPLE), "--flog", str(flog)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout_tail": (proc.stdout or "")[-1500:],
    }


def _check_expected(rep: dict, expected: dict) -> Tuple[bool, str]:
    status = str(rep.get("status") or "")
    allow = list(expected.get("status_in") or [])
    forbid = list(expected.get("forbid_status") or [])
    if allow and status not in allow:
        return False, f"status {status!r} not in {allow}"
    if status in forbid:
        return False, f"status {status!r} forbidden"
    gmin = expected.get("evidence_grade_level_min")
    gmax = expected.get("evidence_grade_level_max")
    if gmin is not None or gmax is not None:
        level = rep.get("evidence_grade_level")
        if level is None:
            return False, "missing evidence_grade_level"
        level_i = int(level)
        if gmin is not None and level_i < int(gmin):
            return False, f"grade_level {level_i} < min {gmin}"
        if gmax is not None and level_i > int(gmax):
            return False, f"grade_level {level_i} > max {gmax}"
    return True, "ok"


def run_case20(
    *,
    dut_root: Path,
    out_dir: Path,
    scenario_ids: Optional[List[str]] = None,
    skip_validate: bool = False,
) -> Dict[str, Any]:
    man = _load(MANIFEST)
    dft = dut_root / "dft"
    sim = dut_root / "sim"
    if not dft.is_dir():
        raise SystemExit(f"DUT DFT missing: {dft} (run Cross-IP gate 01–05 for sram_ctrl first)")

    netlist = _find_netlist(dft)
    spec = dft / "atpg_scan_spec.json"
    if not spec.exists():
        raise SystemExit(f"missing {spec}")
    liberty = _find_liberty()
    scandef = _find_scandef(dft)
    out_dir.mkdir(parents=True, exist_ok=True)

    scenarios = [s for s in (man.get("scenarios") or []) if isinstance(s, dict) and s.get("id")]
    if scenario_ids:
        want = set(scenario_ids)
        scenarios = [s for s in scenarios if s["id"] in want]

    # Skill step 0/2 — dialect sample + Spec validation on a fault flog
    sample_flog = dut_root / "sim" / "declared_u4_stuck_at.flog"
    if not sample_flog.exists():
        sample_flog = dut_root / "sim" / "declared_b2_scan_en_drop.flog"
    dialect = _run_sample_dialect(sample_flog)
    validate = (
        {"ok": True, "skipped": True}
        if skip_validate
        else _run_validate(netlist, spec, sample_flog if sample_flog.exists() else None, liberty)
    )

    golden = None
    for cand in (sim / "declared_u0_clean.vcd", sim / "u0_clean.vcd", sim / "declared_b0_clean.vcd"):
        if cand.exists():
            golden = cand
            break

    results: List[Dict[str, Any]] = []
    for sc in scenarios:
        sid = str(sc["id"])
        vcd = dut_root / str(sc.get("sim_vcd") or f"sim/declared_{sid}.vcd")
        flog_p = dut_root / str(sc.get("sim_flog") or f"sim/declared_{sid}.flog")
        sc_netlist = (dut_root / str(sc["netlist"])) if sc.get("netlist") else netlist
        sc_spec = (dut_root / str(sc["scan_spec"])) if sc.get("scan_spec") else spec
        if "scandef" in sc:
            sc_scandef = (dut_root / str(sc["scandef"])) if sc.get("scandef") else None
        else:
            sc_scandef = scandef
        if "golden_vcd" in sc:
            sc_golden = (dut_root / str(sc["golden_vcd"])) if sc.get("golden_vcd") else None
        else:
            sc_golden = golden if sid != "p0_clean" else None
        diag_out = out_dir / f"diag_{sid}"
        entry: Dict[str, Any] = {
            "id": sid,
            "fault_class": sc.get("fault_class"),
            "counts_toward_s4": bool(sc.get("counts_toward_s4")),
            "vcd": str(vcd).replace("\\", "/"),
        }
        if not vcd.exists():
            entry.update({"ok": False, "match": False, "detail": f"missing VCD {vcd}"})
            results.append(entry)
            continue
        diag_out.mkdir(parents=True, exist_ok=True)
        rep = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=sc_netlist,
            vcd_path=vcd,
            output_dir=diag_out,
            liberty_path=liberty,
            scandef_path=sc_scandef,
            scan_spec_json=sc_spec,
            failure_log_path=flog_p if flog_p.exists() else None,
            golden_vcd_path=sc_golden,
            verify_replay=False,
            scenario_tag=f"case20_{sid}",
        )
        match, detail = _check_expected(rep, sc.get("expected") or {})
        entry.update(
            {
                "ok": True,
                "match": match,
                "detail": detail,
                "status": rep.get("status"),
                "evidence_grade": rep.get("evidence_grade"),
                "evidence_grade_level": rep.get("evidence_grade_level"),
                "admission_status": rep.get("admission_status"),
                "out": str(diag_out).replace("\\", "/"),
            }
        )
        results.append(entry)
        print(
            f"[case20] {sid} -> {entry.get('status')} "
            f"grade={entry.get('evidence_grade')} L{entry.get('evidence_grade_level')} "
            f"match={match} ({detail})"
        )

    s4 = [r for r in results if r.get("counts_toward_s4")]
    s4_pass = bool(s4) and all(r.get("match") for r in s4)
    all_match = all(r.get("match") for r in results if r.get("ok"))
    any_missing = any(not r.get("ok") for r in results)

    # Optional: AcceptanceContractEvaluator on DUT root for gate/full_bar context
    bars: Dict[str, Any] = {}
    policy = ROOT / "benchmarks" / "cross_ip_validation" / "acceptance_policy.json"
    if policy.exists():
        try:
            ev = AcceptanceContractEvaluator.from_paths(policy, root=ROOT)
            rep_bar = ev.evaluate_target(
                "sram_ctrl",
                catalog_entry={"id": "sram_ctrl", "artifacts": "artifacts/cross_ip_sram_ctrl_out"},
            )
            bars = {
                "gate_bar": rep_bar.bars.get("gate_bar"),
                "full_bar": rep_bar.bars.get("full_bar"),
                "S4": rep_bar.success_types.get("S4_ROOT_CAUSE").status
                if "S4_ROOT_CAUSE" in rep_bar.success_types
                else None,
            }
        except Exception as exc:  # noqa: BLE001 — report only
            bars = {"error": str(exc)}

    summary = {
        "case_id": "case20_production_scan_debug",
        "synthetic": False,
        "dut": "sram_ctrl",
        "dut_artifact_root": str(dut_root).replace("\\", "/"),
        "skill": "traceproof-atpg-debug",
        "validate": validate,
        "dialect_sample": dialect,
        "liberty": str(liberty).replace("\\", "/") if liberty else None,
        "scenarios": results,
        "s4_option_a_pass": s4_pass,
        "all_expected_match": all_match and not any_missing,
        "acceptance_bars": bars,
    }
    out_json = out_dir / "case20_summary.json"
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[case20] wrote {out_json}")
    print(
        f"[case20] s4_option_a_pass={s4_pass} all_expected_match={summary['all_expected_match']} bars={bars}"
    )
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Case 20 production scan debug pack")
    ap.add_argument("--dut-root", type=Path, default=DEFAULT_DUT)
    ap.add_argument("--out", type=Path, default=OUT_DEFAULT)
    ap.add_argument("--scenario-id", action="append", default=None)
    ap.add_argument("--skip-validate", action="store_true")
    args = ap.parse_args(argv)

    summary = run_case20(
        dut_root=args.dut_root.resolve(),
        out_dir=args.out.resolve(),
        scenario_ids=args.scenario_id,
        skip_validate=args.skip_validate,
    )
    if not summary.get("all_expected_match"):
        return 1
    if not summary.get("s4_option_a_pass"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
