"""
Step 4: Lightweight L1 screen before full GateLibertyCompiler parse.

Uses Control Inventory (regex) + Spec/ScanDEF presence/size checks.
Fail-closed when scan scale exceeds budget without memory blackbox admission.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from engine.atpg.control_inventory import ControlInventoryExtractor


@dataclass
class L1ScreenResult:
    status: str  # PASS | FAIL | WARN
    admission_status: str
    blocking: bool
    detail: str
    elapsed_seconds: float
    checks: List[dict] = field(default_factory=list)
    inventory_summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "schema_version": "1.0.0",
            "status": self.status,
            "admission_status": self.admission_status,
            "blocking": self.blocking,
            "detail": self.detail,
            "elapsed_seconds": self.elapsed_seconds,
            "checks": list(self.checks),
            "inventory_summary": dict(self.inventory_summary),
        }


class L1Screen:
    """Pre-parse scale / control screen for diagnose."""

    DEFAULT_MAX_SCAN_CELLS_WITHOUT_BLACKBOX = 20000
    DEFAULT_MAX_NETLIST_BYTES_WITHOUT_BLACKBOX = 18 * 1024 * 1024

    @classmethod
    def run(
        cls,
        *,
        netlist_path: Path,
        top_module: Optional[str] = None,
        scan_spec_json: Optional[Path] = None,
        scandef_path: Optional[Path] = None,
        semantics_profile: Optional[str] = None,
        max_scan_cells: Optional[int] = None,
        max_netlist_bytes: Optional[int] = None,
        allow_memory_blackbox: Optional[bool] = None,
    ) -> L1ScreenResult:
        t0 = time.perf_counter()
        checks: List[dict] = []
        netlist_path = Path(netlist_path)
        max_cells = (
            cls.DEFAULT_MAX_SCAN_CELLS_WITHOUT_BLACKBOX
            if max_scan_cells is None
            else int(max_scan_cells)
        )
        max_bytes = (
            cls.DEFAULT_MAX_NETLIST_BYTES_WITHOUT_BLACKBOX
            if max_netlist_bytes is None
            else int(max_netlist_bytes)
        )

        if not netlist_path.exists():
            return L1ScreenResult(
                status="FAIL",
                admission_status="INSUFFICIENT_EVIDENCE",
                blocking=True,
                detail=f"L1: netlist missing: {netlist_path}",
                elapsed_seconds=round(time.perf_counter() - t0, 4),
                checks=[{"id": "L1_NETLIST_PRESENT", "status": "FAIL"}],
            )

        size_b = netlist_path.stat().st_size
        checks.append(
            {
                "id": "L1_NETLIST_PRESENT",
                "status": "PASS",
                "netlist_bytes": size_b,
            }
        )

        spec = cls._load_json(scan_spec_json) if scan_spec_json else None
        memory_bb = bool(allow_memory_blackbox)
        if allow_memory_blackbox is None and spec is not None:
            memory_bb = cls._spec_admits_memory_blackbox(spec)

        # Lightweight inventory (no AST / Liberty compile).
        inv = ControlInventoryExtractor.extract(
            netlist_path,
            top_module=top_module,
            semantics_profile=semantics_profile,
        )
        inv_sum = inv.summary()
        seq_n = int(inv.sequential_cell_count or 0)
        checks.append(
            {
                "id": "L1_INVENTORY",
                "status": "PASS",
                "sequential_cell_count": seq_n,
                "controls": {
                    k: len(v) for k, v in (inv_sum.get("controls_by_role") or {}).items()
                },
            }
        )

        # Spec / ScanDEF presence (non-blocking if absent — diagnose may use STIL).
        if scan_spec_json is not None:
            checks.append(
                {
                    "id": "L1_SPEC_PRESENT",
                    "status": "PASS" if Path(scan_spec_json).exists() else "WARN",
                    "path": str(scan_spec_json).replace("\\", "/"),
                }
            )
        if scandef_path is not None:
            checks.append(
                {
                    "id": "L1_SCANDEF_PRESENT",
                    "status": "PASS" if Path(scandef_path).exists() else "WARN",
                    "path": str(scandef_path).replace("\\", "/"),
                }
            )

        # Chain length from Spec when available.
        chain_cells = 0
        if spec is not None:
            for ch in spec.get("scan_chains") or []:
                if isinstance(ch, dict):
                    chain_cells += len(ch.get("cells") or [])
            checks.append(
                {
                    "id": "L1_SPEC_CHAIN_LENGTH",
                    "status": "PASS",
                    "chain_cells": chain_cells,
                }
            )

        scale_cells = max(seq_n, chain_cells)
        scale_fail = (scale_cells > max_cells or size_b > max_bytes) and not memory_bb
        if scale_fail:
            checks.append(
                {
                    "id": "L1_SCALE_BUDGET",
                    "status": "FAIL",
                    "sequential_or_chain_cells": scale_cells,
                    "max_scan_cells": max_cells,
                    "netlist_bytes": size_b,
                    "max_netlist_bytes": max_bytes,
                    "memory_blackbox_admitted": memory_bb,
                    "reason": "SCALE_EXCEEDS_BUDGET_WITHOUT_MEMORY_BLACKBOX",
                }
            )
            return L1ScreenResult(
                status="FAIL",
                admission_status="RESOURCE_LIMIT",
                blocking=True,
                detail=(
                    f"L1 fail-closed: scale cells={scale_cells} (max={max_cells}) "
                    f"or netlist_bytes={size_b} (max={max_bytes}) without memory blackbox."
                ),
                elapsed_seconds=round(time.perf_counter() - t0, 4),
                checks=checks,
                inventory_summary=inv_sum,
            )

        checks.append(
            {
                "id": "L1_SCALE_BUDGET",
                "status": "PASS",
                "sequential_or_chain_cells": scale_cells,
                "memory_blackbox_admitted": memory_bb,
            }
        )

        # Control presence warn (non-blocking): need at least one CLOCK + SE in inventory.
        roles = inv_sum.get("controls_by_role") or {}
        if not roles.get("CLOCK") or not roles.get("SCAN_ENABLE"):
            checks.append(
                {
                    "id": "L1_CONTROL_ROLES",
                    "status": "WARN",
                    "detail": "Missing CLOCK and/or SCAN_ENABLE in lightweight inventory.",
                }
            )
            status = "WARN"
            admission = "INPUT_VALIDATED"
            blocking = False
            detail = "L1 WARN: inventory missing CLOCK/SE roles; continuing to full parse."
        else:
            checks.append({"id": "L1_CONTROL_ROLES", "status": "PASS"})
            status = "PASS"
            admission = "INPUT_VALIDATED"
            blocking = False
            detail = (
                f"L1 PASS: seq_cells={seq_n}, chain_cells={chain_cells}, "
                f"netlist_bytes={size_b}, elapsed≈{round(time.perf_counter() - t0, 3)}s"
            )

        return L1ScreenResult(
            status=status,
            admission_status=admission,
            blocking=blocking,
            detail=detail,
            elapsed_seconds=round(time.perf_counter() - t0, 4),
            checks=checks,
            inventory_summary=inv_sum,
        )

    @staticmethod
    def _load_json(path: Optional[Path]) -> Optional[dict]:
        if path is None or not Path(path).exists():
            return None
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _spec_admits_memory_blackbox(spec: dict) -> bool:
        """True when Spec declares UNINIT_MEMORY / UNKNOWN init known_x or explicit flag."""
        if spec.get("memory_blackbox") is True:
            return True
        for item in spec.get("known_x_sources") or []:
            if not isinstance(item, dict):
                continue
            cat = str(item.get("category") or "").upper()
            desc = str(item.get("description") or "").upper()
            if cat in ("UNINIT_MEMORY", "UNKNOWN_INIT", "MEMORY_BLACKBOX"):
                return True
            if "UNKNOWN INIT" in desc or "MEMORY BLACKBOX" in desc:
                return True
        return False
