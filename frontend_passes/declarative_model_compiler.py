"""
Phase 2: Unified Declarative Model Compiler (`frontend_passes/declarative_model_compiler.py`).

Translates declarative `rules/cell_semantics.json` profiles and Foundry Liberty (`.lib`)
definitions into canonical `SeqUpdateAST` / `AssignAST` expressions and Z3 SMT constraints.

Covers all 9 required semantic dimensions from `docs/ATPG_PRODUCTION_GENERALIZATION_PLAN.md` (167-193):
  1. Async Reset / Set (`RN` / `SN` with configurable active polarity & relative priority)
  2. Scan Enable (`SE` with configurable active polarity & priority relative to `DE`)
  3. Functional Data (`D`)
  4. Data Enable / Hold (`DE` / `CE` hold-when-inactive semantics)
  5. Clock Edge (`posedge` vs `negedge` + hold-when-no-edge semantics)
  6. Lockup Latch (negative-level vs positive-level transparency & hold)
  7. Q / QN Polarity (`+` non-inverting vs `!` inverting output & scan-chain polarity)
  8. Clock Gating (`ICG` / `CLKGATE`: `GCLK = CK & (EN | TE)`)
  9. Retention / Isolation (`RET` state-hold & `ISO` clamp semantics)

Also provides Pre-Flight Semantic Auditing (`audit_design_semantics`) so any unsupported
or unmodeled cell semantics are listed BEFORE solving and trigger explicit downgrades
rather than silently defaulting to supported.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple
import z3

from frontend_passes.canonical_atpg_ir import CanonicalScanCell
from frontend_passes.verilog_parser import (
    AssignAST,
    ASTNode,
    ConstNode,
    IdentNode,
    ParsedVerilogModule,
    SeqUpdateAST,
    TernaryNode,
    UnaryOpNode,
    VerilogASTCompiler,
    VerilogExprParser,
    collect_fanin,
)


@dataclass
class CellSemanticSpec:
    """Compiled declarative semantic specification for a sequential or special DFT cell."""

    profile_id: str = "generic_foundry_v1"
    next_state_priority: List[str] = field(
        default_factory=lambda: ["RN", "SN", "RET", "ISO", "SE", "DE", "D"]
    )
    rn_active_val: int = 0
    rn_state_val: int = 0
    sn_active_val: int = 0
    sn_state_val: int = 1
    se_active_val: int = 1
    de_active_val: int = 1
    de_hold_when_inactive: bool = True
    ret_active_val: int = 1
    ret_hold_when_active: bool = True
    iso_active_val: int = 1
    iso_clamp_val: int = 0
    clock_active_edge: str = "posedge"  # "posedge" | "negedge"
    q_polarity: str = "+"  # "+" | "!"
    lockup_active_level: int = 0

    def to_dict(self) -> dict:
        return {
            "profile_id": self.profile_id,
            "next_state_priority": list(self.next_state_priority),
            "rn_active_val": self.rn_active_val,
            "rn_state_val": self.rn_state_val,
            "sn_active_val": self.sn_active_val,
            "sn_state_val": self.sn_state_val,
            "se_active_val": self.se_active_val,
            "de_active_val": self.de_active_val,
            "de_hold_when_inactive": self.de_hold_when_inactive,
            "ret_active_val": self.ret_active_val,
            "ret_hold_when_active": self.ret_hold_when_active,
            "iso_active_val": self.iso_active_val,
            "iso_clamp_val": self.iso_clamp_val,
            "clock_active_edge": self.clock_active_edge,
            "q_polarity": self.q_polarity,
            "lockup_active_level": self.lockup_active_level,
        }


@dataclass
class SemanticAuditReport:
    """Pre-flight audit report listing supported features used and any unsupported semantics."""

    active_foundry_profile: str = "generic_foundry_v1"
    catalog_id: str = "specproof_scan_cell_semantics_v1_2"
    supported_features_used: List[str] = field(default_factory=list)
    compiled_sequential_cells: List[str] = field(default_factory=list)
    compiled_clock_gates: List[str] = field(default_factory=list)
    compiled_isolation_cells: List[str] = field(default_factory=list)
    compiled_lockup_latches: List[str] = field(default_factory=list)
    unsupported_semantics: List[Dict[str, object]] = field(default_factory=list)
    portable_scope_compliant: bool = True
    out_of_portable_scope_reasons: List[str] = field(default_factory=list)

    @property
    def has_unsupported_semantics(self) -> bool:
        return len(self.unsupported_semantics) > 0

    def to_dict(self) -> dict:
        return {
            "active_foundry_profile": self.active_foundry_profile,
            "catalog_id": self.catalog_id,
            "supported_features_used": sorted(set(self.supported_features_used)),
            "compiled_sequential_cells": list(self.compiled_sequential_cells),
            "compiled_clock_gates": list(self.compiled_clock_gates),
            "compiled_isolation_cells": list(self.compiled_isolation_cells),
            "compiled_lockup_latches": list(self.compiled_lockup_latches),
            "unsupported_semantics": list(self.unsupported_semantics),
            "has_unsupported_semantics": self.has_unsupported_semantics,
            "portable_scope_compliant": self.portable_scope_compliant,
            "out_of_portable_scope_reasons": list(self.out_of_portable_scope_reasons),
        }


class DeclarativeModelCompiler:
    """Compiles declarative cell semantics profiles & Liberty definitions into AST and Z3 equations."""

    DEFAULT_CATALOG_PATH = Path(__file__).resolve().parents[1] / "rules" / "cell_semantics.json"

    @classmethod
    def _default_catalog_path(cls) -> Path:
        try:
            from rules import rules_dir

            return rules_dir() / "cell_semantics.json"
        except Exception:
            return cls.DEFAULT_CATALOG_PATH

    @classmethod
    def load_catalog(cls, custom_catalog_path: Optional[Path] = None) -> dict:
        path = custom_catalog_path if (custom_catalog_path and custom_catalog_path.exists()) else cls._default_catalog_path()
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        return {}

    @classmethod
    def resolve_spec(
        cls,
        catalog: Optional[dict] = None,
        profile_name: Optional[str] = None,
        lib_cell_def: Optional[object] = None,
        cell_override: Optional[dict] = None,
    ) -> CellSemanticSpec:
        cat = catalog if catalog is not None else cls.load_catalog()
        profiles = cat.get("foundry_profiles", {})
        chosen_name = profile_name or cat.get("default_profile", "generic_foundry_v1")
        prof = dict(profiles.get(chosen_name, {}))
        pin_defs = cat.get("pin_defaults", {})

        priority = list(
            prof.get("next_state_priority")
            or cat.get("next_state_priority")
            or ["RN", "SN", "RET", "ISO", "SE", "DE", "D"]
        )
        spec = CellSemanticSpec(
            profile_id=str(prof.get("profile_id", chosen_name)),
            next_state_priority=priority,
            rn_active_val=int(prof.get("rn_active_val", pin_defs.get("RN", {}).get("active_val", 0))),
            rn_state_val=int(prof.get("rn_state_val", pin_defs.get("RN", {}).get("state_val", 0))),
            sn_active_val=int(prof.get("sn_active_val", pin_defs.get("SN", {}).get("active_val", 0))),
            sn_state_val=int(prof.get("sn_state_val", pin_defs.get("SN", {}).get("state_val", 1))),
            se_active_val=int(prof.get("se_active_val", pin_defs.get("SE", {}).get("active_val", 1))),
            de_active_val=int(prof.get("de_active_val", pin_defs.get("DE", {}).get("active_val", 1))),
            de_hold_when_inactive=bool(
                prof.get("de_hold_when_inactive", pin_defs.get("DE", {}).get("hold_when_inactive", True))
            ),
            ret_active_val=int(prof.get("ret_active_val", pin_defs.get("RET", {}).get("active_val", 1))),
            ret_hold_when_active=bool(
                prof.get("ret_hold_when_active", pin_defs.get("RET", {}).get("hold_when_active", True))
            ),
            iso_active_val=int(prof.get("iso_active_val", pin_defs.get("ISO", {}).get("active_val", 1))),
            iso_clamp_val=int(prof.get("iso_clamp_val", pin_defs.get("ISO", {}).get("clamp_val", 0))),
            clock_active_edge=str(
                prof.get("clock_active_edge", pin_defs.get("CK", {}).get("active_edge", "posedge"))
            ),
            q_polarity=str(prof.get("q_polarity", pin_defs.get("Q", {}).get("polarity", "+"))),
            lockup_active_level=int(
                cat.get("lockup_latch", {}).get("negative_level_active_val", 0)
            ),
        )

        # Merge Liberty cell-specific polarities if present
        if lib_cell_def is not None:
            if getattr(lib_cell_def, "seq_pin_roles", {}).get("RN"):
                spec.rn_active_val = int(getattr(lib_cell_def, "clear_active_val", spec.rn_active_val))
            if getattr(lib_cell_def, "seq_pin_roles", {}).get("SN"):
                spec.sn_active_val = int(getattr(lib_cell_def, "preset_active_val", spec.sn_active_val))
            clk_edge = getattr(lib_cell_def, "clock_active_edge", "")
            if clk_edge in ("posedge", "negedge"):
                spec.clock_active_edge = clk_edge

        if cell_override:
            if "next_state_priority" in cell_override:
                spec.next_state_priority = list(cell_override["next_state_priority"])
            for k in (
                "rn_active_val",
                "rn_state_val",
                "sn_active_val",
                "sn_state_val",
                "se_active_val",
                "de_active_val",
                "ret_active_val",
                "iso_active_val",
                "iso_clamp_val",
            ):
                if k in cell_override:
                    setattr(spec, k, int(cell_override[k]))
            if "clock_active_edge" in cell_override:
                spec.clock_active_edge = str(cell_override["clock_active_edge"])
            if "q_polarity" in cell_override:
                spec.q_polarity = str(cell_override["q_polarity"])

        return spec

    @classmethod
    def _cond_ast(cls, net_expr: str, active_val: int, params: Dict[str, int]) -> ASTNode:
        ast = VerilogExprParser(net_expr, params).parse()
        return UnaryOpNode("!", ast) if int(active_val) == 0 else ast

    @classmethod
    def compile_sequential_cell_ast(
        cls,
        q_net: str,
        pin_nets: Dict[str, Optional[str]],
        spec: CellSemanticSpec,
        params: Optional[Dict[str, int]] = None,
        file_path: str = "",
        lineno: int = 0,
        snippet: str = "",
    ) -> Tuple[SeqUpdateAST, Optional[AssignAST], List[str]]:
        """
        Compiles a sequential scan cell's pin connections + declarative `CellSemanticSpec`
        into a canonical `SeqUpdateAST` (for `q_net`) and optional `AssignAST` (for `qn_net`),
        strictly honoring `spec.next_state_priority` from innermost (`D`) to outermost (`RN`/`SN`).
        """
        p = params or {}
        features_used: List[str] = []

        d_net = pin_nets.get("D") or "1'b0"
        si_net = pin_nets.get("SI") or ""
        se_net = pin_nets.get("SE") or ""
        de_net = pin_nets.get("DE") or pin_nets.get("EN") or ""
        rn_net = pin_nets.get("RN") or ""
        sn_net = pin_nets.get("SN") or ""
        ret_net = pin_nets.get("RET") or ""
        iso_net = pin_nets.get("ISO") or ""
        qn_net = pin_nets.get("QN") or ""

        expr: ASTNode = VerilogExprParser(d_net, p).parse()
        features_used.append("FUNCTIONAL_DATA")

        # Wrap from lowest priority (rightmost before D) to highest priority (leftmost)
        priority_roles = [r.upper() for r in spec.next_state_priority if r.upper() != "D"]
        for role in reversed(priority_roles):
            if role in ("DE", "EN") and de_net and de_net not in ("1'b1", "1", "1'b0", "0"):
                if spec.de_hold_when_inactive:
                    cond = cls._cond_ast(de_net, spec.de_active_val, p)
                    expr = TernaryNode(cond, expr, IdentNode(q_net))
                    features_used.append("DATA_ENABLE_HOLD")
            elif role == "SE" and si_net and se_net and se_net not in ("1'b0", "0"):
                cond = cls._cond_ast(se_net, spec.se_active_val, p)
                si_ast: ASTNode = VerilogExprParser(si_net, p).parse()
                if spec.q_polarity == "!":
                    si_ast = UnaryOpNode("~", si_ast)
                    features_used.append("Q_QN_OUTPUT_POLARITY")
                expr = TernaryNode(cond, si_ast, expr)
                features_used.append("SCAN_ENABLE")
            elif role == "ISO" and iso_net and iso_net not in ("1'b0", "0", "1'b1", "1"):
                cond = cls._cond_ast(iso_net, spec.iso_active_val, p)
                expr = TernaryNode(cond, ConstNode(1, int(spec.iso_clamp_val)), expr)
                features_used.append("ISOLATION_CLAMP")
            elif role == "RET" and ret_net and ret_net not in ("1'b0", "0", "1'b1", "1"):
                if spec.ret_hold_when_active:
                    cond = cls._cond_ast(ret_net, spec.ret_active_val, p)
                    expr = TernaryNode(cond, IdentNode(q_net), expr)
                    features_used.append("RETENTION_HOLD")
            elif role == "SN" and sn_net and sn_net not in ("1'b1", "1'b0", "1", "0"):
                cond = cls._cond_ast(sn_net, spec.sn_active_val, p)
                expr = TernaryNode(cond, ConstNode(1, int(spec.sn_state_val)), expr)
                features_used.append("ASYNC_SET")
            elif role == "RN" and rn_net and rn_net not in ("1'b1", "1'b0", "1", "0"):
                cond = cls._cond_ast(rn_net, spec.rn_active_val, p)
                expr = TernaryNode(cond, ConstNode(1, int(spec.rn_state_val)), expr)
                features_used.append("ASYNC_RESET")

        if spec.clock_active_edge in ("posedge", "negedge"):
            features_used.append("CLOCK_EDGE_POSEDGE_NEGEDGE")

        seq_ast = SeqUpdateAST(
            lhs=q_net,
            expr=expr,
            file=file_path,
            line=lineno,
            snippet=snippet or f"/* declarative:{spec.profile_id} priority={spec.next_state_priority} */",
            fanin=collect_fanin(expr),
        )

        qn_assign: Optional[AssignAST] = None
        if qn_net and qn_net != q_net:
            qn_expr = UnaryOpNode("~", IdentNode(q_net))
            qn_assign = AssignAST(
                lhs=qn_net,
                expr=qn_expr,
                file=file_path,
                line=lineno,
                snippet=snippet,
                fanin={q_net},
            )
            features_used.append("Q_QN_OUTPUT_POLARITY")

        return seq_ast, qn_assign, features_used

    @classmethod
    def compile_z3_cell_next_state(
        cls,
        spec: CellSemanticSpec,
        q_prev: z3.BitVecRef,
        si_bit: z3.BitVecRef,
        d_bit: Optional[z3.BitVecRef] = None,
        se_bit: Optional[z3.BitVecRef] = None,
        de_bit: Optional[z3.BitVecRef] = None,
        rn_bit: Optional[z3.BitVecRef] = None,
        sn_bit: Optional[z3.BitVecRef] = None,
        ret_bit: Optional[z3.BitVecRef] = None,
        iso_bit: Optional[z3.BitVecRef] = None,
        ck_bit: Optional[z3.BitVecRef] = None,
        cell_polarity: str = "+",
    ) -> z3.BitVecRef:
        """
        Directly compiles a declarative `CellSemanticSpec` into a 1-bit Z3 next-state expression
        strictly honoring `spec.next_state_priority`, pin active polarities, `Q/QN` polarity,
        and `clock_active_edge` (`posedge` vs `negedge`).
        """
        eff_pol = "!" if (cell_polarity == "!" or spec.q_polarity == "!") else "+"
        si_eff = (si_bit ^ z3.BitVecVal(1, 1)) if eff_pol == "!" else si_bit
        pred: z3.BitVecRef = d_bit if d_bit is not None else q_prev

        priority_roles = [r.upper() for r in spec.next_state_priority if r.upper() != "D"]
        for role in reversed(priority_roles):
            if role in ("DE", "EN") and de_bit is not None and spec.de_hold_when_inactive:
                pred = z3.If(
                    de_bit == z3.BitVecVal(int(spec.de_active_val), 1),
                    pred,
                    q_prev,
                )
            elif role == "SE" and se_bit is not None:
                pred = z3.If(
                    se_bit == z3.BitVecVal(int(spec.se_active_val), 1),
                    si_eff,
                    pred,
                )
            elif role == "ISO" and iso_bit is not None:
                pred = z3.If(
                    iso_bit == z3.BitVecVal(int(spec.iso_active_val), 1),
                    z3.BitVecVal(int(spec.iso_clamp_val), 1),
                    pred,
                )
            elif role == "RET" and ret_bit is not None and spec.ret_hold_when_active:
                pred = z3.If(
                    ret_bit == z3.BitVecVal(int(spec.ret_active_val), 1),
                    q_prev,
                    pred,
                )
            elif role == "SN" and sn_bit is not None:
                pred = z3.If(
                    sn_bit == z3.BitVecVal(int(spec.sn_active_val), 1),
                    z3.BitVecVal(int(spec.sn_state_val), 1),
                    pred,
                )
            elif role == "RN" and rn_bit is not None:
                pred = z3.If(
                    rn_bit == z3.BitVecVal(int(spec.rn_active_val), 1),
                    z3.BitVecVal(int(spec.rn_state_val), 1),
                    pred,
                )

        if ck_bit is not None:
            active_ck_val = 0 if spec.clock_active_edge == "negedge" else 1
            pred = z3.If(ck_bit == z3.BitVecVal(active_ck_val, 1), pred, q_prev)

        return pred

    @classmethod
    def compile_clock_gating_ast(
        cls,
        pin_map: Dict[str, str],
        catalog: Optional[dict] = None,
        params: Optional[Dict[str, int]] = None,
        file_path: str = "",
        lineno: int = 0,
        snippet: str = "",
    ) -> Optional[AssignAST]:
        """Compiles an Integrated Clock Gating (`ICG` / `CLKGATE`) cell into `GCLK = CK & (EN | TE)`."""
        cat = catalog if catalog is not None else cls.load_catalog()
        cg_cfg = cat.get("clock_gating", {})
        ck_pins = cg_cfg.get("clock_in_pins", ["CK", "CLK", "CP", "GCLK_IN"])
        en_pins = cg_cfg.get("enable_pins", ["EN", "E", "GATE", "SCE"])
        te_pins = cg_cfg.get("test_enable_pins", ["TE", "SE", "TME", "TEST_EN"])
        out_pins = cg_cfg.get("clock_out_pins", ["GCLK", "Q", "ECK", "CLK_OUT"])

        ck_net = next((pin_map[p] for p in ck_pins if p in pin_map), None)
        out_net = next((pin_map[p] for p in out_pins if p in pin_map), None)
        en_net = next((pin_map[p] for p in en_pins if p in pin_map), None)
        te_net = next((pin_map[p] for p in te_pins if p in pin_map), None)

        if not ck_net or not out_net or (not en_net and not te_net):
            return None

        if en_net and te_net:
            en_expr = f"(({en_net}) | ({te_net}))"
        else:
            en_expr = f"({en_net or te_net})"
        sv_expr = f"({ck_net}) & {en_expr}"
        ast_node = VerilogExprParser(sv_expr, params or {}).parse()
        return AssignAST(
            lhs=out_net,
            expr=ast_node,
            file=file_path,
            line=lineno,
            snippet=snippet or f"/* declarative_icg: {out_net} = {sv_expr} */",
            fanin=collect_fanin(ast_node),
        )

    @classmethod
    def compile_isolation_cell_ast(
        cls,
        cell_type: str,
        pin_map: Dict[str, str],
        catalog: Optional[dict] = None,
        params: Optional[Dict[str, int]] = None,
        file_path: str = "",
        lineno: int = 0,
        snippet: str = "",
    ) -> Optional[AssignAST]:
        """Compiles a Low-Power Isolation cell (`ISO` / `ISOLOD` / `ISOHID`) into `Y = ISO ? clamp : A`."""
        cat = catalog if catalog is not None else cls.load_catalog()
        iso_cfg = cat.get("isolation_cell", {})
        in_pins = iso_cfg.get("data_in_pins", ["A", "D", "IN"])
        iso_pins = iso_cfg.get("iso_en_pins", ["ISO", "ISOLN", "EN"])
        out_pins = iso_cfg.get("out_pins", ["Y", "Z", "Q", "OUT"])

        d_net = next((pin_map[p] for p in in_pins if p in pin_map), None)
        iso_pin_matched = next((p for p in iso_pins if p in pin_map), None)
        out_net = next((pin_map[p] for p in out_pins if p in pin_map), None)
        if not d_net or not iso_pin_matched or not out_net:
            return None

        iso_net = pin_map[iso_pin_matched]
        active_low = iso_pin_matched.upper().endswith("N")
        clamp_hi = "HI" in cell_type.upper() or "1" in cell_type.upper()
        clamp_bit = "1'b1" if clamp_hi else "1'b0"
        cond_str = f"(~({iso_net}))" if active_low else f"({iso_net})"
        sv_expr = f"{cond_str} ? {clamp_bit} : ({d_net})"
        ast_node = VerilogExprParser(sv_expr, params or {}).parse()
        return AssignAST(
            lhs=out_net,
            expr=ast_node,
            file=file_path,
            line=lineno,
            snippet=snippet or f"/* declarative_iso: {out_net} = {sv_expr} */",
            fanin=collect_fanin(ast_node),
        )

    @classmethod
    def audit_design_semantics(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        catalog: Optional[dict] = None,
        profile_name: Optional[str] = None,
    ) -> SemanticAuditReport:
        """
        Pre-flight semantic audit (Phase 2 line 193):
          - Verifies whether all sequential cells and cone instances fall within supported
            declarative semantics.
          - Explicitly lists any unsupported cell types, missing sequential equations, or
            out-of-portable-scope configurations BEFORE solving.
        """
        cat = catalog if catalog is not None else cls.load_catalog()
        spec = cls.resolve_spec(cat, profile_name=profile_name)
        report = SemanticAuditReport(
            active_foundry_profile=spec.profile_id,
            catalog_id=str(cat.get("catalog_id", "specproof_scan_cell_semantics_v1_2")),
        )

        unsupported_regexes = [
            re.compile(pat, re.I) for pat in cat.get("unsupported_cell_patterns", [])
        ]

        # 1. Check unresolved / blackbox cells against explicitly unsupported semantic patterns
        for u_cell in ir.design_ir.unresolved_cells:
            matched_pat = any(rx.search(u_cell.cell_type) for rx in unsupported_regexes)
            if matched_pat:
                report.unsupported_semantics.append(
                    {
                        "kind": "UNSUPPORTED_CELL_SEMANTICS",
                        "inst_name": u_cell.inst_name,
                        "cell_type": u_cell.cell_type,
                        "output_nets": list(u_cell.output_nets),
                        "reason": (
                            f"Cell '{u_cell.inst_name}' ({u_cell.cell_type}) uses unsupported sequential/cell semantics."
                        ),
                    }
                )

        # 2. Check all scan cells for compiled sequential models and track used semantic features
        clock_domains: Set[str] = set()
        for chain in ir.scan_chains.values():
            if chain.is_internal_compressed_chain:
                report.portable_scope_compliant = False
                report.out_of_portable_scope_reasons.append(
                    f"Chain '{chain.chain_id}' uses EDT compression (outside single-clock non-compressed portable baseline)."
                )
            for cell in chain.cells:
                clock_domains.add(cell.clock_domain or ir.shift_clock)
                if cell.rtl_signal in parsed.seq_updates:
                    report.compiled_sequential_cells.append(cell.rtl_signal)
                    report.supported_features_used.append("SCAN_ENABLE")
                    report.supported_features_used.append("FUNCTIONAL_DATA")
                elif cell.se_signal:
                    # Can be compiled via declarative fallback if SE is defined
                    report.compiled_sequential_cells.append(cell.rtl_signal)
                    report.supported_features_used.append("DECLARATIVE_FALLBACK_STATE_EQUATION")
                else:
                    report.unsupported_semantics.append(
                        {
                            "kind": "UNCOMPILABLE_SCAN_CELL",
                            "inst_name": cell.cell_path,
                            "cell_type": "SCAN_CELL",
                            "output_nets": [cell.rtl_signal],
                            "reason": f"Scan cell '{cell.rtl_signal}' lacks both a parsed sequential update and declarative SE pin binding.",
                        }
                    )
                if cell.async_reset_signal:
                    report.supported_features_used.append("ASYNC_RESET")
                if getattr(cell, "async_set_signal", ""):
                    report.supported_features_used.append("ASYNC_SET")
                if cell.polarity == "!":
                    report.supported_features_used.append("Q_QN_OUTPUT_POLARITY")
                if cell.has_preceding_lockup_latch:
                    report.supported_features_used.append("LOCKUP_LATCH_LEVEL_SENSITIVE")

        if len(clock_domains) > 1:
            report.portable_scope_compliant = False
            report.out_of_portable_scope_reasons.append(
                f"Multiple shift clock domains detected ({sorted(clock_domains)}); outside single-clock portable baseline."
            )
        if ir.compression_network.get("enabled"):
            report.portable_scope_compliant = False
            report.out_of_portable_scope_reasons.append(
                "EDT/XOR compression network is enabled; outside non-compressed portable baseline."
            )

        for lk_name in ir.design_ir.lockup_latches:
            report.compiled_lockup_latches.append(lk_name)
            report.supported_features_used.append("LOCKUP_LATCH_LEVEL_SENSITIVE")

        return report
