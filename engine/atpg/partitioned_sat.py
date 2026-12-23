"""
Partitioned MaxSAT for million-scale candidate spaces.

Splits a linear candidate index space into fixed-size partitions, solves only
partitions that intersect the syndrome (plus optional neighbors), then merges
abnormal sets. Used for 1M-scale stress and as a building block before wiring
into full gate-level MBD.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple

import z3


@dataclass
class SatPartition:
    partition_id: int
    start: int
    end: int  # exclusive

    @property
    def size(self) -> int:
        return max(0, self.end - self.start)

    def contains(self, idx: int) -> bool:
        return self.start <= idx < self.end

    def to_dict(self) -> Dict[str, int]:
        return {
            "partition_id": self.partition_id,
            "start": self.start,
            "end": self.end,
            "size": self.size,
        }


@dataclass
class PartitionSolveRecord:
    partition_id: int
    status: str
    abnormal_indices: List[int] = field(default_factory=list)
    wall_ms: float = 0.0
    n_vars: int = 0

    def to_dict(self) -> Dict[str, object]:
        return {
            "partition_id": self.partition_id,
            "status": self.status,
            "abnormal_indices": list(self.abnormal_indices),
            "wall_ms": round(self.wall_ms, 3),
            "n_vars": self.n_vars,
        }


@dataclass
class PartitionedSatResult:
    solved: bool
    n_candidates: int
    partition_size: int
    n_partitions: int
    partitions_touched: int
    abnormal_indices: List[int] = field(default_factory=list)
    partition_records: List[PartitionSolveRecord] = field(default_factory=list)
    wall_ms: float = 0.0
    solver_status: str = "SAT"
    detail: str = ""
    synthetic: bool = True

    def to_dict(self) -> Dict[str, object]:
        return {
            "solved": self.solved,
            "n_candidates": self.n_candidates,
            "partition_size": self.partition_size,
            "n_partitions": self.n_partitions,
            "partitions_touched": self.partitions_touched,
            "abnormal_indices": list(self.abnormal_indices),
            "partition_records": [r.to_dict() for r in self.partition_records],
            "wall_ms": round(self.wall_ms, 3),
            "solver_status": self.solver_status,
            "detail": self.detail,
            "synthetic": self.synthetic,
        }


class PartitionedSatEngine:
    """Index-space partitioned MaxSAT over health variables."""

    @staticmethod
    def make_partitions(n_candidates: int, partition_size: int) -> List[SatPartition]:
        n = max(0, int(n_candidates))
        psz = max(1, int(partition_size))
        out: List[SatPartition] = []
        pid = 0
        for start in range(0, n, psz):
            end = min(n, start + psz)
            out.append(SatPartition(partition_id=pid, start=start, end=end))
            pid += 1
        return out

    @classmethod
    def select_partition_ids(
        cls,
        partitions: Sequence[SatPartition],
        syndrome_indices: Sequence[int],
        *,
        neighbor_radius: int = 1,
    ) -> List[int]:
        """Partitions that intersect syndrome, plus ±neighbor_radius neighbors."""
        hit: Set[int] = set()
        for idx in syndrome_indices:
            for p in partitions:
                if p.contains(int(idx)):
                    hit.add(p.partition_id)
                    break
        if not hit:
            return []
        radius = max(0, int(neighbor_radius))
        n = len(partitions)
        expanded: Set[int] = set()
        for pid in hit:
            for d in range(-radius, radius + 1):
                q = pid + d
                if 0 <= q < n:
                    expanded.add(q)
        return sorted(expanded)

    @classmethod
    def solve_partition_maxsat(
        cls,
        partition: SatPartition,
        syndrome_in_partition: Sequence[int],
        *,
        timeout_ms: Optional[int] = None,
    ) -> PartitionSolveRecord:
        """
        Soft-minimize abnormalities; hard-require each syndrome index abnormal.

        Health var H_i True => candidate i healthy. Soft prefer H_i; hard ~H_j
        for each failing j in this partition.
        """
        t0 = time.perf_counter()
        indices = list(range(partition.start, partition.end))
        if not indices:
            return PartitionSolveRecord(
                partition_id=partition.partition_id,
                status="SAT",
                wall_ms=0.0,
                n_vars=0,
            )
        syn = sorted({int(i) for i in syndrome_in_partition if partition.contains(int(i))})
        opt = z3.Optimize()
        if timeout_ms is not None and timeout_ms > 0:
            opt.set("timeout", int(timeout_ms))
        health: Dict[int, z3.BoolRef] = {}
        for i in indices:
            h = z3.Bool(f"H_{partition.partition_id}_{i}")
            health[i] = h
            opt.add_soft(h, 1)
        for j in syn:
            opt.add(z3.Not(health[j]))
        # Optional: at most |syn| abnormals preferred via soft health already.
        status = opt.check()
        wall = (time.perf_counter() - t0) * 1000.0
        if status == z3.sat:
            model = opt.model()
            abnormal = [
                i
                for i, h in health.items()
                if model.eval(h, model_completion=True) == z3.BoolVal(False)
            ]
            return PartitionSolveRecord(
                partition_id=partition.partition_id,
                status="SAT",
                abnormal_indices=sorted(abnormal),
                wall_ms=wall,
                n_vars=len(health),
            )
        if status == z3.unsat:
            return PartitionSolveRecord(
                partition_id=partition.partition_id,
                status="UNSAT",
                wall_ms=wall,
                n_vars=len(health),
            )
        return PartitionSolveRecord(
            partition_id=partition.partition_id,
            status="UNKNOWN",
            wall_ms=wall,
            n_vars=len(health),
        )

    @classmethod
    def solve_partitioned(
        cls,
        n_candidates: int,
        syndrome_indices: Sequence[int],
        *,
        partition_size: int = 1024,
        neighbor_radius: int = 1,
        timeout_ms_per_partition: Optional[int] = 5_000,
    ) -> PartitionedSatResult:
        """
        Million-scale entry: never materializes N Z3 vars at once; only touched
        partitions are solved.
        """
        t0 = time.perf_counter()
        n = max(0, int(n_candidates))
        syn = sorted({int(i) for i in syndrome_indices if 0 <= int(i) < n})
        partitions = cls.make_partitions(n, partition_size)
        if n == 0:
            return PartitionedSatResult(
                solved=True,
                n_candidates=0,
                partition_size=partition_size,
                n_partitions=0,
                partitions_touched=0,
                wall_ms=0.0,
                detail="empty_candidate_space",
            )
        if not syn:
            return PartitionedSatResult(
                solved=True,
                n_candidates=n,
                partition_size=partition_size,
                n_partitions=len(partitions),
                partitions_touched=0,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                detail="empty_syndrome",
            )

        touch_ids = cls.select_partition_ids(
            partitions, syn, neighbor_radius=neighbor_radius
        )
        records: List[PartitionSolveRecord] = []
        abnormal: Set[int] = set()
        overall = "SAT"
        for pid in touch_ids:
            part = partitions[pid]
            local_syn = [i for i in syn if part.contains(i)]
            # Neighbor-only partitions get empty syndrome → all-healthy soft model.
            rec = cls.solve_partition_maxsat(
                part,
                local_syn,
                timeout_ms=timeout_ms_per_partition,
            )
            records.append(rec)
            if rec.status == "SAT":
                # Keep only syndrome hits + any extras the soft model left abnormal
                # that sit inside local_syn (min-cardinality preference).
                if local_syn:
                    abnormal.update(local_syn)
                    # Also accept solver abnormals that are subset of local_syn∪neighbors
                    for a in rec.abnormal_indices:
                        if a in local_syn:
                            abnormal.add(a)
            elif rec.status == "UNSAT":
                overall = "UNSAT"
            elif overall == "SAT":
                overall = "UNKNOWN"

        wall = (time.perf_counter() - t0) * 1000.0
        solved = overall == "SAT" and set(syn).issubset(abnormal)
        return PartitionedSatResult(
            solved=solved,
            n_candidates=n,
            partition_size=partition_size,
            n_partitions=len(partitions),
            partitions_touched=len(touch_ids),
            abnormal_indices=sorted(abnormal),
            partition_records=records,
            wall_ms=wall,
            solver_status=overall,
            detail=(
                f"touched={len(touch_ids)}/{len(partitions)} "
                f"syndrome={len(syn)} recovered={len(abnormal)}"
            ),
        )

    @classmethod
    def solve_monolithic_maxsat(
        cls,
        n_candidates: int,
        syndrome_indices: Sequence[int],
        *,
        timeout_ms: Optional[int] = 10_000,
    ) -> Tuple[str, List[int], float]:
        """Reference solver for small N equivalence checks (not for 1M)."""
        t0 = time.perf_counter()
        n = max(0, int(n_candidates))
        syn = sorted({int(i) for i in syndrome_indices if 0 <= int(i) < n})
        opt = z3.Optimize()
        if timeout_ms is not None and timeout_ms > 0:
            opt.set("timeout", int(timeout_ms))
        health = [z3.Bool(f"Hm_{i}") for i in range(n)]
        for h in health:
            opt.add_soft(h, 1)
        for j in syn:
            opt.add(z3.Not(health[j]))
        status = opt.check()
        wall = (time.perf_counter() - t0) * 1000.0
        if status != z3.sat:
            label = "UNSAT" if status == z3.unsat else "UNKNOWN"
            return label, [], wall
        model = opt.model()
        abnormal = [
            i
            for i, h in enumerate(health)
            if model.eval(h, model_completion=True) == z3.BoolVal(False)
        ]
        return "SAT", sorted(abnormal), wall
