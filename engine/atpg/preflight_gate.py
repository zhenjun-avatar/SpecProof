"""
Step 1a-2: Preflight Gate (PF1 / PF2 / PF4 / PF5).

Runs before U0 simulation. Uses Control Inventory as the netlist-side fact source and
cross-checks Scan Spec / ScanDEF endpoints. PF3 (TB drive coverage) arrives in 1a-3.

Status vocabulary reuses Phase-6 admission statuses; PREFLIGHT_* is a stage conclusion only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from engine.atpg.control_inventory import (
    ControlInventory,
    ControlInventoryExtractor,
)
from frontend_passes.canonical_atpg_ir import PHASE6_ADMISSION_STATUSES


_CONST_RE = re.compile(r"^(?:\d+'[bBhHdD][0-9a-fA-FxXzZ_]+|[01])$")
_SCANDEF_START_RE = re.compile(r"\+\s*START\s+PIN\s+(\S+)", re.I)
_SCANDEF_STOP_RE = re.compile(r"\+\s*STOP\s+PIN\s+(\S+)\s*;?", re.I)

# Static TB drive parsing (PF3) — literal bit values only; no design-name literals.
_LIT_BIT_RE = re.compile(r"^(?:1'[bB]([01])|([01]))$")
_REG_INIT_RE = re.compile(
    r"\breg\s+(?:\[[^\]]+\]\s+)?([A-Za-z_][\w$]*)\s*=\s*([^;]+);",
    re.M,
)
_ALWAYS_TOGGLE_RE = re.compile(
    r"always\s+#\s*\d+\s+([A-Za-z_][\w$]*)\s*=\s*~\s*\1\s*;",
    re.M,
)
_ALWAYS_TOGGLE_BLOCK_RE = re.compile(
    r"always\s+begin\s+([A-Za-z_][\w$]*)\s*=\s*~\s*\1\s*;",
    re.M | re.I,
)
_FORCE_RE = re.compile(r"\bforce\s+([A-Za-z_][\w$]*)\b")
_SHIFT_BEGIN_MARK = "TP:SHIFT_BEGIN"
_INITIAL_BEGIN_RE = re.compile(r"\binitial\s+begin\b", re.I)


@dataclass
class PreflightInputs:
    netlist_path: Path
    top_module: Optional[str] = None
    scan_spec_json: Optional[Path] = None
    scandef_path: Optional[Path] = None
    tb_path: Optional[Path] = None
    drive_plan_json: Optional[Path] = None
    stage: str = "all"  # "spec" | "tb" | "all"
    strict: bool = False
    semantics_profile: Optional[str] = None
    semantics_catalog_path: Optional[Path] = None
    cell_catalog: Optional[dict] = None
    dump_bindings: bool = False


@dataclass
class PreflightCheck:
    check_id: str
    category: str
    status: str  # PASS | FAIL | WARN | UNKNOWN | SKIPPED
    admission_status: str
    detail: str
    groups: List[dict] = field(default_factory=list)
    blocking: bool = False

    def to_dict(self) -> dict:
        return {
            "check_id": self.check_id,
            "category": self.category,
            "status": self.status,
            "admission_status": self.admission_status,
            "detail": self.detail,
            "groups": list(self.groups),
            "blocking": self.blocking,
        }


@dataclass
class PreflightReport:
    schema_version: str = "1.0.0"
    preflight_status: str = "PREFLIGHT_PASS"
    admission_statuses: List[str] = field(default_factory=list)
    checks: List[PreflightCheck] = field(default_factory=list)
    inventory_summary: dict = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    top_module: str = ""
    exit_code: int = 0
    tool_error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "preflight_status": self.preflight_status,
            "admission_statuses": list(self.admission_statuses),
            "checks": [c.to_dict() for c in self.checks],
            "inventory_summary": dict(self.inventory_summary),
            "elapsed_seconds": self.elapsed_seconds,
            "top_module": self.top_module,
            "exit_code": self.exit_code,
            "tool_error": self.tool_error,
        }


class PreflightGate:
    """Deterministic pre-simulation gate for Spec ↔ netlist control consistency."""

    @classmethod
    def run(cls, inputs: PreflightInputs) -> PreflightReport:
        t0 = time.perf_counter()
        report = PreflightReport()
        stage = (inputs.stage or "all").lower().strip()
        if stage not in ("spec", "tb", "all"):
            return cls._tool_error(report, t0, f"invalid stage '{inputs.stage}'")

        try:
            inventory = ControlInventoryExtractor.extract(
                inputs.netlist_path,
                top_module=inputs.top_module,
                cell_catalog=inputs.cell_catalog,
                semantics_catalog_path=inputs.semantics_catalog_path,
                semantics_profile=inputs.semantics_profile,
            )
        except FileNotFoundError as exc:
            return cls._tool_error(report, t0, str(exc))
        except ValueError as exc:
            return cls._tool_error(report, t0, str(exc))

        report.top_module = inventory.top_module
        report.inventory_summary = inventory.summary()
        if inputs.dump_bindings:
            report.inventory_summary["bindings"] = {
                k: v.to_dict() for k, v in inventory.bindings.items()
            }

        # PF1 always
        report.checks.append(cls._check_pf1(inventory, strict=inputs.strict))

        need_spec = stage in ("spec", "all")
        if need_spec:
            spec = cls._load_json(inputs.scan_spec_json) if inputs.scan_spec_json else None
            if inputs.scan_spec_json and spec is None:
                return cls._tool_error(
                    report,
                    t0,
                    f"scan spec missing or invalid JSON: {inputs.scan_spec_json}",
                    inventory=inventory,
                )
            if spec is not None:
                report.checks.append(cls._check_pf2(inventory, spec, strict=inputs.strict))
                report.checks.append(
                    cls._check_pf4(
                        inventory,
                        spec,
                        scandef_path=inputs.scandef_path,
                    )
                )
            else:
                report.checks.append(
                    PreflightCheck(
                        check_id="PF2_SPEC_VS_NETLIST_CONTROLS",
                        category="SPEC_VS_NETLIST",
                        status="SKIPPED",
                        admission_status="INPUT_VALIDATED",
                        detail="No scan_spec_json provided; PF2 skipped.",
                        blocking=False,
                    )
                )
                report.checks.append(
                    PreflightCheck(
                        check_id="PF4_SCAN_PORTS_SCANDEF",
                        category="SCAN_PORTS",
                        status="SKIPPED",
                        admission_status="INPUT_VALIDATED",
                        detail="No scan_spec_json provided; PF4 skipped.",
                        blocking=False,
                    )
                )

        need_tb = stage in ("tb", "all")
        if need_tb and (inputs.tb_path or inputs.drive_plan_json):
            # PF3 needs Spec SI/SO even when stage=tb (pattern ports are non-literal by design).
            spec_for_pf3 = (
                cls._load_json(inputs.scan_spec_json) if inputs.scan_spec_json else None
            )
            report.checks.append(
                cls._check_pf3(
                    inventory,
                    spec=spec_for_pf3,
                    tb_path=inputs.tb_path,
                    drive_plan_json=inputs.drive_plan_json,
                )
            )

        report.checks.append(cls._check_pf5(report.checks, inventory))
        cls._finalize(report, inputs.strict, t0)
        return report

    @classmethod
    def collect_async_reset_conflict_leaves(
        cls,
        inventory: ControlInventory,
        spec: dict,
    ) -> Set[str]:
        """
        IC2-aligned full conflict leaf set for async_reset_signal (used by AES R6).
        Prefer RN net, else SN net — same rule as InputConsistencyChecker.
        """
        leaves: Set[str] = set()
        for ch in spec.get("scan_chains") or []:
            if not isinstance(ch, dict):
                continue
            for cell in ch.get("cells") or []:
                if not isinstance(cell, dict):
                    continue
                leaf = cls._leaf_inst(str(cell.get("cell_path") or ""))
                if not leaf:
                    continue
                binding = inventory.bindings.get(leaf)
                spec_rst = str(cell.get("async_reset_signal") or "").strip()
                if not spec_rst or _CONST_RE.match(spec_rst):
                    continue
                if binding is None:
                    leaves.add(leaf)
                    continue
                if binding.rn_net:
                    actual = binding.rn_net
                elif binding.sn_net:
                    actual = binding.sn_net
                else:
                    actual = ""
                if actual != spec_rst:
                    leaves.add(leaf)
        return leaves

    # ------------------------------------------------------------------
    # Checks
    # ------------------------------------------------------------------

    @classmethod
    def _check_pf1(cls, inventory: ControlInventory, *, strict: bool) -> PreflightCheck:
        clocks = [c for c in inventory.controls if c.role == "CLOCK"]
        sus = [u for u in inventory.unresolved_cell_types if u.suspected_sequential]
        combo_n = sum(
            1 for u in inventory.unresolved_cell_types if not u.suspected_sequential
        )

        if inventory.sequential_cell_count < 1 or not clocks:
            return PreflightCheck(
                check_id="PF1_INVENTORY_ESTABLISHED",
                category="INVENTORY",
                status="FAIL",
                admission_status="INPUT_INCONSISTENT",
                detail=(
                    f"Control Inventory incomplete: sequential_cells="
                    f"{inventory.sequential_cell_count}, clock_controls={len(clocks)}."
                ),
                groups=[
                    {
                        "kind": "inventory_empty",
                        "sequential_cell_count": inventory.sequential_cell_count,
                        "clock_controls": len(clocks),
                    }
                ],
                blocking=True,
            )

        if sus:
            return PreflightCheck(
                check_id="PF1_INVENTORY_ESTABLISHED",
                category="INVENTORY",
                status="WARN",
                admission_status="UNSUPPORTED_SEMANTICS",
                detail=(
                    f"Inventory OK ({inventory.sequential_cell_count} scan cells, "
                    f"{len(clocks)} clock net(s)); "
                    f"{sum(u.count for u in sus)} suspected-sequential unmatched instance(s); "
                    f"{combo_n} unmatched combinational type(s) ignored."
                ),
                groups=[
                    {
                        "kind": "suspected_sequential_unresolved",
                        "types": [u.to_dict() for u in sus[:20]],
                    }
                ],
                blocking=bool(strict),
            )

        return PreflightCheck(
            check_id="PF1_INVENTORY_ESTABLISHED",
            category="INVENTORY",
            status="PASS",
            admission_status="INPUT_VALIDATED",
            detail=(
                f"Inventory OK: sequential_cells={inventory.sequential_cell_count}, "
                f"clock_controls={len(clocks)}, "
                f"unmatched_combinational_types={combo_n}."
            ),
            blocking=False,
        )

    @classmethod
    def _check_pf2(
        cls,
        inventory: ControlInventory,
        spec: dict,
        *,
        strict: bool,
    ) -> PreflightCheck:
        groups: List[dict] = []
        # Aggregate field mismatches: key = (field, spec_val, netlist_val)
        mismatch_acc: Dict[Tuple[str, str, str], dict] = {}

        protocol = spec.get("test_protocol") or {}
        shift_clk = str(protocol.get("shift_clock") or "").strip()
        cap_clk = str(protocol.get("capture_clock") or "").strip()
        se_sig = str(protocol.get("scan_enable_signal") or "").strip()
        tm_constraints = protocol.get("test_mode_constraints") or {}

        clock_nets = {c.net for c in inventory.controls if c.role == "CLOCK"}
        se_nets = {c.net for c in inventory.controls if c.role == "SCAN_ENABLE"}
        top_inputs = set(inventory.top_inputs)

        protocol_errs: List[str] = []
        if not shift_clk or shift_clk not in clock_nets:
            protocol_errs.append(
                f"test_protocol.shift_clock '{shift_clk}' is not an inventory CLOCK net."
            )
        if not cap_clk or cap_clk not in clock_nets:
            protocol_errs.append(
                f"test_protocol.capture_clock '{cap_clk}' is not an inventory CLOCK net."
            )
        if not se_sig or se_sig not in se_nets:
            protocol_errs.append(
                f"test_protocol.scan_enable_signal '{se_sig}' is not an inventory SCAN_ENABLE net."
            )
        for tm_sig in tm_constraints:
            if tm_sig not in top_inputs:
                protocol_errs.append(
                    f"test_mode_constraints signal '{tm_sig}' is not a top-level input."
                )
        if protocol_errs:
            groups.append(
                {
                    "kind": "protocol_control_invalid",
                    "errors": protocol_errs,
                }
            )

        declared_clocks = {n for n in (shift_clk, cap_clk) if n}
        chain_leaves: Set[str] = set()
        chain_cell_count = 0

        for ch in spec.get("scan_chains") or []:
            if not isinstance(ch, dict):
                continue
            for cell in ch.get("cells") or []:
                if not isinstance(cell, dict):
                    continue
                chain_cell_count += 1
                leaf = cls._leaf_inst(str(cell.get("cell_path") or ""))
                if leaf:
                    chain_leaves.add(leaf)
                cls._compare_cell_controls(
                    cell,
                    inventory,
                    leaf=leaf,
                    mismatch_acc=mismatch_acc,
                )

        for key, acc in sorted(mismatch_acc.items(), key=lambda kv: (-kv[1]["cells"], kv[0])):
            field, spec_v, net_v = key
            groups.append(
                {
                    "kind": "field_mismatch",
                    "field": field,
                    "spec": spec_v,
                    "netlist": net_v,
                    "cells": acc["cells"],
                    "types": dict(acc["types"]),
                    "samples": list(acc["samples"]),
                }
            )

        # Clock coverage: other clock domains whose cells are all outside the chain
        unchained_other: List[dict] = []
        for clk in inventory.controls:
            if clk.role != "CLOCK":
                continue
            if clk.net in declared_clocks:
                continue
            outside = [
                inst
                for inst, b in inventory.bindings.items()
                if b.clk_net == clk.net and inst not in chain_leaves
            ]
            inside = [
                inst
                for inst, b in inventory.bindings.items()
                if b.clk_net == clk.net and inst in chain_leaves
            ]
            if inside:
                groups.append(
                    {
                        "kind": "other_clock_in_chain",
                        "clock": clk.net,
                        "cells_in_chain": len(inside),
                        "samples": inside[:5],
                    }
                )
            if outside and not inside:
                unchained_other.append(
                    {
                        "kind": "UNCHAINED_OTHER_CLOCK_DOMAIN",
                        "clock": clk.net,
                        "cells": len(outside),
                        "samples": outside[:5],
                    }
                )
        groups.extend(unchained_other)

        # Chain coverage: inventory cells with SE vs Spec chain length
        inv_with_se = sum(1 for b in inventory.bindings.values() if b.se_net)
        coverage_delta = abs(inv_with_se - chain_cell_count)
        threshold = max(8, (chain_cell_count or inv_with_se) // 200)
        coverage_status = "ok"
        if coverage_delta > threshold:
            coverage_status = "fail"
            groups.append(
                {
                    "kind": "chain_coverage_fail",
                    "inventory_with_se": inv_with_se,
                    "spec_chain_cells": chain_cell_count,
                    "delta": coverage_delta,
                    "threshold": threshold,
                }
            )
        elif coverage_delta > 0:
            coverage_status = "warn"
            groups.append(
                {
                    "kind": "chain_coverage_warn",
                    "inventory_with_se": inv_with_se,
                    "spec_chain_cells": chain_cell_count,
                    "delta": coverage_delta,
                    "threshold": threshold,
                }
            )

        has_field_mismatch = any(g.get("kind") == "field_mismatch" for g in groups)
        has_protocol_err = any(g.get("kind") == "protocol_control_invalid" for g in groups)
        has_foreign_clock_in_chain = any(
            g.get("kind") == "other_clock_in_chain" for g in groups
        )
        blocking_fail = (
            has_field_mismatch
            or has_protocol_err
            or has_foreign_clock_in_chain
            or coverage_status == "fail"
        )

        if blocking_fail:
            status = "FAIL"
            admission = "INPUT_INCONSISTENT"
            blocking = True
        elif coverage_status == "warn" or unchained_other:
            status = "WARN"
            admission = "INPUT_VALIDATED"
            blocking = bool(strict)
        else:
            status = "PASS"
            admission = "INPUT_VALIDATED"
            blocking = False

        mismatch_cells = sum(
            g["cells"] for g in groups if g.get("kind") == "field_mismatch"
        )
        detail = (
            f"PF2 compared {chain_cell_count} Spec cell(s); "
            f"field_mismatch_cells={mismatch_cells}; "
            f"unchained_other_clock_domains={len(unchained_other)}; "
            f"coverage_delta={coverage_delta}."
        )
        return PreflightCheck(
            check_id="PF2_SPEC_VS_NETLIST_CONTROLS",
            category="SPEC_VS_NETLIST",
            status=status,
            admission_status=admission,
            detail=detail,
            groups=groups,
            blocking=blocking,
        )

    @classmethod
    def _compare_cell_controls(
        cls,
        cell: dict,
        inventory: ControlInventory,
        *,
        leaf: str,
        mismatch_acc: Dict[Tuple[str, str, str], dict],
    ) -> None:
        if not leaf:
            return
        binding = inventory.bindings.get(leaf)
        if binding is None:
            cls._bump_mismatch(
                mismatch_acc,
                "missing_binding",
                str(cell.get("cell_path") or leaf),
                "",
                leaf,
                "UNKNOWN",
                cell_index=cell.get("cell_index"),
            )
            return

        # clock_domain
        spec_clk = str(cell.get("clock_domain") or "").strip()
        if not spec_clk or spec_clk == "UNKNOWN" or not binding.clk_net:
            cls._bump_mismatch(
                mismatch_acc,
                "clock_domain",
                spec_clk or "UNKNOWN",
                binding.clk_net or "UNKNOWN",
                leaf,
                binding.cell_type,
                cell_index=cell.get("cell_index"),
            )
        elif spec_clk != binding.clk_net:
            cls._bump_mismatch(
                mismatch_acc,
                "clock_domain",
                spec_clk,
                binding.clk_net,
                leaf,
                binding.cell_type,
                cell_index=cell.get("cell_index"),
            )

        # se_signal
        spec_se = str(cell.get("se_signal") or "").strip()
        if not spec_se or spec_se == "UNKNOWN" or not binding.se_net:
            cls._bump_mismatch(
                mismatch_acc,
                "se_signal",
                spec_se or "UNKNOWN",
                binding.se_net or "UNKNOWN",
                leaf,
                binding.cell_type,
                cell_index=cell.get("cell_index"),
            )
        elif spec_se != binding.se_net:
            cls._bump_mismatch(
                mismatch_acc,
                "se_signal",
                spec_se,
                binding.se_net,
                leaf,
                binding.cell_type,
                cell_index=cell.get("cell_index"),
            )

        # async_reset_signal — IC2-aligned: prefer RN, else SN
        spec_rst = str(cell.get("async_reset_signal") or "").strip()
        if spec_rst and not _CONST_RE.match(spec_rst):
            if binding.rn_net:
                actual = binding.rn_net
                active = binding.rn_active_val
            elif binding.sn_net:
                actual = binding.sn_net
                active = binding.sn_active_val
            else:
                actual = ""
                active = None
            if actual != spec_rst:
                cls._bump_mismatch(
                    mismatch_acc,
                    "async_reset_signal",
                    spec_rst,
                    actual or "NONE",
                    leaf,
                    binding.cell_type,
                    cell_index=cell.get("cell_index"),
                )
            else:
                spec_act = cell.get("async_reset_active_val", None)
                if (
                    spec_act is not None
                    and active is not None
                    and int(spec_act) != int(active)
                ):
                    cls._bump_mismatch(
                        mismatch_acc,
                        "async_reset_active_val",
                        str(int(spec_act)),
                        str(int(active)),
                        leaf,
                        binding.cell_type,
                        cell_index=cell.get("cell_index"),
                    )

        # async_set_signal (when Spec provides it)
        spec_set = str(cell.get("async_set_signal") or "").strip()
        if spec_set and not _CONST_RE.match(spec_set):
            if not binding.sn_net or binding.sn_net != spec_set:
                cls._bump_mismatch(
                    mismatch_acc,
                    "async_set_signal",
                    spec_set,
                    binding.sn_net or "NONE",
                    leaf,
                    binding.cell_type,
                    cell_index=cell.get("cell_index"),
                )

    @staticmethod
    def _bump_mismatch(
        acc: Dict[Tuple[str, str, str], dict],
        field: str,
        spec_v: str,
        net_v: str,
        inst: str,
        cell_type: str,
        *,
        cell_index=None,
    ) -> None:
        key = (field, spec_v, net_v)
        entry = acc.get(key)
        if entry is None:
            entry = {
                "cells": 0,
                "types": {},
                "samples": [],
            }
            acc[key] = entry
        entry["cells"] += 1
        entry["types"][cell_type] = entry["types"].get(cell_type, 0) + 1
        if len(entry["samples"]) < 5:
            entry["samples"].append(
                {
                    "inst": inst,
                    "cell_type": cell_type,
                    "cell_index": cell_index,
                }
            )

    @classmethod
    def _check_pf3(
        cls,
        inventory: ControlInventory,
        *,
        spec: Optional[dict],
        tb_path: Optional[Path],
        drive_plan_json: Optional[Path],
    ) -> PreflightCheck:
        groups: List[dict] = []
        chain_leaves = cls._chain_leaves_from_spec(spec)
        if not chain_leaves:
            # No Spec chain: treat cells with a non-empty SE binding as in-chain.
            chain_leaves = {
                inst for inst, b in inventory.bindings.items() if b.se_net
            }

        # Controls that fan out to at least one in-chain cell.
        chain_controls: List[Tuple[str, str, Optional[int], Optional[int], int]] = []
        # (net, role, active_val, safe_shift_val, fanout_in_chain)
        for cn in inventory.controls:
            fanout = 0
            for inst, b in inventory.bindings.items():
                if inst not in chain_leaves:
                    continue
                if cn.role == "CLOCK" and b.clk_net == cn.net:
                    fanout += 1
                elif cn.role == "SCAN_ENABLE" and b.se_net == cn.net:
                    fanout += 1
                elif cn.role == "ASYNC_RESET" and b.rn_net == cn.net:
                    fanout += 1
                elif cn.role == "ASYNC_SET" and b.sn_net == cn.net:
                    fanout += 1
            if fanout > 0:
                chain_controls.append(
                    (cn.net, cn.role, cn.active_val, cn.safe_shift_val, fanout)
                )

        drive_plan = cls._load_json(drive_plan_json) if drive_plan_json else None
        if drive_plan_json and drive_plan is None:
            return PreflightCheck(
                check_id="PF3_TB_CONTROL_DRIVE",
                category="TB_DRIVE",
                status="FAIL",
                admission_status="PROTOCOL_MISMATCH",
                detail=f"drive_plan_json missing or invalid: {drive_plan_json}",
                blocking=True,
            )

        if drive_plan is not None:
            model = cls._drive_model_from_plan(drive_plan)
            source = "drive_plan"
        elif tb_path is not None:
            if not tb_path.exists():
                return PreflightCheck(
                    check_id="PF3_TB_CONTROL_DRIVE",
                    category="TB_DRIVE",
                    status="FAIL",
                    admission_status="PROTOCOL_MISMATCH",
                    detail=f"TB path not found: {tb_path}",
                    blocking=True,
                )
            se_nets = {
                c.net: c.active_val
                for c in inventory.controls
                if c.role == "SCAN_ENABLE"
            }
            model = cls._drive_model_from_tb(tb_path.read_text(encoding="utf-8", errors="ignore"), se_nets)
            source = "static_tb"
        else:
            return PreflightCheck(
                check_id="PF3_TB_CONTROL_DRIVE",
                category="TB_DRIVE",
                status="SKIPPED",
                admission_status="INPUT_VALIDATED",
                detail="No TB or drive_plan provided.",
                blocking=False,
            )

        if model.get("shift_begin_unknown"):
            groups.append(
                {
                    "kind": "shift_begin_unknown",
                    "detail": model.get("shift_begin_detail")
                    or "Could not locate Shift begin (no SE active assign / TP:SHIFT_BEGIN).",
                }
            )

        fails: List[dict] = []
        unknowns: List[dict] = []
        assumed: List[dict] = []

        for net, role, active, safe, fanout in chain_controls:
            if role == "CLOCK":
                if net in model.get("unknown_nets", set()):
                    unknowns.append(
                        {
                            "net": net,
                            "role": role,
                            "reason": "non_literal_or_force_drive",
                            "fanout_in_chain": fanout,
                        }
                    )
                elif net not in model.get("toggling_clocks", set()):
                    fails.append(
                        {
                            "net": net,
                            "role": role,
                            "reason": "clock_not_toggling",
                            "fanout_in_chain": fanout,
                        }
                    )
                continue

            # ASYNC_RESET / ASYNC_SET / SCAN_ENABLE
            if net in model.get("unknown_nets", set()):
                unknowns.append(
                    {
                        "net": net,
                        "role": role,
                        "reason": "non_literal_or_force_drive",
                        "fanout_in_chain": fanout,
                    }
                )
                continue

            if model.get("shift_begin_unknown"):
                unknowns.append(
                    {
                        "net": net,
                        "role": role,
                        "reason": "shift_begin_unknown",
                        "fanout_in_chain": fanout,
                    }
                )
                continue

            values: Dict[str, int] = model.get("shift_begin_values") or {}
            if net not in values:
                unknowns.append(
                    {
                        "net": net,
                        "role": role,
                        "reason": "no_explicit_drive_before_shift",
                        "fanout_in_chain": fanout,
                    }
                )
                continue

            observed = int(values[net])
            if role in ("ASYNC_RESET", "ASYNC_SET"):
                if safe is None:
                    unknowns.append(
                        {
                            "net": net,
                            "role": role,
                            "reason": "polarity_unknown",
                            "observed": observed,
                            "fanout_in_chain": fanout,
                        }
                    )
                elif observed != int(safe):
                    fails.append(
                        {
                            "net": net,
                            "role": role,
                            "reason": "async_control_active_during_shift",
                            "observed": observed,
                            "required_safe_shift_val": int(safe),
                            "fanout_in_chain": fanout,
                        }
                    )
            elif role == "SCAN_ENABLE":
                if active is None:
                    unknowns.append(
                        {
                            "net": net,
                            "role": role,
                            "reason": "polarity_unknown",
                            "observed": observed,
                            "fanout_in_chain": fanout,
                        }
                    )
                elif observed != int(active):
                    fails.append(
                        {
                            "net": net,
                            "role": role,
                            "reason": "scan_enable_inactive_at_shift_begin",
                            "observed": observed,
                            "required_active_val": int(active),
                            "fanout_in_chain": fanout,
                        }
                    )

        # Remaining top inputs: record drive provenance. Undriven ports are
        # treated as ASSUMED_DEFAULT=0 (explicitly surfaced, non-blocking) so
        # Factory TBs that omit unused protocol inputs do not false-PARTIAL.
        # Non-literal/force on a top input stays UNKNOWN (cannot claim a value),
        # except scan SI/SO endpoints which are expected to be pattern-driven.
        control_nets = {n for n, _r, _a, _s, _f in chain_controls}
        pattern_ports: Set[str] = set()
        if spec:
            for ch in spec.get("scan_chains") or []:
                if not isinstance(ch, dict):
                    continue
                for key in ("scan_in_port", "scan_out_port"):
                    p = str(ch.get(key) or "").strip()
                    if p:
                        pattern_ports.add(p)
        for port in inventory.top_inputs:
            if port in control_nets or port in pattern_ports:
                continue
            values = model.get("shift_begin_values") or {}
            inits = model.get("reg_inits") or {}
            if port in model.get("unknown_nets", set()):
                unknowns.append(
                    {
                        "net": port,
                        "role": "TOP_INPUT",
                        "reason": "non_literal_or_force_drive",
                    }
                )
            elif port in values or port in inits:
                val = values.get(port, inits.get(port))
                assumed.append(
                    {
                        "net": port,
                        "value": val,
                        "source": "ASSUMED_DEFAULT",
                    }
                )
            else:
                assumed.append(
                    {
                        "net": port,
                        "value": 0,
                        "source": "ASSUMED_DEFAULT_UNDRIVEN",
                    }
                )

        if fails:
            groups.append({"kind": "drive_violations", "items": fails})
        if unknowns:
            # Cap assumed/unknown listings for readability
            groups.append(
                {
                    "kind": "drive_unknown",
                    "items": unknowns[:40],
                    "total": len(unknowns),
                }
            )
        if assumed:
            groups.append(
                {
                    "kind": "assumed_defaults",
                    "count": len(assumed),
                    "samples": assumed[:10],
                }
            )
        groups.append(
            {
                "kind": "drive_source",
                "source": source,
                "shift_begin_found": not bool(model.get("shift_begin_unknown")),
                "chain_controls": len(chain_controls),
            }
        )

        if fails:
            return PreflightCheck(
                check_id="PF3_TB_CONTROL_DRIVE",
                category="TB_DRIVE",
                status="FAIL",
                admission_status="PROTOCOL_MISMATCH",
                detail=(
                    f"PF3 found {len(fails)} chain-control drive violation(s) "
                    f"(source={source})."
                ),
                groups=groups,
                blocking=True,
            )
        if unknowns or model.get("shift_begin_unknown"):
            return PreflightCheck(
                check_id="PF3_TB_CONTROL_DRIVE",
                category="TB_DRIVE",
                status="UNKNOWN",
                admission_status="PROTOCOL_MISMATCH",
                detail=(
                    f"PF3 could not fully determine drive for {len(unknowns)} net(s) "
                    f"(source={source}); cannot claim PASS."
                ),
                groups=groups,
                blocking=False,
            )
        return PreflightCheck(
            check_id="PF3_TB_CONTROL_DRIVE",
            category="TB_DRIVE",
            status="PASS",
            admission_status="INPUT_VALIDATED",
            detail=(
                f"PF3 OK: {len(chain_controls)} chain control(s) safe at Shift begin "
                f"(source={source}); assumed_defaults={len(assumed)}."
            ),
            groups=groups,
            blocking=False,
        )

    @classmethod
    def _chain_leaves_from_spec(cls, spec: Optional[dict]) -> Set[str]:
        leaves: Set[str] = set()
        if not spec:
            return leaves
        for ch in spec.get("scan_chains") or []:
            if not isinstance(ch, dict):
                continue
            for cell in ch.get("cells") or []:
                if not isinstance(cell, dict):
                    continue
                leaf = cls._leaf_inst(str(cell.get("cell_path") or ""))
                if leaf:
                    leaves.add(leaf)
        return leaves

    @classmethod
    def _drive_model_from_plan(cls, plan: dict) -> dict:
        values = {
            str(k): int(v)
            for k, v in (plan.get("shift_begin_values") or {}).items()
        }
        toggling = {str(x) for x in (plan.get("toggling_clocks") or [])}
        unknown = {str(x) for x in (plan.get("unknown_nets") or [])}
        inits = {
            str(k): int(v) for k, v in (plan.get("reg_inits") or values).items()
        }
        return {
            "shift_begin_values": values,
            "toggling_clocks": toggling,
            "unknown_nets": unknown,
            "reg_inits": inits,
            "shift_begin_unknown": bool(plan.get("shift_begin_unknown", False)),
            "shift_begin_detail": plan.get("shift_begin_detail"),
        }

    @classmethod
    def _drive_model_from_tb(cls, tb_text: str, se_nets: Dict[str, Optional[int]]) -> dict:
        """
        Static TB analysis:
          - reg inits (literal only)
          - always #N clk = ~clk toggle
          - initial-block literal assignments up to Shift begin
        Shift begin = `// TP:SHIFT_BEGIN` or first SE-net assign to its active value (or 1).
        """
        reg_inits: Dict[str, int] = {}
        unknown_nets: Set[str] = set()
        for m in _REG_INIT_RE.finditer(tb_text):
            name = m.group(1)
            lit = cls._parse_bit_literal(m.group(2).strip())
            if lit is None:
                unknown_nets.add(name)
            else:
                reg_inits[name] = lit

        toggling: Set[str] = set()
        for m in _ALWAYS_TOGGLE_RE.finditer(tb_text):
            toggling.add(m.group(1))
        for m in _ALWAYS_TOGGLE_BLOCK_RE.finditer(tb_text):
            toggling.add(m.group(1))

        for m in _FORCE_RE.finditer(tb_text):
            unknown_nets.add(m.group(1))

        # Walk all initial begin…end blocks in file order (Case16 UART has a
        # preload initial plus a stimulus initial).
        values = dict(reg_inits)
        shift_begin_unknown = True
        shift_begin_detail = "No initial block or Shift begin marker/SE active assign found."
        shift_values: Dict[str, int] = dict(values)
        saw_initial = False

        for body in cls._iter_initial_bodies(tb_text):
            saw_initial = True
            pos = 0
            while pos < len(body):
                line_end = body.find("\n", pos)
                if line_end < 0:
                    line_end = len(body)
                line = body[pos:line_end]
                if _SHIFT_BEGIN_MARK in line:
                    shift_values = dict(values)
                    shift_begin_unknown = False
                    shift_begin_detail = "TP:SHIFT_BEGIN marker"
                    break

                assign_m = re.match(
                    r"\s*([A-Za-z_][\w$]*)\s*=\s*([^;]+);",
                    body[pos:],
                )
                if assign_m:
                    name = assign_m.group(1)
                    rhs = assign_m.group(2).strip()
                    lit = cls._parse_bit_literal(rhs)
                    if lit is None:
                        unknown_nets.add(name)
                        pos += assign_m.end()
                        continue

                    values[name] = lit
                    if name in se_nets and shift_begin_unknown:
                        active = se_nets.get(name)
                        begin = (lit == 1) if active is None else (lit == int(active))
                        if begin:
                            shift_values = dict(values)
                            shift_begin_unknown = False
                            shift_begin_detail = (
                                f"SE net '{name}' assigned active value {lit}"
                            )
                            break
                    pos += assign_m.end()
                    continue

                pos = line_end + 1 if line_end < len(body) else len(body)

            if not shift_begin_unknown:
                break

        if shift_begin_unknown:
            shift_values = dict(values)
            if saw_initial:
                shift_begin_detail = (
                    "initial block(s) parsed but no SE active assign / TP:SHIFT_BEGIN found."
                )

        return {
            "shift_begin_values": shift_values,
            "toggling_clocks": toggling,
            "unknown_nets": unknown_nets,
            "reg_inits": reg_inits,
            "shift_begin_unknown": shift_begin_unknown,
            "shift_begin_detail": shift_begin_detail,
        }

    @staticmethod
    def _parse_bit_literal(text: str) -> Optional[int]:
        s = re.sub(r"\s+", "", text)
        m = _LIT_BIT_RE.match(s)
        if not m:
            return None
        return int(m.group(1) or m.group(2))

    @staticmethod
    def _is_verilog_keyword_at(text: str, i: int, word: str) -> bool:
        """True if `word` is a whole identifier at offset i (not mid-token like 'Backend')."""
        wlen = len(word)
        if i < 0 or i + wlen > len(text):
            return False
        if text[i : i + wlen].lower() != word.lower():
            return False
        if i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
            return False
        after = i + wlen
        if after < len(text) and (text[after].isalnum() or text[after] == "_"):
            return False
        return True

    @classmethod
    def _iter_initial_bodies(cls, tb_text: str) -> List[str]:
        bodies: List[str] = []
        for m in _INITIAL_BEGIN_RE.finditer(tb_text):
            body = cls._extract_balanced_begin_body(tb_text, m.end())
            if body is not None:
                bodies.append(body)
        return bodies

    @classmethod
    def _extract_balanced_begin_body(cls, tb_text: str, start_i: int) -> Optional[str]:
        """Extract text after an opening `begin` until its matching `end`."""
        i = start_i
        depth = 1
        n = len(tb_text)
        while i < n:
            ch = tb_text[i]
            if tb_text.startswith("//", i):
                nl = tb_text.find("\n", i)
                i = n if nl < 0 else nl + 1
                continue
            if tb_text.startswith("/*", i):
                end = tb_text.find("*/", i + 2)
                i = n if end < 0 else end + 2
                continue
            # Skip string literals so paths like .../Backend/... are not `end`.
            if ch == '"':
                i += 1
                while i < n:
                    if tb_text[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if tb_text[i] == '"':
                        i += 1
                        break
                    i += 1
                continue
            if ch == "'":
                i += 1
                continue
            if cls._is_verilog_keyword_at(tb_text, i, "begin"):
                depth += 1
                i += 5
                continue
            if cls._is_verilog_keyword_at(tb_text, i, "end"):
                depth -= 1
                i += 3
                if depth == 0:
                    return tb_text[start_i : i - 3]
                continue
            i += 1
        return tb_text[start_i:]

    @classmethod
    def _check_pf4(
        cls,
        inventory: ControlInventory,
        spec: dict,
        *,
        scandef_path: Optional[Path],
    ) -> PreflightCheck:
        groups: List[dict] = []
        errors: List[str] = []
        top_in = set(inventory.top_inputs)
        top_out = set(inventory.top_outputs)

        for ch in spec.get("scan_chains") or []:
            if not isinstance(ch, dict):
                continue
            cid = str(ch.get("chain_id") or "")
            si = str(ch.get("scan_in_port") or "").strip()
            so = str(ch.get("scan_out_port") or "").strip()
            if not si or si not in top_in:
                errors.append(
                    f"Chain '{cid}': scan_in_port '{si}' missing or not a top-level input."
                )
            if not so or so not in top_out:
                errors.append(
                    f"Chain '{cid}': scan_out_port '{so}' missing or not a top-level output."
                )

        if scandef_path is not None:
            if not scandef_path.exists():
                errors.append(f"ScanDEF not found: {scandef_path}")
            else:
                text = scandef_path.read_text(encoding="utf-8", errors="ignore")
                starts = _SCANDEF_START_RE.findall(text)
                stops = [s.rstrip(";") for s in _SCANDEF_STOP_RE.findall(text)]
                spec_sis = [
                    str(ch.get("scan_in_port") or "").strip()
                    for ch in (spec.get("scan_chains") or [])
                    if isinstance(ch, dict)
                ]
                spec_sos = [
                    str(ch.get("scan_out_port") or "").strip()
                    for ch in (spec.get("scan_chains") or [])
                    if isinstance(ch, dict)
                ]
                if starts != spec_sis:
                    errors.append(
                        f"ScanDEF START PIN(s) {starts} != Spec scan_in_port(s) {spec_sis}."
                    )
                    groups.append(
                        {
                            "kind": "scandef_start_mismatch",
                            "scandef": starts,
                            "spec": spec_sis,
                        }
                    )
                if stops != spec_sos:
                    errors.append(
                        f"ScanDEF STOP PIN(s) {stops} != Spec scan_out_port(s) {spec_sos}."
                    )
                    groups.append(
                        {
                            "kind": "scandef_stop_mismatch",
                            "scandef": stops,
                            "spec": spec_sos,
                        }
                    )

        if errors:
            groups.append({"kind": "scan_port_errors", "errors": errors})
            return PreflightCheck(
                check_id="PF4_SCAN_PORTS_SCANDEF",
                category="SCAN_PORTS",
                status="FAIL",
                admission_status="INPUT_INCONSISTENT",
                detail=f"PF4 found {len(errors)} scan port / ScanDEF endpoint error(s).",
                groups=groups,
                blocking=True,
            )

        return PreflightCheck(
            check_id="PF4_SCAN_PORTS_SCANDEF",
            category="SCAN_PORTS",
            status="PASS",
            admission_status="INPUT_VALIDATED",
            detail="Scan in/out ports present on top module; ScanDEF endpoints match Spec.",
            groups=groups,
            blocking=False,
        )

    @classmethod
    def _check_pf5(
        cls, checks: Sequence[PreflightCheck], inventory: ControlInventory
    ) -> PreflightCheck:
        has_summary = bool(inventory.summary())
        has_groups_ok = True
        for c in checks:
            if c.status in ("FAIL", "WARN") and c.groups is None:
                has_groups_ok = False
        if not has_summary:
            return PreflightCheck(
                check_id="PF5_REPORT_COMPLETE",
                category="REPORT",
                status="FAIL",
                admission_status="INPUT_INCONSISTENT",
                detail="inventory_summary missing.",
                blocking=True,
            )
        return PreflightCheck(
            check_id="PF5_REPORT_COMPLETE",
            category="REPORT",
            status="PASS" if has_groups_ok else "WARN",
            admission_status="INPUT_VALIDATED",
            detail=f"Report complete with {len(checks)} prior check(s) + inventory_summary.",
            blocking=False,
        )

    # ------------------------------------------------------------------
    # Finalize / helpers
    # ------------------------------------------------------------------

    @classmethod
    def _finalize(cls, report: PreflightReport, strict: bool, t0: float) -> None:
        admissions: List[str] = []
        has_blocking_fail = False
        has_unknown = False
        has_strict_warn = False

        for c in report.checks:
            if c.admission_status and c.admission_status not in admissions:
                if c.status != "PASS" and c.status != "SKIPPED":
                    admissions.append(c.admission_status)
            if c.blocking and c.status == "FAIL":
                has_blocking_fail = True
            elif c.blocking and c.status == "WARN" and strict:
                has_strict_warn = True
            if c.status == "UNKNOWN":
                has_unknown = True

        if not admissions:
            admissions = ["INPUT_VALIDATED"]
        # Prefer strongest non-validated admission first
        priority = {
            "INPUT_INCONSISTENT": 0,
            "PROTOCOL_MISMATCH": 1,
            "REFERENCE_MISMATCH": 2,
            "UNSUPPORTED_SEMANTICS": 3,
            "INPUT_VALIDATED": 9,
        }
        admissions.sort(key=lambda s: priority.get(s, 5))
        report.admission_statuses = admissions

        if has_blocking_fail or has_strict_warn:
            report.preflight_status = "PREFLIGHT_FAIL"
            report.exit_code = 2
        elif has_unknown:
            report.preflight_status = "PREFLIGHT_PARTIAL"
            report.exit_code = 3 if not strict else 2
        else:
            # WARN without strict → still PASS stage (non-blocking coverage/domain notes)
            warn_only = any(c.status == "WARN" for c in report.checks)
            if warn_only and strict:
                report.preflight_status = "PREFLIGHT_PARTIAL"
                report.exit_code = 3
            else:
                report.preflight_status = "PREFLIGHT_PASS"
                report.exit_code = 0

        # Any FAIL with blocking already handled; non-blocking FAIL should not happen
        if any(c.status == "FAIL" and c.blocking for c in report.checks):
            report.preflight_status = "PREFLIGHT_FAIL"
            report.exit_code = 2

        report.elapsed_seconds = round(time.perf_counter() - t0, 4)

        report.admission_statuses = [
            s for s in report.admission_statuses if s in PHASE6_ADMISSION_STATUSES
        ] or ["INPUT_VALIDATED"]

    @classmethod
    def _tool_error(
        cls,
        report: PreflightReport,
        t0: float,
        message: str,
        inventory: Optional[ControlInventory] = None,
    ) -> PreflightReport:
        report.tool_error = message
        report.preflight_status = "PREFLIGHT_FAIL"
        report.exit_code = 1
        report.elapsed_seconds = round(time.perf_counter() - t0, 4)
        report.admission_statuses = ["INPUT_INCONSISTENT"]
        if inventory is not None:
            report.inventory_summary = inventory.summary()
            report.top_module = inventory.top_module
        report.checks.append(
            PreflightCheck(
                check_id="PF0_TOOL",
                category="TOOL",
                status="FAIL",
                admission_status="INPUT_INCONSISTENT",
                detail=message,
                blocking=True,
            )
        )
        return report

    @staticmethod
    def _leaf_inst(cell_path: str) -> str:
        if not cell_path:
            return ""
        return cell_path.replace("\\", "/").split("/")[-1]

    @staticmethod
    def _load_json(path: Optional[Path]) -> Optional[dict]:
        if path is None:
            return None
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m engine.atpg.preflight_gate",
        description="SpecProof Preflight Gate (Control Inventory + Spec/ScanDEF checks)",
    )
    p.add_argument("--netlist", type=Path, required=True)
    p.add_argument("--top", default=None)
    p.add_argument("--spec", type=Path, default=None)
    p.add_argument("--scandef", type=Path, default=None)
    p.add_argument("--tb", type=Path, default=None)
    p.add_argument("--drive-plan", type=Path, default=None)
    p.add_argument("--stage", choices=("spec", "tb", "all"), default="all")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--strict", action="store_true")
    p.add_argument("--dump-bindings", action="store_true")
    p.add_argument("--semantics-profile", default=None)
    p.add_argument("--semantics-catalog", type=Path, default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    inputs = PreflightInputs(
        netlist_path=args.netlist,
        top_module=args.top,
        scan_spec_json=args.spec,
        scandef_path=args.scandef,
        tb_path=args.tb,
        drive_plan_json=args.drive_plan,
        stage=args.stage,
        strict=bool(args.strict),
        dump_bindings=bool(args.dump_bindings),
        semantics_profile=args.semantics_profile,
        semantics_catalog_path=args.semantics_catalog,
    )
    report = PreflightGate.run(inputs)
    payload = report.to_dict()
    text = json.dumps(payload, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return int(report.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
