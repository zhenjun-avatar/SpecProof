"""
Phase 5 incremental SAT / compiled-model cache.

Caches netlist parse products and compiled sequential models by content hash.
Incremental queries reuse a Z3 solver with push/pop. Cache hits never change
proof conditions; they only avoid rebuilding identical models.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import hashlib
from typing import Any, Dict, Optional, Tuple

import z3


def file_digest(path: Optional[Path]) -> str:
    if path is None or not path.exists() or not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0
    incremental_queries: int = 0

    def to_dict(self) -> Dict[str, int]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "incremental_queries": self.incremental_queries,
        }


class SatModelCache:
    """Process-wide cache for parsed netlists and compiled cell models."""

    _parse_cache: Dict[str, Any] = {}
    _model_cache: Dict[str, Any] = {}
    stats: CacheStats = CacheStats()

    @classmethod
    def reset(cls) -> None:
        cls._parse_cache.clear()
        cls._model_cache.clear()
        cls.stats = CacheStats()

    @classmethod
    def parse_key(cls, netlist_path: Path, liberty_path: Optional[Path] = None, profile: str = "") -> str:
        return "|".join(
            [
                str(netlist_path.resolve()) if netlist_path else "",
                file_digest(netlist_path),
                file_digest(liberty_path),
                profile or "",
            ]
        )

    @classmethod
    def get_parsed(cls, key: str) -> Optional[Any]:
        hit = cls._parse_cache.get(key)
        if hit is None:
            cls.stats.misses += 1
            return None
        cls.stats.hits += 1
        return hit

    @classmethod
    def put_parsed(cls, key: str, parsed_and_ir: Any) -> None:
        cls._parse_cache[key] = parsed_and_ir

    @classmethod
    def get_model(cls, key: str) -> Optional[Any]:
        hit = cls._model_cache.get(key)
        if hit is None:
            cls.stats.misses += 1
            return None
        cls.stats.hits += 1
        return hit

    @classmethod
    def put_model(cls, key: str, model: Any) -> None:
        cls._model_cache[key] = model


class IncrementalSatSession:
    """Z3 solver session that answers related queries without rebuilding the model."""

    def __init__(self) -> None:
        self.solver = z3.Solver()
        self._base_pushed = False

    def add_base(self, *constraints: z3.BoolRef) -> None:
        if not self._base_pushed:
            self.solver.push()
            self._base_pushed = True
        for item in constraints:
            self.solver.add(item)

    def check_with(self, *assumptions: z3.BoolRef, timeout_ms: Optional[int] = None) -> str:
        SatModelCache.stats.incremental_queries += 1
        if timeout_ms is not None and timeout_ms > 0:
            self.solver.set("timeout", int(timeout_ms))
        self.solver.push()
        for item in assumptions:
            self.solver.add(item)
        result = self.solver.check()
        self.solver.pop()
        if result == z3.sat:
            return "SAT"
        if result == z3.unsat:
            return "UNSAT"
        return "UNKNOWN"

    def close(self) -> None:
        if self._base_pushed:
            self.solver.pop()
            self._base_pushed = False
