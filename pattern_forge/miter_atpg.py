"""
Z3 Good-vs-Faulty Miter SAT-ATPG (`pattern_forge/miter_atpg.py`).

Solves one `ATPGFaultSite` at a time:
  - K=1 Stuck-at: activate opposite-of-stuck on the good copy, inject stuck on the
    faulty copy, require at least one scan cell after capture to differ.
  - K=1 X-propagation: miter the X-source at 0 vs 1; detection == Boolean difference.
  - K=2 LOC transition: launch the required initial value, require the good capture
    transition, inject the delayed (stuck-at-launch) value on the faulty copy.

Does not know about EDT / OCC / STIL. Outer protocol lifting stays in `lifters.py`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import z3

from pattern_forge.combinational_model import (
    CombinationalCaptureModel,
    CombinationalExprParser,
)
from pattern_forge.ir import ATPGFaultSite

_SOLVE_SEQ = 0


def _fresh_bool(prefix: str) -> z3.BoolRef:
    global _SOLVE_SEQ
    _SOLVE_SEQ += 1
    return z3.Bool(f"{prefix}_{_SOLVE_SEQ}")


@dataclass
class MiterSolveResult:
    sat: bool
    care_load_bits: Dict[str, List[str]] = field(default_factory=dict)
    care_pi_frame0: Dict[str, str] = field(default_factory=dict)
    care_pi_frame1: Dict[str, str] = field(default_factory=dict)
    observation_cell_signal: str = ""
    observation_chain_id: str = ""
    observation_cell_index: int = -1
    unsat_reason: str = ""


class Z3MiterSATATPG:
    """Single-fault Good-vs-Faulty Miter solver."""

    def __init__(self, *, timeout_ms: int = 2000, extract_care_bits: bool = True) -> None:
        self.timeout_ms = int(timeout_ms)
        self.extract_care_bits = bool(extract_care_bits)

    def solve_fault(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        fault: ATPGFaultSite,
        *,
        time_frames: int,
    ) -> MiterSolveResult:
        solver, env = self._build_miter(ir, model, fault, time_frames=time_frames)
        solver.set("timeout", self.timeout_ms)
        status = solver.check()
        if status != z3.sat:
            return MiterSolveResult(sat=False, unsat_reason=str(status))

        z3_model = solver.model()
        care_load, care_pi0, care_pi1 = self._extract_assignment(
            ir, model, env, z3_model, time_frames=time_frames, as_care=False
        )
        if self.extract_care_bits:
            care_load, care_pi0, care_pi1 = self._refine_care_bits(
                ir,
                model,
                fault,
                time_frames=time_frames,
                sat_load=care_load,
                sat_pi0=care_pi0,
                sat_pi1=care_pi1,
            )

        filled_preview = {
            cid: [("0" if b == "X" else b) for b in vec] for cid, vec in care_load.items()
        }
        obs_sig, obs_chain, obs_idx = self._pick_observation(
            ir, model, fault, filled_preview, care_pi0, care_pi1, time_frames=time_frames
        )
        return MiterSolveResult(
            sat=True,
            care_load_bits=care_load,
            care_pi_frame0=care_pi0,
            care_pi_frame1=care_pi1,
            observation_cell_signal=obs_sig,
            observation_chain_id=obs_chain,
            observation_cell_index=obs_idx,
        )

    def pattern_detects_fault(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        fault: ATPGFaultSite,
        load_bits: Dict[str, List[str]],
        pi_frame0: Dict[str, str],
        pi_frame1: Dict[str, str],
        *,
        time_frames: int,
    ) -> bool:
        """Concrete fault simulation used by fault dropping (no Z3)."""
        q0 = self._load_to_state(ir, load_bits)
        pi0 = {k: (1 if str(v) in ("1", "H") else 0) for k, v in pi_frame0.items()}
        pi1 = {k: (1 if str(v) in ("1", "H") else 0) for k, v in pi_frame1.items()}
        for pi in model.pi_signals:
            pi0.setdefault(pi, 0)
            pi1.setdefault(pi, 0)

        if fault.fault_model == "X_PROPAGATION":
            pi0_a = dict(pi0)
            pi0_b = dict(pi0)
            pi0_a[fault.target_signal] = 0
            pi0_b[fault.target_signal] = 1
            good_a = self._capture_k(model, q0, pi0_a, pi1, time_frames)
            good_b = self._capture_k(model, q0, pi0_b, pi1, time_frames)
            return any(good_a[s] != good_b[s] for s in model.scan_signals)

        good, faulty = self._good_faulty_capture(
            model, q0, pi0, pi1, fault, time_frames=time_frames
        )
        return any(good[s] != faulty[s] for s in model.scan_signals)

    def _build_miter(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        fault: ATPGFaultSite,
        *,
        time_frames: int,
    ) -> Tuple[z3.Solver, Dict[str, object]]:
        solver = z3.Solver()
        q0 = {sig: _fresh_bool(f"q0_{sig}") for sig in model.scan_signals}
        pi0 = {sig: _fresh_bool(f"pi0_{sig}") for sig in model.pi_signals}
        pi1 = {sig: _fresh_bool(f"pi1_{sig}") for sig in model.pi_signals}

        if fault.fault_model == "X_PROPAGATION":
            # Boolean difference of the X-source: good(S=0) vs good(S=1).
            pi_a = dict(pi0)
            pi_b = dict(pi0)
            pi_a[fault.target_signal] = z3.BoolVal(False)
            pi_b[fault.target_signal] = z3.BoolVal(True)
            obs_a = self._z3_capture_k(model, q0, pi_a, pi1, time_frames)
            obs_b = self._z3_capture_k(model, q0, pi_b, pi1, time_frames)
            solver.add(z3.Or([obs_a[s] != obs_b[s] for s in model.scan_signals]))
        elif time_frames >= 2 and fault.fault_model in ("TRANSITION_STR", "TRANSITION_STF"):
            q1_good = self._z3_capture_frame(model, q0, pi0)
            launch_val = self._signal_at(fault.target_signal, q1_good, pi0)
            # STR launches 0 then captures 1; STF launches 1 then captures 0.
            solver.add(launch_val == (fault.fault_model == "TRANSITION_STF"))
            q2_good = self._z3_capture_frame(model, q1_good, pi1)
            cap_good = self._signal_at(fault.target_signal, q2_good, pi1)
            solver.add(cap_good == (fault.fault_model == "TRANSITION_STR"))
            # Faulty copy: transition fails, so capture-frame value stays at launch value.
            q1_faulty = dict(q1_good)
            if fault.target_signal in q1_faulty:
                q1_faulty[fault.target_signal] = launch_val
            pi1_faulty = dict(pi1)
            if fault.target_signal in pi1_faulty:
                pi1_faulty[fault.target_signal] = launch_val
            q2_faulty = self._z3_capture_frame(model, q1_faulty, pi1_faulty)
            if fault.target_signal in q2_faulty:
                q2_faulty[fault.target_signal] = launch_val
            solver.add(z3.Or([q2_good[s] != q2_faulty[s] for s in model.scan_signals]))
        else:
            stuck = z3.BoolVal(bool(fault.stuck_bool))
            q0_faulty = dict(q0)
            pi0_faulty = dict(pi0)
            if fault.target_signal in q0_faulty:
                q0_faulty[fault.target_signal] = stuck
            if fault.target_signal in pi0_faulty:
                pi0_faulty[fault.target_signal] = stuck
                solver.add(pi0[fault.target_signal] != stuck)
            q1_good = self._z3_capture_frame(model, q0, pi0)
            q1_faulty = self._z3_capture_frame(model, q0_faulty, pi0_faulty)
            if fault.target_signal in q1_good:
                solver.add(q1_good[fault.target_signal] != stuck)
                q1_faulty[fault.target_signal] = stuck
            solver.add(z3.Or([q1_good[s] != q1_faulty[s] for s in model.scan_signals]))

        env = {"q0": q0, "pi0": pi0, "pi1": pi1}
        return solver, env

    def _z3_capture_frame(
        self,
        model: CombinationalCaptureModel,
        state: Dict[str, z3.BoolRef],
        pi_env: Dict[str, z3.BoolRef],
    ) -> Dict[str, z3.BoolRef]:
        env: Dict[str, z3.BoolRef] = {**state, **pi_env}
        nxt: Dict[str, z3.BoolRef] = {}
        for sig in model.scan_signals:
            nxt[sig] = CombinationalExprParser.eval_z3(model.cell_exprs[sig], env)
        return nxt

    def _z3_capture_k(
        self,
        model: CombinationalCaptureModel,
        q0: Dict[str, z3.BoolRef],
        pi0: Dict[str, z3.BoolRef],
        pi1: Dict[str, z3.BoolRef],
        time_frames: int,
    ) -> Dict[str, z3.BoolRef]:
        state = self._z3_capture_frame(model, q0, pi0)
        if time_frames >= 2:
            state = self._z3_capture_frame(model, state, pi1)
        return state

    @staticmethod
    def _signal_at(
        sig: str,
        state: Dict[str, z3.BoolRef],
        pi_env: Dict[str, z3.BoolRef],
    ) -> z3.BoolRef:
        if sig in state:
            return state[sig]
        if sig in pi_env:
            return pi_env[sig]
        return z3.BoolVal(False)

    def _extract_assignment(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        env: Dict[str, object],
        z3_model: z3.ModelRef,
        *,
        time_frames: int,
        as_care: bool,
    ) -> Tuple[Dict[str, List[str]], Dict[str, str], Dict[str, str]]:
        q0: Dict[str, z3.BoolRef] = env["q0"]  # type: ignore[assignment]
        pi0: Dict[str, z3.BoolRef] = env["pi0"]  # type: ignore[assignment]
        pi1: Dict[str, z3.BoolRef] = env["pi1"]  # type: ignore[assignment]

        def bit_of(var: z3.BoolRef) -> str:
            return "1" if z3.is_true(z3_model.eval(var, model_completion=True)) else "0"

        load: Dict[str, List[str]] = {}
        for cid, ch in ir.scan_chains.items():
            load[cid] = [bit_of(q0[c.rtl_signal]) for c in ch.cells]
        care_pi0 = {sig: bit_of(pi0[sig]) for sig in model.pi_signals}
        care_pi1 = {sig: bit_of(pi1[sig]) for sig in model.pi_signals} if time_frames >= 2 else {}
        return load, care_pi0, care_pi1

    def _refine_care_bits(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        fault: ATPGFaultSite,
        *,
        time_frames: int,
        sat_load: Dict[str, List[str]],
        sat_pi0: Dict[str, str],
        sat_pi1: Dict[str, str],
    ) -> Tuple[Dict[str, List[str]], Dict[str, str], Dict[str, str]]:
        """Mark a bit as X if flipping it still detects the same fault."""
        care_load = {cid: list(vec) for cid, vec in sat_load.items()}
        care_pi0 = dict(sat_pi0)
        care_pi1 = dict(sat_pi1)
        pi1_use = sat_pi1 if time_frames >= 2 else {}

        def detects(load, pi0, pi1) -> bool:
            return self.pattern_detects_fault(
                ir, model, fault, load, pi0, pi1, time_frames=time_frames
            )

        for cid, ch in ir.scan_chains.items():
            for idx in range(len(ch.cells)):
                trial = {c: list(v) for c, v in sat_load.items()}
                trial[cid][idx] = "0" if sat_load[cid][idx] == "1" else "1"
                if detects(trial, sat_pi0, pi1_use):
                    care_load[cid][idx] = "X"

        for sig in list(sat_pi0):
            trial_pi = dict(sat_pi0)
            trial_pi[sig] = "0" if sat_pi0[sig] == "1" else "1"
            if detects(sat_load, trial_pi, pi1_use):
                care_pi0[sig] = "X"

        if time_frames >= 2:
            for sig in list(sat_pi1):
                trial_pi = dict(sat_pi1)
                trial_pi[sig] = "0" if sat_pi1[sig] == "1" else "1"
                if detects(sat_load, sat_pi0, trial_pi):
                    care_pi1[sig] = "X"

        return care_load, care_pi0, care_pi1

    def _pick_observation(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        fault: ATPGFaultSite,
        load_bits: Dict[str, List[str]],
        pi0: Dict[str, str],
        pi1: Dict[str, str],
        *,
        time_frames: int,
    ) -> Tuple[str, str, int]:
        q0 = self._load_to_state(ir, load_bits)
        pi0i = {k: (1 if str(v) in ("1", "H") else 0) for k, v in pi0.items()}
        pi1i = {k: (1 if str(v) in ("1", "H") else 0) for k, v in pi1.items()}
        for pi in model.pi_signals:
            pi0i.setdefault(pi, 0)
            pi1i.setdefault(pi, 0)
        if fault.fault_model == "X_PROPAGATION":
            a = dict(pi0i)
            b = dict(pi0i)
            a[fault.target_signal] = 0
            b[fault.target_signal] = 1
            ga = self._capture_k(model, q0, a, pi1i, time_frames)
            gb = self._capture_k(model, q0, b, pi1i, time_frames)
            diff = [s for s in model.scan_signals if ga[s] != gb[s]]
        else:
            good, faulty = self._good_faulty_capture(
                model, q0, pi0i, pi1i, fault, time_frames=time_frames
            )
            diff = [s for s in model.scan_signals if good[s] != faulty[s]]
        if not diff:
            return "", "", -1
        obs = diff[0]
        for cid, ch in ir.scan_chains.items():
            for cell in ch.cells:
                if cell.rtl_signal == obs:
                    return obs, str(cid), int(cell.cell_index)
        return obs, "", -1

    def _good_faulty_capture(
        self,
        model: CombinationalCaptureModel,
        q0: Dict[str, int],
        pi0: Dict[str, int],
        pi1: Dict[str, int],
        fault: ATPGFaultSite,
        *,
        time_frames: int,
    ) -> Tuple[Dict[str, int], Dict[str, int]]:
        if time_frames >= 2 and fault.fault_model in ("TRANSITION_STR", "TRANSITION_STF"):
            q1_good = model.evaluate_bool_frame(q0, pi0)
            launch = self._concrete_signal(fault.target_signal, q1_good, pi0)
            q2_good = model.evaluate_bool_frame(q1_good, pi1)
            q1_faulty = dict(q1_good)
            pi1_faulty = dict(pi1)
            if fault.target_signal in q1_faulty:
                q1_faulty[fault.target_signal] = launch
            if fault.target_signal in pi1_faulty:
                pi1_faulty[fault.target_signal] = launch
            q2_faulty = model.evaluate_bool_frame(q1_faulty, pi1_faulty)
            if fault.target_signal in q2_faulty:
                q2_faulty[fault.target_signal] = launch
            return q2_good, q2_faulty

        stuck = 1 if fault.stuck_bool else 0
        q0_faulty = dict(q0)
        pi0_faulty = dict(pi0)
        if fault.target_signal in q0_faulty:
            q0_faulty[fault.target_signal] = stuck
        if fault.target_signal in pi0_faulty:
            pi0_faulty[fault.target_signal] = stuck
        good = self._capture_k(model, q0, pi0, pi1, time_frames)
        faulty = self._capture_k(model, q0_faulty, pi0_faulty, pi1, time_frames)
        if fault.target_signal in faulty:
            faulty[fault.target_signal] = stuck
        return good, faulty

    def _capture_k(
        self,
        model: CombinationalCaptureModel,
        q0: Dict[str, int],
        pi0: Dict[str, int],
        pi1: Dict[str, int],
        time_frames: int,
    ) -> Dict[str, int]:
        state = model.evaluate_bool_frame(q0, pi0)
        if time_frames >= 2:
            state = model.evaluate_bool_frame(state, pi1)
        return state

    @staticmethod
    def _concrete_signal(sig: str, state: Dict[str, int], pi_env: Dict[str, int]) -> int:
        if sig in state:
            return int(state[sig])
        if sig in pi_env:
            return int(pi_env[sig])
        return 0

    @staticmethod
    def _load_to_state(ir: object, load_bits: Dict[str, List[str]]) -> Dict[str, int]:
        state: Dict[str, int] = {}
        for cid, ch in ir.scan_chains.items():
            vec = load_bits.get(cid, ["0"] * len(ch.cells))
            for idx, cell in enumerate(ch.cells):
                b = vec[idx] if idx < len(vec) else "0"
                state[cell.rtl_signal] = 1 if b in ("1", "H") else 0
        return state


def care_load_as_01(care_load: Dict[str, List[str]], sat_load: Dict[str, List[str]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for cid, vec in care_load.items():
        sat_vec = sat_load.get(cid, vec)
        out[cid] = [
            sat_vec[i] if (i < len(sat_vec) and bit == "X") else bit
            for i, bit in enumerate(vec)
        ]
    return out
