"""
Gate-Level COI SAT-ATPG & 64-Bit Word-Parallel Kleene Fault Simulator
(`pattern_forge/gate_cone_atpg.py`).

Bridges `frontend_passes.gate_liberty_compiler.GateLibertyCompiler` into `PatternForge`
so real synthesized SKY130 gate-level netlists (e.g. OpenTitan `rv_timer`, `pattgen`,
`sram_ctrl`) support functional capture (`K=1` Stuck-at / Capture-X) ATPG without
encoding the entire chip into a single Z3 query:
  1. `GateConeDAG.from_gate_netlist(...)` compiles standard-cell netlist + `.lib`
     into a combinational DAG + flop D-input map.
  2. `extract_flop_coi(...)` slices a bounded local combinational fan-in cone for
     one observation flip-flop.
  3. `BitParallelKleeneSim` evaluates up to 64 patterns in parallel under 3-valued
     Kleene `(0/1/X)` dual-rail bitmask algebra (with optional stuck-at fault injection).
  4. `solve_gate_fault_in_coi(...)` solves Good-vs-Faulty Miter SAT-ATPG on the
     sliced COI in milliseconds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

import z3

from frontend_passes.gate_liberty_compiler import GateLibertyCompiler
from frontend_passes.verilog_parser import (
    ASTNode,
    BinOpNode,
    ConstNode,
    IdentNode,
    ParsedVerilogModule,
    TernaryNode,
    UnaryOpNode,
    collect_fanin,
)


@dataclass
class FlopCOICone:
    target_q_signal: str
    target_d_expr: ASTNode
    internal_nodes: List[Tuple[str, ASTNode]] = field(default_factory=list)
    leaf_inputs: List[str] = field(default_factory=list)
    truncated: bool = False


@dataclass
class GateCOISolveResult:
    sat: bool
    target_q_signal: str
    fault_net: str
    stuck_val: int
    leaf_assignment: Dict[str, int] = field(default_factory=dict)
    good_val: Optional[int] = None
    faulty_val: Optional[int] = None
    unsat_reason: str = ""


class GateConeDAG:
    """Combinational DAG + sequential D-input index compiled from a real gate-level netlist."""

    def __init__(
        self,
        *,
        module_name: str,
        comb_expr_by_net: Dict[str, ASTNode],
        flop_d_expr_by_q: Dict[str, ASTNode],
        flop_q_signals: Set[str],
    ) -> None:
        self.module_name = module_name
        self.comb_expr_by_net = comb_expr_by_net
        self.flop_d_expr_by_q = flop_d_expr_by_q
        self.flop_q_signals = flop_q_signals

    @classmethod
    def from_parsed_module(cls, parsed: ParsedVerilogModule) -> "GateConeDAG":
        comb_map: Dict[str, ASTNode] = {}
        raw_assigns = getattr(parsed, "assigns", None) or {}
        asn_iter = raw_assigns.values() if isinstance(raw_assigns, dict) else raw_assigns
        for asn in asn_iter:
            lhs = str(getattr(asn, "lhs", "") or "").strip()
            rhs = getattr(asn, "expr", None)
            if rhs is None:
                rhs = getattr(asn, "rhs", None)
            if lhs and rhs is not None:
                comb_map[lhs] = rhs

        flop_d: Dict[str, ASTNode] = {}
        flop_qs: Set[str] = set()
        raw_seqs = getattr(parsed, "seq_updates", None) or {}
        seq_iter = raw_seqs.values() if isinstance(raw_seqs, dict) else raw_seqs
        for seq in seq_iter:
            q_sig = str(getattr(seq, "lhs", "") or "").strip()
            d_node = getattr(seq, "expr", None)
            if d_node is None:
                d_node = getattr(seq, "rhs", None)
            if q_sig:
                flop_qs.add(q_sig)
                if d_node is not None and q_sig not in flop_d:
                    flop_d[q_sig] = d_node

        return cls(
            module_name=str(getattr(parsed, "module_name", "") or ""),
            comb_expr_by_net=comb_map,
            flop_d_expr_by_q=flop_d,
            flop_q_signals=flop_qs,
        )

    @classmethod
    def from_gate_netlist(
        cls,
        netlist_path: Path,
        *,
        liberty_path: Optional[Path] = None,
    ) -> "GateConeDAG":
        parsed, _ = GateLibertyCompiler.compile_gate_netlist(
            Path(netlist_path),
            liberty_path=Path(liberty_path) if liberty_path else None,
        )
        return cls.from_parsed_module(parsed)

    def extract_flop_coi(
        self,
        target_q_signal: str,
        *,
        max_depth: int = 16,
        max_nodes: int = 256,
    ) -> Optional[FlopCOICone]:
        d_expr = self.flop_d_expr_by_q.get(target_q_signal)
        if d_expr is None:
            return None

        visited: Set[str] = set()
        visiting: Set[str] = set()
        topo_nodes: List[Tuple[str, ASTNode]] = []
        leaf_set: Set[str] = set()
        truncated = False

        def dfs(sig: str, depth: int) -> None:
            nonlocal truncated
            if sig in visited or sig in visiting:
                return
            if sig in self.flop_q_signals or sig not in self.comb_expr_by_net:
                leaf_set.add(sig)
                return
            if depth >= max_depth or len(topo_nodes) >= max_nodes:
                truncated = True
                leaf_set.add(sig)
                return
            visiting.add(sig)
            expr = self.comb_expr_by_net[sig]
            for dep in sorted(collect_fanin(expr)):
                dfs(dep, depth + 1)
            visiting.remove(sig)
            visited.add(sig)
            topo_nodes.append((sig, expr))

        for dep in sorted(collect_fanin(d_expr)):
            dfs(dep, 0)

        return FlopCOICone(
            target_q_signal=target_q_signal,
            target_d_expr=d_expr,
            internal_nodes=topo_nodes,
            leaf_inputs=sorted(leaf_set),
            truncated=truncated,
        )


class BitParallelKleeneSim:
    """
    64-bit word-parallel 3-valued Kleene (`0` / `1` / `X`) evaluator over `FlopCOICone`.
    Encoding per bit lane `i`:
      - `0` -> (v_i=0, x_i=0)
      - `1` -> (v_i=1, x_i=0)
      - `X` -> (v_i=0, x_i=1)
    """

    @classmethod
    def eval_ast(
        cls,
        node: ASTNode,
        env_v: Dict[str, int],
        env_x: Dict[str, int],
        mask: int,
    ) -> Tuple[int, int]:
        if isinstance(node, ConstNode):
            return (mask if int(node.value) & 1 else 0), 0
        if isinstance(node, IdentNode):
            name = node.name
            if name in env_v:
                return env_v[name] & mask, env_x.get(name, 0) & mask
            return 0, mask  # unknown signal defaults to X
        if isinstance(node, UnaryOpNode):
            v, x = cls.eval_ast(node.operand, env_v, env_x, mask)
            if node.op in ("~", "!"):
                return (~v & ~x) & mask, x & mask
            return v & mask, x & mask
        if isinstance(node, BinOpNode):
            v1, x1 = cls.eval_ast(node.left, env_v, env_x, mask)
            v2, x2 = cls.eval_ast(node.right, env_v, env_x, mask)
            op = node.op
            if op in ("&", "&&"):
                v = (v1 & v2) & mask
                def0 = ((~v1 & ~x1) | (~v2 & ~x2)) & mask
                x = (x1 | x2) & (~def0) & mask
                return v, x
            if op in ("|", "||"):
                v = (v1 | v2) & mask
                x = (x1 | x2) & (~v) & mask
                return v, x
            if op == "^":
                x = (x1 | x2) & mask
                v = (v1 ^ v2) & (~x) & mask
                return v, x
            if op in ("~^", "^~", "=="):
                x = (x1 | x2) & mask
                v = (~(v1 ^ v2)) & (~x) & mask
                return v, x
            if op == "!=":
                x = (x1 | x2) & mask
                v = (v1 ^ v2) & (~x) & mask
                return v, x
            return 0, mask
        if isinstance(node, TernaryNode):
            vc, xc = cls.eval_ast(node.cond, env_v, env_x, mask)
            t_node = getattr(node, "true_expr", None) or getattr(node, "when_true")
            f_node = getattr(node, "false_expr", None) or getattr(node, "when_false")
            vt, xt = cls.eval_ast(t_node, env_v, env_x, mask)
            vf, xf = cls.eval_ast(f_node, env_v, env_x, mask)
            # When cond is 1 -> true branch; cond is 0 -> false branch; cond is X -> agree if vt==vf & ~xt & ~xf else X
            c1 = vc & (~xc) & mask
            c0 = (~vc) & (~xc) & mask
            both_known_eq = (~xt) & (~xf) & (~(vt ^ vf)) & mask
            v = ((c1 & vt) | (c0 & vf) | (xc & both_known_eq & vt)) & mask
            x = ((c1 & xt) | (c0 & xf) | (xc & (~both_known_eq))) & mask
            return v, x
        return 0, mask

    @classmethod
    def eval_cone_parallel(
        cls,
        cone: FlopCOICone,
        input_val_masks: Dict[str, int],
        input_x_masks: Optional[Dict[str, int]] = None,
        *,
        width: int = 64,
        fault_net: str = "",
        fault_stuck_val: Optional[int] = None,
    ) -> Tuple[int, int]:
        mask = (1 << max(1, int(width))) - 1
        env_v: Dict[str, int] = {k: int(v) & mask for k, v in input_val_masks.items()}
        env_x: Dict[str, int] = {k: int(v) & mask for k, v in (input_x_masks or {}).items()}
        if fault_net and fault_stuck_val is not None and fault_net in env_v:
            env_v[fault_net] = mask if (fault_stuck_val & 1) else 0
            env_x[fault_net] = 0

        for sig, expr in cone.internal_nodes:
            if fault_net and fault_stuck_val is not None and sig == fault_net:
                env_v[sig] = mask if (fault_stuck_val & 1) else 0
                env_x[sig] = 0
            else:
                v, x = cls.eval_ast(expr, env_v, env_x, mask)
                env_v[sig] = v
                env_x[sig] = x

        return cls.eval_ast(cone.target_d_expr, env_v, env_x, mask)


def _ast_to_z3(node: ASTNode, env: Dict[str, z3.BoolRef]) -> z3.BoolRef:
    if isinstance(node, ConstNode):
        return z3.BoolVal(bool(int(node.value) & 1))
    if isinstance(node, IdentNode):
        if node.name not in env:
            env[node.name] = z3.Bool(f"leaf_{node.name}")
        return env[node.name]
    if isinstance(node, UnaryOpNode):
        sub = _ast_to_z3(node.operand, env)
        if node.op in ("~", "!"):
            return z3.Not(sub)
        return sub
    if isinstance(node, BinOpNode):
        l = _ast_to_z3(node.left, env)
        r = _ast_to_z3(node.right, env)
        if node.op in ("&", "&&"):
            return z3.And(l, r)
        if node.op in ("|", "||"):
            return z3.Or(l, r)
        if node.op in ("^", "!="):
            return z3.Xor(l, r)
        if node.op in ("~^", "^~", "=="):
            return l == r
    if isinstance(node, TernaryNode):
        c = _ast_to_z3(node.cond, env)
        t_node = getattr(node, "true_expr", None) or getattr(node, "when_true")
        f_node = getattr(node, "false_expr", None) or getattr(node, "when_false")
        t = _ast_to_z3(t_node, env)
        f = _ast_to_z3(f_node, env)
        return z3.If(c, t, f)
    return z3.BoolVal(False)


def solve_gate_fault_in_coi(
    cone: FlopCOICone,
    *,
    fault_net: str,
    stuck_val: int,
    timeout_ms: int = 2000,
) -> GateCOISolveResult:
    """
    Solve single stuck-at fault detection on a real gate-level `FlopCOICone`
    using a local Z3 Good-vs-Faulty Miter (tens of vars instead of full chip).
    """
    solver = z3.Solver()
    solver.set("timeout", int(timeout_ms))

    leaf_vars: Dict[str, z3.BoolRef] = {
        sig: z3.Bool(f"in_{sig}") for sig in cone.leaf_inputs
    }
    good_env: Dict[str, z3.BoolRef] = dict(leaf_vars)
    fault_env: Dict[str, z3.BoolRef] = dict(leaf_vars)
    stuck_b = z3.BoolVal(bool(stuck_val & 1))

    if fault_net in fault_env:
        fault_env[fault_net] = stuck_b

    for sig, expr in cone.internal_nodes:
        g_var = z3.Bool(f"g_{sig}")
        solver.add(g_var == _ast_to_z3(expr, good_env))
        good_env[sig] = g_var

        if sig == fault_net:
            fault_env[sig] = stuck_b
        else:
            f_var = z3.Bool(f"f_{sig}")
            solver.add(f_var == _ast_to_z3(expr, fault_env))
            fault_env[sig] = f_var

    good_out = _ast_to_z3(cone.target_d_expr, good_env)
    fault_out = _ast_to_z3(cone.target_d_expr, fault_env)
    solver.add(good_out != fault_out)

    status = solver.check()
    if status != z3.sat:
        return GateCOISolveResult(
            sat=False,
            target_q_signal=cone.target_q_signal,
            fault_net=fault_net,
            stuck_val=stuck_val,
            unsat_reason=str(status),
        )

    m = solver.model()
    assign: Dict[str, int] = {}
    for sig, var in leaf_vars.items():
        val = m.eval(var, model_completion=True)
        assign[sig] = 1 if z3.is_true(val) else 0
    g_val = 1 if z3.is_true(m.eval(good_out, model_completion=True)) else 0
    f_val = 1 if z3.is_true(m.eval(fault_out, model_completion=True)) else 0

    return GateCOISolveResult(
        sat=True,
        target_q_signal=cone.target_q_signal,
        fault_net=fault_net,
        stuck_val=stuck_val,
        leaf_assignment=assign,
        good_val=g_val,
        faulty_val=f_val,
    )
