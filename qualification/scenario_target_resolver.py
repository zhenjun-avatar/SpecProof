"""
Resolve scenario_manifest target_rule → concrete nets/instances.

Fail-closed: never fall back to pin-name preference tables.
Sources of truth: atpg_scan_spec.json, control_inventory.json, scan_chain.json, netlist ports.

Blind-test rules:
  - CHAIN_CELL select RANDOM is deterministic (seed + chain length), not "always TAIL".
  - CHAIN_CELLS resolves multiple cells (HEAD/MID/TAIL/INDEX/RANDOM count).
  - Dump policy lives in scenario observability — resolver never encodes dump nets.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union


@dataclass
class ResolvedTarget:
    kind: str
    ok: bool
    detail: str = ""
    x_pin: Optional[str] = None
    force_inst: Optional[str] = None
    force_pin: str = "Q"
    cell_index: Optional[int] = None
    force_insts: List[str] = field(default_factory=list)
    cell_indices: List[int] = field(default_factory=list)
    extras: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "ok": self.ok,
            "detail": self.detail,
            "x_pin": self.x_pin,
            "force_inst": self.force_inst,
            "force_pin": self.force_pin,
            "cell_index": self.cell_index,
            "force_insts": list(self.force_insts),
            "cell_indices": list(self.cell_indices),
            "extras": dict(self.extras),
        }


def _load_json(path: Optional[Path]) -> Optional[dict]:
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _chain_cells(spec: Optional[dict], chain: Optional[dict]) -> List[dict]:
    if chain and isinstance(chain.get("cells"), list) and chain["cells"]:
        return [c for c in chain["cells"] if isinstance(c, dict)]
    if spec:
        for ch in spec.get("scan_chains") or []:
            if isinstance(ch, dict) and ch.get("cells"):
                return [c for c in ch["cells"] if isinstance(c, dict)]
    return []


def _cell_inst(cell: dict) -> Optional[str]:
    for key in ("inst", "cell_path", "instance", "name"):
        v = cell.get(key)
        if v:
            return str(v)
    return None


def _known_x_signals(spec: Optional[dict], inventory: Optional[dict]) -> List[str]:
    out: List[str] = []
    seen = set()
    for src in (spec, inventory):
        if not src:
            continue
        for item in src.get("known_x_sources") or []:
            if isinstance(item, dict) and item.get("signal"):
                sig = str(item["signal"])
            elif isinstance(item, str):
                sig = item
            else:
                continue
            if sig not in seen:
                seen.add(sig)
                out.append(sig)
    return out


def _inventory_nets_by_role(inventory: Optional[dict], role: str) -> List[str]:
    out: List[str] = []
    if not inventory:
        return out
    for c in inventory.get("controls") or []:
        if isinstance(c, dict) and c.get("role") == role and c.get("net"):
            out.append(str(c["net"]))
    return out


def _stable_random_indices(
    n: int,
    *,
    count: int,
    seed: Union[int, str],
    salt: str = "",
) -> List[int]:
    """Deterministic distinct indices in [0, n)."""
    if n <= 0 or count <= 0:
        return []
    count = min(int(count), n)
    chosen: List[int] = []
    seen = set()
    # Expand stream until we have `count` unique indices.
    round_i = 0
    while len(chosen) < count and round_i < count * 8 + 16:
        digest = hashlib.sha256(f"{seed}:{salt}:{n}:{round_i}".encode("utf-8")).hexdigest()
        idx = int(digest[:16], 16) % n
        round_i += 1
        if idx in seen:
            continue
        seen.add(idx)
        chosen.append(idx)
    # If collisions exhausted the stream (tiny n), fill sequentially.
    for i in range(n):
        if len(chosen) >= count:
            break
        if i not in seen:
            chosen.append(i)
    return sorted(chosen)


def _select_one_index(select: str, rule: dict, cells: List[dict], *, salt: str = "") -> Optional[int]:
    select = select.upper()
    n = len(cells)
    if select == "HEAD":
        return 0
    if select == "TAIL":
        return n - 1
    if select == "MID":
        return n // 2
    if select == "INDEX":
        if rule.get("index") is None and rule.get("cell_index") is None:
            return None
        return int(rule.get("index", rule.get("cell_index")))
    if select == "RANDOM":
        seed = rule.get("seed", 0)
        idxs = _stable_random_indices(n, count=1, seed=seed, salt=salt or "CHAIN_CELL")
        return idxs[0] if idxs else None
    if select in ("DECLARED_OR_MID", "DECLARED"):
        if rule.get("cell_path") or rule.get("inst"):
            want = str(rule.get("cell_path") or rule.get("inst"))
            for i, c in enumerate(cells):
                if _cell_inst(c) == want:
                    return i
            return None
        if rule.get("index") is not None or rule.get("cell_index") is not None:
            return int(rule.get("index", rule.get("cell_index")))
        return n // 2
    return None


def _resolve_indices_for_cells(rule: dict, cells: List[dict]) -> List[int]:
    """Resolve one or many cell indices from CHAIN_CELL / CHAIN_CELLS rule."""
    n = len(cells)
    select = rule.get("select", "DECLARED_OR_MID")

    # Explicit index list
    if rule.get("indices") is not None:
        return [int(i) for i in rule["indices"]]

    # Multi-select list: ["HEAD", "MID", "TAIL"] or mixed with INDEX objects
    if isinstance(select, list):
        out: List[int] = []
        for i, item in enumerate(select):
            if isinstance(item, dict):
                idx = _select_one_index(
                    str(item.get("select") or "INDEX"),
                    item,
                    cells,
                    salt=f"multi:{i}",
                )
            else:
                idx = _select_one_index(str(item), rule, cells, salt=f"multi:{i}:{item}")
            if idx is not None:
                out.append(idx)
        return out

    select_u = str(select).upper()
    if select_u == "RANDOM" and int(rule.get("count") or 1) > 1:
        return _stable_random_indices(
            n,
            count=int(rule["count"]),
            seed=rule.get("seed", 0),
            salt="CHAIN_CELLS",
        )

    idx = _select_one_index(select_u, rule, cells, salt="CHAIN_CELL")
    return [idx] if idx is not None else []


def resolve_target_rule(
    rule: Optional[dict],
    *,
    spec: Optional[dict] = None,
    inventory: Optional[dict] = None,
    chain: Optional[dict] = None,
    primary_inputs: Optional[Sequence[str]] = None,
) -> ResolvedTarget:
    """
    Resolve one target_rule object.

    Supported kinds:
      NONE
      KNOWN_X_SOURCE
      CHAIN_CELL / CHAIN_CELLS — HEAD|MID|TAIL|INDEX|RANDOM|multi
      SCAN_ENABLE / ASYNC_RESET
      CLOCK_ENABLE — inventory CLOCK_ENABLE / Spec clock_gating.enable
      SECONDARY_CLOCK — non-shift CLOCK from inventory (clock-domain hold proxy)
    """
    rule = rule or {"kind": "NONE"}
    kind = str(rule.get("kind") or "NONE")
    fail_closed = bool(rule.get("fail_closed_if_unresolved", True))
    inputs = set(primary_inputs or [])

    if kind == "NONE":
        return ResolvedTarget(kind=kind, ok=True, detail="no injection target")

    if kind == "KNOWN_X_SOURCE":
        candidates = _known_x_signals(spec, inventory)
        if rule.get("signal"):
            sig = str(rule["signal"])
            if inputs and sig not in inputs:
                return ResolvedTarget(
                    kind=kind,
                    ok=not fail_closed,
                    detail=f"declared signal {sig!r} not in primary inputs",
                )
            return ResolvedTarget(kind=kind, ok=True, x_pin=sig, detail="manifest.signal")
        for sig in candidates:
            if not inputs or sig in inputs:
                return ResolvedTarget(
                    kind=kind,
                    ok=True,
                    x_pin=sig,
                    detail="from known_x_sources",
                    extras={"candidates": candidates},
                )
        return ResolvedTarget(
            kind=kind,
            ok=not fail_closed,
            detail="no known_x_sources resolvable as primary input",
            extras={"candidates": candidates},
        )

    if kind in ("CHAIN_CELL", "CHAIN_CELLS"):
        cells = _chain_cells(spec, chain)
        if not cells:
            return ResolvedTarget(kind=kind, ok=not fail_closed, detail="empty scan chain")
        idxs = _resolve_indices_for_cells(rule, cells)
        if not idxs:
            return ResolvedTarget(
                kind=kind,
                ok=not fail_closed,
                detail=f"could not resolve select={rule.get('select')!r}",
            )
        # Deduplicate while preserving order
        seen = set()
        uniq: List[int] = []
        for i in idxs:
            if i < 0 or i >= len(cells):
                return ResolvedTarget(
                    kind=kind,
                    ok=not fail_closed,
                    detail=f"cell index {i} out of range 0..{len(cells)-1}",
                )
            if i not in seen:
                seen.add(i)
                uniq.append(i)
        insts: List[str] = []
        for i in uniq:
            inst = _cell_inst(cells[i])
            if not inst:
                return ResolvedTarget(
                    kind=kind,
                    ok=not fail_closed,
                    detail=f"cell[{i}] has no inst/cell_path",
                )
            insts.append(inst)
        pin = str(rule.get("force_pin") or "Q")
        return ResolvedTarget(
            kind=kind,
            ok=True,
            force_inst=insts[0],
            force_pin=pin,
            cell_index=uniq[0],
            force_insts=insts,
            cell_indices=uniq,
            detail=f"select={rule.get('select')!r} indices={uniq}",
        )

    if kind == "SCAN_ENABLE":
        tp = (spec or {}).get("test_protocol") or {}
        se = tp.get("scan_enable_signal")
        if not se and inventory:
            nets = _inventory_nets_by_role(inventory, "SCAN_ENABLE")
            se = nets[0] if nets else None
        if not se:
            return ResolvedTarget(kind=kind, ok=not fail_closed, detail="scan_enable unresolved")
        return ResolvedTarget(kind=kind, ok=True, x_pin=str(se), detail="scan_enable")

    if kind == "ASYNC_RESET":
        cells = _chain_cells(spec, chain)
        counts: Dict[str, int] = {}
        for c in cells:
            net = c.get("async_reset_signal") or c.get("rn_net")
            if net:
                counts[str(net)] = counts.get(str(net), 0) + 1
        if not counts and inventory:
            for net in _inventory_nets_by_role(inventory, "ASYNC_RESET"):
                counts[net] = counts.get(net, 0) + 1
        if not counts:
            return ResolvedTarget(kind=kind, ok=not fail_closed, detail="async_reset unresolved")
        net = max(counts.items(), key=lambda kv: kv[1])[0]
        return ResolvedTarget(kind=kind, ok=True, x_pin=net, detail="majority async_reset")

    if kind == "CLOCK_ENABLE":
        # Prefer inventory CLOCK_ENABLE; else Spec clock_gating.enable / enable_signal.
        nets = _inventory_nets_by_role(inventory, "CLOCK_ENABLE")
        if nets:
            return ResolvedTarget(kind=kind, ok=True, x_pin=nets[0], detail="inventory CLOCK_ENABLE")
        cg = (spec or {}).get("clock_gating") or {}
        en = cg.get("enable") or cg.get("enable_signal") or cg.get("clock_enable")
        if en:
            return ResolvedTarget(kind=kind, ok=True, x_pin=str(en), detail="spec clock_gating")
        return ResolvedTarget(
            kind=kind,
            ok=not fail_closed,
            detail="CLOCK_ENABLE unresolved (no inventory role / Spec clock_gating)",
        )

    if kind == "SECONDARY_CLOCK":
        # Non-shift clock — proxy for clock-domain / gating faults when no CLOCK_ENABLE exists.
        tp = (spec or {}).get("test_protocol") or {}
        shift = str(tp.get("shift_clock") or "")
        clocks = _inventory_nets_by_role(inventory, "CLOCK")
        for net in clocks:
            if net != shift:
                return ResolvedTarget(
                    kind=kind,
                    ok=True,
                    x_pin=net,
                    detail=f"secondary clock (shift={shift!r})",
                    extras={"shift_clock": shift, "clocks": clocks},
                )
        return ResolvedTarget(
            kind=kind,
            ok=not fail_closed,
            detail="SECONDARY_CLOCK unresolved (need ≥2 CLOCK nets in inventory)",
            extras={"shift_clock": shift, "clocks": clocks},
        )

    return ResolvedTarget(kind=kind, ok=not fail_closed, detail=f"unknown kind {kind!r}")


def resolve_scenario(
    scenario: dict,
    *,
    spec_path: Optional[Path] = None,
    inventory_path: Optional[Path] = None,
    chain_path: Optional[Path] = None,
    primary_inputs: Optional[Sequence[str]] = None,
) -> ResolvedTarget:
    return resolve_target_rule(
        scenario.get("target_rule"),
        spec=_load_json(spec_path),
        inventory=_load_json(inventory_path),
        chain=_load_json(chain_path),
        primary_inputs=primary_inputs,
    )
