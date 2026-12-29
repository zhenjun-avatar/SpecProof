"""
Metamorphic & Monotonicity Reliability Oracle (`bug_arena/metamorphic.py`).

Enforces production-grade zero-hallucination invariants without relying solely on
pre-baked ground truth:
  1. Observability Monotonicity: strictly less waveform visibility (e.g. partial
     VCD signal drop, `$dumpoff`, or Pass-1 boundary-only cull) MUST NEVER increase
     `evidence_grade_level`.
  2. Alpha-Equivalence / Obfuscation Invariance: renaming internal nets/instances
     (simulating commercial synthesis obfuscation like `\\U_83921 `) MUST preserve
     `diagnosed_mode`, `evidence_grade_level`, and mapped logical root cause.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Dict, List, Tuple


@dataclass
class MetamorphicVerdict:
    invariant_id: str
    passed: bool
    detail: str = ""
    violations: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "invariant_id": self.invariant_id,
            "passed": self.passed,
            "detail": self.detail,
            "violations": list(self.violations),
        }


class MetamorphicOracle:
    """Checks monotonicity and alpha-equivalence invariants across pairs of SpecProof reports."""

    @staticmethod
    def check_observability_monotonicity(
        full_report: Dict[str, object],
        reduced_report: Dict[str, object],
    ) -> MetamorphicVerdict:
        g_full = int(full_report.get("evidence_grade_level", 0) or 0)
        g_red = int(reduced_report.get("evidence_grade_level", 0) or 0)
        ok = g_red <= g_full
        violations = [] if ok else [
            f"MONOTONICITY_VIOLATION: reduced observability grade L{g_red} > full grade L{g_full}"
        ]
        return MetamorphicVerdict(
            invariant_id="OBSERVABILITY_MONOTONICITY",
            passed=ok,
            detail=f"full=L{g_full}, reduced=L{g_red}",
            violations=violations,
        )

    @staticmethod
    def check_obfuscation_invariance(
        orig_report: Dict[str, object],
        obf_report: Dict[str, object],
        signal_map: Dict[str, str],
    ) -> MetamorphicVerdict:
        violations: List[str] = []
        m_orig = str(orig_report.get("diagnosed_mode", ""))
        m_obf = str(obf_report.get("diagnosed_mode", ""))
        if m_orig != m_obf:
            violations.append(f"MODE_DRIFT: orig={m_orig!r} vs obf={m_obf!r}")

        g_orig = int(orig_report.get("evidence_grade_level", 0) or 0)
        g_obf = int(obf_report.get("evidence_grade_level", 0) or 0)
        if g_orig != g_obf:
            violations.append(f"GRADE_DRIFT: orig=L{g_orig} vs obf=L{g_obf}")

        fc_orig = orig_report.get("failure_coordinates") or {}
        fc_obf = obf_report.get("failure_coordinates") or {}
        if isinstance(fc_orig, dict) and isinstance(fc_obf, dict):
            sig_o = str(fc_orig.get("broken_cell_rtl_signal") or "")
            sig_b = str(fc_obf.get("broken_cell_rtl_signal") or "")
            expected_b = signal_map.get(sig_o, sig_o)
            if sig_o and sig_b and sig_b != expected_b:
                violations.append(
                    f"ROOT_SIGNAL_DRIFT: expected mapped {expected_b!r}, got {sig_b!r}"
                )

        return MetamorphicVerdict(
            invariant_id="OBFUSCATION_ALPHA_INVARIANCE",
            passed=(len(violations) == 0),
            detail=f"mode={m_orig}, grade=L{g_orig}, checked_signals={len(signal_map)}",
            violations=violations,
        )

    @staticmethod
    def obfuscate_netlist_and_spec(
        netlist_text: str,
        scan_spec_dict: Dict[str, object],
        *,
        prefix: str = "u_syn_n",
    ) -> Tuple[str, Dict[str, object], Dict[str, str]]:
        """
        Deterministically rename internal scan-cell `rtl_signal` identifiers in both
        the Verilog netlist and `scan_spec_dict`, returning `(obf_verilog, obf_spec, signal_map)`.
        """
        import copy

        spec_copy = copy.deepcopy(scan_spec_dict)
        sig_map: Dict[str, str] = {}
        idx = 0
        for ch in spec_copy.get("scan_chains", []) or []:
            if not isinstance(ch, dict):
                continue
            for cell in ch.get("cells", []) or []:
                if not isinstance(cell, dict):
                    continue
                orig_sig = str(cell.get("rtl_signal") or "")
                if orig_sig and orig_sig not in sig_map:
                    sig_map[orig_sig] = f"{prefix}_{idx:04d}"
                    idx += 1
                if orig_sig in sig_map:
                    cell["rtl_signal"] = sig_map[orig_sig]

        obf_v = netlist_text
        # Replace longest names first to avoid partial prefix collisions
        for orig_sig in sorted(sig_map.keys(), key=len, reverse=True):
            obf_v = re.sub(rf"\b{re.escape(orig_sig)}\b", sig_map[orig_sig], obf_v)

        return obf_v, spec_copy, sig_map
