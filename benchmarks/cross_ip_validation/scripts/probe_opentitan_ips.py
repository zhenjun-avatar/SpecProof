#!/usr/bin/env python3
"""Probe OpenTitan IP availability for cross-IP onboarding (plan §1)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Optional


def default_ot_root() -> str:
    """Return OT root as a POSIX path string (WSL-friendly)."""
    env = os.environ.get("OT_ROOT") or os.environ.get("OPENTITAN_ROOT")
    if env:
        return str(env).replace("\\", "/")
    return (Path.home() / "src" / "opentitan").as_posix()


def _posix(path_like: object) -> str:
    return str(path_like).replace("\\", "/")


def _gate_artifacts_ready(ip_id: str, root: Path) -> bool:
    """True only when Case16-equivalent gate dumps exist for this IP."""
    if ip_id == "uart":
        case16 = root / "artifacts" / "case16_opentitan_uart_atpg_out"
        # When called from TraceProof root context
        return False  # filled by probe_all with tp_root


def probe_ip(
    entry: dict,
    *,
    ot_root: str,
    tp_root: Path,
) -> dict:
    ip_id = str(entry.get("id") or "")
    ot_name = entry.get("opentitan_ip")
    status_declared = entry.get("status")
    ot = _posix(ot_root)
    out: Dict[str, object] = {
        "id": ip_id,
        "opentitan_ip": ot_name,
        "declared_status": status_declared,
        "ot_root": ot,
        "core_present": False,
        "rtl_present": False,
        "gate_artifacts_ready": False,
        "approx_scan_cells": entry.get("approx_scan_cells"),
        "stress": list(entry.get("stress") or []),
        "detail": "",
    }
    if ip_id == "uart":
        art = tp_root / "artifacts" / "case16_opentitan_uart_atpg_out"
        net = art / "dft" / "uart_scan_clean.v"
        out["core_present"] = True
        out["rtl_present"] = True
        out["gate_artifacts_ready"] = net.exists()
        out["detail"] = "Case16 complete gate flow" if net.exists() else "UART artifacts incomplete"
        out["artifacts"] = str(art)
        return out

    if not ot_name:
        out["detail"] = entry.get("note") or "external IP not in OT tree"
        return out

    # Native POSIX path check (Linux / WSL Python)
    ip_dir = Path(ot) / "hw" / "ip" / str(ot_name)
    core = entry.get("core_file")
    core_path = Path(ot) / str(core) if core else None
    out["rtl_present"] = ip_dir.exists()
    out["core_present"] = bool(core_path and core_path.exists()) or (
        ip_dir.exists() and any(ip_dir.glob("*.core"))
    )
    scaffold = tp_root / "benchmarks" / "cross_ip_validation" / "ip_onboarding" / ip_id
    out["scaffold_dir"] = str(scaffold)
    out["scaffold_present"] = scaffold.exists()
    art = tp_root / "artifacts" / f"cross_ip_{ip_id}_out"
    gate = art / "dft" / f"{ip_id}_scan_clean.v"
    u0_log = art / "sim" / "u0_clean.log"
    u0_pass = False
    if u0_log.exists():
        try:
            u0_pass = "mismatches=0" in u0_log.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            u0_pass = False
    out["gate_artifacts_ready"] = gate.exists()
    out["u0_chain_pass"] = u0_pass
    if gate.exists() and u0_pass:
        out["detail"] = "gate artifacts + U0 chain integrity PASS"
    elif gate.exists():
        out["detail"] = "gate artifacts ready; U0 chain integrity not yet PASS"
    elif out["core_present"] or out["rtl_present"]:
        out["detail"] = "OT sources present; awaiting synth→scan→ATPG→sim"
    else:
        out["detail"] = "OT IP directory missing"
    return out


def probe_all(
    catalog: List[dict],
    ot_root: Optional[object] = None,
    tp_root: Optional[Path] = None,
) -> dict:
    ot = _posix(ot_root or default_ot_root())
    tp = tp_root or Path(__file__).resolve().parents[3]
    ips = [probe_ip(e, ot_root=ot, tp_root=tp) for e in catalog]
    # On Windows host, OT usually lives inside WSL — always re-probe via `wsl`.
    needs_wsl = os.name == "nt" and ot.startswith("/home/")
    if needs_wsl:
        import subprocess

        for ip in ips:
            if ip["id"] == "uart":
                continue
            ot_name = ip.get("opentitan_ip")
            if not ot_name:
                continue
            cmd = (
                f"test -d '{ot}/hw/ip/{ot_name}' && echo RTL; "
                f"compgen -G '{ot}/hw/ip/{ot_name}/*.core' >/dev/null && echo CORE"
            )
            try:
                cp = subprocess.run(
                    ["wsl", "-e", "bash", "-lc", cmd],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                text = cp.stdout or ""
                ip["rtl_present"] = "RTL" in text
                ip["core_present"] = "CORE" in text
                if ip.get("gate_artifacts_ready"):
                    ip["detail"] = "gate artifacts ready"
                elif ip["rtl_present"] or ip["core_present"]:
                    ip["detail"] = "OT sources present (via WSL); awaiting synth→scan→ATPG→sim"
                else:
                    ip["detail"] = f"WSL probe miss for {ot_name}"
            except (OSError, subprocess.TimeoutExpired) as exc:
                ip["detail"] = f"WSL probe failed: {exc}"
    return {
        "ot_root": ot,
        "needs_wsl": needs_wsl,
        "ips": ips,
    }


def main() -> int:
    matrix = json.loads(
        (Path(__file__).resolve().parents[1] / "matrix.json").read_text(encoding="utf-8")
    )
    res = probe_all(matrix.get("ip_catalog") or [])
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
