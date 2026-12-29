"""
Deterministic X-Fill (`pattern_forge/xfill.py`).

Fills don't-care (`X`) bits left by SAT-ATPG care-bit extraction with a
reproducible LFSR/PRBS sequence so STIL/WGL/TB stay bit-exact across runs.
"""

from __future__ import annotations

from typing import Dict, List


class DeterministicXFiller:
    @staticmethod
    def fill_bit(idx: int, seed: int = 0) -> str:
        return "1" if (((idx + seed) * 3 + 1) & 1) else "0"

    @classmethod
    def fill_load_cube(
        cls,
        care_bits: Dict[str, List[str]],
        *,
        seed: int = 0,
    ) -> Dict[str, List[str]]:
        filled: Dict[str, List[str]] = {}
        running = 0
        for cid, vec in care_bits.items():
            out: List[str] = []
            for bit in vec:
                if bit in ("0", "1"):
                    out.append(bit)
                else:
                    out.append(cls.fill_bit(running, seed=seed))
                running += 1
            filled[cid] = out
        return filled

    @classmethod
    def fill_pi_cube(cls, care_pi: Dict[str, str], *, seed: int = 0) -> Dict[str, str]:
        filled: Dict[str, str] = {}
        for idx, (sig, bit) in enumerate(sorted(care_pi.items())):
            filled[sig] = bit if bit in ("0", "1") else cls.fill_bit(idx, seed=seed + 17)
        return filled
