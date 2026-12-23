"""Bidirectional mapping between RTL hierarchical names, JTAG scan chain cells, and solver symbols."""

from dataclasses import dataclass
import re
from typing import Dict, List, Optional, Tuple


@dataclass
class SignalDescriptor:
    rtl_name: str
    width: int
    kind: str  # "state", "input", "wire"
    scan_alias: Optional[str] = None
    is_data_payload: bool = False
    description: str = ""
    inverted_in_scan: bool = False


class SymbolMapper:
    """
    Maintains bidirectional mapping between post-silicon scan/CSR names and formal model symbols.
    Supports:
      - Exact RTL or `scan_alias` lookup
      - Synthesis `.namemap` / regex hierarchy normalization (`u_m1/fifo_h0/count_q_reg[0]` -> `u_m1__fifo_h0__count_q`)
      - Graceful optional resolution (`try_resolve_to_rtl`) so pruned/unmapped signals never crash diagnosis
    """

    SYNTH_SUFFIX_RE = re.compile(r"(?:_reg|_q_reg|_ff|_dff)(?:_\d+_)?$")
    BIT_BRACKET_RE = re.compile(r"\[(\d+)\]$")

    def __init__(self) -> None:
        self._by_rtl: Dict[str, SignalDescriptor] = {}
        self._scan_to_rtl: Dict[str, str] = {}
        self._custom_namemap: Dict[str, Tuple[str, bool]] = {}  # scan_name -> (rtl_name, inverted)

    def register(self, desc: SignalDescriptor) -> None:
        self._by_rtl[desc.rtl_name] = desc
        if desc.scan_alias:
            self._scan_to_rtl[desc.scan_alias] = desc.rtl_name

    def load_dft_namemap(self, namemap: Dict[str, object]) -> None:
        """
        Loads synthesis DFT rename rules (e.g. from Synopsys DC / Cadence Genus `.namemap`).
        Each entry maps a physical scan cell name to either an RTL string or `{"rtl": "...", "inverted": true}`.
        """
        for scan_cell, target in namemap.items():
            if isinstance(target, str):
                self._custom_namemap[scan_cell] = (target, False)
            elif isinstance(target, dict) and "rtl" in target:
                self._custom_namemap[scan_cell] = (
                    str(target["rtl"]),
                    bool(target.get("inverted", False)),
                )

    def try_resolve_to_rtl(self, raw_name: str) -> Optional[str]:
        """Non-throwing resolution of JTAG scan cell, hierarchical path, or short RTL name."""
        try:
            return self.resolve_to_rtl(raw_name)
        except KeyError:
            return None

    def is_scan_inverted(self, raw_name: str) -> bool:
        if raw_name in self._custom_namemap:
            return self._custom_namemap[raw_name][1]
        canonical = self.try_resolve_to_rtl(raw_name)
        if canonical and canonical in self._by_rtl:
            return self._by_rtl[canonical].inverted_in_scan
        return False

    def resolve_to_rtl(self, raw_name: str) -> str:
        """Resolve a JTAG scan cell name, hierarchical path, or short RTL name to canonical RTL symbol."""
        clean = self.BIT_BRACKET_RE.sub("", raw_name.strip())

        if clean in self._custom_namemap:
            mapped = self._custom_namemap[clean][0]
            if mapped in self._by_rtl:
                return mapped
            suffix_m = [k for k in self._by_rtl if k.endswith("__" + mapped)]
            if len(suffix_m) == 1:
                return suffix_m[0]

        if clean in self._by_rtl:
            return clean
        if clean in self._scan_to_rtl:
            return self._scan_to_rtl[clean]

        # Normalize hierarchical separators (`.` or `/`) to `__` and strip `scan_chain.` prefix
        norm = re.sub(r"^(?:scan_chain|tb|dut|u_top)[./]", "", clean)
        parts = [p for p in re.split(r"[./]", norm) if p]
        if parts:
            parts[-1] = self.SYNTH_SUFFIX_RE.sub("", parts[-1])
            joined_hier = "__".join(parts)
            if joined_hier in self._by_rtl:
                return joined_hier

            # Suffix match against multi-level inlined signals (e.g. `fifo_h0.count_q` -> `u_m1__fifo_h0__count_q`)
            suffix_target = "__" + joined_hier
            suffix_matches = [k for k in self._by_rtl if k.endswith(suffix_target)]
            if len(suffix_matches) == 1:
                return suffix_matches[0]

            leaf = parts[-1]
            if leaf in self._by_rtl:
                return leaf

            # Strip trailing `_reg` on raw leaf
            leaf_no_reg = re.sub(r"_reg$", "", parts[-1])
            if leaf_no_reg in self._by_rtl:
                return leaf_no_reg

            # Unambiguous single-instance leaf fallback (e.g. `outstanding_q` -> `u_socket__outstanding_q` when unique)
            leaf_suffix_matches = [
                k for k in self._by_rtl if k.endswith("__" + leaf_no_reg)
            ]
            if len(leaf_suffix_matches) == 1:
                return leaf_suffix_matches[0]

        raise KeyError(f"Unmapped signal or scan cell: '{raw_name}'")

    def get_descriptor(self, name: str) -> SignalDescriptor:
        canonical = self.resolve_to_rtl(name)
        return self._by_rtl[canonical]

    def smt_step_symbol(self, rtl_name: str, step: int) -> str:
        canonical = self.resolve_to_rtl(rtl_name)
        return f"{canonical}@t{step}"

    def all_signals(self) -> Dict[str, SignalDescriptor]:
        return dict(self._by_rtl)

    def compute_scan_coverage(self, anchored_signals: List[str]) -> dict:
        """Computes post-silicon scan observability coverage over current COI state registers."""
        state_regs = {k: d for k, d in self._by_rtl.items() if d.kind == "state"}
        total_regs = len(state_regs)
        total_bits = sum(d.width for d in state_regs.values())

        anchored_set = {
            self.try_resolve_to_rtl(s) for s in anchored_signals
        } - {None}
        covered_regs = [k for k in state_regs if k in anchored_set]
        unscanned_regs = [k for k in state_regs if k not in anchored_set]
        covered_bits = sum(state_regs[k].width for k in covered_regs)

        pct = round((covered_bits / total_bits) * 100.0, 1) if total_bits > 0 else 100.0
        return {
            "coi_state_registers": total_regs,
            "coi_state_bits": total_bits,
            "scanned_registers_count": len(covered_regs),
            "scanned_bits": covered_bits,
            "unscanned_free_registers": unscanned_regs,
            "bit_coverage_pct": pct,
        }
