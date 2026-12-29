"""
Pluggable SAT-ATPG Fault Models (`pattern_forge/fault_model.py`).

Enumerates structural / transition / X-propagation faults over the combinational
capture cones. New fault models register here without touching the Miter solver.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List, Sequence, Type

from pattern_forge.combinational_model import CombinationalCaptureModel
from pattern_forge.ir import ATPGFaultSite


class FaultEnumeratorPlugin(ABC):
    fault_model_id: str = "BASE"

    @abstractmethod
    def enumerate_faults(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        *,
        time_frames: int,
    ) -> List[ATPGFaultSite]:
        raise NotImplementedError


FAULT_ENUMERATOR_REGISTRY: Dict[str, Type[FaultEnumeratorPlugin]] = {}


def register_fault_enumerator(cls: Type[FaultEnumeratorPlugin]) -> Type[FaultEnumeratorPlugin]:
    FAULT_ENUMERATOR_REGISTRY[cls.fault_model_id] = cls
    return cls


def _cell_index_map(ir: object) -> Dict[str, tuple]:
    mapping: Dict[str, tuple] = {}
    for cid, ch in (getattr(ir, "scan_chains", {}) or {}).items():
        for cell in getattr(ch, "cells", []) or []:
            mapping[str(cell.rtl_signal)] = (str(cid), int(cell.cell_index))
    return mapping


@register_fault_enumerator
class StuckAtFaultEnumerator(FaultEnumeratorPlugin):
    fault_model_id = "STUCK_AT"

    def enumerate_faults(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        *,
        time_frames: int,
    ) -> List[ATPGFaultSite]:
        if time_frames >= 2:
            return []
        loc = _cell_index_map(ir)
        faults: List[ATPGFaultSite] = []
        targets = list(model.scan_signals) + list(model.pi_signals)
        for sig in targets:
            chain_id, cell_index = loc.get(sig, ("", -1))
            for stuck, model_name in ((0, "STUCK_AT_0"), (1, "STUCK_AT_1")):
                faults.append(
                    ATPGFaultSite(
                        fault_id=f"{model_name}:{sig}",
                        fault_model=model_name,
                        target_signal=sig,
                        observation_cell_signal="",
                        observation_chain_id=chain_id,
                        observation_cell_index=cell_index,
                        stuck_bool=bool(stuck),
                    )
                )
        return faults


@register_fault_enumerator
class TransitionFaultEnumerator(FaultEnumeratorPlugin):
    fault_model_id = "TRANSITION"

    def enumerate_faults(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        *,
        time_frames: int,
    ) -> List[ATPGFaultSite]:
        if time_frames < 2:
            return []
        loc = _cell_index_map(ir)
        faults: List[ATPGFaultSite] = []
        for sig in model.scan_signals:
            chain_id, cell_index = loc.get(sig, ("", -1))
            faults.append(
                ATPGFaultSite(
                    fault_id=f"TRANSITION_STR:{sig}",
                    fault_model="TRANSITION_STR",
                    target_signal=sig,
                    observation_cell_signal="",
                    observation_chain_id=chain_id,
                    observation_cell_index=cell_index,
                    stuck_bool=False,
                )
            )
            faults.append(
                ATPGFaultSite(
                    fault_id=f"TRANSITION_STF:{sig}",
                    fault_model="TRANSITION_STF",
                    target_signal=sig,
                    observation_cell_signal="",
                    observation_chain_id=chain_id,
                    observation_cell_index=cell_index,
                    stuck_bool=True,
                )
            )
        return faults


@register_fault_enumerator
class XPropagationFaultEnumerator(FaultEnumeratorPlugin):
    fault_model_id = "X_PROPAGATION"

    def enumerate_faults(
        self,
        ir: object,
        model: CombinationalCaptureModel,
        *,
        time_frames: int,
    ) -> List[ATPGFaultSite]:
        faults: List[ATPGFaultSite] = []
        seen = set()
        for x_src in getattr(ir, "known_x_sources", None) or []:
            if not isinstance(x_src, dict):
                continue
            sig = str(x_src.get("signal", "")).strip()
            if not sig or sig in seen:
                continue
            seen.add(sig)
            faults.append(
                ATPGFaultSite(
                    fault_id=f"X_PROPAGATION:{sig}",
                    fault_model="X_PROPAGATION",
                    target_signal=sig,
                    observation_cell_signal="",
                    observation_chain_id="",
                    observation_cell_index=-1,
                    stuck_bool=False,
                )
            )
        return faults


def enumerate_faults_for_frames(
    ir: object,
    model: CombinationalCaptureModel,
    *,
    time_frames: int,
    enumerator_ids: Sequence[str] | None = None,
) -> List[ATPGFaultSite]:
    ids = list(enumerator_ids) if enumerator_ids is not None else list(FAULT_ENUMERATOR_REGISTRY)
    faults: List[ATPGFaultSite] = []
    seen = set()
    for fid in ids:
        cls = FAULT_ENUMERATOR_REGISTRY.get(fid)
        if cls is None:
            raise KeyError(f"Unregistered fault enumerator: {fid!r}")
        for fault in cls().enumerate_faults(ir, model, time_frames=time_frames):
            if fault.fault_id not in seen:
                seen.add(fault.fault_id)
                faults.append(fault)
    return faults
