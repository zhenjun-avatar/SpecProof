"""
COI Dynamic Timing Engine & IEEE 1497 SDF Parser (`engine/atpg/coi_dynamic_timing.py`).

Zero-external-EDA runtime timing diagnoser for SpecProof:
  1. Parses standard IEEE 1497 `.sdf` files (from OpenSTA, PrimeTime, or Tempus):
     `TIMESCALE`, `IOPATH`, `INTERCONNECT`, and `TIMINGCHECK` (`SETUP`, `HOLD`,
     `SETUPHOLD`, `RECOVERY`, `REMOVAL`, `RECREM`, including `min:typ:max` triplets
     and negative limits).
  2. Performs **waveform-aware dynamic sensitization** over the broken scan cell's
     local COI: checks whether the offending data / reset / launch-clock pin actually
     toggled in the failure sampling window (filtering out false static STA alarms).
  3. Computes exact arrival/clock times (`t_data_ns`, `t_clk_ns`, `slack_ns`) against
     the SDF timing checks to produce auditable `SETUP_HOLD`, `RECOVERY_REMOVAL`, and
     `CLOCK_SKEW` proofs without requiring PrimeTime or OpenSTA at runtime.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple


_UNIT_TO_NS: Dict[str, float] = {
    "s": 1e9,
    "ms": 1e6,
    "us": 1e3,
    "ns": 1.0,
    "ps": 1e-3,
    "fs": 1e-6,
}


def parse_timescale_to_ns(raw_ts: str) -> float:
    """Convert a VCD/SDF timescale string (e.g. '1ns', '10ps', '100ps') to nanoseconds per tick."""
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(fs|ps|ns|us|ms|s)\b", raw_ts or "", re.IGNORECASE)
    if not m:
        return 1.0
    mag = float(m.group(1))
    unit = m.group(2).lower()
    return mag * _UNIT_TO_NS.get(unit, 1.0)


def parse_sdf_triplet(raw: str, corner: str = "typ") -> Optional[float]:
    """Parse an IEEE 1497 SDF `(min:typ:max)` or scalar delay/check triplet."""
    txt = (raw or "").strip().strip("()")
    if not txt:
        return None
    parts = [p.strip() for p in txt.split(":")]
    vals: List[Optional[float]] = []
    for p in parts:
        if not p:
            vals.append(None)
            continue
        try:
            vals.append(float(p))
        except ValueError:
            vals.append(None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    idx = {"min": 0, "typ": 1, "max": 2}.get((corner or "typ").lower(), 1)
    if idx < len(vals) and vals[idx] is not None:
        return vals[idx]
    for v in vals:
        if v is not None:
            return v
    return None


@dataclass
class SdfIoPath:
    instance: str
    src_pin: str
    dst_pin: str
    rise_ns: float
    fall_ns: float


@dataclass
class SdfInterconnect:
    src_port: str
    dst_port: str
    rise_ns: float
    fall_ns: float

    @property
    def delay_ns(self) -> float:
        return max(self.rise_ns, self.fall_ns)


@dataclass
class SdfTimingCheck:
    instance: str
    celltype: str
    check_kind: str  # "SETUP" | "HOLD" | "RECOVERY" | "REMOVAL"
    data_pin: str
    clock_pin: str
    clock_edge: str  # "posedge" | "negedge" | ""
    limit_ns: float
    source: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "instance": self.instance,
            "celltype": self.celltype,
            "kind": self.check_kind,
            "data_pin": self.data_pin,
            "clock_pin": self.clock_pin,
            "clock_edge": self.clock_edge,
            "limit_ns": round(self.limit_ns, 6),
            "source": self.source,
        }


@dataclass
class SdfTimingGraph:
    sdf_path: str
    timescale_ns: float = 1.0
    corner: str = "typ"
    iopaths: List[SdfIoPath] = field(default_factory=list)
    interconnects: List[SdfInterconnect] = field(default_factory=list)
    timing_checks: List[SdfTimingCheck] = field(default_factory=list)
    skipped_non_coi_cells: int = 0
    streaming_coi_filtered: bool = False

    @classmethod
    def parse(cls, sdf_path: Path, *, corner: str = "typ") -> "SdfTimingGraph":
        path = Path(sdf_path)
        text = path.read_text(encoding="utf-8", errors="ignore")
        # Strip C/C++ style comments
        text = re.sub(r"//[^\n]*", "", text)
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)

        ts_m = re.search(r"\(\s*TIMESCALE\s+([^)]+)\)", text, re.IGNORECASE)
        ts_ns = parse_timescale_to_ns(ts_m.group(1)) if ts_m else 1.0
        graph = cls(sdf_path=str(path), timescale_ns=ts_ns, corner=corner)

        # Parse INTERCONNECT statements anywhere in the SDF
        ic_re = re.compile(
            r"\(\s*INTERCONNECT\s+([^\s\)]+)\s+([^\s\)]+)\s+\(([^)]*)\)(?:\s*\(([^)]*)\))?\s*\)",
            re.IGNORECASE,
        )
        for m in ic_re.finditer(text):
            r_val = parse_sdf_triplet(m.group(3), corner=corner)
            f_val = parse_sdf_triplet(m.group(4) or m.group(3), corner=corner)
            if r_val is None and f_val is None:
                continue
            r_ns = (r_val if r_val is not None else f_val or 0.0) * ts_ns
            f_ns = (f_val if f_val is not None else r_val or 0.0) * ts_ns
            graph.interconnects.append(
                SdfInterconnect(
                    src_port=m.group(1).strip().strip('"'),
                    dst_port=m.group(2).strip().strip('"'),
                    rise_ns=r_ns,
                    fall_ns=f_ns,
                )
            )

        # Extract balanced `(CELL ...)` blocks
        for cell_body in _iter_paren_blocks(text, "CELL"):
            ct_m = re.search(r'\(\s*CELLTYPE\s+"?([^"\)\s]+)"?\s*\)', cell_body, re.IGNORECASE)
            inst_m = re.search(r'\(\s*INSTANCE\s+"?([^"\)\s]*)"?\s*\)', cell_body, re.IGNORECASE)
            celltype = ct_m.group(1) if ct_m else ""
            instance = inst_m.group(1) if inst_m else ""

            # IOPATHs
            io_re = re.compile(
                r"\(\s*IOPATH\s+(?:\(\s*(?:posedge|negedge)\s+([^\s\)]+)\s*\)|([^\s\)]+))\s+([^\s\)]+)\s+\(([^)]*)\)(?:\s*\(([^)]*)\))?\s*\)",
                re.IGNORECASE,
            )
            for m in io_re.finditer(cell_body):
                src = (m.group(1) or m.group(2) or "").strip()
                dst = m.group(3).strip()
                r_val = parse_sdf_triplet(m.group(4), corner=corner)
                f_val = parse_sdf_triplet(m.group(5) or m.group(4), corner=corner)
                if r_val is None and f_val is None:
                    continue
                graph.iopaths.append(
                    SdfIoPath(
                        instance=instance,
                        src_pin=src,
                        dst_pin=dst,
                        rise_ns=(r_val if r_val is not None else f_val or 0.0) * ts_ns,
                        fall_ns=(f_val if f_val is not None else r_val or 0.0) * ts_ns,
                    )
                )

            # TIMINGCHECK entries
            pin_expr = r"(?:\(\s*(posedge|negedge)\s+([^\s\)]+)\s*\)|([^\s\)]+))"
            # Single-limit checks: SETUP, HOLD, RECOVERY, REMOVAL
            single_re = re.compile(
                rf"\(\s*(SETUP|HOLD|RECOVERY|REMOVAL)\s+{pin_expr}\s+{pin_expr}\s+\(([^)]*)\)\s*\)",
                re.IGNORECASE,
            )
            for m in single_re.finditer(cell_body):
                kind = m.group(1).upper()
                data_pin = (m.group(3) or m.group(4) or "").strip()
                clk_edge = (m.group(5) or "").lower()
                clk_pin = (m.group(6) or m.group(7) or "").strip()
                lim = parse_sdf_triplet(m.group(8), corner=corner)
                if lim is None:
                    continue
                graph.timing_checks.append(
                    SdfTimingCheck(
                        instance=instance,
                        celltype=celltype,
                        check_kind=kind,
                        data_pin=data_pin,
                        clock_pin=clk_pin,
                        clock_edge=clk_edge,
                        limit_ns=lim * ts_ns,
                        source=path.name,
                    )
                )

            # Dual-limit checks: SETUPHOLD, RECREM
            dual_re = re.compile(
                rf"\(\s*(SETUPHOLD|RECREM)\s+{pin_expr}\s+{pin_expr}\s+\(([^)]*)\)\s+\(([^)]*)\)\s*\)",
                re.IGNORECASE,
            )
            for m in dual_re.finditer(cell_body):
                pair_kind = m.group(1).upper()
                k1, k2 = ("SETUP", "HOLD") if pair_kind == "SETUPHOLD" else ("RECOVERY", "REMOVAL")
                data_pin = (m.group(3) or m.group(4) or "").strip()
                clk_edge = (m.group(5) or "").lower()
                clk_pin = (m.group(6) or m.group(7) or "").strip()
                lim1 = parse_sdf_triplet(m.group(8), corner=corner)
                lim2 = parse_sdf_triplet(m.group(9), corner=corner)
                if lim1 is not None:
                    graph.timing_checks.append(
                        SdfTimingCheck(
                            instance=instance,
                            celltype=celltype,
                            check_kind=k1,
                            data_pin=data_pin,
                            clock_pin=clk_pin,
                            clock_edge=clk_edge,
                            limit_ns=lim1 * ts_ns,
                            source=path.name,
                        )
                    )
                if lim2 is not None:
                    graph.timing_checks.append(
                        SdfTimingCheck(
                            instance=instance,
                            celltype=celltype,
                            check_kind=k2,
                            data_pin=data_pin,
                            clock_pin=clk_pin,
                            clock_edge=clk_edge,
                            limit_ns=lim2 * ts_ns,
                            source=path.name,
                        )
                    )

        return graph

    @classmethod
    def parse_streaming_for_coi(
        cls,
        sdf_path: Path,
        coi_instances: Sequence[str],
        *,
        corner: str = "typ",
    ) -> "SdfTimingGraph":
        """
        Memory-bounded streaming SDF parser for 100k–1M gate netlists.
        Streams `.sdf` line-by-line and parses ONLY `(CELL ...)` blocks and
        `(INTERCONNECT ...)` records touching `coi_instances` (discarding >99% of chip).
        """
        path = Path(sdf_path)
        norm_targets = {
            c.replace(".", "/").strip("/") for c in coi_instances if c and str(c).strip()
        }
        leaf_targets = {c.split("/")[-1] for c in norm_targets if c}
        if not norm_targets:
            return cls.parse(path, corner=corner)

        def _matches_coi(inst_raw: str) -> bool:
            inst = inst_raw.replace(".", "/").strip("/")
            if not inst:
                return False
            leaf = inst.split("/")[-1]
            return (inst in norm_targets) or (leaf in leaf_targets)

        graph = cls(
            sdf_path=str(path),
            timescale_ns=1.0,
            corner=corner,
            streaming_coi_filtered=True,
        )
        in_cell = False
        cell_depth = 0
        cell_buf: List[str] = []
        cell_start_re = re.compile(r"\(\s*CELL\b", re.IGNORECASE)
        ts_re = re.compile(r"\(\s*TIMESCALE\s+([^)]+)\)", re.IGNORECASE)

        def _flush_cell(raw_block: str) -> None:
            inst_m = re.search(r'\(\s*INSTANCE\s+"?([^"\)\s]*)"?\s*\)', raw_block, re.IGNORECASE)
            inst_name = inst_m.group(1) if inst_m else ""
            # Top-level design cell has empty `(INSTANCE)` and holds INTERCONNECTs
            if inst_name and not _matches_coi(inst_name):
                graph.skipped_non_coi_cells += 1
                return
            if not inst_name:
                ic_re = re.compile(
                    r"\(\s*INTERCONNECT\s+([^\s\)]+)\s+([^\s\)]+)\s+\(([^)]*)\)(?:\s*\(([^)]*)\))?\s*\)",
                    re.IGNORECASE,
                )
                for m in ic_re.finditer(raw_block):
                    dst = m.group(2).strip().strip('"')
                    dst_inst = "/".join(dst.replace(".", "/").split("/")[:-1])
                    if not _matches_coi(dst_inst):
                        continue
                    r_val = parse_sdf_triplet(m.group(3), corner=corner)
                    f_val = parse_sdf_triplet(m.group(4) or m.group(3), corner=corner)
                    if r_val is None and f_val is None:
                        continue
                    graph.interconnects.append(
                        SdfInterconnect(
                            src_port=m.group(1).strip().strip('"'),
                            dst_port=dst,
                            rise_ns=(r_val if r_val is not None else f_val or 0.0) * graph.timescale_ns,
                            fall_ns=(f_val if f_val is not None else r_val or 0.0) * graph.timescale_ns,
                        )
                    )
                return
            # Parse only this matched COI cell via existing single-block parser
            mini = f"(DELAYFILE (TIMESCALE {graph.timescale_ns}ns) {raw_block})"
            tmp_graph = cls._parse_text_fragment(mini, str(path), path.name, corner=corner)
            graph.iopaths.extend(tmp_graph.iopaths)
            graph.timing_checks.extend(tmp_graph.timing_checks)

        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = re.sub(r"//[^\n]*", "", raw_line)
                if not in_cell:
                    ts_m = ts_re.search(line)
                    if ts_m:
                        graph.timescale_ns = parse_timescale_to_ns(ts_m.group(1))
                    if cell_start_re.search(line):
                        in_cell = True
                        cell_buf = [line]
                        cell_depth = line.count("(") - line.count(")")
                        if cell_depth <= 0:
                            _flush_cell("".join(cell_buf))
                            in_cell = False
                            cell_buf = []
                else:
                    cell_buf.append(line)
                    cell_depth += line.count("(") - line.count(")")
                    if cell_depth <= 0:
                        _flush_cell("".join(cell_buf))
                        in_cell = False
                        cell_buf = []

        return graph

    @classmethod
    def _parse_text_fragment(
        cls, text: str, sdf_path_str: str, source_name: str, *, corner: str = "typ"
    ) -> "SdfTimingGraph":
        ts_m = re.search(r"\(\s*TIMESCALE\s+([^)]+)\)", text, re.IGNORECASE)
        ts_ns = parse_timescale_to_ns(ts_m.group(1)) if ts_m else 1.0
        g = cls(sdf_path=sdf_path_str, timescale_ns=ts_ns, corner=corner)
        for cell_body in _iter_paren_blocks(text, "CELL"):
            ct_m = re.search(r'\(\s*CELLTYPE\s+"?([^"\)\s]+)"?\s*\)', cell_body, re.IGNORECASE)
            inst_m = re.search(r'\(\s*INSTANCE\s+"?([^"\)\s]*)"?\s*\)', cell_body, re.IGNORECASE)
            celltype = ct_m.group(1) if ct_m else ""
            instance = inst_m.group(1) if inst_m else ""
            io_re = re.compile(
                r"\(\s*IOPATH\s+(?:\(\s*(?:posedge|negedge)\s+([^\s\)]+)\s*\)|([^\s\)]+))\s+([^\s\)]+)\s+\(([^)]*)\)(?:\s*\(([^)]*)\))?\s*\)",
                re.IGNORECASE,
            )
            for m in io_re.finditer(cell_body):
                src = (m.group(1) or m.group(2) or "").strip()
                dst = m.group(3).strip()
                r_val = parse_sdf_triplet(m.group(4), corner=corner)
                f_val = parse_sdf_triplet(m.group(5) or m.group(4), corner=corner)
                if r_val is not None or f_val is not None:
                    g.iopaths.append(
                        SdfIoPath(
                            instance=instance,
                            src_pin=src,
                            dst_pin=dst,
                            rise_ns=(r_val if r_val is not None else f_val or 0.0) * ts_ns,
                            fall_ns=(f_val if f_val is not None else r_val or 0.0) * ts_ns,
                        )
                    )
            pin_expr = r"(?:\(\s*(posedge|negedge)\s+([^\s\)]+)\s*\)|([^\s\)]+))"
            for m in re.finditer(
                rf"\(\s*(SETUP|HOLD|RECOVERY|REMOVAL)\s+{pin_expr}\s+{pin_expr}\s+\(([^)]*)\)\s*\)",
                cell_body,
                re.IGNORECASE,
            ):
                lim = parse_sdf_triplet(m.group(8), corner=corner)
                if lim is not None:
                    g.timing_checks.append(
                        SdfTimingCheck(
                            instance=instance,
                            celltype=celltype,
                            check_kind=m.group(1).upper(),
                            data_pin=(m.group(3) or m.group(4) or "").strip(),
                            clock_pin=(m.group(6) or m.group(7) or "").strip(),
                            clock_edge=(m.group(5) or "").lower(),
                            limit_ns=lim * ts_ns,
                            source=source_name,
                        )
                    )
            for m in re.finditer(
                rf"\(\s*(SETUPHOLD|RECREM)\s+{pin_expr}\s+{pin_expr}\s+\(([^)]*)\)\s+\(([^)]*)\)\s*\)",
                cell_body,
                re.IGNORECASE,
            ):
                k1, k2 = ("SETUP", "HOLD") if m.group(1).upper() == "SETUPHOLD" else ("RECOVERY", "REMOVAL")
                for kind_k, grp_idx in ((k1, 8), (k2, 9)):
                    lim = parse_sdf_triplet(m.group(grp_idx), corner=corner)
                    if lim is not None:
                        g.timing_checks.append(
                            SdfTimingCheck(
                                instance=instance,
                                celltype=celltype,
                                check_kind=kind_k,
                                data_pin=(m.group(3) or m.group(4) or "").strip(),
                                clock_pin=(m.group(6) or m.group(7) or "").strip(),
                                clock_edge=(m.group(5) or "").lower(),
                                limit_ns=lim * ts_ns,
                                source=source_name,
                            )
                        )
        return g

    def checks_for_instance(self, cell_path: str) -> List[SdfTimingCheck]:
        if not cell_path:
            return list(self.timing_checks)
        norm = cell_path.replace(".", "/").strip("/")
        leaf = norm.split("/")[-1]
        matched: List[SdfTimingCheck] = []
        for chk in self.timing_checks:
            inst = chk.instance.replace(".", "/").strip("/")
            if not inst:
                continue
            if inst == norm or inst.endswith("/" + leaf) or inst == leaf or leaf in inst:
                matched.append(chk)
        return matched

    def interconnect_delay_to(self, cell_path: str, pin_name: str) -> float:
        if not cell_path or not pin_name:
            return 0.0
        norm = cell_path.replace(".", "/").strip("/")
        leaf = norm.split("/")[-1]
        pin_up = pin_name.upper()
        best = 0.0
        for ic in self.interconnects:
            dst = ic.dst_port.replace(".", "/").strip("/")
            parts = dst.split("/")
            if len(parts) < 2:
                continue
            dst_pin = parts[-1].upper()
            dst_inst = "/".join(parts[:-1])
            if dst_pin == pin_up and (
                dst_inst == norm or dst_inst.endswith("/" + leaf) or dst_inst == leaf
            ):
                best = max(best, ic.delay_ns)
        return best

    def clk_to_q_delay(self, cell_path: str) -> float:
        if not cell_path:
            return 0.0
        norm = cell_path.replace(".", "/").strip("/")
        leaf = norm.split("/")[-1]
        best = 0.0
        for io in self.iopaths:
            inst = io.instance.replace(".", "/").strip("/")
            if (inst == norm or inst.endswith("/" + leaf) or inst == leaf) and io.dst_pin.upper() in ("Q", "Q_N", "SO"):
                best = max(best, io.rise_ns, io.fall_ns)
        return best


def _iter_paren_blocks(text: str, keyword: str) -> List[str]:
    """Yield balanced `(<keyword> ...)` block bodies without failing on nested parens."""
    out: List[str] = []
    rx = re.compile(rf"\(\s*{re.escape(keyword)}\b", re.IGNORECASE)
    for m in rx.finditer(text):
        start = m.start()
        depth = 0
        pos = start
        n = len(text)
        while pos < n:
            ch = text[pos]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    out.append(text[start : pos + 1])
                    break
            pos += 1
    return out


@dataclass
class DynamicTimingProof:
    proven: bool = False
    violation_kind: str = ""  # "SETUP_HOLD" | "RECOVERY_REMOVAL" | "CLOCK_SKEW" | ""
    sub_kind: str = ""  # "SETUP" | "HOLD" | "RECOVERY" | "REMOVAL" | "CLOCK_SKEW_HOLD" | ""
    dynamic_sensitized: bool = False
    target_instance: str = ""
    data_pin: str = ""
    clock_pin: str = ""
    t_data_ns: Optional[float] = None
    t_clk_ns: Optional[float] = None
    limit_ns: Optional[float] = None
    slack_ns: Optional[float] = None
    skew_ns: Optional[float] = None
    evidence_summary: str = ""
    rejected_static_false_alarms: List[Dict[str, object]] = field(default_factory=list)
    evaluated_checks: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "proven": self.proven,
            "violation_kind": self.violation_kind,
            "sub_kind": self.sub_kind,
            "dynamic_sensitized": self.dynamic_sensitized,
            "target_instance": self.target_instance,
            "data_pin": self.data_pin,
            "clock_pin": self.clock_pin,
            "t_data_ns": round(self.t_data_ns, 6) if self.t_data_ns is not None else None,
            "t_clk_ns": round(self.t_clk_ns, 6) if self.t_clk_ns is not None else None,
            "limit_ns": round(self.limit_ns, 6) if self.limit_ns is not None else None,
            "slack_ns": round(self.slack_ns, 6) if self.slack_ns is not None else None,
            "skew_ns": round(self.skew_ns, 6) if self.skew_ns is not None else None,
            "evidence_summary": self.evidence_summary,
            "rejected_static_false_alarms": list(self.rejected_static_false_alarms),
            "evaluated_checks": list(self.evaluated_checks),
        }


def extract_vcd_pin_transitions(
    vcd_path: Path,
    target_signals: Set[str],
    *,
    window_start_ns: Optional[float] = None,
    window_end_ns: Optional[float] = None,
) -> Tuple[float, Dict[str, List[Tuple[float, str, str]]]]:
    """
    Stream a VCD and collect actual `(time_ns, old_val, new_val)` transitions for
    `target_signals` within `[window_start_ns, window_end_ns]`.
    """
    want = {s.strip() for s in target_signals if s and s.strip()}
    if not want or not vcd_path.exists():
        return 1.0, {}

    var_re = re.compile(
        r"^\$var\s+\S+\s+\d+\s+(\S+)\s+([^\s\$]+)(?:\s+\[\d+:\d+\])?\s+\$end"
    )
    id_to_targets: Dict[str, List[str]] = {}
    ts_ns = 1.0
    in_header = True
    in_ts = False
    cur_t_ns = 0.0
    last_val: Dict[str, str] = {}
    transitions: Dict[str, List[Tuple[float, str, str]]] = {s: [] for s in want}

    with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            if in_header:
                if "$timescale" in line:
                    in_ts = True
                if in_ts:
                    if any(u in line.lower() for u in ("fs", "ps", "ns", "us", "ms")):
                        ts_ns = parse_timescale_to_ns(line)
                    if "$end" in line:
                        in_ts = False
                m = var_re.match(line)
                if m:
                    vid, name = m.group(1), m.group(2)
                    leaf = name.split(".")[-1].split("/")[-1]
                    for w in want:
                        w_leaf = w.split(".")[-1].split("/")[-1]
                        if name == w or leaf == w or leaf == w_leaf:
                            id_to_targets.setdefault(vid, []).append(w)
                if "$enddefinitions" in line:
                    in_header = False
                continue

            if line.startswith("#"):
                try:
                    cur_t_ns = int(line[1:]) * ts_ns
                except ValueError:
                    pass
                if window_end_ns is not None and cur_t_ns > window_end_ns:
                    break
                continue

            vid = ""
            val = ""
            if line[0] in "01xXzZ":
                val = line[0].lower()
                vid = line[1:].strip()
            elif line[0] in "bB":
                parts = line[1:].split()
                if len(parts) == 2:
                    val = parts[0].lower()
                    vid = parts[1].strip()
            if not vid or vid not in id_to_targets:
                continue

            for target in id_to_targets[vid]:
                prev = last_val.get(target)
                last_val[target] = val
                if prev is None or prev == val:
                    continue
                if window_start_ns is not None and cur_t_ns < window_start_ns:
                    continue
                if window_end_ns is not None and cur_t_ns > window_end_ns:
                    continue
                transitions[target].append((cur_t_ns, prev, val))

    return ts_ns, transitions


class COIDynamicTimingEngine:
    """
    Lightweight, waveform-aware local COI dynamic timing verifier.
    Combines SDF `IOPATH`/`INTERCONNECT`/`TIMINGCHECK` with observed VCD pin transitions
    around `broken_cell_path` to prove or reject `SETUP_HOLD`, `RECOVERY_REMOVAL`, and `CLOCK_SKEW`.
    """

    @classmethod
    def analyze(
        cls,
        *,
        sdf_path: Path,
        vcd_path: Optional[Path],
        broken_cell_path: str,
        clock_net: str,
        data_signals: Sequence[str] = (),
        reset_signal: str = "",
        prev_clock_net: str = "",
        prev_cell_path: str = "",
        sampling_window: Optional[Dict[str, object]] = None,
        static_sta_violations: Optional[Sequence[Dict[str, object]]] = None,
        corner: str = "typ",
    ) -> DynamicTimingProof:
        graph = SdfTimingGraph.parse(sdf_path, corner=corner)
        checks = graph.checks_for_instance(broken_cell_path)
        proof = DynamicTimingProof(target_instance=broken_cell_path)
        if not checks:
            proof.evidence_summary = f"No SDF TIMINGCHECK matched instance '{broken_cell_path}'."
            return proof

        # Determine search window in nanoseconds around the failure sample edge
        win_start_ns: Optional[float] = None
        win_end_ns: Optional[float] = None
        ts_ns = 1.0
        if sampling_window:
            ts_ns = parse_timescale_to_ns(str(sampling_window.get("timescale") or "1ns"))
            w0 = sampling_window.get("window_start")
            w1 = sampling_window.get("window_end")
            if w0 is not None and w1 is not None:
                # Include a small post-clock margin (half a cycle or 5ns) to observe hold/removal transitions
                span = max(float(w1) - float(w0), 10.0) * ts_ns
                win_start_ns = max(0.0, float(w0) * ts_ns)
                win_end_ns = float(w1) * ts_ns + min(span * 0.5, 5.0)

        probe_sigs: Set[str] = set()
        if clock_net:
            probe_sigs.add(clock_net)
        if prev_clock_net:
            probe_sigs.add(prev_clock_net)
        if reset_signal:
            probe_sigs.add(reset_signal)
        for ds in data_signals:
            if ds:
                probe_sigs.add(ds)

        transitions: Dict[str, List[Tuple[float, str, str]]] = {}
        if vcd_path is not None and vcd_path.exists():
            _, transitions = extract_vcd_pin_transitions(
                vcd_path,
                probe_sigs,
                window_start_ns=win_start_ns,
                window_end_ns=win_end_ns,
            )

        # Locate active clock edge on `clock_net` inside the failure window
        clk_edges = [
            t for (t, old, new) in transitions.get(clock_net, []) if old == "0" and new == "1"
        ]
        if not clk_edges:
            proof.evidence_summary = (
                f"No active clock edge observed on '{clock_net}' in sampling window; "
                "cannot dynamically sensitize SDF timing checks."
            )
            return proof

        # Use the clock edge closest to window_end (the failing capture/shift edge)
        t_clk_raw = clk_edges[-1]

        # Check cross-domain CLOCK_SKEW if `prev_clock_net` differs or SDF clock interconnect adds skew
        prev_clk_edges = (
            [
                t
                for (t, old, new) in transitions.get(prev_clock_net, [])
                if old == "0" and new == "1"
            ]
            if prev_clock_net and prev_clock_net != clock_net
            else []
        )

        best_violation: Optional[Tuple[float, DynamicTimingProof]] = None
        any_data_toggled = False

        for chk in checks:
            clk_ic = graph.interconnect_delay_to(broken_cell_path, chk.clock_pin)
            t_clk = t_clk_raw + clk_ic
            data_ic = graph.interconnect_delay_to(broken_cell_path, chk.data_pin)

            if chk.check_kind in ("SETUP", "HOLD"):
                # Gather real toggles on candidate data signals in the window
                data_toggles: List[float] = []
                for ds in data_signals:
                    for (t_sig, _o, _n) in transitions.get(ds, []):
                        data_toggles.append(t_sig + data_ic)

                # Also consider launch-clock -> clk_to_q -> interconnect path when cross-domain skew exists
                if prev_clk_edges:
                    t_launch = prev_clk_edges[-1]
                    skew_ns = t_clk - t_launch
                    if skew_ns > 0.0 and chk.check_kind == "HOLD":
                        c2q = graph.clk_to_q_delay(prev_cell_path) if prev_cell_path else 0.0
                        t_arrival_from_launch = t_launch + c2q + data_ic
                        skew_slack = t_arrival_from_launch - (t_clk + chk.limit_ns)
                        proof.evaluated_checks.append(
                            {
                                "check": chk.to_dict(),
                                "mode": "CLOCK_SKEW_HOLD",
                                "t_launch_ns": round(t_launch, 6),
                                "t_clk_ns": round(t_clk, 6),
                                "skew_ns": round(skew_ns, 6),
                                "t_data_ns": round(t_arrival_from_launch, 6),
                                "slack_ns": round(skew_slack, 6),
                            }
                        )
                        if skew_slack < 0.0 and (data_toggles or len(prev_clk_edges) > 0):
                            any_data_toggled = True
                            cand = DynamicTimingProof(
                                proven=True,
                                violation_kind="CLOCK_SKEW",
                                sub_kind="CLOCK_SKEW_HOLD",
                                dynamic_sensitized=True,
                                target_instance=broken_cell_path,
                                data_pin=chk.data_pin,
                                clock_pin=chk.clock_pin,
                                t_data_ns=t_arrival_from_launch,
                                t_clk_ns=t_clk,
                                limit_ns=chk.limit_ns,
                                slack_ns=skew_slack,
                                skew_ns=skew_ns,
                                evidence_summary=(
                                    f"Clock skew ({skew_ns:.3f}ns) between '{prev_clock_net}' and '{clock_net}' "
                                    f"violates HOLD ({chk.limit_ns:.3f}ns) on {broken_cell_path}/{chk.data_pin} "
                                    f"(slack={skew_slack:.3f}ns)."
                                ),
                            )
                            if best_violation is None or skew_slack < best_violation[0]:
                                best_violation = (skew_slack, cand)

                if not data_toggles:
                    continue
                any_data_toggled = True

                for t_data in data_toggles:
                    if chk.check_kind == "SETUP" and t_data <= t_clk:
                        slack = (t_clk - chk.limit_ns) - t_data
                        proof.evaluated_checks.append(
                            {
                                "check": chk.to_dict(),
                                "t_data_ns": round(t_data, 6),
                                "t_clk_ns": round(t_clk, 6),
                                "slack_ns": round(slack, 6),
                            }
                        )
                        if slack < 0.0:
                            cand = DynamicTimingProof(
                                proven=True,
                                violation_kind="SETUP_HOLD",
                                sub_kind="SETUP",
                                dynamic_sensitized=True,
                                target_instance=broken_cell_path,
                                data_pin=chk.data_pin,
                                clock_pin=chk.clock_pin,
                                t_data_ns=t_data,
                                t_clk_ns=t_clk,
                                limit_ns=chk.limit_ns,
                                slack_ns=slack,
                                evidence_summary=(
                                    f"Dynamic SETUP violation on {broken_cell_path}/{chk.data_pin}: "
                                    f"t_data={t_data:.3f}ns vs required={t_clk - chk.limit_ns:.3f}ns "
                                    f"(t_clk={t_clk:.3f}ns, T_setup={chk.limit_ns:.3f}ns, slack={slack:.3f}ns)."
                                ),
                            )
                            if best_violation is None or slack < best_violation[0]:
                                best_violation = (slack, cand)

                    elif chk.check_kind == "HOLD" and t_data >= t_clk:
                        slack = t_data - (t_clk + chk.limit_ns)
                        proof.evaluated_checks.append(
                            {
                                "check": chk.to_dict(),
                                "t_data_ns": round(t_data, 6),
                                "t_clk_ns": round(t_clk, 6),
                                "slack_ns": round(slack, 6),
                            }
                        )
                        if slack < 0.0:
                            cand = DynamicTimingProof(
                                proven=True,
                                violation_kind="SETUP_HOLD",
                                sub_kind="HOLD",
                                dynamic_sensitized=True,
                                target_instance=broken_cell_path,
                                data_pin=chk.data_pin,
                                clock_pin=chk.clock_pin,
                                t_data_ns=t_data,
                                t_clk_ns=t_clk,
                                limit_ns=chk.limit_ns,
                                slack_ns=slack,
                                evidence_summary=(
                                    f"Dynamic HOLD violation on {broken_cell_path}/{chk.data_pin}: "
                                    f"t_data={t_data:.3f}ns < required={t_clk + chk.limit_ns:.3f}ns "
                                    f"(t_clk={t_clk:.3f}ns, T_hold={chk.limit_ns:.3f}ns, slack={slack:.3f}ns)."
                                ),
                            )
                            if best_violation is None or slack < best_violation[0]:
                                best_violation = (slack, cand)

            elif chk.check_kind in ("RECOVERY", "REMOVAL") and reset_signal:
                rst_toggles = [t + data_ic for (t, _o, _n) in transitions.get(reset_signal, [])]
                if not rst_toggles:
                    continue
                any_data_toggled = True
                for t_rst in rst_toggles:
                    if chk.check_kind == "RECOVERY" and t_rst <= t_clk:
                        slack = (t_clk - chk.limit_ns) - t_rst
                    elif chk.check_kind == "REMOVAL" and t_rst >= t_clk:
                        slack = t_rst - (t_clk + chk.limit_ns)
                    else:
                        continue
                    proof.evaluated_checks.append(
                        {
                            "check": chk.to_dict(),
                            "t_data_ns": round(t_rst, 6),
                            "t_clk_ns": round(t_clk, 6),
                            "slack_ns": round(slack, 6),
                        }
                    )
                    if slack < 0.0:
                        cand = DynamicTimingProof(
                            proven=True,
                            violation_kind="RECOVERY_REMOVAL",
                            sub_kind=chk.check_kind,
                            dynamic_sensitized=True,
                            target_instance=broken_cell_path,
                            data_pin=chk.data_pin,
                            clock_pin=chk.clock_pin,
                            t_data_ns=t_rst,
                            t_clk_ns=t_clk,
                            limit_ns=chk.limit_ns,
                            slack_ns=slack,
                            evidence_summary=(
                                f"Dynamic {chk.check_kind} violation on {broken_cell_path}/{chk.data_pin} "
                                f"({reset_signal}): t_rst={t_rst:.3f}ns vs t_clk={t_clk:.3f}ns "
                                f"(limit={chk.limit_ns:.3f}ns, slack={slack:.3f}ns)."
                            ),
                        )
                        if best_violation is None or slack < best_violation[0]:
                            best_violation = (slack, cand)

        if best_violation is not None:
            winner = best_violation[1]
            winner.evaluated_checks = proof.evaluated_checks
            return winner

        # No dynamic violation found: filter out any static STA false alarms on unsensitized pins
        if not any_data_toggled and static_sta_violations:
            for sv in static_sta_violations:
                proof.rejected_static_false_alarms.append(
                    {
                        "static_violation": dict(sv),
                        "reason": "Target data/reset pin did not toggle in failure sampling window (unsensitized path).",
                    }
                )
        proof.dynamic_sensitized = any_data_toggled
        proof.evidence_summary = (
            "All dynamically sensitized SDF timing checks passed with non-negative slack."
            if any_data_toggled
            else "No offending data/reset toggle occurred in sampling window; static STA timing alarms rejected as unsensitized."
        )
        return proof

    @classmethod
    def propagate_coi_arrival_bounds(
        cls,
        graph: SdfTimingGraph,
        *,
        anchor_time_ns: float,
        path_hops: Sequence[Tuple[str, str, str]],
        dst_instance: str = "",
        dst_pin: str = "",
    ) -> Tuple[float, float]:
        """
        Multi-hop COI arrival bound propagation `[t_min_ns, t_max_ns]` from a dumped anchor
        flop/PI transition (`anchor_time_ns`) across undumped internal combinational gates
        `path_hops = [(instance, src_pin, dst_pin), ...]` using SDF IOPATH + INTERCONNECT.
        """
        t_min = float(anchor_time_ns)
        t_max = float(anchor_time_ns)
        for inst, src_p, dst_p in path_hops:
            ic_d = graph.interconnect_delay_to(inst, src_p)
            t_min += ic_d
            t_max += ic_d
            norm = inst.replace(".", "/").strip("/")
            leaf = norm.split("/")[-1]
            io_delays: List[float] = []
            for io in graph.iopaths:
                io_inst = io.instance.replace(".", "/").strip("/")
                if (io_inst == norm or io_inst.endswith("/" + leaf) or io_inst == leaf) and (
                    io.src_pin.upper() == src_p.upper() and io.dst_pin.upper() == dst_p.upper()
                ):
                    io_delays.extend([io.rise_ns, io.fall_ns])
            if io_delays:
                t_min += min(io_delays)
                t_max += max(io_delays)
        if dst_instance and dst_pin:
            final_ic = graph.interconnect_delay_to(dst_instance, dst_pin)
            t_min += final_ic
            t_max += final_ic
        return round(t_min, 6), round(t_max, 6)


# ---------------------------------------------------------------------------
# X-Storm Timing-Warning Joint Anchoring (Deterministic Micro-Kernel)
# ---------------------------------------------------------------------------


@dataclass
class TimingWarningRecord:
    """Single simulator `$setuphold`/`$recrem`/`$hold`/`$setup` timing violation warning."""

    time_ns: float
    kind: str
    instance_path: str
    raw_line: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "time_ns": round(self.time_ns, 6),
            "kind": self.kind,
            "instance_path": self.instance_path,
        }


@dataclass
class XStormOriginAnchor:
    """Earliest upstream root-cause anchor for a multi-cell X-storm."""

    anchored: bool = False
    root_instance: str = ""
    root_chain_id: str = ""
    root_cell_index: Optional[int] = None
    root_rtl_signal: str = ""
    warning_kind: str = ""
    earliest_warning_time_ns: Optional[float] = None
    earliest_x_cycle: Optional[int] = None
    total_timing_warnings: int = 0
    affected_x_cells_count: int = 0
    corroborated_by_scan_topology: bool = False
    evidence_summary: str = ""
    top_warnings: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "anchored": self.anchored,
            "root_instance": self.root_instance,
            "root_chain_id": self.root_chain_id,
            "root_cell_index": self.root_cell_index,
            "root_rtl_signal": self.root_rtl_signal,
            "warning_kind": self.warning_kind,
            "earliest_warning_time_ns": (
                round(self.earliest_warning_time_ns, 6)
                if self.earliest_warning_time_ns is not None
                else None
            ),
            "earliest_x_cycle": self.earliest_x_cycle,
            "total_timing_warnings": self.total_timing_warnings,
            "affected_x_cells_count": self.affected_x_cells_count,
            "corroborated_by_scan_topology": self.corroborated_by_scan_topology,
            "evidence_summary": self.evidence_summary,
            "top_warnings": list(self.top_warnings),
        }


def _normalize_hier(path: str) -> str:
    return re.sub(r"[./]+", "/", (path or "").strip().strip(".,;:()\"'")).strip("/")


def parse_simulator_timing_warnings(
    sim_log_text: str,
    *,
    default_timescale_ns: float = 1.0,
) -> List[TimingWarningRecord]:
    """
    Parse VCS / Xcelium / Questa / Icarus simulator timing-check warnings
    (`$setuphold`, `$setup`, `$hold`, `$recrem`, `$recovery`, `$removal`, `$width`)
    from raw simulation logs into sorted `TimingWarningRecord` entries.
    """
    records: List[TimingWarningRecord] = []
    if not sim_log_text:
        return records

    kind_re = re.compile(
        r"\$(setuphold|recrem|recovery|removal|setup|hold|width)\b|"
        r"\b(SETUPHOLD|RECREM|RECOVERY|REMOVAL|SETUP|HOLD|WIDTH)\s+(?:timing\s+)?violation\b",
        re.IGNORECASE,
    )
    time_re = re.compile(
        r"(?:Time\s*[:=]\s*|at\s+time\s+|@\s*)([0-9]+(?:\.[0-9]+)?)\s*(fs|ps|ns|us|ms|s)?\b",
        re.IGNORECASE,
    )
    scope_re = re.compile(
        r"(?:Scope|Instance|Path|Module)\s*[:=]\s*([A-Za-z0-9_./\\\[\]$]+)|"
        r"\bin\s+([A-Za-z_][A-Za-z0-9_]*(?:[./][A-Za-z0-9_$\[\]]+)+)",
        re.IGNORECASE,
    )

    lines = sim_log_text.splitlines()
    for idx, line in enumerate(lines):
        km = kind_re.search(line)
        if not km:
            continue
        kind = (km.group(1) or km.group(2) or "UNKNOWN").upper()

        # Look at current line + up to 2 continuation lines (VCS/Xcelium often wrap Scope/Time)
        window = " ".join(lines[idx : min(len(lines), idx + 3)])
        tm = time_re.search(window)
        if tm:
            raw_val = float(tm.group(1))
            unit = (tm.group(2) or "").lower()
            time_ns = raw_val * _UNIT_TO_NS[unit] if unit in _UNIT_TO_NS else raw_val * float(default_timescale_ns)
        else:
            time_ns = 0.0

        sm = scope_re.search(window)
        inst_raw = (sm.group(1) or sm.group(2) or "") if sm else ""
        inst = _normalize_hier(inst_raw)
        if not inst:
            continue

        records.append(
            TimingWarningRecord(
                time_ns=time_ns,
                kind=kind,
                instance_path=inst,
                raw_line=line.strip()[:240],
            )
        )

    records.sort(key=lambda r: (r.time_ns, r.instance_path, r.kind))
    return records


def anchor_x_storm_origin(
    sim_log_text: str,
    *,
    x_events_by_cell: Optional[Dict[str, Sequence[int]]] = None,
    scan_ir: object = None,
    default_timescale_ns: float = 1.0,
) -> XStormOriginAnchor:
    """
    Jointly anchor a multi-cell X-storm to its earliest upstream root-cause instance
    by intersecting simulator timing-check warnings (`$setuphold`/`$recrem`/...) with
    observed X-propagation cycles and `CanonicalScanIR` scan-chain topology.

    Deterministic priority:
      1. Earliest timing warning matching a scan cell (or its leaf/RTL signal) that
         also exhibits observed X propagation (tie-break: earliest `x_cycle`, then
         upstream `cell_index` closest to ScanIn = 0).
      2. If timing warnings exist without exact `x_events_by_cell` overlap, anchor to
         the earliest timing warning matched to scan topology (or earliest warning overall).
      3. If no timing warnings exist, fall back to earliest `x_cycle` + most upstream
         `cell_index` in `scan_ir` (uncorroborated by timing warning).
    """
    warnings = parse_simulator_timing_warnings(
        sim_log_text, default_timescale_ns=default_timescale_ns
    )
    x_map: Dict[str, List[int]] = {
        _normalize_hier(k): sorted(int(c) for c in v)
        for k, v in (x_events_by_cell or {}).items()
        if v
    }

    # Build lookup from CanonicalScanIR scan cells
    cell_index_map: Dict[str, Tuple[str, int, str, str]] = {}
    if scan_ir is not None and getattr(scan_ir, "scan_chains", None):
        for cid, ch in (scan_ir.scan_chains or {}).items():
            for cell in getattr(ch, "cells", []) or []:
                cpath = _normalize_hier(str(getattr(cell, "cell_path", "") or ""))
                rsig = str(getattr(cell, "rtl_signal", "") or "")
                cidx = int(getattr(cell, "cell_index", 0) or 0)
                info = (str(cid), cidx, rsig, cpath)
                if cpath:
                    cell_index_map[cpath] = info
                    cell_index_map[cpath.split("/")[-1]] = info
                if rsig:
                    cell_index_map[rsig] = info

    def _match_scan_cell(inst_path: str) -> Optional[Tuple[str, int, str, str]]:
        norm = _normalize_hier(inst_path)
        if norm in cell_index_map:
            return cell_index_map[norm]
        parts = norm.split("/")
        for i in range(len(parts)):
            suffix = "/".join(parts[i:])
            if suffix in cell_index_map:
                return cell_index_map[suffix]
        leaf = parts[-1] if parts else ""
        if leaf in cell_index_map:
            return cell_index_map[leaf]
        return None

    def _earliest_x_for(inst_path: str, rtl_sig: str) -> Optional[int]:
        norm = _normalize_hier(inst_path)
        leaf = norm.split("/")[-1] if norm else ""
        best: Optional[int] = None
        for k, cycs in x_map.items():
            if not cycs:
                continue
            k_leaf = k.split("/")[-1]
            if k == norm or (leaf and k_leaf == leaf) or (rtl_sig and k_leaf == rtl_sig):
                c0 = cycs[0]
                if best is None or c0 < best:
                    best = c0
        return best

    if warnings:
        scored: List[Tuple[int, float, int, int, TimingWarningRecord, Optional[Tuple[str, int, str, str]], Optional[int]]] = []
        for w in warnings:
            cell_info = _match_scan_cell(w.instance_path)
            rtl_sig = cell_info[2] if cell_info else ""
            cidx = cell_info[1] if cell_info else 10**9
            ex_cyc = _earliest_x_for(w.instance_path, rtl_sig)
            # Tier 0: timing warning + scan cell + observed X
            # Tier 1: timing warning + scan cell
            # Tier 2: timing warning only
            if cell_info is not None and ex_cyc is not None:
                tier = 0
            elif cell_info is not None:
                tier = 1
            else:
                tier = 2
            scored.append((tier, w.time_ns, ex_cyc if ex_cyc is not None else 10**9, cidx, w, cell_info, ex_cyc))
        scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        _, _, _, _, best_w, best_cell, best_x_cyc = scored[0]
        cid = best_cell[0] if best_cell else ""
        cidx_val = best_cell[1] if best_cell else None
        rsig = best_cell[2] if best_cell else ""
        corrob = best_cell is not None
        summary = (
            f"Anchored X-storm origin to {best_w.instance_path} "
            f"({best_w.kind} at {best_w.time_ns:.3f}ns"
            + (f", chain={cid}[{cidx_val}]/{rsig}" if best_cell else "")
            + (f", earliest_x_cycle={best_x_cyc}" if best_x_cyc is not None else "")
            + f"; filtered {len(warnings)} timing warnings across {len(x_map)} X-affected cells)."
        )
        return XStormOriginAnchor(
            anchored=True,
            root_instance=best_w.instance_path,
            root_chain_id=cid,
            root_cell_index=cidx_val,
            root_rtl_signal=rsig,
            warning_kind=best_w.kind,
            earliest_warning_time_ns=best_w.time_ns,
            earliest_x_cycle=best_x_cyc,
            total_timing_warnings=len(warnings),
            affected_x_cells_count=len(x_map),
            corroborated_by_scan_topology=corrob,
            evidence_summary=summary,
            top_warnings=[w.to_dict() for w in warnings[:5]],
        )

    if x_map:
        # Topology-only fallback when no simulator timing warnings were emitted
        cands: List[Tuple[int, int, str, Optional[Tuple[str, int, str, str]]]] = []
        for k, cycs in x_map.items():
            ci = _match_scan_cell(k)
            cidx = ci[1] if ci else 10**9
            cands.append((cycs[0], cidx, k, ci))
        cands.sort(key=lambda item: (item[0], item[1], item[2]))
        c0, _, k0, ci0 = cands[0]
        return XStormOriginAnchor(
            anchored=True,
            root_instance=k0,
            root_chain_id=ci0[0] if ci0 else "",
            root_cell_index=ci0[1] if ci0 else None,
            root_rtl_signal=ci0[2] if ci0 else "",
            warning_kind="TOPOLOGY_ONLY",
            earliest_warning_time_ns=None,
            earliest_x_cycle=c0,
            total_timing_warnings=0,
            affected_x_cells_count=len(x_map),
            corroborated_by_scan_topology=ci0 is not None,
            evidence_summary=(
                f"No simulator timing warnings found; anchored X-storm by earliest X cycle "
                f"({c0}) and upstream scan topology to {k0}."
            ),
        )

    return XStormOriginAnchor(
        anchored=False,
        evidence_summary="No simulator timing warnings or X-events supplied for X-storm anchoring.",
    )
