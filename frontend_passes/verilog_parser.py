"""
Production-Native SystemVerilog & Synthesizable Verilog AST Compiler (`verilog_parser.py`).
Eliminates manual `sv2v` downgrading by natively compiling industrial SystemVerilog constructs:
  - Preprocessor macros (`` `define ``) and parameterized bit-widths (`parameter`, `localparam`, `[WIDTH-1:0]`)
  - SystemVerilog types (`logic`, `bit`, `reg`, `wire`)
  - Combinational blocks (`assign` AND `always_comb` with blocking `=`)
  - Sequential blocks (`always_ff @(posedge clk ...)` AND `always @(posedge clk ...)`)
  - Finite State Machine `case (...) ... default: ... endcase` statements + nested `if / else if / else`
  - Hardware bit-slicing (`sig[msb:lsb]`, `sig[bit]`), bit-concatenation (`{a, b, c}`), shifts (`<<`, `>>`), XOR (`^`)
"""

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple, Union
import z3

from frontend_passes.symbol_mapper import SignalDescriptor


# --- AST Node Definitions ---
@dataclass
class ASTNode:
    pass


@dataclass
class ConstNode(ASTNode):
    width: int
    value: int


@dataclass
class IdentNode(ASTNode):
    name: str


@dataclass
class SliceNode(ASTNode):
    name: str
    msb: int
    lsb: int


@dataclass
class ConcatNode(ASTNode):
    parts: List[ASTNode]


@dataclass
class UnaryOpNode(ASTNode):
    op: str  # "!", "~"
    operand: ASTNode


@dataclass
class BinOpNode(ASTNode):
    op: str  # "&&", "||", "==", "!=", ">=", "<=", ">", "<", "+", "-", "&", "|", "^", "<<", ">>"
    left: ASTNode
    right: ASTNode


@dataclass
class TernaryNode(ASTNode):
    cond: ASTNode
    true_expr: ASTNode
    false_expr: ASTNode


@dataclass
class AssignAST:
    lhs: str
    expr: ASTNode
    file: str
    line: int
    snippet: str
    fanin: Set[str] = field(default_factory=set)


@dataclass
class SeqUpdateAST:
    lhs: str
    expr: ASTNode
    file: str
    line: int
    snippet: str
    fanin: Set[str] = field(default_factory=set)


@dataclass
class ParsedVerilogModule:
    module_name: str
    file_path: str
    parameters: Dict[str, int]
    signals: Dict[str, SignalDescriptor]
    assigns: Dict[str, AssignAST]
    reset_values: Dict[str, int]
    seq_updates: Dict[str, SeqUpdateAST]
    dependency_cone: Dict[str, Set[str]]
    sliced_payload_macros: Dict[str, int]


def eval_param_expr(expr_str: str, params: Dict[str, int]) -> int:
    """Evaluates constant parameter/macro expressions like `ADDR_W - 1`, `(1 << 2)`, or `$clog2(N)`."""
    s = expr_str.strip()
    for k, v in sorted(params.items(), key=lambda x: -len(x[0])):
        s = re.sub(rf"\b{re.escape(k)}\b", str(v), s)
    # Convert sized constants like 4'd3 or 4'hA
    def repl_sized(m: re.Match) -> str:
        base = {"b": 2, "d": 10, "h": 16}[m.group(2).lower()]
        return str(int(m.group(3).replace("_", ""), base))

    s = re.sub(r"(\d+)'([bBdDhH])([0-9a-fA-F_]+)", repl_sized, s)
    s = re.sub(r"\b[a-zA-Z0-9_]+'\s*\(", "(", s)
    while True:
        m_clog = re.search(
            r"(?:\$clog2|(?:prim_util_pkg::)?vbits)\s*\(\s*([^()]+)\s*\)", s
        )
        if not m_clog:
            break
        inner_val = int(eval(m_clog.group(1), {"__builtins__": None}, {}))
        clog_v = 1 if inner_val <= 1 else (inner_val - 1).bit_length()
        s = s[: m_clog.start()] + str(clog_v) + s[m_clog.end() :]

    if not re.match(r"^[0-9+\-*/()<>%?:=\s]+$", s):
        raise ValueError(f"Cannot evaluate parameter expression: '{expr_str}' -> '{s}'")
    return int(eval(s, {"__builtins__": None}, {}))


class VerilogExprParser:
    """Recursive-descent parser for SystemVerilog / Verilog hardware expressions."""

    TOKEN_RE = re.compile(
        r"\s*(?:(\d+'[bBdDhH][0-9a-fA-F_]+)|(\d+)|(==|!=|>=|<=|&&|\|\||<<|>>|[?:()!~+\-&|^><{}\[\]:,])|([a-zA-Z_][a-zA-Z0-9_]*))\s*"
    )

    def __init__(self, text: str, params: Optional[Dict[str, int]] = None) -> None:
        self.params = params or {}
        norm_text = re.sub(r"\b[a-zA-Z0-9_]+'\s*\(", "(", text)
        norm_text = re.sub(r"(?<![a-zA-Z0-9_])'0\b", "0", norm_text)
        norm_text = re.sub(r"(?<![a-zA-Z0-9_])'1\b", "1", norm_text)
        self.tokens: List[Tuple[str, str]] = []
        pos = 0
        while pos < len(norm_text):
            m = self.TOKEN_RE.match(norm_text, pos)
            if not m:
                raise SyntaxError(f"Unexpected SystemVerilog token near: '{norm_text[pos:pos+24]}'")
            pos = m.end()
            if m.group(1):
                self.tokens.append(("CONST_SIZED", m.group(1)))
            elif m.group(2):
                self.tokens.append(("CONST_INT", m.group(2)))
            elif m.group(3):
                self.tokens.append(("OP", m.group(3)))
            elif m.group(4):
                ident = m.group(4)
                if ident in self.params:
                    self.tokens.append(("CONST_INT", str(self.params[ident])))
                else:
                    self.tokens.append(("IDENT", ident))
        self.idx = 0

    def _peek(self) -> Optional[Tuple[str, str]]:
        return self.tokens[self.idx] if self.idx < len(self.tokens) else None

    def _consume(self, expected_val: Optional[str] = None) -> Tuple[str, str]:
        tok = self._peek()
        if tok is None:
            raise SyntaxError("Unexpected end of expression")
        if expected_val is not None and tok[1] != expected_val:
            raise SyntaxError(f"Expected '{expected_val}', got '{tok[1]}'")
        self.idx += 1
        return tok

    def parse(self) -> ASTNode:
        node = self._parse_ternary()
        if self._peek() is not None:
            raise SyntaxError(f"Trailing tokens in expression: {self.tokens[self.idx:]}")
        return node

    def _parse_ternary(self) -> ASTNode:
        cond = self._parse_logical_or()
        tok = self._peek()
        if tok and tok[1] == "?":
            self._consume("?")
            t_expr = self._parse_ternary()
            self._consume(":")
            f_expr = self._parse_ternary()
            return TernaryNode(cond, t_expr, f_expr)
        return cond

    def _parse_logical_or(self) -> ASTNode:
        node = self._parse_logical_and()
        while self._peek() and self._peek()[1] == "||":
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_logical_and())
        return node

    def _parse_logical_and(self) -> ASTNode:
        node = self._parse_bitwise_or()
        while self._peek() and self._peek()[1] == "&&":
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_bitwise_or())
        return node

    def _parse_bitwise_or(self) -> ASTNode:
        node = self._parse_bitwise_xor()
        while self._peek() and self._peek()[1] == "|":
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_bitwise_xor())
        return node

    def _parse_bitwise_xor(self) -> ASTNode:
        node = self._parse_bitwise_and()
        while self._peek() and self._peek()[1] == "^":
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_bitwise_and())
        return node

    def _parse_bitwise_and(self) -> ASTNode:
        node = self._parse_relational()
        while self._peek() and self._peek()[1] == "&":
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_relational())
        return node

    def _parse_relational(self) -> ASTNode:
        node = self._parse_shift()
        while self._peek() and self._peek()[1] in ("==", "!=", ">=", "<=", ">", "<"):
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_shift())
        return node

    def _parse_shift(self) -> ASTNode:
        node = self._parse_additive()
        while self._peek() and self._peek()[1] in ("<<", ">>"):
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_additive())
        return node

    def _parse_additive(self) -> ASTNode:
        node = self._parse_unary()
        while self._peek() and self._peek()[1] in ("+", "-"):
            op = self._consume()[1]
            node = BinOpNode(op, node, self._parse_unary())
        return node

    def _parse_unary(self) -> ASTNode:
        tok = self._peek()
        if tok and tok[1] in ("!", "~"):
            op = self._consume()[1]
            return UnaryOpNode(op, self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self) -> ASTNode:
        tok = self._peek()
        if tok is None:
            raise SyntaxError("Expected primary expression")
        if tok[1] == "(":
            self._consume("(")
            node = self._parse_ternary()
            self._consume(")")
            return node
        if tok[1] == "{":
            # Bit concatenation `{a, b, c}`
            self._consume("{")
            parts: List[ASTNode] = [self._parse_ternary()]
            while self._peek() and self._peek()[1] == ",":
                self._consume(",")
                parts.append(self._parse_ternary())
            self._consume("}")
            return ConcatNode(parts)
        if tok[0] == "CONST_SIZED":
            raw = self._consume()[1].replace("_", "")
            w_str, rest = raw.split("'")
            base_ch = rest[0].lower()
            val_str = rest[1:]
            base = {"b": 2, "d": 10, "h": 16}[base_ch]
            return ConstNode(int(w_str), int(val_str, base))
        if tok[0] == "CONST_INT":
            val = int(self._consume()[1])
            return ConstNode(32, val)
        if tok[0] == "IDENT":
            ident = self._consume()[1]
            # Check for bit-slice `sig[msb:lsb]` or single bit-select `sig[idx]`
            if self._peek() and self._peek()[1] == "[":
                self._consume("[")
                msb_node = self._parse_additive()
                if not isinstance(msb_node, ConstNode):
                    raise SyntaxError(f"Bit-select index on '{ident}' must be constant")
                msb = msb_node.value
                if self._peek() and self._peek()[1] == ":":
                    self._consume(":")
                    lsb_node = self._parse_additive()
                    if not isinstance(lsb_node, ConstNode):
                        raise SyntaxError(f"Bit-slice LSB on '{ident}' must be constant")
                    lsb = lsb_node.value
                else:
                    lsb = msb
                self._consume("]")
                return SliceNode(ident, msb, lsb)
            return IdentNode(ident)
        raise SyntaxError(f"Unexpected token in primary: {tok}")


def collect_fanin(node: ASTNode) -> Set[str]:
    if isinstance(node, IdentNode):
        return {node.name}
    if isinstance(node, SliceNode):
        return {node.name}
    if isinstance(node, ConcatNode):
        s: Set[str] = set()
        for p in node.parts:
            s |= collect_fanin(p)
        return s
    if isinstance(node, ConstNode):
        return set()
    if isinstance(node, UnaryOpNode):
        return collect_fanin(node.operand)
    if isinstance(node, BinOpNode):
        return collect_fanin(node.left) | collect_fanin(node.right)
    if isinstance(node, TernaryNode):
        return (
            collect_fanin(node.cond)
            | collect_fanin(node.true_expr)
            | collect_fanin(node.false_expr)
        )
    return set()


class VerilogASTCompiler:
    """
    Production-Native SystemVerilog & Verilog Compiler.
    Supports `parameter`, `localparam`, `` `define ``, `logic`, `always_comb`, `always_ff`,
    `case / endcase`, bit-slices, and concatenations.
    """

    PARAM_RE = re.compile(
        r"\b(?:parameter|localparam)\s+(?:int\s+)?(?:unsigned\s+)?(?:logic\s+|bit\s+)?(?:\[[^\]]+\]\s*)?([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*([^,;)+]+)"
    )
    DEFINE_RE = re.compile(r"^\s*`define\s+([a-zA-Z_][a-zA-Z0-9_]*)\s+(.+)$")
    DECL_RE = re.compile(
        r"^\s*(input|output|reg|wire|logic|bit)\s+(?:(wire|reg|logic|bit)\s+)?(?:\[([^\]:]+):([^\]]+)\]\s+)?([a-zA-Z_][a-zA-Z0-9_]*(?:\s*,\s*[a-zA-Z_][a-zA-Z0-9_]*)*)\s*[,;]?"
    )
    ASSIGN_RE = re.compile(r"^\s*assign\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+?)\s*;\s*$")
    NBA_RE = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*<=\s*(.+?)\s*;\s*$")
    BA_RE = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+?)\s*;\s*$")

    @classmethod
    def parse_file(
        cls,
        verilog_path: Path,
        data_payload_blacklist: Optional[Set[str]] = None,
    ) -> ParsedVerilogModule:
        blacklist = data_payload_blacklist or {
            "m0_wdata",
            "m1_wdata",
            "m0_rdata",
            "m1_rdata",
            "flit_payload_in",
            "flit_payload_out",
        }
        raw_text_orig = verilog_path.read_text(encoding="utf-8")
        try:
            from frontend_passes.industrial_sv_frontend import IndustrialSVFrontend
            lowered_src, _, _, _ = (
                IndustrialSVFrontend.lower_sv_packages_interfaces_functions(
                    raw_text_orig
                )
            )
            raw_lines = lowered_src.splitlines()
        except Exception:
            raw_lines = raw_text_orig.splitlines()
        rel_file = verilog_path.as_posix()

        module_name = "top"
        params: Dict[str, int] = {}
        macros: Dict[str, str] = {}
        signals: Dict[str, SignalDescriptor] = {}
        assigns: Dict[str, AssignAST] = {}
        reset_values: Dict[str, int] = {}
        seq_updates: Dict[str, SeqUpdateAST] = {}
        sliced_macros: Dict[str, int] = {}

        # Pass 0: Strip comments, collect `` `define `` macros, `parameter / localparam`,
        # and lower SystemVerilog `typedef enum`, `typedef struct packed`, and `generate for` loops!
        raw_clean_lines: List[Tuple[int, str, str]] = []
        for idx, line in enumerate(raw_lines, 1):
            code_only = re.sub(r"//.*$", "", line).strip()
            m_def = cls.DEFINE_RE.match(code_only)
            if m_def:
                macros[m_def.group(1)] = m_def.group(2).strip()
                continue
            for m_name, m_val in macros.items():
                code_only = re.sub(f"`{re.escape(m_name)}\\b", m_val, code_only)

            for m_param in cls.PARAM_RE.finditer(code_only):
                p_name, p_expr = m_param.groups()
                try:
                    params[p_name] = eval_param_expr(p_expr, params)
                except ValueError:
                    pass

            raw_clean_lines.append((idx, code_only, line.strip()))

        clean_lines = cls.lower_sv_types_and_generate(raw_clean_lines, params)

        # Pass 1: Parse module header, signal declarations, and continuous `assign`
        for lineno, code, orig in clean_lines:
            if not code or code.startswith(("parameter ", "localparam ")):
                continue
            m_mod = re.match(r"^\s*module\s+([a-zA-Z_][a-zA-Z0-9_]*)", code)
            if m_mod:
                module_name = m_mod.group(1)
                continue

            m_decl = cls.DECL_RE.match(code)
            if m_decl:
                dir_or_kind, sub_kind, msb_s, lsb_s, sig_names_raw = m_decl.groups()
                if msb_s is not None and lsb_s is not None:
                    msb = eval_param_expr(msb_s, params)
                    lsb = eval_param_expr(lsb_s, params)
                    width = abs(msb - lsb) + 1
                else:
                    width = 1

                if dir_or_kind == "input":
                    kind = "input"
                elif dir_or_kind in ("reg", "bit") or sub_kind in ("reg", "bit"):
                    kind = "state"
                else:
                    # `logic` or `output logic` or `wire`: promoted to "state" if assigned in `always_ff`
                    kind = "wire"

                for sig_name in [s.strip() for s in sig_names_raw.split(",") if s.strip()]:
                    if sig_name in ("clk", "clock", "clk_i") or sig_name in params:
                        continue
                    is_payload = sig_name in blacklist or width >= 24
                    if is_payload:
                        sliced_macros[f"{sig_name}[{width-1}:0] (COI Data Payload Sliced)"] = width
                        continue
                    scan_alias = f"scan_chain.u_dut.{sig_name}_reg"
                    signals[sig_name] = SignalDescriptor(
                        rtl_name=sig_name,
                        width=width,
                        kind=kind,
                        scan_alias=scan_alias,
                        is_data_payload=False,
                    )
                continue

            m_assign = cls.ASSIGN_RE.match(code)
            if m_assign:
                lhs, rhs_str = m_assign.groups()
                if lhs in signals and signals[lhs].kind != "state":
                    signals[lhs].kind = "wire"
                ast_expr = VerilogExprParser(rhs_str, params).parse()
                assigns[lhs] = AssignAST(
                    lhs=lhs,
                    expr=ast_expr,
                    file=rel_file,
                    line=lineno,
                    snippet=orig,
                    fanin=collect_fanin(ast_expr),
                )
                continue

            m_lockup = re.match(
                r"^\s*(?:LOCKUP|TLAT|LATCH)\w*\s+\w+\s*\((.+)\)\s*;\s*$",
                code,
                re.I,
            )
            if m_lockup:
                pin_body = m_lockup.group(1)
                d_m = re.search(r"\.D\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", pin_body)
                q_m = re.search(r"\.Q\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", pin_body)
                if d_m and q_m:
                    d_sig, q_sig = d_m.group(1), q_m.group(1)
                    ast_expr = VerilogExprParser(d_sig, params).parse()
                    assigns[q_sig] = AssignAST(
                        lhs=q_sig,
                        expr=ast_expr,
                        file=rel_file,
                        line=lineno,
                        snippet=orig,
                        fanin=collect_fanin(ast_expr),
                    )
                continue

        # Pass 2: Parse `always_comb` blocks into combinational `assigns`
        cls._parse_always_comb_blocks(clean_lines, rel_file, params, signals, assigns)

        # Pass 3: Parse sequential `always_ff` / `always @(posedge ...)` blocks (supporting `if/else` & `case`)
        cls._parse_always_ff_blocks(
            clean_lines, rel_file, params, signals, reset_values, seq_updates
        )

        # Update scan aliases based on finalized signal kinds
        for sig_name, desc in signals.items():
            if desc.kind == "state":
                desc.scan_alias = f"scan_chain.u_xbar.{sig_name}_reg"
            else:
                desc.scan_alias = f"u_xbar.{sig_name}"

        # Pass 4: Build unified structural dependency cone
        dep_cone: Dict[str, Set[str]] = {}
        for lhs, a_ast in assigns.items():
            dep_cone[lhs] = set(a_ast.fanin)
        for lhs, s_ast in seq_updates.items():
            dep_cone.setdefault(lhs, set()).update(s_ast.fanin)

        return ParsedVerilogModule(
            module_name=module_name,
            file_path=rel_file,
            parameters=params,
            signals=signals,
            assigns=assigns,
            reset_values=reset_values,
            seq_updates=seq_updates,
            dependency_cone=dep_cone,
            sliced_payload_macros=sliced_macros,
        )

    @classmethod
    def lower_sv_types_and_generate(
        cls,
        raw_clean_lines: List[Tuple[int, str, str]],
        params: Dict[str, int],
    ) -> List[Tuple[int, str, str]]:
        """
        Production SystemVerilog Lowering Pass (preserving 100% original `.sv` line numbers):
          1. Parses `typedef enum logic [msb:lsb] { ... } type_e;` and lowers enum types & constants.
          2. Parses `typedef struct packed { ... } type_s;` and lowers struct types & `.field` slices.
          3. Unrolls `generate for (genvar i = 0; i < N; i = i + 1) begin ... end endgenerate` loops.
        """
        type_widths: Dict[str, int] = {}
        enum_literals: Dict[str, str] = {}
        struct_fields: Dict[str, Dict[str, Tuple[int, int]]] = {}
        var_struct_type: Dict[str, str] = {}

        # Step A: Collect multi-line or single-line `typedef enum` and `typedef struct packed`
        lines_after_typedef: List[Tuple[int, str, str]] = []
        i = 0
        n = len(raw_clean_lines)
        while i < n:
            lineno, code, orig = raw_clean_lines[i]
            if code.startswith("typedef enum") or code.startswith("typedef struct"):
                block_codes = [code]
                while i + 1 < n and ";" not in raw_clean_lines[i][1] or (
                    "}" not in " ".join(block_codes) and i + 1 < n
                ):
                    i += 1
                    block_codes.append(raw_clean_lines[i][1])
                    if "}" in raw_clean_lines[i][1] and ";" in raw_clean_lines[i][1]:
                        break
                full_td = " ".join(block_codes)

                matched_td = False
                # Case A1: `typedef enum ... { ... } enum_name;` (supports multiple on one line from package imports)
                for m_enum in re.finditer(
                    r"typedef\s+enum\s+(?:(?:logic|bit|reg|int)\s*)?(?:\[\s*([^\]:]+)\s*:\s*([^\]]+)\s*\]\s*)?\{([^}]+)\}\s*([a-zA-Z_]\w*)\s*;",
                    full_td,
                ):
                    matched_td = True
                    msb_s, lsb_s, body_s, type_name = m_enum.groups()
                    w = (
                        abs(eval_param_expr(msb_s, params) - eval_param_expr(lsb_s, params)) + 1
                        if (msb_s and lsb_s)
                        else 2
                    )
                    type_widths[type_name] = w
                    auto_val = 0
                    for item in body_s.split(","):
                        item = item.strip()
                        if not item:
                            continue
                        if "=" in item:
                            e_name, e_expr = [x.strip() for x in item.split("=", 1)]
                            val = eval_param_expr(e_expr, params)
                        else:
                            e_name = item
                            val = auto_val
                        auto_val = val + 1
                        params[e_name] = val
                        enum_literals[e_name] = f"{w}'d{val}"

                # Case A2: `typedef struct packed { ... } struct_name;`
                for m_struct in re.finditer(
                    r"typedef\s+struct\s+packed\s*\{([^}]+)\}\s*([a-zA-Z_]\w*)\s*;",
                    full_td,
                ):
                    matched_td = True
                    body_s, type_name = m_struct.groups()
                    fields_list: List[Tuple[str, int]] = []
                    for f_stmt in body_s.split(";"):
                        f_stmt = f_stmt.strip()
                        if not f_stmt:
                            continue
                        m_f = re.match(
                            r"^(?:logic|bit|reg|wire|[a-zA-Z_]\w*)\s*(?:\[\s*([^\]:]+)\s*:\s*([^\]]+)\s*\])?\s*([a-zA-Z_]\w*)$",
                            f_stmt,
                        )
                        if m_f:
                            f_msb, f_lsb, f_name = m_f.groups()
                            fw = (
                                abs(eval_param_expr(f_msb, params) - eval_param_expr(f_lsb, params)) + 1
                                if (f_msb and f_lsb)
                                else 1
                            )
                            fields_list.append((f_name, fw))
                    total_w = sum(fw for _, fw in fields_list)
                    type_widths[type_name] = total_w
                    cursor = total_w - 1
                    f_map: Dict[str, Tuple[int, int]] = {}
                    for f_name, fw in fields_list:
                        f_map[f_name] = (cursor, cursor - fw + 1)
                        cursor -= fw
                    struct_fields[type_name] = f_map

                if matched_td:
                    i += 1
                    continue

            lines_after_typedef.append((lineno, code, orig))
            i += 1

        # Step B: Unroll `generate ... for (genvar g = start; g < end; ...) begin ... end ... endgenerate`
        unrolled_lines: List[Tuple[int, str, str]] = []
        i = 0
        n = len(lines_after_typedef)
        while i < n:
            lineno, code, orig = lines_after_typedef[i]
            if code in ("generate", "endgenerate"):
                i += 1
                continue
            if code.startswith("genvar "):
                i += 1
                continue

            m_for = re.match(
                r"^for\s*\(\s*(?:genvar\s+|int\s+)?([a-zA-Z_]\w*)\s*=\s*([^;]+);\s*\1\s*(<|<=)\s*([^;]+);\s*[^)]+\)\s*begin(?:\s*:\s*[a-zA-Z_]\w*)?$",
                code,
            )
            if m_for:
                g_var, start_s, cmp_op, limit_s = m_for.groups()
                start_v = eval_param_expr(start_s, params)
                limit_v = eval_param_expr(limit_s, params)
                end_exclusive = limit_v + 1 if cmp_op == "<=" else limit_v

                body_block: List[Tuple[int, str, str]] = []
                depth = 1
                i += 1
                while i < n and depth > 0:
                    b_ln, b_code, b_orig = lines_after_typedef[i]
                    # Count `begin` and `end` tokens outside identifiers
                    begins = len(re.findall(r"\bbegin\b", b_code))
                    ends = len(re.findall(r"\bend\b", b_code))
                    if depth + begins - ends <= 0:
                        depth = 0
                        break
                    depth += begins - ends
                    body_block.append((b_ln, b_code, b_orig))
                    i += 1

                for g_val in range(start_v, end_exclusive):
                    for b_ln, b_code, b_orig in body_block:
                        sub = b_code
                        # Substitute `sig[(g + K) % M]` -> `sig_{(g_val + K) % M}`
                        sub = re.sub(
                            rf"([a-zA-Z_]\w*)\s*\[\s*\(\s*{re.escape(g_var)}\s*\+\s*(\d+)\s*\)\s*%\s*(\d+)\s*\]",
                            lambda m: f"{m.group(1)}_{(g_val + int(m.group(2))) % int(m.group(3))}",
                            sub,
                        )
                        # Substitute `sig[g + K]` -> `sig_{g_val + K}`
                        sub = re.sub(
                            rf"([a-zA-Z_]\w*)\s*\[\s*{re.escape(g_var)}\s*\+\s*(\d+)\s*\]",
                            lambda m: f"{m.group(1)}_{g_val + int(m.group(2))}",
                            sub,
                        )
                        # Substitute `sig[g]` -> `sig_{g_val}`
                        sub = re.sub(
                            rf"([a-zA-Z_]\w*)\s*\[\s*{re.escape(g_var)}\s*\]",
                            lambda m: f"{m.group(1)}_{g_val}",
                            sub,
                        )
                        # Substitute standalone `g`
                        sub = re.sub(rf"\b{re.escape(g_var)}\b", str(g_val), sub)
                        unrolled_lines.append((b_ln, sub, b_orig))
                i += 1
                continue

            unrolled_lines.append((lineno, code, orig))
            i += 1

        # Step C: Rewrite user-defined `enum` / `struct packed` declarations, `.field` member accesses, and enum literals
        final_lines: List[Tuple[int, str, str]] = []
        for lineno, code, orig in unrolled_lines:
            rewritten = code

            # 1. Rewrite declarations using user-defined types:
            # e.g., `input flit_hdr_s north_hdr_in,` or `vc_fsm_state_e vc_fsm_state;`
            for t_name, t_w in type_widths.items():
                m_io_td = re.match(
                    rf"^(input|output)\s+{re.escape(t_name)}\s+([a-zA-Z_]\w*)\s*([,;]?)$",
                    rewritten,
                )
                if m_io_td:
                    io_dir, sig_n, tail = m_io_td.groups()
                    if t_name in struct_fields:
                        var_struct_type[sig_n] = t_name
                    rewritten = f"{io_dir} logic [{t_w - 1}:0] {sig_n}{tail}"
                    break

                m_var_td = re.match(
                    rf"^{re.escape(t_name)}\s+([a-zA-Z_]\w*)\s*;\s*$",
                    rewritten,
                )
                if m_var_td:
                    sig_n = m_var_td.group(1)
                    if t_name in struct_fields:
                        var_struct_type[sig_n] = t_name
                    rewritten = f"logic [{t_w - 1}:0] {sig_n};"
                    break

            # 2. Rewrite struct member access `sig.field` -> `sig[hi:lo]`
            for sig_n, s_type in var_struct_type.items():
                for f_name, (hi, lo) in struct_fields[s_type].items():
                    slice_str = f"{sig_n}[{hi}:{lo}]" if hi != lo else f"{sig_n}[{hi}]"
                    rewritten = re.sub(
                        rf"\b{re.escape(sig_n)}\.{re.escape(f_name)}\b",
                        slice_str,
                        rewritten,
                    )

            # 3. Replace bare enum literals with their sized constants
            for e_name, e_lit in enum_literals.items():
                rewritten = re.sub(rf"\b{re.escape(e_name)}\b", e_lit, rewritten)

            final_lines.append((lineno, rewritten, orig))

        # Step D: Join multi-line assignment expressions (`assign ...`, `lhs = ...`, `lhs <= ...`) until `;`
        merged_lines: List[Tuple[int, str, str]] = []
        idx_m = 0
        while idx_m < len(final_lines):
            ln_no, c_str, o_str = final_lines[idx_m]
            if (
                c_str
                and not c_str.endswith((";", "begin", "end", "endcase", ")", ","))
                and not c_str.startswith(("module ", "parameter ", "localparam ", "if ", "else", "case", "always", "input ", "output "))
                and ("=" in c_str)
            ):
                acc_code = [c_str]
                while idx_m + 1 < len(final_lines) and not acc_code[-1].endswith(";"):
                    idx_m += 1
                    acc_code.append(final_lines[idx_m][1])
                c_str = " ".join(acc_code)
            merged_lines.append((ln_no, c_str, o_str))
            idx_m += 1

        return merged_lines

    @classmethod
    def _parse_always_comb_blocks(
        cls,
        clean_lines: List[Tuple[int, str, str]],
        rel_file: str,
        params: Dict[str, int],
        signals: Dict[str, SignalDescriptor],
        assigns: Dict[str, AssignAST],
    ) -> None:
        in_comb = False
        depth = 0
        cond_chain: List[ASTNode] = []
        comb_branches: Dict[str, List[Tuple[Optional[ASTNode], ASTNode, int, str]]] = {}

        for lineno, code, orig in clean_lines:
            if not code:
                continue
            if re.match(r"^always_comb\b", code) or re.match(r"^always\s*@\s*\(\s*\*\s*\)", code):
                in_comb = True
                depth = 1 if "begin" in code else 0
                cond_chain = []
                continue
            if not in_comb:
                continue

            m_if = re.match(r"^if\s*\((.+)\)\s*begin$", code)
            if m_if:
                depth += 1
                cond_chain = [VerilogExprParser(m_if.group(1), params).parse()]
                continue

            m_elif = re.match(r"^end\s*else\s*if\s*\((.+)\)\s*begin$", code)
            if m_elif:
                cond_chain.append(VerilogExprParser(m_elif.group(1), params).parse())
                continue

            if re.match(r"^end\s*else\s*begin$", code):
                cond_chain.append(ConstNode(1, 1))
                continue

            if code == "end":
                depth -= 1
                cond_chain = []
                if depth <= 0:
                    in_comb = False
                continue

            m_ba = cls.BA_RE.match(code)
            if m_ba:
                lhs, rhs_s = m_ba.groups()
                if lhs not in signals:
                    continue
                rhs_ast = VerilogExprParser(rhs_s, params).parse()
                active_cond = cond_chain[-1] if cond_chain else None
                comb_branches.setdefault(lhs, []).append(
                    (active_cond, rhs_ast, lineno, orig)
                )

        for lhs, branches in comb_branches.items():
            if len(branches) == 1 and branches[0][0] is None:
                _, expr_ast, lno, snip = branches[0]
                assigns[lhs] = AssignAST(
                    lhs=lhs,
                    expr=expr_ast,
                    file=rel_file,
                    line=lno,
                    snippet=snip,
                    fanin=collect_fanin(expr_ast),
                )
            else:
                folded: ASTNode = ConstNode(signals[lhs].width, 0)
                first_line = branches[-1][2]
                snippets: List[str] = []
                for cond_node, rhs_node, lno, snip in reversed(branches):
                    snippets.append(f"L{lno}: {snip}")
                    if cond_node is None or (
                        isinstance(cond_node, ConstNode) and cond_node.value == 1
                    ):
                        folded = rhs_node
                    else:
                        folded = TernaryNode(cond_node, rhs_node, folded)
                assigns[lhs] = AssignAST(
                    lhs=lhs,
                    expr=folded,
                    file=rel_file,
                    line=first_line,
                    snippet=" | ".join(reversed(snippets)),
                    fanin=collect_fanin(folded),
                )

    @classmethod
    def _parse_always_ff_blocks(
        cls,
        clean_lines: List[Tuple[int, str, str]],
        rel_file: str,
        params: Dict[str, int],
        signals: Dict[str, SignalDescriptor],
        reset_values: Dict[str, int],
        seq_updates: Dict[str, SeqUpdateAST],
    ) -> None:
        in_always = False
        in_reset_branch = False
        async_reset_names: Set[str] = set()
        cond_chain: List[ASTNode] = []
        case_expr: Optional[ASTNode] = None
        branch_assignments: Dict[str, List[Tuple[Optional[ASTNode], ASTNode, int, str]]] = {}

        def _flush_seq() -> None:
            for lhs, branches in list(branch_assignments.items()):
                if not branches:
                    continue
                if len(branches) == 1 and branches[0][0] is None:
                    _, expr_ast, line0, snip0 = branches[0]
                    seq_updates[lhs] = SeqUpdateAST(
                        lhs=lhs,
                        expr=expr_ast,
                        file=rel_file,
                        line=line0,
                        snippet=snip0,
                        fanin=collect_fanin(expr_ast),
                    )
                    continue
                folded: ASTNode = IdentNode(lhs)
                first_line = branches[0][2]
                snippets: List[str] = []
                for cond_node, rhs_node, lno, snip in reversed(branches):
                    snippets.append(f"L{lno}: {snip}")
                    if cond_node is None or (
                        isinstance(cond_node, ConstNode) and cond_node.value == 1
                    ):
                        folded = rhs_node
                    else:
                        folded = TernaryNode(cond_node, rhs_node, folded)
                seq_updates[lhs] = SeqUpdateAST(
                    lhs=lhs,
                    expr=folded,
                    file=rel_file,
                    line=first_line,
                    snippet=" | ".join(reversed(snippets)),
                    fanin=collect_fanin(folded),
                )
            branch_assignments.clear()

        def _strip_begin(stmt: str) -> str:
            s = stmt.strip()
            if s.endswith(" begin"):
                return s[: -len(" begin")].strip()
            if s.endswith("begin") and s != "begin":
                return s[: -len("begin")].strip()
            return s

        def _is_reset_cond(cond_s: str) -> bool:
            m = re.match(r"^[!~]\s*([a-zA-Z_][a-zA-Z0-9_]*)$", cond_s.strip())
            if m and m.group(1) in async_reset_names:
                return True
            m2 = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)$", cond_s.strip())
            if m2 and m2.group(1) in async_reset_names:
                return True
            rst_name = ""
            m3 = re.search(r"[!~]?\s*([a-zA-Z_][a-zA-Z0-9_]*)", cond_s)
            if m3:
                rst_name = m3.group(1).lower()
            return rst_name in {"rst_n", "rst_ni", "aresetn", "reset_n", "rn"} or rst_name.endswith(
                "rst_n"
            )

        def _record_nba(lhs: str, rhs_s: str, lineno: int, orig: str, cond: Optional[ASTNode]) -> None:
            if lhs not in signals:
                return
            signals[lhs].kind = "state"
            rhs_ast = VerilogExprParser(rhs_s, params).parse()
            if in_reset_branch:
                if isinstance(rhs_ast, ConstNode):
                    reset_values[lhs] = rhs_ast.value
                return
            branch_assignments.setdefault(lhs, []).append((cond, rhs_ast, lineno, orig))

        always_hdr = re.compile(r"^always(?:_ff)?\s*@\s*\((.+)\)")
        for lineno, code, orig in clean_lines:
            if not code:
                continue
            m_always = always_hdr.match(code)
            if m_always and re.search(r"\bposedge\b", m_always.group(1)):
                _flush_seq()
                in_always = True
                in_reset_branch = False
                cond_chain = []
                case_expr = None
                async_reset_names = set()
                for tok in re.findall(r"(?:posedge|negedge)\s+([a-zA-Z_][a-zA-Z0-9_]*)", m_always.group(1)):
                    if tok.lower() not in {"clk", "clock", "clk_i", "ck"}:
                        async_reset_names.add(tok)
                continue
            if not in_always:
                continue
            if code.startswith("endmodule") or re.match(r"^always(?:_comb|_ff)?\b", code):
                _flush_seq()
                in_always = False
                in_reset_branch = False
                cond_chain = []
                case_expr = None
                continue

            core = _strip_begin(code)

            m_if_nba = re.match(
                r"^(?:end\s+)?if\s*\((.+)\)\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*<=\s*(.+?)\s*;\s*$",
                code,
            )
            m_elif_nba = re.match(
                r"^(?:end\s+)?else\s+if\s*\((.+)\)\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*<=\s*(.+?)\s*;\s*$",
                code,
            )
            m_else_nba = re.match(
                r"^(?:end\s+)?else\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*<=\s*(.+?)\s*;\s*$",
                code,
            )
            if m_if_nba:
                cond_s, lhs, rhs_s = m_if_nba.groups()
                if _is_reset_cond(cond_s):
                    in_reset_branch = True
                    _record_nba(lhs, rhs_s, lineno, orig, None)
                    in_reset_branch = False
                else:
                    cond_ast = VerilogExprParser(cond_s, params).parse()
                    _record_nba(lhs, rhs_s, lineno, orig, cond_ast)
                continue
            if m_elif_nba:
                cond_s, lhs, rhs_s = m_elif_nba.groups()
                in_reset_branch = False
                cond_ast = VerilogExprParser(cond_s, params).parse()
                _record_nba(lhs, rhs_s, lineno, orig, cond_ast)
                continue
            if m_else_nba:
                lhs, rhs_s = m_else_nba.groups()
                in_reset_branch = False
                _record_nba(lhs, rhs_s, lineno, orig, ConstNode(1, 1))
                continue

            m_if = re.match(r"^(?:end\s+)?if\s*\((.+)\)$", core)
            if m_if:
                cond_s = m_if.group(1)
                if _is_reset_cond(cond_s):
                    in_reset_branch = True
                    cond_chain = []
                else:
                    in_reset_branch = False
                    cond_chain = [VerilogExprParser(cond_s, params).parse()]
                continue

            m_elif = re.match(r"^(?:end\s+)?else\s+if\s*\((.+)\)$", core)
            if m_elif:
                in_reset_branch = False
                cond_chain.append(VerilogExprParser(m_elif.group(1), params).parse())
                continue

            if re.match(r"^(?:end\s+)?else$", core):
                in_reset_branch = False
                cond_chain.append(ConstNode(1, 1))
                continue

            if in_reset_branch and re.match(r"^end\s*else\s*if\s*\(\s*clr_i\s*\)\s*begin", code):
                continue

            m_case = re.match(r"^(?:unique\s+)?case[zx]?\s*\((.+)\)$", core)
            if m_case and not in_reset_branch:
                case_expr = VerilogExprParser(m_case.group(1), params).parse()
                cond_chain = []
                continue

            if code == "endcase":
                case_expr = None
                cond_chain = []
                continue

            if case_expr is not None and not in_reset_branch:
                m_citem = re.match(
                    r"^([^:]+):\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*<=\s*(.+?)\s*;\s*$", code
                )
                if m_citem:
                    label_s, lhs, rhs_s = m_citem.groups()
                    if lhs in signals:
                        signals[lhs].kind = "state"
                        rhs_ast = VerilogExprParser(rhs_s, params).parse()
                        if label_s.strip() == "default":
                            c_node: Optional[ASTNode] = ConstNode(1, 1)
                        else:
                            lbl_ast = VerilogExprParser(label_s.strip(), params).parse()
                            c_node = BinOpNode("==", case_expr, lbl_ast)
                        branch_assignments.setdefault(lhs, []).append(
                            (c_node, rhs_ast, lineno, orig)
                        )
                    continue

            if code == "end":
                if in_reset_branch:
                    in_reset_branch = False
                cond_chain = []
                continue

            m_nba = cls.NBA_RE.match(code)
            if m_nba:
                lhs, rhs_s = m_nba.groups()
                active_cond = None if in_reset_branch else (cond_chain[-1] if cond_chain else None)
                _record_nba(lhs, rhs_s, lineno, orig, active_cond)

        _flush_seq()

    @staticmethod
    def compile_ast_to_z3(
        node: ASTNode,
        step_vars: Dict[str, z3.BitVecRef],
        target_width: int,
    ) -> Union[z3.BitVecRef, z3.BoolRef]:
        """Recursively compiles a SystemVerilog ASTNode into a Z3 BitVecRef."""

        def to_bool(val: Union[z3.BitVecRef, z3.BoolRef]) -> z3.BoolRef:
            if z3.is_bool(val):
                return val
            return val != z3.BitVecVal(0, val.size())

        def to_bv(val: Union[z3.BitVecRef, z3.BoolRef], width: int) -> z3.BitVecRef:
            w = max(1, width)
            if z3.is_bv(val):
                if val.size() == w:
                    return val
                if val.size() < w:
                    return z3.ZeroExt(w - val.size(), val)
                return z3.Extract(w - 1, 0, val)
            return z3.If(val, z3.BitVecVal(1, w), z3.BitVecVal(0, w))

        def eval_node(n: ASTNode, hint_w: int) -> Union[z3.BitVecRef, z3.BoolRef]:
            if isinstance(n, ConstNode):
                return z3.BitVecVal(n.value, hint_w if hint_w > 0 else n.width)
            if isinstance(n, IdentNode):
                if n.name not in step_vars:
                    return z3.BitVecVal(0, max(1, hint_w))
                return step_vars[n.name]
            if isinstance(n, SliceNode):
                if n.name not in step_vars:
                    slice_w = abs(n.msb - n.lsb) + 1
                    return z3.BitVecVal(0, max(1, slice_w))
                return z3.Extract(n.msb, n.lsb, step_vars[n.name])
            if isinstance(n, ConcatNode):
                bvs = [to_bv(eval_node(p, 0), 1) for p in n.parts]
                return z3.Concat(*bvs) if len(bvs) > 1 else bvs[0]
            if isinstance(n, UnaryOpNode):
                sub = eval_node(n.operand, 1)
                if n.op == "!":
                    return z3.Not(to_bool(sub))
                if n.op == "~":
                    bv = to_bv(sub, hint_w)
                    return ~bv
                raise ValueError(f"Unsupported unary op: {n.op}")
            if isinstance(n, BinOpNode):
                if n.op in ("&&", "||"):
                    l_b = to_bool(eval_node(n.left, 1))
                    r_b = to_bool(eval_node(n.right, 1))
                    return z3.And(l_b, r_b) if n.op == "&&" else z3.Or(l_b, r_b)

                l_raw = eval_node(n.left, 0)
                r_raw = eval_node(n.right, 0)
                w = max(
                    l_raw.size() if z3.is_bv(l_raw) else 1,
                    r_raw.size() if z3.is_bv(r_raw) else 1,
                    hint_w,
                )
                l_bv = to_bv(l_raw, w)
                r_bv = to_bv(r_raw, w)

                if n.op == "==":
                    return l_bv == r_bv
                if n.op == "!=":
                    return l_bv != r_bv
                if n.op == ">=":
                    return z3.UGE(l_bv, r_bv)
                if n.op == "<=":
                    return z3.ULE(l_bv, r_bv)
                if n.op == ">":
                    return z3.UGT(l_bv, r_bv)
                if n.op == "<":
                    return z3.ULT(l_bv, r_bv)
                if n.op == "+":
                    return l_bv + r_bv
                if n.op == "-":
                    return l_bv - r_bv
                if n.op == "&":
                    return l_bv & r_bv
                if n.op == "|":
                    return l_bv | r_bv
                if n.op == "^":
                    return l_bv ^ r_bv
                if n.op == "<<":
                    return l_bv << r_bv
                if n.op == ">>":
                    return z3.LShR(l_bv, r_bv)
                raise ValueError(f"Unsupported binary op: {n.op}")
            if isinstance(n, TernaryNode):
                c_b = to_bool(eval_node(n.cond, 1))
                t_bv = to_bv(eval_node(n.true_expr, hint_w), hint_w)
                f_bv = to_bv(eval_node(n.false_expr, hint_w), hint_w)
                return z3.If(c_b, t_bv, f_bv)
            raise TypeError(f"Unknown AST node: {n}")

        res = eval_node(node, target_width)
        return to_bv(res, target_width)
