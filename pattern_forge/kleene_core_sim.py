"""
3-Valued K-Frame Core Simulator (`pattern_forge/kleene_core_sim.py`).

Evaluates scan-cell capture responses (`L`/`H`/`X`) from a load vector and PI
stimulus. Used by:
  - golden expected-unload generation after ATPG X-fill
  - EDT lifter re-evaluation of broadcast-landed internal chain state
"""

from __future__ import annotations

from typing import Dict, Optional

from pattern_forge.combinational_model import CombinationalCaptureModel, CombinationalExprParser


class KleeneCoreSimulator:
    """K-frame (`K=0` flush, `K=1` stuck-at, `K=2` LOC) 3-valued capture simulator."""

    @classmethod
    def evaluate_capture_unload(
        cls,
        ir: object,
        load_bits: Dict[str, list],
        pi_frame0: Dict[str, str],
        pi_frame1: Optional[Dict[str, str]] = None,
        capture_pulses: int = 1,
    ) -> Dict[str, list]:
        if capture_pulses <= 0:
            return {
                cid: [("H" if b in ("1", "H") else ("L" if b in ("0", "L") else "X")) for b in vec]
                for cid, vec in load_bits.items()
            }

        model = CombinationalCaptureModel.from_scan_ir(ir)
        state: Dict[str, str] = {}
        for cid, ch in ir.scan_chains.items():
            vec = load_bits.get(cid, ["0"] * len(ch.cells))
            for idx, cell in enumerate(ch.cells):
                b = vec[idx] if idx < len(vec) else "0"
                state[cell.rtl_signal] = "1" if b in ("1", "H") else ("0" if b in ("0", "L") else "X")

        for pulses_idx in range(capture_pulses):
            pi_env = dict(pi_frame0)
            if pulses_idx >= 1 and pi_frame1:
                pi_env.update(pi_frame1)
            # Missing PIs default to 0 so golden sim matches TB init.
            for pi in model.pi_signals:
                pi_env.setdefault(pi, "0")
            state = model.evaluate_kleene_frame(state, pi_env)

        unload: Dict[str, list] = {}
        for cid, ch in ir.scan_chains.items():
            unload[cid] = [
                "H" if state.get(c.rtl_signal, "0") == "1" else (
                    "L" if state.get(c.rtl_signal, "0") == "0" else "X"
                )
                for c in ch.cells
            ]
        return unload

    @staticmethod
    def _eval_kleene_expr(expr: str, env: Dict[str, str]) -> str:
        """Backward-compatible single-expression evaluator."""
        parsed = CombinationalExprParser.parse(expr)
        bit = CombinationalExprParser.eval_kleene(parsed, env)
        return bit
