"""
Phase 2A & 2.5: Production Foundry Liberty (`.lib`) & Gate-Level Standard-Cell / UDP Netlist Compiler
(`frontend_passes/gate_liberty_compiler.py`).

Upgrades over initial Phase 2A:
  1. Complete Sequential Liberty Semantics:
     - Parses `next_state : "<expr>"` equations on `ff (...)` blocks as well as `test_scan_in` /
       `test_scan_enable` pin attributes.
     - Preserves active-low (`!RN`, `RN'`) vs active-high (`CLR`, `RST`) polarity on `clear`,
       `preset`, and `clocked_on` attributes!
  2. First-Class Lockup Latch & Unresolved Cell Tracking:
     - Records `LockupLatchDescriptor` (preserving clock pin, active transparency level, D/Q nets)
       and `UnresolvedCellRecord` (never silently dropping unrecognized standard cells!).
  3. Structural Pin-Role Taint Propagation (`propagate_pin_roles_across_buffers`):
     - Traces from top-level `scan_en`, `test_mode`, `rst_n`, `clk` ports through `BUF`/`INV`/`CLKBUF`
       trees so obfuscated internal nets (e.g. `n_se_buf_42`, `n_rst_tree_7`) are tagged with their
       exact semantic role and cumulative inversion parity!
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple

from frontend_passes.canonical_atpg_ir import (
    DesignIR,
    LockupLatchDescriptor,
    TaintedPinRole,
    UnresolvedCellRecord,
)
from frontend_passes.symbol_mapper import SignalDescriptor
from frontend_passes.verilog_parser import (
    AssignAST,
    ASTNode,
    BinOpNode,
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
class LibertyCellDef:
    cell_name: str
    is_sequential_ff: bool = False
    is_scan_ff: bool = False
    is_lockup_latch: bool = False
    output_functions: Dict[str, str] = field(default_factory=dict)
    next_state_expr: str = ""
    seq_pin_roles: Dict[str, str] = field(default_factory=dict)
    clear_active_val: int = 0
    preset_active_val: int = 0
    clock_active_edge: str = "posedge"


class GateLibertyCompiler:
    """Compiles Foundry `.lib` + structural gate-level `.v` netlists into `ParsedVerilogModule` & `DesignIR`."""

    CELL_HDR_RE = re.compile(r"\bcell\s*\(\s*\"?([a-zA-Z0-9_]+)\"?\s*\)\s*\{")
    PIN_HDR_RE = re.compile(r"\bpin\s*\(\s*\"?([a-zA-Z0-9_]+)\"?\s*\)\s*\{")
    FUNC_RE = re.compile(r"\bfunction\s*:\s*\"([^\"]+)\"\s*;")
    NEXT_STATE_RE = re.compile(r"\bnext_state\s*:\s*\"([^\"]+)\"\s*;")
    CLEAR_RE = re.compile(r"\bclear\s*:\s*\"([^\"]+)\"\s*;")
    PRESET_RE = re.compile(r"\bpreset\s*:\s*\"([^\"]+)\"\s*;")
    CLOCKED_ON_RE = re.compile(r"\bclocked_on\s*:\s*\"([^\"]+)\"\s*;")
    DATA_IN_RE = re.compile(r"\bdata_in\s*:\s*\"([^\"]+)\"\s*;")
    ENABLE_RE = re.compile(r"\benable\s*:\s*\"([^\"]+)\"\s*;")
    SCAN_IN_PIN_RE = re.compile(r"\bsignal_type\s*:\s*\"?test_scan_in\"?\s*;")
    SCAN_EN_PIN_RE = re.compile(r"\bsignal_type\s*:\s*\"?test_scan_enable\"?\s*;")

    @classmethod
    def parse_liberty_file(cls, lib_path: Path) -> Dict[str, LibertyCellDef]:
        """Parses a Synopsys Liberty (`.lib`) file into `LibertyCellDef` descriptors."""
        if not lib_path or not lib_path.exists():
            return {}
        text = lib_path.read_text(encoding="utf-8", errors="ignore")
        cells: Dict[str, LibertyCellDef] = {}

        for m_cell in cls.CELL_HDR_RE.finditer(text):
            c_name = m_cell.group(1)
            body = cls._extract_braced_body(text, m_cell.end() - 1)
            c_def = LibertyCellDef(cell_name=c_name)

            if re.search(r"\bff\s*\(", body) or "SDFF" in c_name.upper() or "DFF" in c_name.upper():
                c_def.is_sequential_ff = True
            if (
                "test_cell" in body
                or "test_scan_in" in body
                or re.search(r"SDF|SCAN", c_name, re.I)
            ):
                c_def.is_sequential_ff = True
                c_def.is_scan_ff = True
            if re.search(r"\blatch\s*\(", body) or re.search(r"LOCKUP|TLAT|LATCH", c_name, re.I):
                c_def.is_lockup_latch = True

            m_ns = cls.NEXT_STATE_RE.search(body)
            if m_ns:
                c_def.next_state_expr = m_ns.group(1).strip()

            m_clr = cls.CLEAR_RE.search(body)
            if m_clr:
                raw_clr = m_clr.group(1).strip()
                is_neg = ("!" in raw_clr) or ("'" in raw_clr) or ("~" in raw_clr)
                c_def.clear_active_val = 0 if is_neg else 1
                c_def.seq_pin_roles["RN"] = re.sub(r"[!'~\s]", "", raw_clr)

            m_pre = cls.PRESET_RE.search(body)
            if m_pre:
                raw_pre = m_pre.group(1).strip()
                is_neg = ("!" in raw_pre) or ("'" in raw_pre) or ("~" in raw_pre)
                c_def.preset_active_val = 0 if is_neg else 1
                c_def.seq_pin_roles["SN"] = re.sub(r"[!'~\s]", "", raw_pre)

            m_clk = cls.CLOCKED_ON_RE.search(body)
            if m_clk:
                raw_clk = m_clk.group(1).strip()
                is_neg = ("!" in raw_clk) or ("'" in raw_clk) or ("~" in raw_clk)
                c_def.clock_active_edge = "negedge" if is_neg else "posedge"
                c_def.seq_pin_roles["CK"] = re.sub(r"[!'~\s]", "", raw_clk)

            m_en = cls.ENABLE_RE.search(body)
            if m_en:
                raw_en = m_en.group(1).strip()
                c_def.seq_pin_roles["EN"] = re.sub(r"[!'~\s]", "", raw_en)

            for m_pin in cls.PIN_HDR_RE.finditer(body):
                p_name = m_pin.group(1)
                p_body = cls._extract_braced_body(body, m_pin.end() - 1)
                m_fn = cls.FUNC_RE.search(p_body)
                if m_fn:
                    c_def.output_functions[p_name] = m_fn.group(1).strip()
                if cls.SCAN_IN_PIN_RE.search(p_body):
                    c_def.seq_pin_roles["SI"] = p_name
                    c_def.is_scan_ff = True
                if cls.SCAN_EN_PIN_RE.search(p_body):
                    c_def.seq_pin_roles["SE"] = p_name
                    c_def.is_scan_ff = True
                if p_name.upper() in ("DE", "CE", "EN", "E") and "EN" not in c_def.seq_pin_roles:
                    c_def.seq_pin_roles["EN"] = p_name

            cells[c_name] = c_def

        return cells

    @classmethod
    def liberty_expr_to_sv_expr(cls, lib_expr: str, pin_to_net: Dict[str, str]) -> str:
        """
        Translates a Liberty boolean expression (`"!(A1 * A2) + B'"`) into a standard
        Verilog expression string with formal pin names substituted by netlist wires.
        """
        s = lib_expr.strip()
        s = re.sub(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*'", r"(~\1)", s)
        s = re.sub(r"\)\s*'", r")", s)
        s = s.replace("!", "~").replace("*", " & ").replace("+", " | ")

        def repl_id(m: re.Match) -> str:
            tok = m.group(0)
            if tok in ("1", "0"):
                return f"1'b{tok}"
            return pin_to_net.get(tok, tok)

        s = re.sub(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b", repl_id, s)
        s = re.sub(r"(\b[a-zA-Z0-9_']+\b|\))\s+(?=\b[a-zA-Z0-9_']+\b|\(|~)", r"\1 & ", s)
        return s

    @classmethod
    def _resolve_filelist_paths(cls, netlist_or_filelist: Path) -> List[Path]:
        """Resolve a single Verilog file or a `-f` multi-file filelist into concrete source paths."""
        p = Path(netlist_or_filelist)
        if p.suffix.lower() not in (".f", ".fl", ".filelist"):
            return [p]
        resolved: List[Path] = []
        base_dir = p.parent
        for raw_ln in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = re.sub(r"(?://|#).*$", "", raw_ln).strip()
            if not ln:
                continue
            if ln.startswith("+"):
                continue
            if ln.startswith("-f ") or ln.startswith("-F "):
                nested = Path(ln[3:].strip().strip('"'))
                if not nested.is_absolute():
                    nested = base_dir / nested
                resolved.extend(cls._resolve_filelist_paths(nested))
                continue
            if ln.startswith("-v "):
                cand = Path(ln[3:].strip().strip('"'))
            elif ln.startswith("-"):
                continue
            else:
                cand = Path(ln.strip('"'))
            if not cand.is_absolute():
                cand = base_dir / cand
            if cand.exists() and cand.is_file():
                resolved.append(cand)
        return resolved

    @classmethod
    def _extract_gate_instances_with_pyslang(
        cls,
        source_files: List[Path],
    ) -> Tuple[
        bool,
        List[Tuple[str, str, Dict[str, str], int, str]],
        Dict[str, object],
        Optional[ParsedVerilogModule],
    ]:
        """
        P1-1: Native C++ `pyslang` IEEE 1800 gate-level extractor & structural module builder.
        Natively handles escaped identifiers (`\\u_core/reg_0_ `), bus concatenations
        (`.SI({a, b[1:0]})`), MBFF multi-bit instances, and multi-file `-f filelist` at C++ speed.
        For pure gate-level netlists (no behavioral `always` blocks), builds `ParsedVerilogModule`
        directly from C++ `pyslang` AST, completely bypassing Python regex scanning!
        """
        try:
            import pyslang
        except ImportError:
            return False, [], {"engine": "regex_fallback", "reason": "pyslang_not_installed"}, None

        import time as _time

        t0 = _time.perf_counter()
        instances: List[Tuple[str, str, Dict[str, str], int, str]] = []
        has_behavioral_always = False
        module_names: List[str] = []
        signals: Dict[str, SignalDescriptor] = {}
        assigns: Dict[str, AssignAST] = {}
        dep_cone: Dict[str, Set[str]] = {}

        always_kinds = {
            getattr(pyslang.syntax.SyntaxKind, nm, None)
            for nm in ("AlwaysBlock", "AlwaysFFBlock", "AlwaysCombBlock", "AlwaysLatchBlock")
        }
        always_kinds.discard(None)

        try:
            for src in source_files:
                if not src.exists():
                    continue
                tree = pyslang.syntax.SyntaxTree.fromFile(str(src))

                def _walk(node: object) -> None:
                    nonlocal has_behavioral_always
                    kind = getattr(node, "kind", None)
                    if kind in always_kinds:
                        has_behavioral_always = True
                        return
                    if kind == pyslang.syntax.SyntaxKind.ModuleHeader:
                        m_name = str(node.name.valueText).strip()
                        if m_name:
                            module_names.append(m_name)
                        # Extract ANSI port names
                        hdr_txt = str(node)
                        for pm in re.finditer(
                            r"\b(input|output|inout)\b[^,);]*?\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?=[,)])",
                            hdr_txt,
                        ):
                            pdir, pname = pm.group(1), pm.group(2)
                            signals[pname] = SignalDescriptor(
                                rtl_name=pname,
                                width=1,
                                kind=pdir,
                                scan_alias=f"u_top.{pname}",
                                is_data_payload=False,
                            )
                        return
                    if kind == pyslang.syntax.SyntaxKind.ContinuousAssign:
                        a_txt = str(node).strip()
                        am = re.match(r"assign\s+([^\s=]+)\s*=\s*([^;]+);", a_txt)
                        if am:
                            lhs = DesignIR.normalize_identifier(am.group(1))
                            rhs_str = am.group(2).strip()
                            try:
                                expr_ast = VerilogExprParser(rhs_str).parse()
                                fanin = set(re.findall(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b", rhs_str))
                                assigns[lhs] = AssignAST(
                                    lhs=lhs, expr=expr_ast, file=str(src), line=0, snippet=a_txt, fanin=fanin
                                )
                                dep_cone.setdefault(lhs, set()).update(fanin)
                            except Exception:
                                pass
                        return
                    if kind == pyslang.syntax.SyntaxKind.HierarchyInstantiation:
                        cell_type = str(node.type.valueText).strip()
                        for inst in node.instances:
                            raw_name = str(inst.decl.name.valueText).strip()
                            inst_name = DesignIR.normalize_identifier(raw_name)
                            pin_map: Dict[str, str] = {}
                            for conn in inst.connections:
                                if getattr(conn, "kind", None) == pyslang.syntax.SyntaxKind.NamedPortConnection:
                                    p_formal = str(conn.name.valueText).strip()
                                    expr_node = getattr(conn, "expr", None)
                                    if expr_node is None:
                                        continue
                                    raw_actual = str(expr_node).strip()
                                    if raw_actual.startswith("{") and raw_actual.endswith("}"):
                                        net_clean = re.sub(r"\s+", "", raw_actual)
                                    else:
                                        net_clean = DesignIR.normalize_identifier(raw_actual)
                                    if p_formal and net_clean:
                                        pin_map[p_formal] = net_clean
                            if pin_map:
                                instances.append((cell_type, inst_name, pin_map, 0, f"{cell_type} {inst_name}(...)"))
                        return
                    for ch in node:  # type: ignore[attr-defined]
                        if isinstance(ch, pyslang.syntax.SyntaxNode):
                            _walk(ch)

                _walk(tree.root)

            shell_mod: Optional[ParsedVerilogModule] = None
            if not has_behavioral_always and module_names:
                shell_mod = ParsedVerilogModule(
                    module_name=module_names[-1],
                    file_path=str(source_files[-1]),
                    parameters={},
                    signals=signals,
                    assigns=assigns,
                    reset_values={},
                    seq_updates={},
                    dependency_cone=dep_cone,
                    sliced_payload_macros={},
                )
            dt_ms = round((_time.perf_counter() - t0) * 1000.0, 2)
            return True, instances, {
                "engine": "pyslang",
                "files_parsed": len(source_files),
                "instances_extracted": len(instances),
                "has_behavioral_always": has_behavioral_always,
                "parse_time_ms": dt_ms,
            }, shell_mod
        except Exception as exc:
            return False, [], {"engine": "regex_fallback", "reason": str(exc)}, None

    @classmethod
    def compile_gate_netlist(
        cls,
        netlist_path: Path,
        liberty_path: Optional[Path] = None,
        cell_semantics_profile: Optional[str] = None,
        cell_semantics_catalog_path: Optional[Path] = None,
    ) -> Tuple[ParsedVerilogModule, Dict[str, Dict[str, str]]]:
        """
        Compiles a gate-level (or mixed RTL + gate-level) Verilog file into `ParsedVerilogModule`,
        returning `(parsed_module, scan_cell_inst_metadata)`.
        Also populates `scan_cell_inst_metadata["__design_ir__"]` with `DesignIR` metadata
        (pin-role tainting, lockup latches, unresolved cells).
        """
        from frontend_passes.declarative_model_compiler import DeclarativeModelCompiler

        raw_text = ""
        source_files = cls._resolve_filelist_paths(netlist_path)
        (
            pyslang_ok,
            pyslang_instances,
            pyslang_meta,
            pyslang_shell,
        ) = cls._extract_gate_instances_with_pyslang(source_files)

        if (
            pyslang_ok
            and pyslang_shell is not None
            and not bool(pyslang_meta.get("has_behavioral_always"))
            and len(pyslang_instances) > 0
        ):
            # P1-1 Full Bypass: Pure structural/gate-level netlist built directly from C++ pyslang
            # without running Python regex full-file scanning (`VerilogASTCompiler.parse_file`).
            parsed = pyslang_shell
            pyslang_meta["bypassed_python_ast"] = True
        elif len(source_files) == 1 and source_files[0] == netlist_path:
            parsed = VerilogASTCompiler.parse_file(netlist_path)
            raw_text = netlist_path.read_text(encoding="utf-8", errors="ignore")
            pyslang_meta["bypassed_python_ast"] = False
        else:
            top_v = source_files[-1] if source_files else netlist_path
            parsed = VerilogASTCompiler.parse_file(top_v)
            raw_text = "\n".join(
                p.read_text(encoding="utf-8", errors="ignore") for p in source_files if p.exists()
            )
            pyslang_meta["bypassed_python_ast"] = False

        lib_cells = cls.parse_liberty_file(liberty_path) if liberty_path else {}
        sem_catalog = DeclarativeModelCompiler.load_catalog(cell_semantics_catalog_path)
        base_spec = DeclarativeModelCompiler.resolve_spec(sem_catalog, profile_name=cell_semantics_profile)
        design_ir = DesignIR(
            module_name=parsed.module_name,
            active_foundry_profile=base_spec.profile_id,
        )

        reserved_kw = {
            "module",
            "endmodule",
            "input",
            "output",
            "inout",
            "wire",
            "reg",
            "logic",
            "assign",
            "always",
            "always_ff",
            "always_comb",
            "if",
            "else",
            "case",
            "for",
            "primitive",
        }

        scan_inst_meta: Dict[str, Dict[str, str]] = {}
        scan_inst_meta["__frontend_backend__"] = pyslang_meta  # type: ignore[assignment]

        if pyslang_ok:
            instance_records = pyslang_instances
        else:
            clean_text = re.sub(r"//.*$", "", raw_text, flags=re.MULTILINE)
            clean_text = re.sub(r"/\*.*?\*/", "", clean_text, flags=re.DOTALL)
            inst_re = re.compile(
                r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s+([a-zA-Z_\\][a-zA-Z0-9_\\\[\]]*)\s*\(([^;]+?)\)\s*;",
                re.DOTALL,
            )
            pin_conn_re = re.compile(r"\.\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\(\s*([^)]*?)\s*\)")
            instance_records = []
            for m_inst in inst_re.finditer(clean_text):
                cell_type, raw_inst_name, port_body = m_inst.groups()
                if cell_type in reserved_kw:
                    continue
                inst_name = DesignIR.normalize_identifier(raw_inst_name)
                pin_map: Dict[str, str] = {}
                for p_formal, p_actual in pin_conn_re.findall(port_body):
                    net_clean = DesignIR.normalize_identifier(p_actual)
                    if net_clean:
                        pin_map[p_formal] = net_clean
                if not pin_map:
                    continue
                lineno = raw_text[: m_inst.start()].count("\n") + 1
                snippet = " ".join(m_inst.group(0).split())
                instance_records.append((cell_type, inst_name, pin_map, lineno, snippet))

        for cell_type, inst_name, pin_map, lineno, snippet in instance_records:
            if cell_type in reserved_kw or not pin_map:
                continue

            for net_expr in pin_map.values():
                if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", net_expr) and net_expr not in parsed.signals:
                    if net_expr not in ("clk", "clk_i", "clock", "scan_clk"):
                        parsed.signals[net_expr] = SignalDescriptor(
                            rtl_name=net_expr,
                            width=1,
                            kind="wire",
                            scan_alias=f"u_top.{net_expr}",
                            is_data_payload=False,
                        )

            c_def = lib_cells.get(cell_type)
            unsup_patterns = sem_catalog.get("unsupported_cell_patterns", [])
            is_explicitly_unsupported = (c_def is None) and any(
                re.search(pat, cell_type, re.I) for pat in unsup_patterns
            )
            is_sdff = (not is_explicitly_unsupported) and (
                (c_def and c_def.is_sequential_ff)
                or bool(re.search(r"^(?:SDFF|SDF|SCAN_FF|DFF|MBFF|sky130.*sdf|TSMC.*SDF)", cell_type, re.I))
            )
            is_lockup = (not is_explicitly_unsupported) and (
                (c_def and c_def.is_lockup_latch)
                or bool(re.search(r"^(?:LOCKUP|TLAT|LATCH)", cell_type, re.I))
            )

            if is_sdff:
                cls._lower_sdff_instance(
                    parsed,
                    cell_type,
                    inst_name,
                    pin_map,
                    c_def,
                    lineno,
                    snippet,
                    scan_inst_meta,
                    sem_catalog=sem_catalog,
                    profile_name=cell_semantics_profile,
                )
            elif is_lockup:
                cls._lower_lockup_latch_instance(
                    parsed, cell_type, inst_name, pin_map, c_def, lineno, snippet, scan_inst_meta, design_ir
                )
            else:
                resolved = (
                    False
                    if is_explicitly_unsupported
                    else cls._lower_combinational_gate_instance(
                        parsed, cell_type, inst_name, pin_map, c_def, lineno, snippet, sem_catalog=sem_catalog
                    )
                )
                if not resolved:
                    out_candidates = [
                        net
                        for pin, net in pin_map.items()
                        if pin.upper() in ("Y", "Z", "ZN", "Q", "QN", "X", "SO", "OUT")
                        or pin.upper().startswith(("OUT", "Y", "Z", "Q"))
                    ]
                    if not out_candidates and pin_map:
                        out_candidates = [list(pin_map.values())[-1]]
                    in_candidates = [
                        net
                        for pin, net in pin_map.items()
                        if net not in out_candidates
                        and pin.upper() not in ("VDD", "VSS", "VPWR", "VGND")
                    ]
                    for o_net in out_candidates:
                        parsed.dependency_cone.setdefault(o_net, set()).update(in_candidates)
                    design_ir.unresolved_cells.append(
                        UnresolvedCellRecord(
                            inst_name=inst_name,
                            cell_type=cell_type,
                            connected_pins=dict(pin_map),
                            output_nets=out_candidates,
                            input_nets=in_candidates,
                            line=lineno,
                        )
                    )

        # Rebuild dependency cone
        for lhs, a_ast in parsed.assigns.items():
            parsed.dependency_cone[lhs] = set(a_ast.fanin)
        for lhs, s_ast in parsed.seq_updates.items():
            parsed.dependency_cone.setdefault(lhs, set()).update(s_ast.fanin)

        # Perform Structural Pin-Role Taint Propagation across buffer/inverter trees
        cls.propagate_pin_roles_across_buffers(parsed, design_ir, scan_inst_meta=scan_inst_meta)
        scan_inst_meta["__design_ir__"] = design_ir  # type: ignore[assignment]

        return parsed, scan_inst_meta

    @classmethod
    def propagate_pin_roles_across_buffers(
        cls,
        parsed: ParsedVerilogModule,
        design_ir: DesignIR,
        scan_inst_meta: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> None:
        """
        Traces semantic control roles (`SCAN_ENABLE`, `ASYNC_RESET`, `TEST_MODE`, `SHIFT_CLOCK`)
        from structural cell-pin connections (`scan_inst_meta`) and primary inputs forward through
        `BUF`/`INV` assign trees so internal nets carry proven semantic roles and inversion parities
        regardless of wire naming!
        """
        se_re = re.compile(
            r"(?:^|__|_)(?:scan_enable|scan_en|se|test_se|dft_se|shift_en|sen)(?:_\d+)?(?:_i|_o)?$",
            re.I,
        )
        rst_re = re.compile(
            r"(?:^|__|_)(?:rst_n|rst_ni|async_rst_n|reset_n|rst|clr)(?:_\d+)?(?:_i)?$",
            re.I,
        )
        set_re = re.compile(
            r"(?:^|__|_)(?:set_n|sn|preset_n|preset|pre)(?:_\d+)?(?:_i)?$",
            re.I,
        )
        de_re = re.compile(r"(?:^|__|_)(?:data_en|de|ce)(?:_\d+)?(?:_i)?$", re.I)
        ret_re = re.compile(r"(?:^|__|_)(?:ret|save|retn)(?:_\d+)?(?:_i)?$", re.I)
        iso_re = re.compile(r"(?:^|__|_)(?:iso|isoln|iso_en)(?:_\d+)?(?:_i)?$", re.I)
        tm_re = re.compile(
            r"(?:^|__|_)(?:test_mode|tm|dft_mode|atpg_mode|scan_mode)(?:_\d+)?(?:_i)?$",
            re.I,
        )
        clk_re = re.compile(
            r"(?:^|__|_)(?:clk|clk_i|scan_clk|clock|tck)(?:_[a-zA-Z0-9]+)?$",
            re.I,
        )

        queue: List[TaintedPinRole] = []
        # 1. Seed directly from structural SDFF pin connections when available
        if scan_inst_meta:
            for meta in scan_inst_meta.values():
                if not isinstance(meta, dict) or meta.get("is_lockup") == "true":
                    continue
                se_n = meta.get("se_net", "")
                if se_n and se_n in parsed.signals and se_n not in design_ir.tainted_pin_roles:
                    se_act = int(meta.get("se_active_val", 1))
                    role_obj = TaintedPinRole(se_n, "SCAN_ENABLE", se_n, 0, se_act)
                    design_ir.tainted_pin_roles[se_n] = role_obj
                    queue.append(role_obj)
                ck_n = meta.get("ck_net", "")
                if ck_n and ck_n != "UNKNOWN" and ck_n not in design_ir.tainted_pin_roles:
                    role_obj = TaintedPinRole(ck_n, "SHIFT_CLOCK", ck_n, 0, 1)
                    design_ir.tainted_pin_roles[ck_n] = role_obj
                    queue.append(role_obj)
                rn_n = meta.get("rn_net", "")
                if rn_n and rn_n in parsed.signals and rn_n not in design_ir.tainted_pin_roles:
                    rn_act = int(meta.get("rn_active_val", 0))
                    role_obj = TaintedPinRole(rn_n, "ASYNC_RESET", rn_n, 0, rn_act)
                    design_ir.tainted_pin_roles[rn_n] = role_obj
                    queue.append(role_obj)
                sn_n = meta.get("sn_net", "")
                if sn_n and sn_n in parsed.signals and sn_n not in design_ir.tainted_pin_roles:
                    sn_act = int(meta.get("sn_active_val", 0))
                    role_obj = TaintedPinRole(sn_n, "ASYNC_SET", sn_n, 0, sn_act)
                    design_ir.tainted_pin_roles[sn_n] = role_obj
                    queue.append(role_obj)

        for sig_name, desc in parsed.signals.items():
            if desc.kind != "input" or sig_name in design_ir.tainted_pin_roles:
                continue
            if se_re.search(sig_name):
                role_obj = TaintedPinRole(sig_name, "SCAN_ENABLE", sig_name, 0, 1)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)
            elif rst_re.search(sig_name):
                act_v = 0 if sig_name.lower().endswith(("n", "ni", "b")) else 1
                role_obj = TaintedPinRole(sig_name, "ASYNC_RESET", sig_name, 0, act_v)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)
            elif set_re.search(sig_name):
                act_v = 0 if sig_name.lower().endswith(("n", "ni", "b")) else 1
                role_obj = TaintedPinRole(sig_name, "ASYNC_SET", sig_name, 0, act_v)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)
            elif de_re.search(sig_name):
                role_obj = TaintedPinRole(sig_name, "DATA_ENABLE", sig_name, 0, 1)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)
            elif ret_re.search(sig_name):
                act_v = 0 if sig_name.lower().endswith("n") else 1
                role_obj = TaintedPinRole(sig_name, "RETENTION", sig_name, 0, act_v)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)
            elif iso_re.search(sig_name):
                act_v = 0 if sig_name.lower().endswith("n") else 1
                role_obj = TaintedPinRole(sig_name, "ISOLATION", sig_name, 0, act_v)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)
            elif tm_re.search(sig_name):
                role_obj = TaintedPinRole(sig_name, "TEST_MODE", sig_name, 0, 1)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)
            elif clk_re.search(sig_name):
                role_obj = TaintedPinRole(sig_name, "SHIFT_CLOCK", sig_name, 0, 1)
                design_ir.tainted_pin_roles[sig_name] = role_obj
                queue.append(role_obj)

        # Also extract explicit clock ports from RTL `always @(posedge/negedge <clk>)` or `input ... <clk>`
        # because `VerilogASTCompiler` excludes primary clock names from `parsed.signals`.
        if getattr(parsed, "file_path", ""):
            fpath = Path(parsed.file_path)
            if fpath.exists():
                src_txt = fpath.read_text(encoding="utf-8", errors="ignore")
                for m_clk in re.finditer(
                    r"always(?:_ff)?\s*@\s*\(\s*(?:posedge|negedge)\s+([a-zA-Z_][a-zA-Z0-9_]*)",
                    src_txt,
                ):
                    c_name = m_clk.group(1)
                    if c_name not in design_ir.tainted_pin_roles:
                        role_obj = TaintedPinRole(c_name, "SHIFT_CLOCK", c_name, 0, 1)
                        design_ir.tainted_pin_roles[c_name] = role_obj
                        queue.append(role_obj)
                for m_in in re.finditer(
                    r"\binput\b[^;()]*?\b(clk|clk_i|clock|scan_clk)\b",
                    src_txt,
                ):
                    c_name = m_in.group(1)
                    if c_name not in design_ir.tainted_pin_roles:
                        role_obj = TaintedPinRole(c_name, "SHIFT_CLOCK", c_name, 0, 1)
                        design_ir.tainted_pin_roles[c_name] = role_obj
                        queue.append(role_obj)

        # Forward propagate through single-input buffer/inverter `AssignAST` nodes
        while queue:
            cur = queue.pop(0)
            for lhs, a_ast in parsed.assigns.items():
                if lhs in design_ir.tainted_pin_roles:
                    continue
                if isinstance(a_ast.expr, IdentNode) and a_ast.expr.name == cur.net_name:
                    nxt = TaintedPinRole(
                        net_name=lhs,
                        role=cur.role,
                        root_port=cur.root_port,
                        inversion_parity=cur.inversion_parity,
                        active_val=cur.active_val,
                    )
                    design_ir.tainted_pin_roles[lhs] = nxt
                    queue.append(nxt)
                elif (
                    isinstance(a_ast.expr, UnaryOpNode)
                    and a_ast.expr.op in ("~", "!")
                    and isinstance(a_ast.expr.operand, IdentNode)
                    and a_ast.expr.operand.name == cur.net_name
                ):
                    nxt = TaintedPinRole(
                        net_name=lhs,
                        role=cur.role,
                        root_port=cur.root_port,
                        inversion_parity=cur.inversion_parity ^ 1,
                        active_val=1 - cur.active_val,
                    )
                    design_ir.tainted_pin_roles[lhs] = nxt
                    queue.append(nxt)

    @classmethod
    def _lower_sdff_instance(
        cls,
        parsed: ParsedVerilogModule,
        cell_type: str,
        inst_name: str,
        pin_map: Dict[str, str],
        c_def: Optional[LibertyCellDef],
        lineno: int,
        snippet: str,
        scan_inst_meta: Dict[str, Dict[str, str]],
        sem_catalog: Optional[dict] = None,
        profile_name: Optional[str] = None,
    ) -> None:
        from frontend_passes.declarative_model_compiler import DeclarativeModelCompiler

        # P1-1: Multi-Bit Flip-Flop (MBFF) expansion (`Q0..Q{W-1}` or `.Q({q3,q2,q1,q0})`)
        mbff_q_indices = sorted(
            int(m.group(1))
            for k in pin_map.keys()
            for m in [re.match(r"^Q(\d+)$", k)]
            if m
        )
        raw_q_concat = str(pin_map.get("Q") or "")
        if len(mbff_q_indices) >= 2:
            width = len(mbff_q_indices)
            prev_q = pin_map.get("SI") or pin_map.get("SI0") or "1'b0"
            for bit_pos, qi in enumerate(mbff_q_indices):
                sub_pins = dict(pin_map)
                q_sig = pin_map[f"Q{qi}"]
                sub_pins["Q"] = q_sig
                sub_pins["D"] = pin_map.get(f"D{qi}", pin_map.get("D", "1'b0"))
                sub_pins["SI"] = pin_map.get(f"SI{qi}", prev_q)
                for rem_i in mbff_q_indices:
                    sub_pins.pop(f"Q{rem_i}", None)
                sub_inst = f"{inst_name}__b{qi}"
                cls._lower_sdff_instance(
                    parsed,
                    cell_type,
                    sub_inst,
                    sub_pins,
                    c_def,
                    lineno,
                    snippet,
                    scan_inst_meta,
                    sem_catalog=sem_catalog,
                    profile_name=profile_name,
                )
                if sub_inst in scan_inst_meta:
                    scan_inst_meta[sub_inst]["mbff_group_id"] = inst_name
                    scan_inst_meta[sub_inst]["mbff_width"] = str(width)
                    scan_inst_meta[sub_inst]["mbff_bit_index"] = str(bit_pos)
                prev_q = q_sig
            return
        if raw_q_concat.startswith("{") and raw_q_concat.endswith("}"):
            q_items = [x.strip() for x in raw_q_concat[1:-1].split(",") if x.strip()]
            d_raw = str(pin_map.get("D") or "")
            d_items = (
                [x.strip() for x in d_raw[1:-1].split(",") if x.strip()]
                if (d_raw.startswith("{") and d_raw.endswith("}"))
                else []
            )
            if len(q_items) >= 2:
                width = len(q_items)
                q_lsb = list(reversed(q_items))
                d_lsb = list(reversed(d_items)) if len(d_items) == width else []
                prev_q = pin_map.get("SI", "1'b0")
                for bit_pos, q_sig in enumerate(q_lsb):
                    sub_pins = dict(pin_map)
                    sub_pins["Q"] = q_sig
                    sub_pins["D"] = d_lsb[bit_pos] if d_lsb else "1'b0"
                    sub_pins["SI"] = prev_q
                    sub_inst = f"{inst_name}__b{bit_pos}"
                    cls._lower_sdff_instance(
                        parsed,
                        cell_type,
                        sub_inst,
                        sub_pins,
                        c_def,
                        lineno,
                        snippet,
                        scan_inst_meta,
                        sem_catalog=sem_catalog,
                        profile_name=profile_name,
                    )
                    if sub_inst in scan_inst_meta:
                        scan_inst_meta[sub_inst]["mbff_group_id"] = inst_name
                        scan_inst_meta[sub_inst]["mbff_width"] = str(width)
                        scan_inst_meta[sub_inst]["mbff_bit_index"] = str(bit_pos)
                    prev_q = q_sig
                return

        def pick(candidates: List[str], role: str) -> Optional[str]:
            if c_def and role in c_def.seq_pin_roles and c_def.seq_pin_roles[role] in pin_map:
                return pin_map[c_def.seq_pin_roles[role]]
            for c in candidates:
                if c in pin_map:
                    return pin_map[c]
            return None

        raw_q_net = pick(["Q", "SO", "q_out"], "Q")
        qn_net = pick(["QN", "SON", "q_bar"], "QN")
        q_from_qn = False
        if not raw_q_net and qn_net:
            q_net = qn_net
            q_from_qn = True
        else:
            q_net = raw_q_net
        si_net = pick(["SI", "TI", "scan_in", "sdi", "SCD"], "SI")
        se_net = pick(["SE", "TE", "scan_enable", "test_en", "SCE"], "SE")
        d_net = pick(["D", "d_in"], "D") or "1'b0"
        en_net = pick(["DE", "CE", "EN", "E"], "EN")
        rn_net = pick(["RN", "CDN", "RB", "CLR", "RST", "rst_n", "rst_ni", "RESET_B"], "RN")
        sn_net = pick(["SN", "SDN", "SB", "PRE", "SET", "set_n", "SET_B"], "SN")
        ret_net = pick(["RET", "RETN", "SAVE"], "RET")
        iso_net = pick(["ISO", "ISOLN", "ISO_EN"], "ISO")
        ck_net = pick(["CK", "CLK", "CP", "CPN", "clk", "CLK_N"], "CK") or "UNKNOWN"

        if not q_net:
            return

        if q_net in parsed.signals:
            parsed.signals[q_net].kind = "state"
            parsed.signals[q_net].scan_alias = inst_name
        parsed.reset_values[q_net] = 0

        # Resolve declarative CellSemanticSpec from catalog + profile + Liberty cell definition
        cell_override: Dict[str, object] = {}
        if c_def is None and profile_name is None:
            # Infer clear/preset active polarity from formal pin name when no profile or .lib is supplied
            if any(p in pin_map for p in ("CLR", "RST")):
                cell_override["rn_active_val"] = 1
            if any(p in pin_map for p in ("PRE", "SET")):
                cell_override["sn_active_val"] = 1
            if any(p in pin_map for p in ("CPN", "CLK_N")) or "NEG" in cell_type.upper():
                cell_override["clock_active_edge"] = "negedge"
        if q_from_qn:
            cell_override["q_polarity"] = "!"

        spec = DeclarativeModelCompiler.resolve_spec(
            catalog=sem_catalog,
            profile_name=profile_name,
            lib_cell_def=c_def,
            cell_override=cell_override if cell_override else None,
        )

        # If Liberty `next_state` is present without explicit `SI`/`SE` pins, use `next_state` for the core mux,
        # otherwise compile the full priority chain declaratively via `DeclarativeModelCompiler`.
        if (not si_net or not se_net) and c_def and c_def.next_state_expr:
            pin_map_with_iq = dict(pin_map)
            pin_map_with_iq.setdefault("IQ", q_net)
            pin_map_with_iq.setdefault("IQ_N", qn_net or f"~{q_net}")
            sv_ns = cls.liberty_expr_to_sv_expr(c_def.next_state_expr, pin_map_with_iq)
            d_for_compile = f"({sv_ns})"
        else:
            d_for_compile = d_net

        seq_ast, qn_assign, _ = DeclarativeModelCompiler.compile_sequential_cell_ast(
            q_net=q_net,
            pin_nets={
                "D": d_for_compile,
                "SI": si_net,
                "SE": se_net,
                "DE": en_net,
                "RN": rn_net,
                "SN": sn_net,
                "RET": ret_net,
                "ISO": iso_net,
                "QN": None if q_from_qn else qn_net,
            },
            spec=spec,
            params=parsed.parameters,
            file_path=parsed.file_path,
            lineno=lineno,
            snippet=snippet,
        )
        parsed.seq_updates[q_net] = seq_ast
        if qn_assign is not None and qn_net:
            parsed.assigns[qn_net] = qn_assign

        scan_inst_meta[inst_name] = {
            "cell_type": cell_type,
            "q_net": q_net,
            "qn_net": qn_net or "",
            "q_polarity": spec.q_polarity,
            "si_net": si_net or "",
            "se_net": se_net or "",
            "se_active_val": str(spec.se_active_val),
            "d_net": d_net,
            "en_net": en_net or "",
            "de_active_val": str(spec.de_active_val),
            "rn_net": rn_net or "",
            "rn_active_val": str(spec.rn_active_val),
            "sn_net": sn_net or "",
            "sn_active_val": str(spec.sn_active_val),
            "ret_net": ret_net or "",
            "ret_active_val": str(spec.ret_active_val),
            "iso_net": iso_net or "",
            "iso_active_val": str(spec.iso_active_val),
            "iso_clamp_val": str(spec.iso_clamp_val),
            "ck_net": ck_net,
            "clock_active_edge": spec.clock_active_edge,
            "profile_id": spec.profile_id,
            "next_state_priority": ",".join(spec.next_state_priority),
            "is_lockup": "false",
        }

    @classmethod
    def _lower_lockup_latch_instance(
        cls,
        parsed: ParsedVerilogModule,
        cell_type: str,
        inst_name: str,
        pin_map: Dict[str, str],
        c_def: Optional[LibertyCellDef],
        lineno: int,
        snippet: str,
        scan_inst_meta: Dict[str, Dict[str, str]],
        design_ir: DesignIR,
    ) -> None:
        q_net = pin_map.get("Q")
        d_net = pin_map.get("D")
        ck_net = pin_map.get("CK") or pin_map.get("G") or pin_map.get("GN") or pin_map.get("CLK") or "UNKNOWN"
        active_lvl = 0 if ("N" in cell_type.upper() or "GN" in pin_map) else 1
        if q_net and d_net:
            expr = VerilogExprParser(d_net, parsed.parameters).parse()
            parsed.assigns[q_net] = AssignAST(
                lhs=q_net,
                expr=expr,
                file=parsed.file_path,
                line=lineno,
                snippet=snippet,
                fanin=collect_fanin(expr),
            )
            scan_inst_meta[inst_name] = {
                "cell_type": cell_type,
                "q_net": q_net,
                "si_net": d_net,
                "ck_net": ck_net,
                "active_level": str(active_lvl),
                "is_lockup": "true",
            }
            design_ir.lockup_latches[inst_name] = LockupLatchDescriptor(
                inst_name=inst_name,
                cell_type=cell_type,
                d_net=d_net,
                q_net=q_net,
                clock_net=ck_net,
                active_level=active_lvl,
            )

    @classmethod
    def _lower_combinational_gate_instance(
        cls,
        parsed: ParsedVerilogModule,
        cell_type: str,
        inst_name: str,
        pin_map: Dict[str, str],
        c_def: Optional[LibertyCellDef],
        lineno: int,
        snippet: str,
        sem_catalog: Optional[dict] = None,
    ) -> bool:
        from frontend_passes.declarative_model_compiler import DeclarativeModelCompiler

        # 1. Use exact Liberty `.lib` pin function if available
        if c_def and c_def.output_functions:
            matched_any = False
            for out_pin, fn_str in c_def.output_functions.items():
                if out_pin in pin_map:
                    lhs_net = pin_map[out_pin]
                    sv_str = cls.liberty_expr_to_sv_expr(fn_str, pin_map)
                    ast_node = VerilogExprParser(sv_str, parsed.parameters).parse()
                    parsed.assigns[lhs_net] = AssignAST(
                        lhs=lhs_net,
                        expr=ast_node,
                        file=parsed.file_path,
                        line=lineno,
                        snippet=f"{snippet} /* lib:{fn_str} */",
                        fanin=collect_fanin(ast_node),
                    )
                    matched_any = True
            if matched_any:
                return True

        up = cell_type.upper()
        cat = sem_catalog or DeclarativeModelCompiler.load_catalog()

        # 2. Declarative Clock Gating (`ICG` / `CLKGATE` / `TLATNTSCA` / `CKLNQD`)
        cg_prefixes = tuple(p.upper() for p in cat.get("clock_gating", {}).get("cell_prefixes", ["ICG", "CLKGATE", "TLATNTSCA", "CKLNQD", "GCLK"]))
        if up.startswith(cg_prefixes):
            cg_ast = DeclarativeModelCompiler.compile_clock_gating_ast(
                pin_map=pin_map,
                catalog=cat,
                params=parsed.parameters,
                file_path=parsed.file_path,
                lineno=lineno,
                snippet=snippet,
            )
            if cg_ast is not None:
                parsed.assigns[cg_ast.lhs] = cg_ast
                return True

        # 3. Declarative Low-Power Isolation Cell (`ISO` / `ISOLOD` / `ISOHID`)
        iso_prefixes = tuple(p.upper() for p in cat.get("isolation_cell", {}).get("cell_prefixes", ["ISO", "ISOLOD", "ISOHID", "LVL_ISO"]))
        if up.startswith(iso_prefixes):
            iso_ast = DeclarativeModelCompiler.compile_isolation_cell_ast(
                cell_type=cell_type,
                pin_map=pin_map,
                catalog=cat,
                params=parsed.parameters,
                file_path=parsed.file_path,
                lineno=lineno,
                snippet=snippet,
            )
            if iso_ast is not None:
                parsed.assigns[iso_ast.lhs] = iso_ast
                return True

        # 4. Universal Standard-Cell Naming Convention Fallback
        out_net = (
            pin_map.get("Y")
            or pin_map.get("Z")
            or pin_map.get("ZN")
            or pin_map.get("X")
            or pin_map.get("Q")
        )
        if not out_net:
            return False

        in_nets = [
            v
            for k, v in sorted(pin_map.items())
            if k not in ("Y", "Z", "ZN", "X", "Q", "VDD", "VSS", "VPWR", "VGND")
        ]
        if not in_nets:
            return False

        up = cell_type.upper()
        sv_expr = ""
        if up.startswith("INV") or up.startswith("NOT"):
            sv_expr = f"~({in_nets[0]})"
        elif up.startswith("BUF") or up.startswith("CLKBUF") or up.startswith("DLY"):
            sv_expr = in_nets[0]
        elif up.startswith("MUX2"):
            s_pin = pin_map.get("S") or pin_map.get("S0") or pin_map.get("SEL") or in_nets[-1]
            a1 = pin_map.get("I1") or pin_map.get("A1") or pin_map.get("B") or in_nets[1]
            a0 = pin_map.get("I0") or pin_map.get("A0") or pin_map.get("A") or in_nets[0]
            sv_expr = f"({s_pin}) ? ({a1}) : ({a0})"
        elif up.startswith("AOI21") and len(in_nets) >= 3:
            a1 = pin_map.get("A1") or in_nets[0]
            a2 = pin_map.get("A2") or in_nets[1]
            b = pin_map.get("B") or pin_map.get("B1") or in_nets[2]
            sv_expr = f"~((({a1}) & ({a2})) | ({b}))"
        elif up.startswith("OAI21") and len(in_nets) >= 3:
            a1 = pin_map.get("A1") or in_nets[0]
            a2 = pin_map.get("A2") or in_nets[1]
            b = pin_map.get("B") or pin_map.get("B1") or in_nets[2]
            sv_expr = f"~((({a1}) | ({a2})) & ({b}))"
        elif up.startswith("NAND"):
            sv_expr = "~(" + " & ".join(f"({x})" for x in in_nets) + ")"
        elif up.startswith("AND"):
            sv_expr = " & ".join(f"({x})" for x in in_nets)
        elif up.startswith("NOR"):
            sv_expr = "~(" + " | ".join(f"({x})" for x in in_nets) + ")"
        elif up.startswith("OR"):
            sv_expr = " | ".join(f"({x})" for x in in_nets)
        elif up.startswith("XNOR"):
            sv_expr = "~(" + " ^ ".join(f"({x})" for x in in_nets) + ")"
        elif up.startswith("XOR"):
            sv_expr = " ^ ".join(f"({x})" for x in in_nets)

        if sv_expr:
            ast_node = VerilogExprParser(sv_expr, parsed.parameters).parse()
            parsed.assigns[out_net] = AssignAST(
                lhs=out_net,
                expr=ast_node,
                file=parsed.file_path,
                line=lineno,
                snippet=snippet,
                fanin=collect_fanin(ast_node),
            )
            return True

        return False

    @staticmethod
    def _extract_braced_body(text: str, open_brace_idx: int) -> str:
        depth = 0
        n = len(text)
        for i in range(open_brace_idx, n):
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[open_brace_idx + 1 : i]
        return text[open_brace_idx + 1 :]
