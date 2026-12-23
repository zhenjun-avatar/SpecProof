"""
Step 1a-1: Lightweight Control Inventory extraction from DFT gate netlists.

Extracts clocks, async reset/set, and scan-enable bindings from scan-cell instances
using declarative cell-library catalogs — without GateLibertyCompiler / full AST parse.

Constraints (docs/ATPG_STEP1_PREFLIGHT_GATE_DESIGN.md):
  - Role names come only from catalog `ports` maps (no hard-coded pin or design names).
  - Polarity comes only from `rules/cell_semantics.json` profiles; missing → null/UNKNOWN.
  - Unmatched cell types are counted; clock-pin presence (from catalog CK aliases) marks
    `suspected_sequential` without inventing a binding.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple


_CONST_NET_RE = re.compile(r"^(?:\d+'[bBhHdD][0-9a-fA-FxXzZ_]+|[01])$")
_MODULE_RE = re.compile(r"^\s*module\s+([A-Za-z_][\w$]*)\b", re.M)
_ENDMODULE_RE = re.compile(r"^\s*endmodule\b", re.M)
# Allow multiple decls on one line (e.g. `input a; input b; output c;`).
_PORT_DECL_RE = re.compile(
    r"\b(input|output|inout)\s+(?:wire\s+|reg\s+)?(?:\[[^\]]+\]\s+)?"
    r"([A-Za-z_][\w$]*(?:\s*,\s*[A-Za-z_][\w$]*)*)\s*;",
)
_INST_START_RE = re.compile(
    r"^\s*([A-Za-z_][\w$]*)\s+([A-Za-z_\\][\w$\\]*)\s*\(",
    re.M,
)
_PIN_RE = re.compile(r"\.([A-Za-z_][\w$]*)\s*\(\s*([^)]*?)\s*\)", re.S)

_VERILOG_KEYWORDS = frozenset(
    {
        "module",
        "endmodule",
        "primitive",
        "function",
        "task",
        "input",
        "output",
        "inout",
        "wire",
        "reg",
        "logic",
        "assign",
        "always",
        "initial",
        "generate",
        "genvar",
        "parameter",
        "localparam",
        "defparam",
        "specify",
        "if",
        "else",
        "for",
        "while",
        "case",
        "casex",
        "casez",
        "begin",
        "end",
        "fork",
        "join",
    }
)


@dataclass
class ControlNet:
    net: str
    role: str  # CLOCK | ASYNC_RESET | ASYNC_SET | SCAN_ENABLE
    is_top_port: bool
    active_val: Optional[int]
    safe_shift_val: Optional[int]
    fanout_cells: int = 0
    cell_type_histogram: Dict[str, int] = field(default_factory=dict)
    sample_instances: List[str] = field(default_factory=list)
    provenance: str = "EXTRACTED"

    def to_dict(self) -> dict:
        return {
            "net": self.net,
            "role": self.role,
            "is_top_port": self.is_top_port,
            "active_val": self.active_val,
            "safe_shift_val": self.safe_shift_val,
            "fanout_cells": self.fanout_cells,
            "cell_type_histogram": dict(self.cell_type_histogram),
            "sample_instances": list(self.sample_instances),
            "provenance": self.provenance,
        }


@dataclass
class CellControlBinding:
    inst: str
    cell_type: str
    q_net: str = ""
    clk_net: str = ""
    se_net: str = ""
    si_net: str = ""
    rn_net: str = ""
    sn_net: str = ""
    rn_active_val: Optional[int] = None
    sn_active_val: Optional[int] = None
    family: str = ""

    def to_dict(self) -> dict:
        return {
            "inst": self.inst,
            "cell_type": self.cell_type,
            "q_net": self.q_net,
            "clk_net": self.clk_net,
            "se_net": self.se_net,
            "si_net": self.si_net,
            "rn_net": self.rn_net,
            "sn_net": self.sn_net,
            "rn_active_val": self.rn_active_val,
            "sn_active_val": self.sn_active_val,
            "family": self.family,
        }


@dataclass
class UnresolvedCellType:
    cell_type: str
    count: int
    suspected_sequential: bool
    sample_instances: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "cell_type": self.cell_type,
            "count": self.count,
            "suspected_sequential": self.suspected_sequential,
            "sample_instances": list(self.sample_instances),
        }


@dataclass
class ControlInventory:
    schema_version: str = "1.0.0"
    netlist_path: str = ""
    top_module: str = ""
    sequential_cell_count: int = 0
    controls: List[ControlNet] = field(default_factory=list)
    bindings: Dict[str, CellControlBinding] = field(default_factory=dict)
    top_inputs: List[str] = field(default_factory=list)
    top_outputs: List[str] = field(default_factory=list)
    unbound_sequential: List[dict] = field(default_factory=list)
    unresolved_cell_types: List[UnresolvedCellType] = field(default_factory=list)
    extraction_seconds: float = 0.0
    warnings: List[str] = field(default_factory=list)
    semantics_profile: Optional[str] = None
    catalog_families: List[str] = field(default_factory=list)

    def to_dict(self, *, include_bindings: bool = True) -> dict:
        out: dict = {
            "schema_version": self.schema_version,
            "netlist_path": self.netlist_path,
            "top_module": self.top_module,
            "sequential_cell_count": self.sequential_cell_count,
            "controls": [c.to_dict() for c in self.controls],
            "top_inputs": list(self.top_inputs),
            "top_outputs": list(self.top_outputs),
            "unbound_sequential": list(self.unbound_sequential),
            "unresolved_cell_types": [u.to_dict() for u in self.unresolved_cell_types],
            "extraction_seconds": self.extraction_seconds,
            "warnings": list(self.warnings),
            "semantics_profile": self.semantics_profile,
            "catalog_families": list(self.catalog_families),
        }
        if include_bindings:
            out["bindings"] = {k: v.to_dict() for k, v in self.bindings.items()}
        else:
            out["bindings_count"] = len(self.bindings)
        return out

    def summary(self) -> dict:
        by_role: Dict[str, List[dict]] = {}
        for c in self.controls:
            by_role.setdefault(c.role, []).append(
                {"net": c.net, "fanout_cells": c.fanout_cells, "active_val": c.active_val}
            )
        return {
            "top_module": self.top_module,
            "sequential_cell_count": self.sequential_cell_count,
            "controls_by_role": by_role,
            "unbound_sequential_count": len(self.unbound_sequential),
            "unresolved_suspected_sequential": [
                u.to_dict()
                for u in self.unresolved_cell_types
                if u.suspected_sequential
            ],
            "unresolved_combinational_type_count": sum(
                1 for u in self.unresolved_cell_types if not u.suspected_sequential
            ),
            "extraction_seconds": self.extraction_seconds,
            "warnings": list(self.warnings),
        }


class ControlInventoryExtractor:
    """Deterministic lightweight extractor for scan-cell control bindings."""

    @classmethod
    def extract(
        cls,
        netlist_path: Path,
        *,
        top_module: Optional[str] = None,
        cell_catalog: Optional[dict] = None,
        semantics_catalog_path: Optional[Path] = None,
        semantics_profile: Optional[str] = None,
    ) -> ControlInventory:
        t0 = time.perf_counter()
        path = Path(netlist_path)
        if not path.exists():
            raise FileNotFoundError(f"netlist not found: {path}")

        text = path.read_text(encoding="utf-8", errors="ignore")
        catalog = cell_catalog if cell_catalog is not None else cls._default_cell_catalog()
        primitives = cls._compile_primitives(catalog)
        if not primitives:
            raise ValueError("cell catalog contains zero scan_cell_primitives")

        ports = cls.parse_top_ports(text, top_module)
        resolved_top = ports.get("module") or (top_module or "")
        top_inputs = list(ports.get("input") or [])
        top_outputs = list(ports.get("output") or [])
        top_input_set = set(top_inputs)

        polarity = cls._load_polarity(semantics_catalog_path, semantics_profile)
        ck_aliases = cls._collect_role_aliases(primitives, "CK")
        known_combo = {
            str(t)
            for t in (catalog.get("combinational_cell_types") or [])
            if isinstance(t, str) and t
        }

        bindings: Dict[str, CellControlBinding] = {}
        unbound: List[dict] = []
        unresolved_acc: Dict[str, dict] = {}
        warnings: List[str] = []

        for cell_type, inst, pin_map in cls._iter_instances(text):
            prim = cls._match_primitive(cell_type, primitives)
            if prim is None:
                # Known combinational Liberty types are not unresolved noise.
                if cell_type in known_combo:
                    continue
                cls._record_unresolved(
                    unresolved_acc, cell_type, inst, pin_map, ck_aliases
                )
                continue

            binding = cls._binding_from_pins(
                inst=inst,
                cell_type=cell_type,
                pin_map=pin_map,
                prim=prim,
                polarity=polarity,
            )
            bindings[inst] = binding

            reasons: List[str] = []
            if not binding.clk_net:
                reasons.append("missing_clk")
            if not binding.se_net:
                reasons.append("missing_se")
            if reasons:
                unbound.append(
                    {
                        "inst": inst,
                        "cell_type": cell_type,
                        "clk_net": binding.clk_net,
                        "se_net": binding.se_net,
                        "reason": "+".join(reasons),
                    }
                )

        controls = cls._aggregate_controls(bindings, top_input_set, polarity)
        unresolved = [
            UnresolvedCellType(
                cell_type=k,
                count=int(v["count"]),
                suspected_sequential=bool(v["suspected_sequential"]),
                sample_instances=list(v["sample_instances"]),
            )
            for k, v in sorted(unresolved_acc.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
        ]

        if not bindings:
            warnings.append("No catalog-matched sequential cells found in netlist.")
        sus_n = sum(u.count for u in unresolved if u.suspected_sequential)
        if sus_n:
            warnings.append(
                f"{sus_n} instance(s) of catalog-unmatched types have catalog CK-role pins "
                f"(suspected_sequential)."
            )

        inv = ControlInventory(
            netlist_path=str(path).replace("\\", "/"),
            top_module=resolved_top,
            sequential_cell_count=len(bindings),
            controls=controls,
            bindings=bindings,
            top_inputs=top_inputs,
            top_outputs=top_outputs,
            unbound_sequential=unbound,
            unresolved_cell_types=unresolved,
            extraction_seconds=round(time.perf_counter() - t0, 4),
            warnings=warnings,
            semantics_profile=polarity.get("profile_id"),
            catalog_families=[p["family"] for p in primitives],
        )
        return inv

    @staticmethod
    def parse_top_ports(
        netlist_text: str, top_module: Optional[str] = None
    ) -> Dict[str, object]:
        """Parse Yosys-style non-ANSI `input`/`output` decls inside the target module."""
        modules = list(_MODULE_RE.finditer(netlist_text))
        if not modules:
            return {"module": top_module or "", "input": [], "output": [], "inout": []}

        chosen = None
        if top_module:
            for m in modules:
                if m.group(1) == top_module:
                    chosen = m
                    break
        if chosen is None:
            chosen = modules[0]

        start = chosen.end()
        end_m = _ENDMODULE_RE.search(netlist_text, start)
        end = end_m.start() if end_m else len(netlist_text)
        body = netlist_text[start:end]

        buckets: Dict[str, List[str]] = {"input": [], "output": [], "inout": []}
        seen: Dict[str, Set[str]] = {k: set() for k in buckets}
        for m in _PORT_DECL_RE.finditer(body):
            direction = m.group(1)
            names = [n.strip() for n in m.group(2).split(",") if n.strip()]
            for name in names:
                if name not in seen[direction]:
                    seen[direction].add(name)
                    buckets[direction].append(name)

        return {
            "module": chosen.group(1),
            "input": buckets["input"],
            "output": buckets["output"],
            "inout": buckets["inout"],
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @classmethod
    def _default_cell_catalog(cls) -> dict:
        from frontend_passes.rule_catalog_loader import RuleCatalogLoader

        merged, _prov = RuleCatalogLoader.load_merged_rules()
        return merged

    @classmethod
    def _compile_primitives(cls, catalog: dict) -> List[dict]:
        out: List[dict] = []
        for prim in catalog.get("scan_cell_primitives") or []:
            if not isinstance(prim, dict):
                continue
            regex = str(prim.get("module_regex") or "").strip()
            ports = prim.get("ports") or {}
            if not regex or not isinstance(ports, dict):
                continue
            try:
                cre = re.compile(regex)
            except re.error:
                continue
            role_to_pins: Dict[str, Tuple[str, ...]] = {}
            for role, aliases in ports.items():
                if isinstance(aliases, (list, tuple)):
                    role_to_pins[str(role)] = tuple(str(a) for a in aliases)
                elif isinstance(aliases, str):
                    role_to_pins[str(role)] = (aliases,)
            out.append(
                {
                    "family": str(prim.get("family") or "unnamed_family"),
                    "module_re": cre,
                    "role_to_pins": role_to_pins,
                }
            )
        return out

    @staticmethod
    def _collect_role_aliases(primitives: Sequence[dict], role: str) -> Set[str]:
        names: Set[str] = set()
        for prim in primitives:
            for alias in prim["role_to_pins"].get(role, ()):
                names.add(alias)
        return names

    @staticmethod
    def _match_primitive(cell_type: str, primitives: Sequence[dict]) -> Optional[dict]:
        for prim in primitives:
            if prim["module_re"].match(cell_type):
                return prim
        return None

    @classmethod
    def _iter_instances(cls, text: str) -> Iterable[Tuple[str, str, Dict[str, str]]]:
        for m in _INST_START_RE.finditer(text):
            cell_type = m.group(1)
            inst = m.group(2)
            if cell_type in _VERILOG_KEYWORDS:
                continue
            # Find matching close-paren for this instantiation.
            body, ok = cls._extract_paren_body(text, m.end() - 1)
            if not ok:
                continue
            pins = {p: cls._normalize_net(v) for p, v in _PIN_RE.findall(body)}
            yield cell_type, inst, pins

    @staticmethod
    def _extract_paren_body(text: str, open_idx: int) -> Tuple[str, bool]:
        """Return contents inside the '(' at open_idx through its matching ')'."""
        if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
            return "", False
        depth = 0
        i = open_idx
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[open_idx + 1 : i], True
            i += 1
        return "", False

    @staticmethod
    def _normalize_net(raw: str) -> str:
        return re.sub(r"\s+", "", raw.strip())

    @staticmethod
    def _is_const_net(net: str) -> bool:
        return bool(net) and bool(_CONST_NET_RE.match(net))

    @classmethod
    def _pick_role_net(cls, pin_map: Dict[str, str], aliases: Sequence[str]) -> str:
        for alias in aliases:
            if alias not in pin_map:
                continue
            net = pin_map[alias]
            if not net or cls._is_const_net(net):
                # Constant tie-off or empty: try next alias; do not invent a control.
                continue
            return net
        return ""

    @classmethod
    def _binding_from_pins(
        cls,
        *,
        inst: str,
        cell_type: str,
        pin_map: Dict[str, str],
        prim: dict,
        polarity: dict,
    ) -> CellControlBinding:
        roles: Dict[str, Tuple[str, ...]] = prim["role_to_pins"]
        q_net = cls._pick_role_net(pin_map, roles.get("Q", ()))
        if not q_net:
            # Allow QN-only cells: keep empty q_net rather than inventing.
            q_net = cls._pick_role_net(pin_map, roles.get("QN", ()))
        return CellControlBinding(
            inst=inst,
            cell_type=cell_type,
            q_net=q_net,
            clk_net=cls._pick_role_net(pin_map, roles.get("CK", ())),
            se_net=cls._pick_role_net(pin_map, roles.get("SE", ())),
            si_net=cls._pick_role_net(pin_map, roles.get("SI", ())),
            rn_net=cls._pick_role_net(pin_map, roles.get("RN", ())),
            sn_net=cls._pick_role_net(pin_map, roles.get("SN", ())),
            rn_active_val=polarity.get("rn_active_val"),
            sn_active_val=polarity.get("sn_active_val"),
            family=str(prim.get("family") or ""),
        )

    @classmethod
    def _record_unresolved(
        cls,
        acc: Dict[str, dict],
        cell_type: str,
        inst: str,
        pin_map: Dict[str, str],
        ck_aliases: Set[str],
    ) -> None:
        suspected = any(alias in pin_map for alias in ck_aliases)
        entry = acc.get(cell_type)
        if entry is None:
            acc[cell_type] = {
                "count": 1,
                "suspected_sequential": suspected,
                "sample_instances": [inst],
            }
            return
        entry["count"] += 1
        entry["suspected_sequential"] = bool(entry["suspected_sequential"] or suspected)
        samples: List[str] = entry["sample_instances"]
        if len(samples) < 5 and inst not in samples:
            samples.append(inst)

    @classmethod
    def _aggregate_controls(
        cls,
        bindings: Dict[str, CellControlBinding],
        top_input_set: Set[str],
        polarity: dict,
    ) -> List[ControlNet]:
        # key: (net, role)
        buckets: Dict[Tuple[str, str], ControlNet] = {}

        def _bump(net: str, role: str, active: Optional[int], cell_type: str, inst: str) -> None:
            if not net or cls._is_const_net(net):
                return
            key = (net, role)
            cn = buckets.get(key)
            if cn is None:
                safe = cls._safe_shift_val(role, active)
                prov = "EXTRACTED"
                if active is not None and polarity.get("profile_id"):
                    prov = f"EXTRACTED+polarity:{polarity['profile_id']}"
                cn = ControlNet(
                    net=net,
                    role=role,
                    is_top_port=net in top_input_set,
                    active_val=active,
                    safe_shift_val=safe,
                    provenance=prov,
                )
                buckets[key] = cn
            cn.fanout_cells += 1
            cn.cell_type_histogram[cell_type] = cn.cell_type_histogram.get(cell_type, 0) + 1
            if len(cn.sample_instances) < 5 and inst not in cn.sample_instances:
                cn.sample_instances.append(inst)

        se_active = polarity.get("se_active_val")
        for inst, b in bindings.items():
            _bump(b.clk_net, "CLOCK", None, b.cell_type, inst)
            _bump(b.se_net, "SCAN_ENABLE", se_active, b.cell_type, inst)
            _bump(b.rn_net, "ASYNC_RESET", b.rn_active_val, b.cell_type, inst)
            _bump(b.sn_net, "ASYNC_SET", b.sn_active_val, b.cell_type, inst)

        role_order = {"CLOCK": 0, "ASYNC_RESET": 1, "ASYNC_SET": 2, "SCAN_ENABLE": 3}
        return sorted(
            buckets.values(),
            key=lambda c: (role_order.get(c.role, 9), -c.fanout_cells, c.net),
        )

    @staticmethod
    def _safe_shift_val(role: str, active_val: Optional[int]) -> Optional[int]:
        if active_val is None:
            return None
        if role in ("ASYNC_RESET", "ASYNC_SET"):
            return 1 - int(active_val)
        if role == "SCAN_ENABLE":
            return int(active_val)
        return None  # CLOCK: must toggle

    @classmethod
    def _load_polarity(
        cls,
        semantics_catalog_path: Optional[Path],
        semantics_profile: Optional[str],
    ) -> dict:
        """Return polarity fields; missing profile/keys → None (UNKNOWN), never invent defaults."""
        out: dict = {
            "profile_id": None,
            "rn_active_val": None,
            "sn_active_val": None,
            "se_active_val": None,
        }
        if not semantics_profile:
            return out

        path = semantics_catalog_path
        if path is None:
            try:
                from rules import rules_dir

                path = rules_dir() / "cell_semantics.json"
            except Exception:
                path = Path(__file__).resolve().parents[2] / "rules" / "cell_semantics.json"
        if not path.exists():
            return out

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return out

        profiles = data.get("foundry_profiles") or {}
        prof = profiles.get(semantics_profile)
        if not isinstance(prof, dict):
            return out

        out["profile_id"] = str(prof.get("profile_id") or semantics_profile)
        for key in ("rn_active_val", "sn_active_val", "se_active_val"):
            if key in prof and prof[key] is not None:
                try:
                    out[key] = int(prof[key])
                except (TypeError, ValueError):
                    out[key] = None
        return out
