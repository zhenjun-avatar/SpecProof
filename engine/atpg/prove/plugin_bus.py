"""
Composable ProvePlugin bus (`engine/atpg/prove/plugin_bus.py`).

Capture-phase diagnosis is no longer a single Dual-Rail X template. Plugins
register a predicate + prover; the bus runs every applicable plugin and keeps
the strongest independently verified proof. Novel H/L capture / transition /
combinational residuals are handled by BinaryCaptureTransitionMBD without
requiring a pre-programmed fault name.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

from engine.atpg.binary_capture_transition_mbd import (
    BinaryCaptureTransitionMBDSolver,
    BinaryCaptureTransitionResult,
)
from engine.atpg.dual_rail_capture_x_tracer import DualRailCaptureXResult, DualRailCaptureXTracer
from frontend_passes.atpg_format_adapters import CanonicalScanCell, CanonicalScanIR
from frontend_passes.canonical_atpg_ir import EvidenceIR
from frontend_passes.verilog_parser import ParsedVerilogModule


@dataclass
class ProvePluginOutcome:
    plugin_id: str
    evidence_ir: Optional[EvidenceIR] = None
    payload: Dict[str, object] = field(default_factory=dict)
    proven: bool = False
    detail: str = ""


class ProvePluginBus:
    """Runs every applicable capture-phase prove plugin and selects the proof."""

    @classmethod
    def run_capture_plugins(
        cls,
        *,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        div: object,
        failing_cells: Sequence[CanonicalScanCell],
        capture_cycle: int,
        val_snaps: Sequence[dict],
        xmask_snaps: Sequence[dict],
        max_alternatives: int,
        timeout_ms: Optional[int],
        verify_x: Callable[..., EvidenceIR],
    ) -> Dict[str, object]:
        x_res: DualRailCaptureXResult = DualRailCaptureXTracer.trace_capture_x_sources(
            parsed=parsed,
            ir=ir,
            failing_cells=list(failing_cells),
            capture_cycle=capture_cycle,
            val_snaps=list(val_snaps),
            xmask_snaps=list(xmask_snaps),
            max_alternatives=max_alternatives,
            timeout_ms=timeout_ms,
        )
        x_ev = verify_x(parsed=parsed, ir=ir, div=div, x_res=x_res)
        x_proven = bool(x_res.proven_x_propagation and x_res.root_x_sources)

        has_x_cells = bool(getattr(div, "capture_x_cells", None))
        has_binary_mismatch = bool(getattr(div, "capture_mismatch_cells", None))
        flog_binary = False
        for rec in getattr(ir, "failure_log_records", None) or []:
            sim = str(getattr(rec, "simulated_symbol", "") or "").strip().upper()
            if sim in ("H", "L", "0", "1"):
                flog_binary = True
                break

        bin_res: Optional[BinaryCaptureTransitionResult] = None
        bin_ev: Optional[EvidenceIR] = None
        run_binary = (not x_proven) or has_binary_mismatch or (flog_binary and not has_x_cells)
        if run_binary:
            bin_res = BinaryCaptureTransitionMBDSolver.solve_capture_transition_mbd(
                parsed=parsed,
                ir=ir,
                failing_cells=list(failing_cells),
                capture_cycle=capture_cycle,
                val_snaps=val_snaps,
                xmask_snaps=xmask_snaps,
            )
            bin_ev = BinaryCaptureTransitionMBDSolver.verify_binary_capture_evidence(
                parsed=parsed,
                ir=ir,
                div=div,
                cap_res=bin_res,
            )

        use_binary = bool(
            bin_res is not None
            and bin_res.proven_capture_violation
            and not x_proven
        )
        return {
            "x_res": x_res,
            "x_evidence": x_ev,
            "binary_res": bin_res,
            "binary_evidence": bin_ev,
            "selected": "binary_capture_transition" if use_binary else "dual_rail_capture_x",
            "x_proven": x_proven,
            "binary_proven": bool(bin_res.proven_capture_violation) if bin_res else False,
        }
