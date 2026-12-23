"""
Step 4: Compile Liberty (.lib) into SpecProof cell-library catalog JSON.

Reuses GateLibertyCompiler.parse_liberty_file. Emits:
  - scan_cell_primitives (sequential / scan FF families with port aliases)
  - combinational_cell_types (named list for inventory unresolved noise reduction)

Does not rewrite GateLibertyCompiler / Layer 5–6.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from frontend_passes.gate_liberty_compiler import GateLibertyCompiler, LibertyCellDef


def _escape_regex(s: str) -> str:
    return re.escape(s)


def _common_prefix(names: Sequence[str]) -> str:
    if not names:
        return ""
    prefix = names[0]
    for n in names[1:]:
        while prefix and not n.startswith(prefix):
            prefix = prefix[:-1]
        if not prefix:
            break
    # Trim to last underscore boundary when possible.
    if "_" in prefix and not prefix.endswith("_"):
        prefix = prefix[: prefix.rfind("_") + 1]
    return prefix


def _family_id(kind: str, prefix: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_]+", "_", prefix).strip("_").lower() or "cells"
    return f"liberty_{kind}_{clean}"


def _ports_from_roles(roles: Dict[str, str], *, scan: bool) -> Dict[str, List[str]]:
    """Map Liberty role→pin into catalog ports map (aliases include common foundry names)."""
    ports: Dict[str, List[str]] = {}
    alias_extras = {
        "SI": ["SCD", "SI", "TI"],
        "SE": ["SCE", "SE", "TE"],
        "D": ["D"],
        "CK": ["CLK", "CK", "CP"],
        "Q": ["Q"],
        "QN": ["Q_N", "QN"],
        "RN": ["RESET_B", "RN", "CDN"],
        "SN": ["SET_B", "SN", "SDN"],
        "DE": ["DE", "CE", "EN"],
    }
    role_map = {
        "SI": "SI",
        "SE": "SE",
        "CK": "CK",
        "RN": "RN",
        "SN": "SN",
        "EN": "DE",
    }
    for role, pin in roles.items():
        cat_role = role_map.get(role, role)
        aliases = list(alias_extras.get(cat_role, [cat_role]))
        if pin and pin not in aliases:
            aliases.insert(0, pin)
        ports[cat_role] = aliases
    # Ensure Q always present for scan cells.
    if scan and "Q" not in ports:
        ports["Q"] = list(alias_extras["Q"])
    if scan and "D" not in ports:
        ports["D"] = list(alias_extras["D"])
    return ports


def _cluster_scan_primitives(cells: Dict[str, LibertyCellDef]) -> List[dict]:
    """Group scan FFs by sorted role-pin signature → one primitive regex family."""
    buckets: Dict[Tuple[Tuple[str, str], ...], List[str]] = defaultdict(list)
    for name, cdef in cells.items():
        if not cdef.is_scan_ff and not (
            cdef.is_sequential_ff and ("SI" in cdef.seq_pin_roles or "SE" in cdef.seq_pin_roles)
        ):
            continue
        if not cdef.is_sequential_ff:
            continue
        sig = tuple(sorted((k, v) for k, v in cdef.seq_pin_roles.items()))
        buckets[sig].append(name)

    primitives: List[dict] = []
    for sig, names in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        names_sorted = sorted(names)
        prefix = _common_prefix(names_sorted)
        if len(prefix) >= 8:
            module_regex = f"^{_escape_regex(prefix)}.*$"
        else:
            # Exact alternation for small/noisy clusters.
            alts = "|".join(_escape_regex(n) for n in names_sorted)
            module_regex = f"^(?:{alts})$"
        roles = {k: v for k, v in sig}
        ports = _ports_from_roles(roles, scan=True)
        primitives.append(
            {
                "family": _family_id("scan", prefix or names_sorted[0]),
                "module_regex": module_regex,
                "ports": ports,
                "provenance": {
                    "source": "liberty_catalog_compiler",
                    "member_count": len(names_sorted),
                    "sample_cells": names_sorted[:5],
                },
            }
        )
    return primitives


def _combinational_types(cells: Dict[str, LibertyCellDef]) -> List[str]:
    out = sorted(
        name
        for name, cdef in cells.items()
        if (not cdef.is_sequential_ff) and (not cdef.is_lockup_latch)
    )
    return out


def compile_catalog_from_liberty(
    liberty_path: Path,
    *,
    catalog_id: str = "specproof_cell_lib_from_liberty_v1",
    precedence_tier: str = "foundry",
    merge_with: Optional[dict] = None,
) -> dict:
    """
    Parse Liberty and emit a cell-library catalog dict.

    When merge_with is provided, keeps existing scan_cell_primitives families and
    appends newly discovered families whose module_regex is not already covered.
    """
    cells = GateLibertyCompiler.parse_liberty_file(Path(liberty_path))
    if not cells:
        raise ValueError(f"no cells parsed from liberty: {liberty_path}")

    generated = _cluster_scan_primitives(cells)
    combo = _combinational_types(cells)

    if merge_with:
        existing = list(merge_with.get("scan_cell_primitives") or [])
        existing_res = []
        for prim in existing:
            try:
                existing_res.append(re.compile(str(prim.get("module_regex") or "")))
            except re.error:
                continue

        def _covered(sample: str) -> bool:
            return any(rx.match(sample) for rx in existing_res)

        appended = []
        for prim in generated:
            samples = (prim.get("provenance") or {}).get("sample_cells") or []
            if samples and all(_covered(s) for s in samples):
                continue
            appended.append(prim)
        scan_prims = existing + appended
        catalog_id_out = str(merge_with.get("catalog_id") or catalog_id)
        tier = str(merge_with.get("precedence_tier") or precedence_tier)
    else:
        scan_prims = generated
        catalog_id_out = catalog_id
        tier = precedence_tier
        appended = generated

    return {
        "schema_version": "1.0.0",
        "catalog_id": catalog_id_out,
        "precedence_tier": tier,
        "liberty_source": str(Path(liberty_path)).replace("\\", "/"),
        "scan_cell_primitives": scan_prims,
        "combinational_cell_types": combo,
        "compiler_stats": {
            "liberty_cells": len(cells),
            "scan_primitives": len(scan_prims),
            "combinational_types": len(combo),
            "newly_appended_primitives": len(appended) if merge_with else len(generated),
        },
    }


def write_catalog(catalog: dict, out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    return out_path


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Compile Liberty → SpecProof cell catalog JSON")
    ap.add_argument("--liberty", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--merge-with", type=Path, default=None, help="Existing catalog to merge into")
    ap.add_argument("--catalog-id", default="specproof_cell_lib_from_liberty_v1")
    args = ap.parse_args(list(argv) if argv is not None else None)

    merge = None
    if args.merge_with and args.merge_with.exists():
        merge = json.loads(args.merge_with.read_text(encoding="utf-8"))
    catalog = compile_catalog_from_liberty(
        args.liberty,
        catalog_id=args.catalog_id,
        merge_with=merge,
    )
    write_catalog(catalog, args.out)
    stats = catalog.get("compiler_stats") or {}
    print(
        f"wrote {args.out} liberty_cells={stats.get('liberty_cells')} "
        f"scan_primitives={stats.get('scan_primitives')} "
        f"combo={stats.get('combinational_types')} "
        f"appended={stats.get('newly_appended_primitives')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
