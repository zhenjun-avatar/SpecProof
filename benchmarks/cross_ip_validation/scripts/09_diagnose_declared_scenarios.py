#!/usr/bin/env python3
"""
Flow step 09: diagnose each counts_toward_s4 scenario from scenario_manifest.

Reads structural diagnosis_glob / sim artifacts under the IP artifact root.
Does NOT invent fault injection targets — scenarios must already have VCD/flog
from flow 08 (or Case16 legacy sim/). Writes reports under diag_contract_<id>/.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.atpg.atpg_controller import ATPGController  # noqa: E402


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_manifest(art: Path, manifest: Path | None) -> Path:
    if manifest and manifest.exists():
        return manifest
    for rel in (
        "scenarios/scenario_manifest.json",
        "dft/scenario_manifest.json",
        "scenario_manifest.json",
    ):
        p = art / rel
        if p.exists():
            return p
    raise SystemExit(f"scenario_manifest not found under {art}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Diagnose declared scenarios (flow 09)")
    ap.add_argument("--artifact-root", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, default=None)
    ap.add_argument("--netlist", type=Path, default=None)
    ap.add_argument("--liberty", type=Path, default=None)
    ap.add_argument("--stil", type=Path, default=None)
    ap.add_argument("--scandef", type=Path, default=None)
    ap.add_argument("--scan-spec", type=Path, default=None)
    ap.add_argument("--golden-vcd", type=Path, default=None)
    ap.add_argument(
        "--all-scenarios",
        action="store_true",
        help="Include scenarios with counts_toward_s4=false (blind-test manifests).",
    )
    ap.add_argument("--scenario-id", action="append", default=None)
    args = ap.parse_args()

    art = args.artifact_root.resolve()
    man_path = _resolve_manifest(art, args.manifest)
    man = _load(man_path)
    dft = art / "dft"
    sim = art / "sim"

    netlist = args.netlist
    if netlist is None:
        cands = list(dft.glob("*_scan_clean.v"))
        if not cands:
            raise SystemExit(f"no *_scan_clean.v under {dft}")
        netlist = cands[0]

    scenarios = [
        s
        for s in (man.get("scenarios") or [])
        if isinstance(s, dict)
        and (args.all_scenarios or args.scenario_id or s.get("counts_toward_s4", True))
    ]
    if args.scenario_id:
        want = set(args.scenario_id)
        scenarios = [s for s in scenarios if s.get("id") in want]
    summary = []
    for sc in scenarios:
        sid = str(sc["id"])
        # VCD/flog resolution order:
        # 1) explicit sim_vcd / sim_flog in scenario
        # 2) flow-08 declared_<id>.*
        # 3) Case16/legacy sim/<id>.*
        vcd = None
        flog = None
        if sc.get("sim_vcd"):
            vcd = art / str(sc["sim_vcd"])
        if sc.get("sim_flog"):
            flog = art / str(sc["sim_flog"])
        if vcd is None:
            for cand in (sim / f"declared_{sid}.vcd", sim / f"{sid}.vcd"):
                if cand.exists():
                    vcd = cand
                    break
        if flog is None:
            for cand in (sim / f"declared_{sid}.flog", sim / f"{sid}.flog"):
                if cand.exists():
                    flog = cand
                    break
        short = sid.split("_")[0]
        # Blind / non-u* scenarios get isolated diag dirs (do not clobber S4 diag_contract_*).
        if sid.startswith("b") or short not in ("u0", "u1", "u2", "u3", "u4", "u5"):
            out = art / f"diag_blind_{sid}"
        elif short in ("u0", "u1", "u2", "u3", "u4", "u5"):
            out = art / f"diag_contract_{short}"
        else:
            out = art / f"diag_contract_{sid}"
        if vcd is None or not vcd.exists():
            summary.append({"id": sid, "ok": False, "detail": f"missing VCD for {sid}"})
            continue
        out.mkdir(parents=True, exist_ok=True)
        golden = args.golden_vcd
        if golden is None:
            for cand in (
                sim / "declared_b0_clean.vcd",
                sim / "declared_u0_clean.vcd",
                sim / "u0_clean.vcd",
            ):
                if cand.exists():
                    golden = cand
                    break
        # Prefer clean declared VCD as golden when diagnosing fault scenarios.
        if sid != "b0_clean" and sid != "u0_clean":
            for cand in (sim / "declared_b0_clean.vcd", sim / "declared_u0_clean.vcd"):
                if cand.exists():
                    golden = cand
                    break
        rep = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=netlist,
            vcd_path=vcd,
            output_dir=out,
            stil_path=args.stil,
            scandef_path=args.scandef,
            liberty_path=args.liberty,
            scan_spec_json=args.scan_spec or (dft / "atpg_scan_spec.json"),
            failure_log_path=flog if flog is not None and flog.exists() else None,
            golden_vcd_path=golden,
            verify_replay=False,
            scenario_tag=f"blind_{sid}" if sid.startswith("b") else f"contract_{short}",
        )
        summary.append(
            {
                "id": sid,
                "ok": True,
                "status": rep.get("status"),
                "evidence_grade": rep.get("evidence_grade"),
                "evidence_grade_level": rep.get("evidence_grade_level"),
                "vcd": str(vcd).replace("\\", "/"),
                "out": str(out).replace("\\", "/"),
            }
        )
        print(f"[09] {sid} -> {rep.get('status')} grade={rep.get('evidence_grade')}")

    out_json = art / "scenarios" / "diagnose_summary.json"
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps({"manifest": str(man_path).replace("\\", "/"), "scenarios": summary}, indent=2), encoding="utf-8")
    print(f"[09] wrote {out_json}")
    return 0 if all(s.get("ok") for s in summary) else 1


if __name__ == "__main__":
    raise SystemExit(main())
