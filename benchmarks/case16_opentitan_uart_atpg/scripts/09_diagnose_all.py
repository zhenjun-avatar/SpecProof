#!/usr/bin/env python3
"""Run TraceProof ATPG diagnosis on Case 16 OpenTitan UART scan scenarios."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "artifacts" / "case16_opentitan_uart_atpg_out"
DFT = OUT / "dft"
SIM = OUT / "sim"

SCENARIOS = [
    ("u0_clean", "auto", None),
    ("u1_reset_during_shift", "shift_broken", SIM / "u1_reset_during_shift.flog"),
    ("u2_scan_en_drop", "auto", SIM / "u2_scan_en_drop.flog"),
    ("u3_rx_x_capture", "capture_x", SIM / "u3_rx_x_capture.flog"),
    ("u4_stuck_at", "shift_broken", SIM / "u4_stuck_at.flog"),
    ("u5_incomplete", "auto", None),
]


def main() -> int:
    summary = []
    rc = 0
    for scen, mode, flog in SCENARIOS:
        out_dir = OUT / f"diag_{scen.split('_')[0]}"
        cmd = [
            sys.executable,
            str(ROOT / "traceproof_cli.py"),
            "atpg-diagnose",
            "--rtl",
            str(DFT / "uart_scan_clean.v"),
            "--liberty",
            str(OUT / "sky130_fd_sc_hd__tt_025C_1v80.lib"),
            "--scan-spec",
            str(DFT / "atpg_scan_spec.json"),
            "--stil",
            str(DFT / "uart_scan.spf"),
            "--scandef",
            str(DFT / "uart_scan.scandef"),
            "--vcd",
            str(SIM / f"{scen}.vcd"),
            "--mode",
            mode,
            "--tag",
            f"case16_{scen}",
            "-o",
            str(out_dir),
        ]
        if flog is not None and flog.exists() and flog.stat().st_size > 0:
            cmd.extend(["--flog", str(flog)])
        print(f"[case16] diagnose {scen} mode={mode}", flush=True)
        proc = subprocess.run(cmd, cwd=str(ROOT), text=True, capture_output=True)
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        reports = sorted(out_dir.glob("atpg_diagnosis_*.json"))
        rec = {"scenario": scen, "mode": mode, "returncode": proc.returncode}
        if reports:
            data = json.loads(reports[-1].read_text(encoding="utf-8"))
            rec.update(
                {
                    "status": data.get("status"),
                    "evidence_status": data.get("evidence_status"),
                    "diagnosed_mode": data.get("diagnosed_mode"),
                    "root_cause_summary": data.get("root_cause_summary"),
                    "report": str(reports[-1]),
                }
            )
        else:
            rec["status"] = "NO_REPORT"
            rc = 1
        if proc.returncode not in (0, 1):
            rc = proc.returncode
        summary.append(rec)
    summary_path = OUT / "diag_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[case16] wrote {summary_path}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
