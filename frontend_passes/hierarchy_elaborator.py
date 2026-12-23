"""
Multi-File Hierarchical SystemVerilog Elaborator & `-f filelist.f` Loader (`hierarchy_elaborator.py`).
Enables production-grade multi-module RTL ingestion:
  1. Parses EDA standard `-f filelist.f` (supporting `+incdir+`, `+define+`, comments, and multi-file lists).
  2. Resolves `` `include "header.svh" `` directives across include directories while preserving exact line numbers
     of the target `.sv` module file!
  3. Parses all child modules and elaborates/inlines module instantiations (`sub_mod #(...) u_inst (.port(wire), ...)`)
     into the top-level `ParsedVerilogModule` while preserving each AST statement's original child `.sv` file path
     and exact line number for cross-file root-cause attribution!
"""

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple

from frontend_passes.symbol_mapper import SignalDescriptor
from frontend_passes.verilog_parser import (
    ASTNode,
    AssignAST,
    BinOpNode,
    ConcatNode,
    ConstNode,
    IdentNode,
    ParsedVerilogModule,
    SeqUpdateAST,
    SliceNode,
    TernaryNode,
    UnaryOpNode,
    VerilogASTCompiler,
    collect_fanin,
)


@dataclass
class ModuleInstantiation:
    sub_module_type: str
    inst_name: str
    param_overrides: Dict[str, int]
    port_connections: Dict[str, str]  # sub_port_name -> top_signal_name
    line: int


class HierarchyElaborator:
    """Loads `-f filelist.f` projects, resolves `` `include `` headers, and inlines hierarchical child modules."""

    INCLUDE_RE = re.compile(r'^\s*`include\s+"([^"]+)"\s*$')
    INST_HEADER_RE = re.compile(
        r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+(?:#\s*\((.*?)\)\s*)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\(\s*$",
        re.DOTALL,
    )
    PORT_CONN_RE = re.compile(
        r"\.\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)"
    )

    RESERVED_KEYWORDS = {
        "module",
        "endmodule",
        "input",
        "output",
        "inout",
        "wire",
        "reg",
        "logic",
        "bit",
        "assign",
        "always",
        "always_comb",
        "always_ff",
        "if",
        "else",
        "case",
        "casez",
        "casex",
        "endcase",
        "begin",
        "end",
        "parameter",
        "localparam",
        "for",
        "generate",
        "endgenerate",
    }

    @classmethod
    def parse_filelist(cls, filelist_path: Path) -> Tuple[List[Path], List[Path], Dict[str, str]]:
        """
        Parses a standard EDA `-f filelist.f` file.
        Returns `(rtl_files, include_dirs, cli_defines)`.
        """
        base_dir = filelist_path.parent
        rtl_files: List[Path] = []
        inc_dirs: List[Path] = [base_dir]
        defines: Dict[str, str] = {}

        for raw in filelist_path.read_text(encoding="utf-8").splitlines():
            line = re.sub(r"//.*$|#.*$", "", raw).strip()
            if not line:
                continue
            if line.startswith("+incdir+"):
                for p_str in line[len("+incdir+") :].split("+"):
                    if p_str:
                        inc_dirs.append((base_dir / p_str).resolve())
            elif line.startswith("+define+"):
                for d_str in line[len("+define+") :].split("+"):
                    if "=" in d_str:
                        k, v = d_str.split("=", 1)
                        defines[k.strip()] = v.strip()
                    elif d_str:
                        defines[d_str.strip()] = "1"
            else:
                rtl_files.append((base_dir / line).resolve())

        return rtl_files, inc_dirs, defines

    @classmethod
    def elaborate_filelist(
        cls,
        filelist_path: Path,
        top_module: Optional[str] = None,
        whitebox_instances: Optional[Set[str]] = None,
    ) -> Tuple[ParsedVerilogModule, Dict[str, str]]:
        """
        Compiles a multi-file hierarchical SystemVerilog project specified by `filelist.f`.
        When `whitebox_instances` is provided (Lazy Assume-Guarantee / `--focus-instance` mode),
        only top-level instances in `whitebox_instances` are elaborated and inlined; other top-level
        child instances remain blackboxed with free boundary ports!
        Returns `(elaborated_top_module, source_files_content_map)`.
        """
        rtl_files, inc_dirs, cli_defines = cls.parse_filelist(filelist_path)
        header_macros = cls._collect_include_macros(rtl_files, inc_dirs, cli_defines)

        parsed_modules: Dict[str, ParsedVerilogModule] = {}
        raw_texts: Dict[str, str] = {}
        source_files_map: Dict[str, str] = {}

        for fpath in rtl_files:
            orig_text = fpath.read_text(encoding="utf-8")
            try:
                rel_p = fpath.relative_to(Path.cwd()).as_posix()
            except ValueError:
                rel_p = fpath.as_posix()
            source_files_map[rel_p] = orig_text

            # Replace `include lines with a single-line comment so line numbers of the `.sv` file remain 100% intact!
            preprocessed_lines: List[str] = []
            for line in orig_text.splitlines():
                if cls.INCLUDE_RE.match(line):
                    preprocessed_lines.append("// [expanded `include header]")
                else:
                    expanded = line
                    for m_name, m_val in header_macros.items():
                        expanded = re.sub(f"`{re.escape(m_name)}\\b", m_val, expanded)
                    preprocessed_lines.append(expanded)

            pre_text = "\n".join(preprocessed_lines) + "\n"
            mod = cls._parse_text_preserving_path(pre_text, rel_p)
            parsed_modules[mod.module_name] = mod
            raw_texts[mod.module_name] = pre_text

        target_top = top_module or list(parsed_modules.keys())[-1]
        if target_top not in parsed_modules:
            raise KeyError(
                f"Top module '{target_top}' not found in filelist (available: {list(parsed_modules.keys())})"
            )

        # Bottom-Up Recursive Multi-Level Hierarchy Inlining:
        # Resolve child modules recursively so N-level hierarchies (e.g. xbar -> socket_m1 -> tlul_fifo_sync -> prim_fifo_sync)
        # preserve 100% of deep leaf state registers and combinational logic!
        known_mod_names = set(parsed_modules.keys())
        insts_by_mod: Dict[str, List[ModuleInstantiation]] = {
            m_name: cls._extract_instantiations(raw_texts[m_name], known_mod_names)
            for m_name in parsed_modules
        }
        elaborated_done: Set[str] = set()

        def elaborate_recursive(mod_name: str, visiting: Set[str], is_root_top: bool = False) -> None:
            if mod_name in elaborated_done or mod_name in visiting:
                return
            visiting.add(mod_name)
            parent_mod = parsed_modules[mod_name]
            active_insts = [
                inst
                for inst in insts_by_mod.get(mod_name, [])
                if not (is_root_top and whitebox_instances is not None and inst.inst_name not in whitebox_instances)
                and inst.sub_module_type in parsed_modules
            ]

            for inst in active_insts:
                elaborate_recursive(inst.sub_module_type, visiting, is_root_top=False)

            # Deterministic Multi-Instance Naming (A1):
            # Pre-compute which internal signal names appear across >=2 child instances of `parent_mod`
            # (or collide with `parent_mod.signals`) so ALL sibling instances receive symmetric
            # `<inst_name>__<sig>` prefixes instead of "first-inlined wins bare leaf name"!
            internal_sig_counts: Dict[str, int] = {}
            for inst in active_insts:
                c_mod = parsed_modules[inst.sub_module_type]
                bound_ports = set(inst.port_connections.keys()) | {"clk", "clk_i", "rst_n", "rst_ni"}
                for s_name in c_mod.signals:
                    if s_name not in bound_ports:
                        internal_sig_counts[s_name] = internal_sig_counts.get(s_name, 0) + 1

            force_prefix_sigs = {
                s_name for s_name, cnt in internal_sig_counts.items() if cnt > 1
            }

            for inst in active_insts:
                child_mod = parsed_modules[inst.sub_module_type]
                cls._inline_child_instance(
                    parent_mod,
                    child_mod,
                    inst,
                    force_prefix_sigs=force_prefix_sigs,
                    has_multiple_child_instances=(len(active_insts) > 1),
                )
            visiting.remove(mod_name)
            elaborated_done.add(mod_name)

        elaborate_recursive(target_top, set(), is_root_top=True)
        top_mod = parsed_modules[target_top]

        # Rebuild unified structural dependency cone after recursive inlining
        dep_cone: Dict[str, Set[str]] = {}
        for lhs, a_ast in top_mod.assigns.items():
            dep_cone[lhs] = set(a_ast.fanin)
        for lhs, s_ast in top_mod.seq_updates.items():
            dep_cone.setdefault(lhs, set()).update(s_ast.fanin)
        top_mod.dependency_cone = dep_cone

        return top_mod, source_files_map

    @classmethod
    def inspect_module_partition_graph(
        cls,
        filelist_path: Path,
        top_module: Optional[str] = None,
    ) -> Dict[str, object]:
        """
        Inspects the top-level module partition graph (`G_inst`) without flattening,
        returning each child instance's module type, connected top signals, and output/input port directions.
        """
        rtl_files, inc_dirs, cli_defines = cls.parse_filelist(filelist_path)
        header_macros = cls._collect_include_macros(rtl_files, inc_dirs, cli_defines)

        parsed_modules: Dict[str, ParsedVerilogModule] = {}
        raw_texts: Dict[str, str] = {}
        for fpath in rtl_files:
            orig_text = fpath.read_text(encoding="utf-8")
            preprocessed_lines: List[str] = []
            for line in orig_text.splitlines():
                if cls.INCLUDE_RE.match(line):
                    preprocessed_lines.append("// [expanded `include header]")
                else:
                    expanded = line
                    for m_name, m_val in header_macros.items():
                        expanded = re.sub(f"`{re.escape(m_name)}\\b", m_val, expanded)
                    preprocessed_lines.append(expanded)
            pre_text = "\n".join(preprocessed_lines) + "\n"
            mod = cls._parse_text_preserving_path(pre_text, fpath.as_posix())
            parsed_modules[mod.module_name] = mod
            raw_texts[mod.module_name] = pre_text

        target_top = top_module or list(parsed_modules.keys())[-1]
        known_mod_names = set(parsed_modules.keys())
        top_insts = cls._extract_instantiations(raw_texts[target_top], known_mod_names)

        instances_info: List[Dict[str, object]] = []
        signal_to_driver_inst: Dict[str, Dict[str, str]] = {}
        for inst in top_insts:
            c_mod = parsed_modules.get(inst.sub_module_type)
            driven_top_signals: List[str] = []
            sampled_top_signals: List[str] = []
            for sub_p, top_s in inst.port_connections.items():
                if sub_p in ("clk", "clk_i", "rst_n", "rst_ni"):
                    continue
                is_out = False
                if sub_p.endswith("_i") or "_i_" in sub_p:
                    is_out = False
                elif sub_p.endswith("_o") or "_o_" in sub_p or "ready_o" in sub_p or "valid_o" in sub_p:
                    is_out = True
                elif c_mod and (sub_p in c_mod.assigns or sub_p in c_mod.seq_updates):
                    is_out = True
                if is_out:
                    driven_top_signals.append(top_s)
                    signal_to_driver_inst[top_s] = {
                        "inst_name": inst.inst_name,
                        "sub_module_type": inst.sub_module_type,
                        "sub_port": sub_p,
                    }
                else:
                    sampled_top_signals.append(top_s)

            instances_info.append(
                {
                    "inst_name": inst.inst_name,
                    "sub_module_type": inst.sub_module_type,
                    "line": inst.line,
                    "port_connections": inst.port_connections,
                    "driven_top_signals": driven_top_signals,
                    "sampled_top_signals": sampled_top_signals,
                }
            )

        return {
            "top_module": target_top,
            "instances": instances_info,
            "signal_to_driver_inst": signal_to_driver_inst,
        }

    @classmethod
    def _collect_include_macros(
        cls,
        rtl_files: List[Path],
        inc_dirs: List[Path],
        cli_defines: Dict[str, str],
    ) -> Dict[str, str]:
        macros = dict(cli_defines)
        for fpath in rtl_files:
            for line in fpath.read_text(encoding="utf-8").splitlines():
                m_inc = cls.INCLUDE_RE.match(line)
                if m_inc:
                    inc_name = m_inc.group(1)
                    for idir in inc_dirs:
                        cand = idir / inc_name
                        if cand.exists():
                            for hline in cand.read_text(encoding="utf-8").splitlines():
                                clean_h = re.sub(r"//.*$", "", hline).strip()
                                m_def = VerilogASTCompiler.DEFINE_RE.match(clean_h)
                                if m_def:
                                    macros[m_def.group(1)] = m_def.group(2).strip()
                            break
        return macros

    @classmethod
    def _parse_text_preserving_path(cls, text: str, display_path: str) -> ParsedVerilogModule:
        """Parses preprocessed Verilog text while stamping `display_path` as the source file."""
        tmp_path = Path("artifacts/.tmp_parse.sv")
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(text, encoding="utf-8")
        mod = VerilogASTCompiler.parse_file(tmp_path)
        mod.file_path = display_path
        for a in mod.assigns.values():
            a.file = display_path
        for s in mod.seq_updates.values():
            s.file = display_path
        return mod

    @classmethod
    def _extract_instantiations(
        cls, top_text: str, known_modules: Set[str]
    ) -> List[ModuleInstantiation]:
        insts: List[ModuleInstantiation] = []
        raw_lines = [
            (idx, re.sub(r"//.*$", "", ln).strip(), ln.strip())
            for idx, ln in enumerate(top_text.splitlines(), 1)
        ]
        # Unroll any `generate for (genvar g = ...)` loops around module instantiations!
        unrolled = VerilogASTCompiler.lower_sv_types_and_generate(raw_lines, {})
        i = 0
        while i < len(unrolled):
            start_line, clean, _ = unrolled[i]
            tokens = clean.split()
            if tokens and tokens[0] in known_modules and tokens[0] not in cls.RESERVED_KEYWORDS:
                stmt_lines = [clean]
                while i + 1 < len(unrolled) and ";" not in clean:
                    i += 1
                    _, clean, _ = unrolled[i]
                    stmt_lines.append(clean)
                full_stmt = " ".join(stmt_lines)
                mod_type = tokens[0]
                # Extract instance name before the port list `(` (handling nested parens in `#(.PARAM(VAL))`)
                no_params = re.sub(r"#\s*\((?:[^()]|\([^()]*\))*\)", " ", full_stmt)
                m_inst = re.match(
                    r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\((.*)\)\s*;",
                    no_params,
                )
                if m_inst:
                    _, inst_name, ports_body = m_inst.groups()
                    port_map: Dict[str, str] = {}
                    for m_p in cls.PORT_CONN_RE.finditer(ports_body):
                        sub_p, top_s = m_p.groups()
                        port_map[sub_p] = top_s
                    insts.append(
                        ModuleInstantiation(
                            sub_module_type=mod_type,
                            inst_name=inst_name,
                            param_overrides={},
                            port_connections=port_map,
                            line=start_line,
                        )
                    )
            i += 1
        return insts

    @classmethod
    def _rename_ast(cls, node: ASTNode, name_map: Dict[str, str]) -> ASTNode:
        if isinstance(node, IdentNode):
            return IdentNode(name_map.get(node.name, node.name))
        if isinstance(node, SliceNode):
            return SliceNode(name_map.get(node.name, node.name), node.msb, node.lsb)
        if isinstance(node, ConcatNode):
            return ConcatNode([cls._rename_ast(p, name_map) for p in node.parts])
        if isinstance(node, ConstNode):
            return node
        if isinstance(node, UnaryOpNode):
            return UnaryOpNode(node.op, cls._rename_ast(node.operand, name_map))
        if isinstance(node, BinOpNode):
            return BinOpNode(
                node.op,
                cls._rename_ast(node.left, name_map),
                cls._rename_ast(node.right, name_map),
            )
        if isinstance(node, TernaryNode):
            return TernaryNode(
                cls._rename_ast(node.cond, name_map),
                cls._rename_ast(node.true_expr, name_map),
                cls._rename_ast(node.false_expr, name_map),
            )
        return node

    @classmethod
    def _inline_child_instance(
        cls,
        top_mod: ParsedVerilogModule,
        child_mod: ParsedVerilogModule,
        inst: ModuleInstantiation,
        force_prefix_sigs: Optional[Set[str]] = None,
        has_multiple_child_instances: bool = False,
    ) -> None:
        # Build symbol substitution map: connected ports map directly to top_mod signals;
        # internal child signals map to `<inst_name>__<sig>` whenever `sig` appears in multiple
        # sibling instances (`force_prefix_sigs`), already exists in `top_mod.signals`, is nested,
        # or `top_mod` instantiates multiple child instances (`has_multiple_child_instances`)!
        forced = force_prefix_sigs or set()
        name_map: Dict[str, str] = {
            "clk": "clk",
            "clk_i": "clk",
            "rst_n": "rst_n",
            "rst_ni": "rst_n",
        }
        for sub_port, top_sig in inst.port_connections.items():
            if sub_port in ("clk", "clk_i", "rst_n", "rst_ni"):
                continue
            name_map[sub_port] = top_sig

        for sig_name, desc in child_mod.signals.items():
            if sig_name in name_map:
                mapped_name = name_map[sig_name]
                # If the child signal is sequential state (`reg` / `always_ff`), promote the connected top signal to `state`
                if desc.kind == "state" and mapped_name in top_mod.signals:
                    top_mod.signals[mapped_name].kind = "state"
                    top_mod.signals[mapped_name].scan_alias = (
                        f"scan_chain.{inst.inst_name}.{sig_name}_reg"
                    )
                elif mapped_name not in top_mod.signals:
                    top_mod.signals[mapped_name] = SignalDescriptor(
                        rtl_name=mapped_name,
                        width=desc.width,
                        kind=desc.kind,
                        scan_alias=(
                            f"scan_chain.{inst.inst_name}.{sig_name}_reg"
                            if desc.kind == "state"
                            else f"{inst.inst_name}.{sig_name}"
                        ),
                    )
            else:
                needs_prefix = (
                    (sig_name in top_mod.signals)
                    or (sig_name in forced)
                    or ("__" in sig_name)
                    or has_multiple_child_instances
                )
                mapped_name = (
                    f"{inst.inst_name}__{sig_name}" if needs_prefix else sig_name
                )
                name_map[sig_name] = mapped_name
                top_mod.signals[mapped_name] = SignalDescriptor(
                    rtl_name=mapped_name,
                    width=desc.width,
                    kind=desc.kind,
                    scan_alias=(
                        f"scan_chain.{inst.inst_name}.{sig_name}_reg"
                        if desc.kind == "state"
                        else f"{inst.inst_name}.{sig_name}"
                    ),
                )

        # Inline child combinational `assigns` (preserving child_mod.file_path and line!)
        for lhs, a_ast in child_mod.assigns.items():
            mapped_lhs = name_map.get(lhs, lhs)
            renamed_expr = cls._rename_ast(a_ast.expr, name_map)
            top_mod.assigns[mapped_lhs] = AssignAST(
                lhs=mapped_lhs,
                expr=renamed_expr,
                file=a_ast.file,
                line=a_ast.line,
                snippet=a_ast.snippet,
                fanin=collect_fanin(renamed_expr),
            )

        # Inline child reset values and sequential `always_ff` updates (preserving child_mod.file_path and line!)
        for reg_name, rst_val in child_mod.reset_values.items():
            mapped_reg = name_map.get(reg_name, reg_name)
            top_mod.reset_values[mapped_reg] = rst_val

        for lhs, s_ast in child_mod.seq_updates.items():
            mapped_lhs = name_map.get(lhs, lhs)
            renamed_expr = cls._rename_ast(s_ast.expr, name_map)
            top_mod.seq_updates[mapped_lhs] = SeqUpdateAST(
                lhs=mapped_lhs,
                expr=renamed_expr,
                file=s_ast.file,
                line=s_ast.line,
                snippet=s_ast.snippet,
                fanin=collect_fanin(renamed_expr),
            )

        top_mod.sliced_payload_macros.update(child_mod.sliced_payload_macros)
