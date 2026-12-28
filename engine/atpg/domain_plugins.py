"""
Extensible Diagnosis Domain Plugin Registry (`engine/atpg/domain_plugins.py`).

Provides a clean plugin contract for decoupling fault-domain analyzers
(`ShiftBroken`, `CaptureX`, `EdtCompactor`, `DynamicTiming`, `FabricBoundary`)
from the monolithic `ATPGController` orchestrator, with isolated exception/budget
handling and typed result envelopes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Type


@dataclass
class PluginContext:
    mode: str
    report: Dict[str, Any] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PluginResult:
    plugin_id: str
    domain_kind: str
    executed: bool = True
    detected: bool = False
    status: str = "NO_FAILURE_DETECTED"
    evidence_grade_cap: int = 5
    payload: Dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "domain_kind": self.domain_kind,
            "executed": self.executed,
            "detected": self.detected,
            "status": self.status,
            "evidence_grade_cap": self.evidence_grade_cap,
            "payload": dict(self.payload),
            "error": self.error,
        }


class DomainSolverPlugin(ABC):
    plugin_id: str = "BASE"
    domain_kind: str = "GENERIC"

    def supports(self, ctx: PluginContext) -> bool:
        return True

    @abstractmethod
    def run(self, ctx: PluginContext) -> PluginResult:
        """Execute domain diagnosis and return a typed `PluginResult`."""


DOMAIN_PLUGIN_REGISTRY: Dict[str, Type[DomainSolverPlugin]] = {}


def register_domain_plugin(cls: Type[DomainSolverPlugin]) -> Type[DomainSolverPlugin]:
    DOMAIN_PLUGIN_REGISTRY[cls.plugin_id] = cls
    return cls


@register_domain_plugin
class DynamicTimingDomainPlugin(DomainSolverPlugin):
    plugin_id = "dynamic_timing_coi"
    domain_kind = "TIMING_VIOLATION"

    def supports(self, ctx: PluginContext) -> bool:
        cta = ctx.report.get("clock_timing_analysis")
        return isinstance(cta, dict) and bool(cta)

    def run(self, ctx: PluginContext) -> PluginResult:
        cta = ctx.report.get("clock_timing_analysis") or {}
        dtp = (cta.get("dynamic_timing_proof") or {}) if isinstance(cta, dict) else {}
        proven = bool(dtp.get("proven") is True and dtp.get("dynamic_sensitized") is True)
        return PluginResult(
            plugin_id=self.plugin_id,
            domain_kind=self.domain_kind,
            detected=bool(cta.get("detected", False)),
            status=str(cta.get("status", "NO_FAILURE_DETECTED")),
            evidence_grade_cap=3 if proven else 1,
            payload=dict(cta),
        )


@register_domain_plugin
class ShiftBrokenDomainPlugin(DomainSolverPlugin):
    plugin_id = "shift_broken_sat"
    domain_kind = "SHIFT_BROKEN"

    def supports(self, ctx: PluginContext) -> bool:
        return isinstance(ctx.report.get("shift_broken_analysis"), dict)

    def run(self, ctx: PluginContext) -> PluginResult:
        sb = ctx.report.get("shift_broken_analysis") or {}
        detected = bool(sb.get("violated_pin_type") or sb.get("violated_net"))
        return PluginResult(
            plugin_id=self.plugin_id,
            domain_kind=self.domain_kind,
            detected=detected,
            status="LOCAL_CAUSE_PROVEN" if detected else "NO_FAILURE_DETECTED",
            payload=dict(sb),
        )


@register_domain_plugin
class CaptureXDomainPlugin(DomainSolverPlugin):
    plugin_id = "capture_x_dual_rail"
    domain_kind = "CAPTURE_X"

    def supports(self, ctx: PluginContext) -> bool:
        return isinstance(ctx.report.get("capture_x_mismatch_analysis"), dict)

    def run(self, ctx: PluginContext) -> PluginResult:
        cx = ctx.report.get("capture_x_mismatch_analysis") or {}
        detected = bool(cx.get("root_x_sources"))
        return PluginResult(
            plugin_id=self.plugin_id,
            domain_kind=self.domain_kind,
            detected=detected,
            status="LOCAL_CAUSE_PROVEN" if detected else "NO_FAILURE_DETECTED",
            payload=dict(cx),
        )


@register_domain_plugin
class EdtCompactorDomainPlugin(DomainSolverPlugin):
    plugin_id = "edt_compactor_maxsat"
    domain_kind = "EDT"

    def supports(self, ctx: PluginContext) -> bool:
        return isinstance(ctx.report.get("edt_compression_analysis"), dict)

    def run(self, ctx: PluginContext) -> PluginResult:
        edt = ctx.report.get("edt_compression_analysis") or {}
        cands = edt.get("maxsat_candidate_internal_chains") or []
        return PluginResult(
            plugin_id=self.plugin_id,
            domain_kind=self.domain_kind,
            detected=len(cands) > 0,
            status="LOCAL_CAUSE_PROVEN" if cands else "NO_FAILURE_DETECTED",
            payload=dict(edt),
        )


def run_registered_plugins(
    ctx: PluginContext,
    *,
    plugin_ids: Optional[Sequence[str]] = None,
) -> List[PluginResult]:
    """Execute registered plugins with strict per-plugin exception isolation."""
    ids = list(plugin_ids) if plugin_ids is not None else list(DOMAIN_PLUGIN_REGISTRY.keys())
    results: List[PluginResult] = []
    for pid in ids:
        cls = DOMAIN_PLUGIN_REGISTRY.get(pid)
        if cls is None:
            continue
        inst = cls()
        if not inst.supports(ctx):
            continue
        try:
            results.append(inst.run(ctx))
        except Exception as exc:
            results.append(
                PluginResult(
                    plugin_id=pid,
                    domain_kind=inst.domain_kind,
                    executed=False,
                    detected=False,
                    status="PLUGIN_ERROR",
                    evidence_grade_cap=1,
                    error=str(exc),
                )
            )
    return results
