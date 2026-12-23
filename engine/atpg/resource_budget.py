"""
Phase 5 resource budgets, performance metrics, and fail-closed downgrade.

Exceeding a project budget returns INCONCLUSIVE plus suggested recapture
signals. Proof conditions are never relaxed to stay inside the budget.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import time
from typing import Dict, List, Optional, Sequence


def _rss_mb() -> float:
    try:
        import psutil  # type: ignore

        return float(psutil.Process(os.getpid()).memory_info().rss) / (1024.0 * 1024.0)
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
            peak = float(counters.PeakWorkingSetSize) / (1024.0 * 1024.0)
            current = float(counters.WorkingSetSize) / (1024.0 * 1024.0)
            return max(peak, current)
        except Exception:
            return 0.0
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports KB; macOS reports bytes.
        if usage > 10**9:
            return float(usage) / (1024.0 * 1024.0)
        return float(usage) / 1024.0
    except Exception:
        return 0.0


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


@dataclass
class ResourceBudget:
    solver_timeout_ms: Optional[int] = None
    wall_timeout_ms: Optional[int] = None
    peak_memory_mb: Optional[float] = None
    replay_timeout_s: Optional[int] = None
    max_solutions: int = 12
    window_radius: int = 8
    enable_on_demand_slicing: bool = True
    # Scale / streaming controls (100k-flop path)
    max_coi_signals: int = 2048
    neighbor_radius: int = 2
    sparse_stride: int = 0  # 0 = auto from scan-cell count
    auto_center_from_flog: bool = True
    scale_tier: str = "default"

    def to_dict(self) -> Dict[str, object]:
        return {
            "solver_timeout_ms": self.solver_timeout_ms,
            "wall_timeout_ms": self.wall_timeout_ms,
            "peak_memory_mb": self.peak_memory_mb,
            "replay_timeout_s": self.replay_timeout_s,
            "max_solutions": self.max_solutions,
            "window_radius": self.window_radius,
            "enable_on_demand_slicing": self.enable_on_demand_slicing,
            "max_coi_signals": self.max_coi_signals,
            "neighbor_radius": self.neighbor_radius,
            "sparse_stride": self.sparse_stride,
            "auto_center_from_flog": self.auto_center_from_flog,
            "scale_tier": self.scale_tier,
        }

    @classmethod
    def for_scan_cells(cls, n_cells: int, **overrides: object) -> "ResourceBudget":
        """
        Production scale presets from `rules/runtime_policy.json` (M1).

        Falls back to built-in defaults only if the policy file is missing/empty.
        """
        from engine.atpg.runtime_provenance import load_runtime_policy

        n = max(0, int(n_cells))
        policy = load_runtime_policy()
        tiers = list(policy.get("scale_tiers") or [])
        # Policy lists largest-first; pick first matching min_scan_cells.
        chosen: Optional[dict] = None
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            if n >= int(tier.get("min_scan_cells") or 0):
                chosen = tier
                break
        if chosen is None:
            # Hard fallback identical to pre-M1 "small" semantics.
            base = cls(
                enable_on_demand_slicing=True,
                max_coi_signals=4096,
                neighbor_radius=8,
                sparse_stride=1,
                auto_center_from_flog=False,
                scale_tier="small",
            )
        else:
            div = int(chosen.get("sparse_stride_div") or 1)
            smin = int(chosen.get("sparse_stride_min") or 1)
            if div <= 1:
                stride = 1
            else:
                stride = max(smin, n // div)
            wall = chosen.get("wall_timeout_ms")
            peak = chosen.get("peak_memory_mb")
            replay = chosen.get("replay_timeout_s")
            base = cls(
                wall_timeout_ms=int(wall) if wall is not None else None,
                peak_memory_mb=float(peak) if peak is not None else None,
                replay_timeout_s=int(replay) if replay is not None else None,
                max_solutions=int(chosen.get("max_solutions") or 12),
                window_radius=int(chosen.get("window_radius") or 8),
                enable_on_demand_slicing=bool(chosen.get("enable_on_demand_slicing", True)),
                max_coi_signals=int(chosen.get("max_coi_signals") or 2048),
                neighbor_radius=int(chosen.get("neighbor_radius") or 2),
                sparse_stride=stride,
                auto_center_from_flog=bool(chosen.get("auto_center_from_flog", False)),
                scale_tier=str(chosen.get("id") or "default"),
            )
        if overrides:
            return cls.from_mapping(base.to_dict(), **overrides)
        return base

    @staticmethod
    def expand_fanin_for_cells(n_cells: int) -> bool:
        from engine.atpg.runtime_provenance import load_runtime_policy

        n = max(0, int(n_cells))
        for tier in load_runtime_policy().get("scale_tiers") or []:
            if isinstance(tier, dict) and n >= int(tier.get("min_scan_cells") or 0):
                return bool(tier.get("expand_fanin", False))
        return False

    @staticmethod
    def coi_policy() -> Dict[str, int]:
        from engine.atpg.runtime_provenance import load_runtime_policy

        coi = load_runtime_policy().get("coi") or {}
        return {
            "max_mapped_targets_for_neighborhood": int(
                coi.get("max_mapped_targets_for_neighborhood") or 64
            ),
            "max_frontier_targets_for_neighborhood": int(
                coi.get("max_frontier_targets_for_neighborhood") or 16
            ),
            "force_center_min_scan_cells": int(coi.get("force_center_min_scan_cells") or 8000),
            "require_window_min_scan_cells": int(coi.get("require_window_min_scan_cells") or 8000),
        }

    @classmethod
    def from_mapping(cls, data: Optional[Dict[str, object]] = None, **overrides: object) -> "ResourceBudget":
        src = dict(data or {})
        src.update({k: v for k, v in overrides.items() if v is not None or k in overrides})

        def _opt_int(key: str) -> Optional[int]:
            if key not in src or src[key] is None:
                return None
            return int(src[key])  # type: ignore[arg-type]

        def _opt_float(key: str) -> Optional[float]:
            if key not in src or src[key] is None:
                return None
            return float(src[key])  # type: ignore[arg-type]
        return cls(
            solver_timeout_ms=_opt_int("solver_timeout_ms"),
            wall_timeout_ms=_opt_int("wall_timeout_ms"),
            peak_memory_mb=_opt_float("peak_memory_mb"),
            replay_timeout_s=_opt_int("replay_timeout_s"),
            max_solutions=int(src.get("max_solutions", 12) or 12),
            window_radius=int(src.get("window_radius", 8) or 8),
            enable_on_demand_slicing=bool(src.get("enable_on_demand_slicing", True)),
            max_coi_signals=int(src.get("max_coi_signals", 2048) or 2048),
            neighbor_radius=int(src.get("neighbor_radius", 2) or 2),
            sparse_stride=int(src.get("sparse_stride", 0) or 0),
            auto_center_from_flog=bool(src.get("auto_center_from_flog", True)),
            scale_tier=str(src.get("scale_tier") or "default"),
        )

    @staticmethod
    def estimate_snapshot_memory_mb(n_signals: int, n_cycles: int) -> float:
        """Rough Python dict snapshot footprint (conservative)."""
        # ~120 bytes/entry overhead + 16 bytes payload, *2 for val+xmask
        bytes_per = 140.0
        return (float(n_signals) * float(n_cycles) * bytes_per * 2.0) / (1024.0 * 1024.0)


@dataclass
class PerformanceMetrics:
    wall_time_ms: float = 0.0
    peak_memory_mb: float = 0.0
    timeout: bool = False
    timeout_reason: str = ""
    replay_cost_ms: float = 0.0
    slice_vs_full_match: Optional[bool] = None
    p95_latency_ms: float = 0.0
    timeout_rate: float = 0.0
    samples_ms: List[float] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "wall_time_ms": round(self.wall_time_ms, 3),
            "peak_memory_mb": round(self.peak_memory_mb, 3),
            "timeout": self.timeout,
            "timeout_reason": self.timeout_reason,
            "replay_cost_ms": round(self.replay_cost_ms, 3),
            "slice_vs_full_match": self.slice_vs_full_match,
            "p95_latency_ms": round(self.p95_latency_ms or percentile(self.samples_ms, 95.0), 3),
            "timeout_rate": self.timeout_rate,
            "samples_ms": [round(x, 3) for x in self.samples_ms],
        }


class ResourceBudgetMonitor:
    def __init__(self, budget: Optional[ResourceBudget] = None) -> None:
        self.budget = budget or ResourceBudget()
        self.t0 = time.perf_counter()
        self.peak_memory_mb = _rss_mb()
        self.timeout = False
        self.timeout_reason = ""

    def sample(self) -> None:
        self.peak_memory_mb = max(self.peak_memory_mb, _rss_mb())

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000.0

    def check(self) -> bool:
        """Return True when the run is still inside budget."""
        self.sample()
        if self.budget.wall_timeout_ms is not None:
            wall = float(self.budget.wall_timeout_ms)
            # A non-positive wall budget is an immediate fail-closed timeout.
            if wall <= 0.0 or self.elapsed_ms() > wall:
                self.timeout = True
                self.timeout_reason = f"WALL_TIMEOUT_MS:{self.budget.wall_timeout_ms}"
                return False
        if self.budget.peak_memory_mb is not None and self.peak_memory_mb > float(self.budget.peak_memory_mb):
            self.timeout = True
            self.timeout_reason = f"PEAK_MEMORY_MB:{self.budget.peak_memory_mb}"
            return False
        return True

    def metrics(self, replay_cost_ms: float = 0.0) -> PerformanceMetrics:
        self.sample()
        wall = self.elapsed_ms()
        return PerformanceMetrics(
            wall_time_ms=wall,
            peak_memory_mb=self.peak_memory_mb,
            timeout=self.timeout,
            timeout_reason=self.timeout_reason,
            replay_cost_ms=replay_cost_ms,
            p95_latency_ms=wall,
            timeout_rate=1.0 if self.timeout else 0.0,
            samples_ms=[wall],
        )


def suggest_recapture_signals(
    missing_waveform_signals: Optional[Sequence[str]] = None,
    coi_signals: Optional[Sequence[str]] = None,
    extra: Optional[Sequence[str]] = None,
) -> List[str]:
    seen = []
    for group in (missing_waveform_signals or [], coi_signals or [], extra or []):
        for sig in group:
            name = str(sig).strip()
            if name and name not in seen and name != "<EMPTY_WAVEFORM>":
                seen.append(name)
    return seen[:32]


def apply_budget_downgrade(
    report: Dict[str, object],
    monitor: ResourceBudgetMonitor,
    suggested_signals: Optional[Sequence[str]] = None,
) -> Dict[str, object]:
    """Fail closed: never keep PROVEN after a budget miss, never relax proof checks."""
    if monitor.check():
        report["resource_budget"] = monitor.budget.to_dict()
        report["performance_metrics"] = monitor.metrics().to_dict()
        return report
    proven = {
        "ROOT_CAUSE_PROVEN",
        "BEHAVIOR_VIOLATION_PROVEN",
        "VERIFIED_BY_REPLAY",
        "DIAGNOSED_ROOT_CAUSE",
    }
    if str(report.get("evidence_status")) in proven or str(report.get("status")) in proven:
        report["evidence_status"] = "INCONCLUSIVE"
        report["status"] = "INCONCLUSIVE"
        report["diagnosis_grade"] = "NONE"
    report["budget_exceeded"] = True
    report["budget_exceeded_reason"] = monitor.timeout_reason
    report["suggested_recapture_signals"] = list(suggested_signals or [])
    report["resource_budget"] = monitor.budget.to_dict()
    metrics = monitor.metrics()
    report["performance_metrics"] = metrics.to_dict()
    summary = str(report.get("root_cause_summary") or "")
    report["root_cause_summary"] = (
        f"Resource budget exceeded ({monitor.timeout_reason}); diagnosis remains INCONCLUSIVE. "
        f"Suggested recapture signals: {report['suggested_recapture_signals']}. {summary}"
    ).strip()
    return report
