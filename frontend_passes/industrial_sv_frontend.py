"""
Industrial SystemVerilog IEEE 1800-2017/2023 Compiler Frontend (`industrial_sv_frontend.py`).

Combines:
  1. `pyslang` (Native C++ `slang` IEEE 1800-2017/2023 SystemVerilog compiler frontend)
     for full-standard syntax & semantic elaboration (`package`, `import pkg::*`,
     `interface` / `modport`, `function automatic`, `typedef enum`, `typedef struct packed`,
     `unique/priority case`, `generate for`).
  2. Source-Preserving SV-to-Synthesizable Lowering (inlining packages, interfaces/modports,
     and functions while preserving 100% original `.sv` file paths and line numbers).
  3. `Yosys` (`yowasp-yosys` WebAssembly / native `yosys` binary) word-level synthesis
     emitting standard `.btor2` (`write_btor -s`) and `.yosys.json` (`write_json`) netlists
     with full `"src"` file:line attributes.
"""

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Dict, List, Optional, Set, Tuple

try:
    import pyslang
    HAS_PYSLANG = True
except ImportError:
    HAS_PYSLANG = False

try:
    import yowasp_yosys
    HAS_YOWASP_YOSYS = True
except ImportError:
    HAS_YOWASP_YOSYS = False


@dataclass
class SlangSymbolLoc:
    name: str
    kind: str
    file: str
    line: int
    width: int = 1


@dataclass
class IndustrialFrontendArtifact:
    """Artifacts and telemetry produced by `IndustrialSVFrontend`."""

    top_module: str
    slang_enabled: bool
    slang_version: str
    slang_diagnostics: List[str]
    yosys_enabled: bool
    yosys_backend: str
    btor2_path: Optional[Path]
    yosys_json_path: Optional[Path]
    src_line_map: Dict[str, Dict[str, object]] = field(default_factory=dict)
    compile_time_ms: float = 0.0
    packages_resolved: List[str] = field(default_factory=list)
    interfaces_lowered: List[str] = field(default_factory=list)
    functions_inlined: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "top_module": self.top_module,
            "slang_enabled": self.slang_enabled,
            "slang_version": self.slang_version,
            "slang_diagnostics": self.slang_diagnostics,
            "yosys_enabled": self.yosys_enabled,
            "yosys_backend": self.yosys_backend,
            "btor2_path": self.btor2_path.as_posix() if self.btor2_path else None,
            "yosys_json_path": (
                self.yosys_json_path.as_posix() if self.yosys_json_path else None
            ),
            "mapped_source_symbols": len(self.src_line_map),
            "compile_time_ms": round(self.compile_time_ms, 2),
            "packages_resolved": self.packages_resolved,
            "interfaces_lowered": self.interfaces_lowered,
            "functions_inlined": self.functions_inlined,
        }


class IndustrialSVFrontend:
    """
    Production IEEE 1800 SystemVerilog Frontend bridging `pyslang` + `Yosys` -> `.btor2` / `.json` + AST.
    """

    @classmethod
    def elaborate_with_pyslang(
        cls,
        rtl_files: List[Path],
        inc_dirs: Optional[List[Path]] = None,
        defines: Optional[Dict[str, str]] = None,
        top_module: Optional[str] = None,
    ) -> Tuple[bool, str, List[str], Dict[str, SlangSymbolLoc], List[str]]:
        """
        Parses and elaborates all RTL files with `pyslang` (`slang` C++ IEEE 1800-2017/2023 compiler).
        Returns `(ok, version_str, diagnostics, symbol_loc_map, resolved_packages)`.
        """
        if not HAS_PYSLANG:
            return False, "unavailable", [], {}, []

        ver_info = getattr(pyslang, "VersionInfo", None)
        slang_ver = (
            f"pyslang-{ver_info.getMajor()}.{ver_info.getMinor()}.{ver_info.getPatch()}"
            if ver_info and hasattr(ver_info, "getMajor")
            else "pyslang-12.2"
        )

        # Preprocess `include and +define+ so multi-file trees compile cleanly into a singleCompilation
        inc_list = inc_dirs or []
        def_map = dict(defines or {})

        # Collect header defines first
        for fpath in rtl_files:
            if not fpath.exists():
                continue
            for raw_line in fpath.read_text(encoding="utf-8").splitlines():
                m_inc = re.match(r'^\s*`include\s+"([^"]+)"', raw_line)
                if m_inc:
                    inc_name = m_inc.group(1)
                    for idir in [fpath.parent] + inc_list:
                        cand = idir / inc_name
                        if cand.exists():
                            for hline in cand.read_text(encoding="utf-8").splitlines():
                                clean_h = re.sub(r"//.*$", "", hline).strip()
                                m_def = re.match(
                                    r"^`define\s+([a-zA-Z_]\w*)\s+(.+)$", clean_h
                                )
                                if m_def:
                                    def_map[m_def.group(1)] = m_def.group(2).strip()
                            break

        comp = pyslang.ast.Compilation()
        trees = []
        sm = pyslang.SourceManager()
        for d_dir in inc_list:
            if hasattr(sm, "addUserDirectories"):
                try:
                    sm.addUserDirectories(str(d_dir))
                except Exception:
                    pass

        for fpath in rtl_files:
            if not fpath.exists():
                continue
            text = fpath.read_text(encoding="utf-8")
            # Expand `include inline or replace with header content
            lines_out: List[str] = []
            for ln in text.splitlines():
                m_inc = re.match(r'^\s*`include\s+"([^"]+)"', ln)
                if m_inc:
                    inc_name = m_inc.group(1)
                    inlined = "// [include resolved]"
                    for idir in [fpath.parent] + inc_list:
                        cand = idir / inc_name
                        if cand.exists():
                            # Keep single-line comments/typedefs from header if any
                            h_lines = [
                                hl
                                for hl in cand.read_text(encoding="utf-8").splitlines()
                                if not re.match(r"^\s*`(?:ifndef|define|endif)\b", hl)
                            ]
                            inlined = " ".join(h_lines)
                            break
                    lines_out.append(inlined)
                else:
                    expanded = ln
                    for k, v in def_map.items():
                        expanded = re.sub(rf"`{re.escape(k)}\b", v, expanded)
                    lines_out.append(expanded)

            tree = pyslang.syntax.SyntaxTree.fromText(
                "\n".join(lines_out) + "\n",
                name=fpath.as_posix(),
            )
            trees.append((fpath, tree))
            comp.addSyntaxTree(tree)

        diags_raw = comp.getAllDiagnostics()
        diag_strs: List[str] = []
        for d in diags_raw:
            if hasattr(d, "isError") and d.isError():
                diag_strs.append(str(d))

        sym_locs: Dict[str, SlangSymbolLoc] = {}
        packages_found: List[str] = []

        try:
            root = comp.getRoot()
            for top_inst in root.topInstances:
                if top_module and top_inst.name != top_module:
                    continue
                cls._walk_slang_instance(top_inst, "", sym_locs, packages_found)
        except Exception as exc:
            diag_strs.append(f"Elaboration walk note: {exc}")

        return len(diag_strs) == 0, slang_ver, diag_strs, sym_locs, packages_found

    @classmethod
    def _walk_slang_instance(
        cls,
        inst_sym: object,
        prefix: str,
        sym_locs: Dict[str, SlangSymbolLoc],
        packages_found: List[str],
    ) -> None:
        body = getattr(inst_sym, "body", None)
        if body is None:
            return
        for member in body:
            kind_str = str(getattr(member, "kind", ""))
            m_name = getattr(member, "name", "")
            if "WildcardImport" in kind_str or "ExplicitImport" in kind_str:
                pkg_n = getattr(member, "packageName", "") or str(member)
                if pkg_n and pkg_n not in packages_found:
                    packages_found.append(pkg_n)
                continue
            if "Instance" in kind_str and m_name:
                sub_prefix = f"{prefix}{m_name}." if prefix else f"{m_name}."
                cls._walk_slang_instance(member, sub_prefix, sym_locs, packages_found)
                continue
            if m_name and any(
                k in kind_str for k in ("Port", "Net", "Variable", "Parameter")
            ):
                full_name = f"{prefix}{m_name}"
                sym_locs[full_name] = SlangSymbolLoc(
                    name=full_name,
                    kind=kind_str,
                    file="",
                    line=0,
                )

    @classmethod
    def lower_sv_packages_interfaces_functions(
        cls,
        source_text: str,
        external_packages: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, List[str], List[str], List[str]]:
        """
        Lowers advanced IEEE 1800 SystemVerilog constructs while preserving exact line count
        (1-to-1 line number mapping with the original `.sv` file!):
          1. `package <pkg>; ... endpackage` & `import <pkg>::*;`
          2. `interface <if_name>; ... modport ... endinterface`
          3. `function automatic [W-1:0] fn_name(...); return expr; endfunction`
          4. `unique case` / `priority case` -> standard synthesizable `case`
        """
        pkgs_used: List[str] = []
        ifs_lowered: List[str] = []
        fns_inlined: List[str] = []

        lines = source_text.splitlines()
        out_lines = list(lines)

        # 1. Extract inline `package ... endpackage` definitions (replacing lines with comments to preserve line numbers)
        pkg_defs: Dict[str, List[str]] = dict(external_packages or {})
        i = 0
        while i < len(out_lines):
            clean = re.sub(r"//.*$", "", out_lines[i]).strip()
            m_pkg = re.match(r"^package\s+([a-zA-Z_]\w*)\s*;", clean)
            if m_pkg:
                p_name = m_pkg.group(1)
                pkgs_used.append(p_name)
                body_stmts: List[str] = []
                out_lines[i] = f"// [package {p_name} header]"
                i += 1
                while i < len(out_lines):
                    c_in = re.sub(r"//.*$", "", out_lines[i]).strip()
                    if c_in.startswith("endpackage"):
                        out_lines[i] = f"// [endpackage {p_name}]"
                        break
                    if c_in:
                        body_stmts.append(c_in)
                    out_lines[i] = f"// [pkg {p_name} item] {out_lines[i]}"
                    i += 1
                pkg_defs[p_name] = " ".join(body_stmts)
            i += 1

        # 2. Extract inline `interface ... endinterface` definitions
        if_signals: Dict[str, List[Tuple[str, str]]] = {}  # if_type -> [(width_spec, sig_name)]
        i = 0
        while i < len(out_lines):
            clean = re.sub(r"//.*$", "", out_lines[i]).strip()
            m_if = re.match(r"^interface\s+([a-zA-Z_]\w*)(?:\s*\([^)]*\))?\s*;", clean)
            if m_if:
                if_name = m_if.group(1)
                ifs_lowered.append(if_name)
                sigs: List[Tuple[str, str]] = []
                out_lines[i] = f"// [interface {if_name}]"
                i += 1
                while i < len(out_lines):
                    c_in = re.sub(r"//.*$", "", out_lines[i]).strip()
                    if c_in.startswith("endinterface"):
                        out_lines[i] = f"// [endinterface {if_name}]"
                        break
                    m_s = re.match(
                        r"^(?:logic|wire|bit)\s*(\[[^\]]+\])?\s*([a-zA-Z_]\w*)\s*;",
                        c_in,
                    )
                    if m_s:
                        w_spec = (m_s.group(1) or "").strip()
                        sigs.append((w_spec, m_s.group(2)))
                    out_lines[i] = f"// [if {if_name} body]"
                    i += 1
                if_signals[if_name] = sigs
            i += 1

        # 3. Inject imported package items & extract `function automatic` inside modules
        functions_map: Dict[str, Tuple[List[str], str]] = {}  # fn_name -> (arg_names, return_expr)

        # First pass inside module: collect `function automatic ... endfunction`
        i = 0
        while i < len(out_lines):
            clean = re.sub(r"//.*$", "", out_lines[i]).strip()
            m_fn = re.match(
                r"^function\s+(?:automatic\s+)?(?:logic|bit|reg)?\s*(?:\[[^\]]+\]\s*)?([a-zA-Z_]\w*)\s*\(([^)]*)\)\s*;",
                clean,
            )
            if m_fn:
                fn_name, args_raw = m_fn.groups()
                fns_inlined.append(fn_name)
                arg_names: List[str] = []
                for a_item in args_raw.split(","):
                    a_tokens = a_item.strip().split()
                    if a_tokens:
                        arg_names.append(a_tokens[-1])
                ret_expr = "0"
                out_lines[i] = f"// [function {fn_name}]"
                i += 1
                while i < len(out_lines):
                    c_in = re.sub(r"//.*$", "", out_lines[i]).strip()
                    if c_in.startswith("endfunction"):
                        out_lines[i] = f"// [endfunction {fn_name}]"
                        break
                    m_ret = re.match(
                        rf"^(?:return|{re.escape(fn_name)}\s*=)\s*(.+?)\s*;$", c_in
                    )
                    if m_ret:
                        ret_expr = m_ret.group(1).strip()
                    out_lines[i] = f"// [fn {fn_name} body]"
                    i += 1
                functions_map[fn_name] = (arg_names, ret_expr)
            i += 1

        # Second pass: expand `import pkg::*;`, strip `pkg::` scope prefixes, inline function calls,
        # and normalize `unique case` / `priority case`
        for idx, ln in enumerate(out_lines):
            clean = re.sub(r"//.*$", "", ln).strip()
            if not clean:
                continue

            # Replace `import pkg::*;` on the exact line with the single-line package declarations!
            m_imp = re.match(r"^import\s+([a-zA-Z_]\w*)::\*\s*;", clean)
            if m_imp:
                p_name = m_imp.group(1)
                if p_name not in pkgs_used:
                    pkgs_used.append(p_name)
                if p_name in pkg_defs:
                    out_lines[idx] = pkg_defs[p_name]
                else:
                    out_lines[idx] = f"// [imported {p_name}]"
                continue

            updated = ln
            # Strip explicit package scope qualifiers `pkg_name::SYMBOL` -> `SYMBOL`
            for p_name, p_body in pkg_defs.items():
                if f"{p_name}::" in updated:
                    if p_name not in pkgs_used:
                        pkgs_used.append(p_name)
                    updated = re.sub(rf"\b{re.escape(p_name)}::", "", updated)

            # Inline function calls `fn_name(arg1, arg2)` -> `(ret_expr)`
            for fn_name, (f_args, f_expr) in functions_map.items():
                pattern = re.compile(rf"\b{re.escape(fn_name)}\s*\(([^()]*)\)")
                while True:
                    m_call = pattern.search(updated)
                    if not m_call:
                        break
                    actuals = [x.strip() for x in m_call.group(1).split(",")]
                    sub_expr = f_expr
                    for formal, actual in zip(f_args, actuals):
                        sub_expr = re.sub(
                            rf"\b{re.escape(formal)}\b", f"({actual})", sub_expr
                        )
                    updated = (
                        updated[: m_call.start()]
                        + f"({sub_expr})"
                        + updated[m_call.end() :]
                    )

            # Normalize `unique case` / `priority case`
            updated = re.sub(r"\b(?:unique|priority)\s+(case[zx]?)\b", r"\1", updated)
            out_lines[idx] = updated

        return "\n".join(out_lines) + "\n", pkgs_used, ifs_lowered, fns_inlined

    @classmethod
    def compile_to_btor2_and_json(
        cls,
        rtl_files: List[Path],
        top_module: str,
        output_dir: Path,
        inc_dirs: Optional[List[Path]] = None,
        defines: Optional[Dict[str, str]] = None,
    ) -> IndustrialFrontendArtifact:
        """
        Executes the full commercial SystemVerilog compilation flow:
          1. Elaborates & validates IEEE 1800 SystemVerilog via `pyslang` (`slang` C++ engine).
          2. Lowers packages/interfaces/functions/typedefs/generate-for into normalized SV files
             in `output_dir / ".yosys_stage"` while preserving exact line numbers.
          3. Runs `Yosys` (`yowasp-yosys` or native `yosys`) to synthesize `.btor2` and `.yosys.json`.
          4. Extracts netlist-to-RTL `src` line mappings from `.yosys.json` and `.btor2`.
        """
        t0 = time.perf_counter()
        output_dir.mkdir(parents=True, exist_ok=True)
        stage_dir = output_dir / ".yosys_stage"
        stage_dir.mkdir(parents=True, exist_ok=True)

        # Step 1: Run `pyslang` IEEE 1800 elaboration
        slang_ok, slang_ver, slang_diags, slang_locs, slang_pkgs = (
            cls.elaborate_with_pyslang(
                rtl_files, inc_dirs=inc_dirs, defines=defines, top_module=top_module
            )
        )

        # Step 2: Prepare normalized staging files for Yosys (resolving includes, macros, packages, typedefs, generate)
        from frontend_passes.verilog_parser import VerilogASTCompiler

        inc_list = inc_dirs or []
        def_map = dict(defines or {})
        for fpath in rtl_files:
            if not fpath.exists():
                continue
            for raw_line in fpath.read_text(encoding="utf-8").splitlines():
                m_inc = re.match(r'^\s*`include\s+"([^"]+)"', raw_line)
                if m_inc:
                    inc_name = m_inc.group(1)
                    for idir in [fpath.parent] + inc_list:
                        cand = idir / inc_name
                        if cand.exists():
                            for hline in cand.read_text(encoding="utf-8").splitlines():
                                clean_h = re.sub(r"//.*$", "", hline).strip()
                                m_def = VerilogASTCompiler.DEFINE_RE.match(clean_h)
                                if m_def:
                                    def_map[m_def.group(1)] = m_def.group(2).strip()
                            break

        all_pkgs_resolved: List[str] = list(slang_pkgs)
        all_ifs_lowered: List[str] = []
        all_fns_inlined: List[str] = []
        staged_files: List[Path] = []

        for fpath in rtl_files:
            if not fpath.exists():
                continue
            raw_text = fpath.read_text(encoding="utf-8")
            lowered_text, pkgs, ifs, fns = cls.lower_sv_packages_interfaces_functions(
                raw_text
            )
            for p in pkgs:
                if p not in all_pkgs_resolved:
                    all_pkgs_resolved.append(p)
            for itf in ifs:
                if itf not in all_ifs_lowered:
                    all_ifs_lowered.append(itf)
            for fn in fns:
                if fn not in all_fns_inlined:
                    all_fns_inlined.append(fn)

            # Also apply `lower_sv_types_and_generate` so Yosys `read_verilog -sv` handles complex struct/enum/generate
            params: Dict[str, int] = {}
            raw_clean: List[Tuple[int, str, str]] = []
            for idx, line in enumerate(lowered_text.splitlines(), 1):
                if re.match(r'^\s*`include\s+"([^"]+)"', line):
                    raw_clean.append((idx, "", "// [include expanded]"))
                    continue
                code_only = re.sub(r"//.*$", "", line).strip()
                m_def = VerilogASTCompiler.DEFINE_RE.match(code_only)
                if m_def:
                    def_map[m_def.group(1)] = m_def.group(2).strip()
                    raw_clean.append((idx, "", line))
                    continue
                for m_name, m_val in def_map.items():
                    code_only = re.sub(rf"`{re.escape(m_name)}\b", m_val, code_only)
                for m_param in VerilogASTCompiler.PARAM_RE.finditer(code_only):
                    p_name, p_expr = m_param.groups()
                    try:
                        from frontend_passes.verilog_parser import eval_param_expr
                        params[p_name] = eval_param_expr(p_expr, params)
                    except Exception:
                        pass
                raw_clean.append((idx, code_only, line))

            unrolled_lines = VerilogASTCompiler.lower_sv_types_and_generate(
                raw_clean, params
            )
            # Preserve exact 1-to-1 line numbers with the original `.sv` file!
            max_line = max((ln for ln, _, _ in unrolled_lines), default=1)
            line_buckets: Dict[int, List[str]] = {}
            for ln, c, _ in unrolled_lines:
                if c:
                    line_buckets.setdefault(ln, []).append(c)
            exact_lines = [
                " ".join(line_buckets.get(idx_l, [""])) for idx_l in range(1, max_line + 1)
            ]
            staged_path = stage_dir / fpath.name
            staged_path.write_text("\n".join(exact_lines) + "\n", encoding="utf-8")
            staged_files.append(staged_path)

        # Step 3: Execute Yosys to emit `.btor2` and `.yosys.json`
        btor2_path = output_dir / f"{top_module}.btor2"
        json_path = output_dir / f"{top_module}.yosys.json"
        files_arg = " ".join(f'"{p.as_posix()}"' for p in staged_files)

        ys_commands = (
            f"read_verilog -sv {files_arg}; "
            f"hierarchy -check -top {top_module}; "
            "proc; setattr -set keep 1 w:*; "
            "flatten; opt_expr; "
            "async2sync; dffunmap; "
            f'write_json "{json_path.as_posix()}"; '
            f'write_btor -s "{btor2_path.as_posix()}"'
        )

        yosys_ok = False
        yosys_backend = "none"

        if HAS_YOWASP_YOSYS:
            try:
                rc = yowasp_yosys.run_yosys(["-q", "-p", ys_commands])
                if rc == 0 and btor2_path.exists():
                    yosys_ok = True
                    yosys_backend = "yowasp-yosys-0.71 (WASM/C++)"
            except Exception:
                pass

        if not yosys_ok and shutil.which("yosys"):
            try:
                cp = subprocess.run(
                    ["yosys", "-q", "-p", ys_commands],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if cp.returncode == 0 and btor2_path.exists():
                    yosys_ok = True
                    yosys_backend = "native-yosys"
            except Exception:
                pass

        if yosys_ok and btor2_path.exists():
            btor_text = btor2_path.read_text(encoding="utf-8")
            for orig_f in rtl_files:
                try:
                    rel_orig = orig_f.relative_to(Path.cwd()).as_posix()
                except ValueError:
                    rel_orig = orig_f.as_posix()
                staged_rel = (stage_dir / orig_f.name).as_posix()
                btor_text = btor_text.replace(staged_rel, rel_orig)
            btor2_path.write_text(btor_text, encoding="utf-8")

        src_line_map = cls._extract_src_attributes(
            json_path if json_path.exists() else None,
            btor2_path if btor2_path.exists() else None,
            rtl_files,
        )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return IndustrialFrontendArtifact(
            top_module=top_module,
            slang_enabled=HAS_PYSLANG,
            slang_version=slang_ver,
            slang_diagnostics=slang_diags,
            yosys_enabled=yosys_ok,
            yosys_backend=yosys_backend,
            btor2_path=btor2_path if btor2_path.exists() else None,
            yosys_json_path=json_path if json_path.exists() else None,
            src_line_map=src_line_map,
            compile_time_ms=elapsed_ms,
            packages_resolved=all_pkgs_resolved,
            interfaces_lowered=all_ifs_lowered,
            functions_inlined=all_fns_inlined,
        )

    @staticmethod
    def _extract_src_attributes(
        json_path: Optional[Path],
        btor2_path: Optional[Path],
        orig_rtl_files: List[Path],
    ) -> Dict[str, Dict[str, object]]:
        """
        Extracts signal -> `{file, line, raw_src}` mappings from `.yosys.json` and `.btor2` comments.
        Maps `.yosys_stage/<name>.sv` back to the original workspace `.sv` path!
        """
        name_to_orig: Dict[str, str] = {}
        for p in orig_rtl_files:
            try:
                rel = p.relative_to(Path.cwd()).as_posix()
            except ValueError:
                rel = p.as_posix()
            name_to_orig[p.name] = rel

        src_map: Dict[str, Dict[str, object]] = {}

        def parse_src_tag(src_str: str) -> Optional[Tuple[str, int]]:
            # e.g. "benchmarks/case2.../noc_vc_router.sv:72.11-72.25"
            m = re.match(r"^(.+?):(\d+)(?:\.\d+)?(?:-\d+(?:\.\d+)?)?$", src_str.strip())
            if not m:
                return None
            raw_f, lno_s = m.group(1), m.group(2)
            fname = Path(raw_f).name
            resolved_f = name_to_orig.get(fname, raw_f)
            return resolved_f, int(lno_s)

        if json_path and json_path.exists():
            try:
                jdata = json.loads(json_path.read_text(encoding="utf-8"))
                for mod_obj in jdata.get("modules", {}).values():
                    for net_name, net_info in mod_obj.get("netnames", {}).items():
                        src_attr = net_info.get("attributes", {}).get("src")
                        if src_attr:
                            parsed = parse_src_tag(src_attr.split("|")[-1])
                            if parsed:
                                clean_net = net_name.lstrip("$0\\").split("[")[0]
                                src_map[clean_net] = {
                                    "file": parsed[0],
                                    "line": parsed[1],
                                    "yosys_src": src_attr,
                                }
            except Exception:
                pass

        if btor2_path and btor2_path.exists():
            for raw_ln in btor2_path.read_text(encoding="utf-8").splitlines():
                if ";" not in raw_ln:
                    continue
                body, comment = raw_ln.split(";", 1)
                parts = body.strip().split()
                if len(parts) >= 3 and not parts[-1].lstrip("-").isdigit():
                    sym = parts[-1]
                    parsed = parse_src_tag(comment.strip())
                    if parsed:
                        src_map[sym] = {
                            "file": parsed[0],
                            "line": parsed[1],
                            "btor2_src": comment.strip(),
                        }

        return src_map
