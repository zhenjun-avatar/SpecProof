"""
Combinational Next-State Model (`pattern_forge/combinational_model.py`).

Parses each scan cell's `d_expr_override` into a small Boolean AST and evaluates it
under three backends that MUST stay semantically aligned:
  1. Kleene 3-valued (`0` / `1` / `X`) for golden capture simulation.
  2. Z3 Bool for Good-vs-Faulty Miter SAT-ATPG.
  3. Concrete `0`/`1` for fault-dropping simulation after X-fill.

Supported operators (extensible without changing ATPG):
  `~`  `&`  `|`  `^`  `cond ? a : b`  parentheses  identifiers  `0`/`1`/`1'b0`/`1'b1`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple, Union

import z3

KleeneBit = str  # "0" | "1" | "X"


@dataclass(frozen=True)
class ConstExpr:
    value: int  # 0 or 1


@dataclass(frozen=True)
class SignalExpr:
    name: str


@dataclass(frozen=True)
class NotExpr:
    operand: "BoolExpr"


@dataclass(frozen=True)
class BinExpr:
    op: str  # "&" | "|" | "^"
    left: "BoolExpr"
    right: "BoolExpr"


@dataclass(frozen=True)
class MuxExpr:
    cond: "BoolExpr"
    when_true: "BoolExpr"
    when_false: "BoolExpr"


BoolExpr = Union[ConstExpr, SignalExpr, NotExpr, BinExpr, MuxExpr]


class CombinationalExprParser:
    """Recursive-descent parser for scan-cell D-input expressions."""

    def __init__(self, text: str) -> None:
        self._tokens = self._tokenize(text)
        self._idx = 0

    @classmethod
    def parse(cls, text: str) -> BoolExpr:
        src = (text or "").strip()
        if not src:
            raise ValueError("Empty combinational expression")
        parser = cls(src)
        expr = parser._parse_ternary()
        if parser._peek() is not None:
            raise ValueError(f"Unexpected token {parser._peek()!r} in expression {text!r}")
        return expr

    @staticmethod
    def collect_signals(expr: BoolExpr) -> Set[str]:
        if isinstance(expr, ConstExpr):
            return set()
        if isinstance(expr, SignalExpr):
            return {expr.name}
        if isinstance(expr, NotExpr):
            return CombinationalExprParser.collect_signals(expr.operand)
        if isinstance(expr, BinExpr):
            return CombinationalExprParser.collect_signals(expr.left) | CombinationalExprParser.collect_signals(
                expr.right
            )
        if isinstance(expr, MuxExpr):
            return (
                CombinationalExprParser.collect_signals(expr.cond)
                | CombinationalExprParser.collect_signals(expr.when_true)
                | CombinationalExprParser.collect_signals(expr.when_false)
            )
        return set()

    @staticmethod
    def eval_kleene(expr: BoolExpr, env: Dict[str, str]) -> KleeneBit:
        if isinstance(expr, ConstExpr):
            return "1" if expr.value else "0"
        if isinstance(expr, SignalExpr):
            return _norm_kleene(env.get(expr.name, "0"))
        if isinstance(expr, NotExpr):
            v = CombinationalExprParser.eval_kleene(expr.operand, env)
            if v == "X":
                return "X"
            return "0" if v == "1" else "1"
        if isinstance(expr, BinExpr):
            a = CombinationalExprParser.eval_kleene(expr.left, env)
            b = CombinationalExprParser.eval_kleene(expr.right, env)
            if expr.op == "&":
                if a == "0" or b == "0":
                    return "0"
                if a == "X" or b == "X":
                    return "X"
                return "1"
            if expr.op == "|":
                if a == "1" or b == "1":
                    return "1"
                if a == "X" or b == "X":
                    return "X"
                return "0"
            # XOR
            if a == "X" or b == "X":
                return "X"
            return "1" if a != b else "0"
        if isinstance(expr, MuxExpr):
            c = CombinationalExprParser.eval_kleene(expr.cond, env)
            t = CombinationalExprParser.eval_kleene(expr.when_true, env)
            f = CombinationalExprParser.eval_kleene(expr.when_false, env)
            if c == "1":
                return t
            if c == "0":
                return f
            if t == f:
                return t
            return "X"
        return "X"

    @staticmethod
    def eval_bool(expr: BoolExpr, env: Dict[str, int]) -> int:
        bit = CombinationalExprParser.eval_kleene(
            expr, {k: ("1" if int(v) else "0") for k, v in env.items()}
        )
        return 1 if bit == "1" else 0

    @staticmethod
    def eval_z3(expr: BoolExpr, env: Dict[str, z3.BoolRef]) -> z3.BoolRef:
        if isinstance(expr, ConstExpr):
            return z3.BoolVal(bool(expr.value))
        if isinstance(expr, SignalExpr):
            if expr.name not in env:
                env[expr.name] = z3.Bool(f"anon_{expr.name}")
            return env[expr.name]
        if isinstance(expr, NotExpr):
            return z3.Not(CombinationalExprParser.eval_z3(expr.operand, env))
        if isinstance(expr, BinExpr):
            left = CombinationalExprParser.eval_z3(expr.left, env)
            right = CombinationalExprParser.eval_z3(expr.right, env)
            if expr.op == "&":
                return z3.And(left, right)
            if expr.op == "|":
                return z3.Or(left, right)
            return z3.Xor(left, right)
        if isinstance(expr, MuxExpr):
            return z3.If(
                CombinationalExprParser.eval_z3(expr.cond, env),
                CombinationalExprParser.eval_z3(expr.when_true, env),
                CombinationalExprParser.eval_z3(expr.when_false, env),
            )
        return z3.BoolVal(False)

    def _parse_ternary(self) -> BoolExpr:
        cond = self._parse_or()
        if self._peek() == "?":
            self._eat("?")
            when_true = self._parse_ternary()
            self._eat(":")
            when_false = self._parse_ternary()
            return MuxExpr(cond=cond, when_true=when_true, when_false=when_false)
        return cond

    def _parse_or(self) -> BoolExpr:
        node = self._parse_xor()
        while self._peek() == "|":
            self._eat("|")
            node = BinExpr(op="|", left=node, right=self._parse_xor())
        return node

    def _parse_xor(self) -> BoolExpr:
        node = self._parse_and()
        while self._peek() == "^":
            self._eat("^")
            node = BinExpr(op="^", left=node, right=self._parse_and())
        return node

    def _parse_and(self) -> BoolExpr:
        node = self._parse_unary()
        while self._peek() == "&":
            self._eat("&")
            node = BinExpr(op="&", left=node, right=self._parse_unary())
        return node

    def _parse_unary(self) -> BoolExpr:
        if self._peek() in ("~", "!"):
            self._idx += 1
            return NotExpr(self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self) -> BoolExpr:
        tok = self._peek()
        if tok is None:
            raise ValueError("Unexpected end of combinational expression")
        if tok == "(":
            self._eat("(")
            node = self._parse_ternary()
            self._eat(")")
            return node
        self._idx += 1
        if tok in ("0", "1"):
            return ConstExpr(int(tok))
        if tok in ("1'b0", "1'b1", "1'B0", "1'B1"):
            return ConstExpr(0 if tok[-1] == "0" else 1)
        return SignalExpr(tok)

    def _peek(self) -> Optional[str]:
        if self._idx >= len(self._tokens):
            return None
        return self._tokens[self._idx]

    def _eat(self, expected: str) -> None:
        tok = self._peek()
        if tok != expected:
            raise ValueError(f"Expected {expected!r}, got {tok!r}")
        self._idx += 1

    @staticmethod
    def _tokenize(text: str) -> List[str]:
        tokens: List[str] = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch.isspace():
                i += 1
                continue
            if ch in "()~!&^|?:":
                tokens.append(ch)
                i += 1
                continue
            if text.startswith("1'b", i) or text.startswith("1'B", i):
                tokens.append(text[i : i + 4])
                i += 4
                continue
            if ch.isalnum() or ch in "._$[]/\\":
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] in "._$[]/\\"):
                    j += 1
                tokens.append(text[i:j])
                i = j
                continue
            raise ValueError(f"Illegal character {ch!r} in combinational expression {text!r}")
        return tokens


def _norm_kleene(raw: str) -> KleeneBit:
    v = str(raw).strip().upper()
    if v in ("1", "H"):
        return "1"
    if v in ("0", "L"):
        return "0"
    return "X"


class CombinationalCaptureModel:
    """Compiled per-cell D-input cones extracted from `CanonicalScanIR`."""

    def __init__(
        self,
        cell_exprs: Dict[str, BoolExpr],
        scan_signals: List[str],
        pi_signals: List[str],
    ) -> None:
        self.cell_exprs = dict(cell_exprs)
        self.scan_signals = list(scan_signals)
        self.pi_signals = list(pi_signals)

    @classmethod
    def from_scan_ir(cls, ir: object) -> "CombinationalCaptureModel":
        scan_signals: List[str] = []
        cell_exprs: Dict[str, BoolExpr] = {}
        pi_set: Set[str] = set()
        scan_set: Set[str] = set()

        for ch in (getattr(ir, "scan_chains", {}) or {}).values():
            for cell in getattr(ch, "cells", []) or []:
                sig = str(cell.rtl_signal)
                scan_signals.append(sig)
                scan_set.add(sig)
                raw = str(getattr(cell, "d_expr_override", "") or "").strip()
                if raw:
                    cell_exprs[sig] = CombinationalExprParser.parse(raw)
                else:
                    cell_exprs[sig] = SignalExpr(sig)

        for expr in cell_exprs.values():
            for name in CombinationalExprParser.collect_signals(expr):
                if name not in scan_set:
                    pi_set.add(name)

        for x_src in getattr(ir, "known_x_sources", None) or []:
            if isinstance(x_src, dict) and x_src.get("signal"):
                pi_set.add(str(x_src["signal"]))

        return cls(
            cell_exprs=cell_exprs,
            scan_signals=scan_signals,
            pi_signals=sorted(pi_set),
        )

    def cone_signals(self) -> Set[str]:
        names: Set[str] = set(self.scan_signals)
        names.update(self.pi_signals)
        return names

    def evaluate_kleene_frame(
        self,
        state: Dict[str, str],
        pi_env: Dict[str, str],
    ) -> Dict[str, str]:
        env = {**state, **pi_env}
        nxt: Dict[str, str] = {}
        for sig in self.scan_signals:
            nxt[sig] = CombinationalExprParser.eval_kleene(self.cell_exprs[sig], env)
        return nxt

    def evaluate_bool_frame(
        self,
        state: Dict[str, int],
        pi_env: Dict[str, int],
    ) -> Dict[str, int]:
        env = {**state, **pi_env}
        nxt: Dict[str, int] = {}
        for sig in self.scan_signals:
            nxt[sig] = CombinationalExprParser.eval_bool(self.cell_exprs[sig], env)
        return nxt
