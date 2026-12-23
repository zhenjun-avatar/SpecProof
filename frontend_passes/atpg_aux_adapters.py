"""
Layer 3 auxiliary adapters for production ATPG simulation debug.

Loads optional FSDB (via fsdb2vcd), WGL, SDF, STA reports, timing-violation logs,
simulator logs, and UPF isolation hints into Canonical IR side records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
from typing import Dict, List, Optional


@dataclass
class AuxSimulationEvidence:
    fsdb_converted_vcd: str = ""
    wgl_pattern_count: int = 0
    sdf_present: bool = False
    sdf_path: str = ""
    sta_violations: List[Dict[str, object]] = field(default_factory=list)
    timing_log_violations: List[Dict[str, object]] = field(default_factory=list)
    simulator_notes: List[str] = field(default_factory=list)
    upf_isolation_signals: List[str] = field(default_factory=list)
    force_release_hits: List[str] = field(default_factory=list)
    dumpoff_seen: bool = False
    sdf_checks: List[Dict[str, object]] = field(default_factory=list)
    vcd_timescale: str = ""

    def to_dict(self) -> dict:
        return {
            "fsdb_converted_vcd": self.fsdb_converted_vcd,
            "wgl_pattern_count": self.wgl_pattern_count,
            "sdf_present": self.sdf_present,
            "sdf_path": self.sdf_path,
            "sta_violations": self.sta_violations,
            "timing_log_violations": self.timing_log_violations,
            "simulator_notes": self.simulator_notes,
            "upf_isolation_signals": self.upf_isolation_signals,
            "force_release_hits": self.force_release_hits,
            "dumpoff_seen": self.dumpoff_seen,
            "sdf_checks": self.sdf_checks,
            "vcd_timescale": self.vcd_timescale,
        }


class ATPGAuxAdapters:
    """Discover and parse optional production simulation artifacts."""

    @classmethod
    def convert_fsdb_if_needed(cls, waveform: Path, output_dir: Path) -> Path:
        if waveform.suffix.lower() != ".fsdb":
            sibling = waveform.with_suffix(".fsdb")
            if waveform.exists() or not sibling.exists():
                return waveform
            waveform = sibling
        fsdb2vcd = shutil.which("fsdb2vcd")
        if not fsdb2vcd:
            return waveform
        output_dir.mkdir(parents=True, exist_ok=True)
        out_vcd = output_dir / (waveform.stem + ".converted.vcd")
        subprocess.run(
            [fsdb2vcd, str(waveform), "-o", str(out_vcd)],
            capture_output=True,
            text=True,
            check=False,
        )
        return out_vcd if out_vcd.exists() else waveform

    @classmethod
    def discover_and_load(
        cls,
        search_roots: List[Path],
        sdf_path: Optional[Path] = None,
        sta_report_path: Optional[Path] = None,
        timing_log_path: Optional[Path] = None,
        sim_log_path: Optional[Path] = None,
        wgl_path: Optional[Path] = None,
        upf_path: Optional[Path] = None,
        fsdb_path: Optional[Path] = None,
        output_dir: Optional[Path] = None,
    ) -> AuxSimulationEvidence:
        ev = AuxSimulationEvidence()
        roots = [p for p in search_roots if p is not None]

        def first_existing(explicit: Optional[Path], suffixes: tuple[str, ...]) -> Optional[Path]:
            if explicit is not None and explicit.exists():
                return explicit
            for root in roots:
                base = root if root.is_dir() else root.parent
                if not base.exists():
                    continue
                for suf in suffixes:
                    hits = list(base.glob(f"*{suf}"))
                    if hits:
                        return hits[0]
            return None

        sdf = first_existing(sdf_path, (".sdf",))
        if sdf is not None:
            ev.sdf_present = True
            ev.sdf_path = str(sdf)
            text = sdf.read_text(encoding="utf-8", errors="ignore")
            if "TIMINGCHECK" not in text and "IOPATH" not in text:
                ev.simulator_notes.append(f"SDF {sdf.name} has no TIMINGCHECK/IOPATH records.")
            ev.sdf_checks.extend(cls._parse_sdf_timingchecks(text, sdf.name))

        sta = first_existing(sta_report_path, (".sta", ".rpt", ".timing.rpt"))
        if sta is not None:
            ev.sta_violations.extend(cls._parse_timing_text(sta.read_text(encoding="utf-8", errors="ignore"), sta.name))

        tlog = first_existing(timing_log_path, (".timing.log", "_timing.log"))
        if tlog is not None:
            ev.timing_log_violations.extend(
                cls._parse_timing_text(tlog.read_text(encoding="utf-8", errors="ignore"), tlog.name)
            )

        slog = first_existing(sim_log_path, (".log",))
        if slog is not None:
            text = slog.read_text(encoding="utf-8", errors="ignore")
            if "$dumpoff" in text or "dumpoff" in text.lower():
                ev.dumpoff_seen = True
                ev.simulator_notes.append("Simulator log records $dumpoff; tail samples may be stale.")
            for m in re.finditer(r"\b(force|deposit|release)\b[^\n]{0,80}", text, flags=re.I):
                ev.force_release_hits.append(m.group(0).strip())

        wgl = first_existing(wgl_path, (".wgl",))
        if wgl is not None:
            text = wgl.read_text(encoding="utf-8", errors="ignore")
            ev.wgl_pattern_count = len(re.findall(r"\bpattern\b", text, flags=re.I))

        upf = first_existing(upf_path, (".upf",))
        if upf is not None:
            text = upf.read_text(encoding="utf-8", errors="ignore")
            ev.upf_isolation_signals = sorted(set(re.findall(r"isolation[^\n]*?-elements\s+\{([^}]+)\}", text, flags=re.I)))

        if fsdb_path is not None and output_dir is not None:
            converted = cls.convert_fsdb_if_needed(fsdb_path, output_dir)
            if converted.suffix.lower() == ".vcd" and converted.exists():
                ev.fsdb_converted_vcd = str(converted)
        return ev

    @classmethod
    def _parse_timing_text(cls, text: str, source: str) -> List[Dict[str, object]]:
        hits: List[Dict[str, object]] = []
        for line in text.splitlines():
            low = line.lower()
            kind = ""
            if "setup" in low:
                kind = "SETUP_HOLD"
            elif "hold" in low:
                kind = "SETUP_HOLD"
            elif "recovery" in low or "removal" in low:
                kind = "RECOVERY_REMOVAL"
            elif "skew" in low:
                kind = "CLOCK_SKEW"
            time_m = re.search(r"(?:time|@)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)", line, flags=re.I)
            inst_m = re.search(r"(?:instance|inst|cell)\s*[:=]?\s*([A-Za-z0-9_./]+)", line, flags=re.I)
            if kind:
                rec: Dict[str, object] = {"source": source, "kind": kind, "line": line.strip()[:240]}
                if time_m:
                    rec["time"] = float(time_m.group(1))
                if inst_m:
                    rec["instance"] = inst_m.group(1)
                hits.append(rec)
        return hits

    @classmethod
    def _parse_sdf_timingchecks(cls, text: str, source: str) -> List[Dict[str, object]]:
        checks: List[Dict[str, object]] = []
        current_inst = ""
        for raw in text.splitlines():
            line = raw.strip()
            m_inst = re.search(r"\(INSTANCE\s+([^)]+)\)", line, flags=re.I)
            if m_inst:
                current_inst = m_inst.group(1).strip().strip('"')
            m_chk = re.search(r"\((SETUP|HOLD|RECOVERY|REMOVAL|WIDTH|PERIOD)\b", line, flags=re.I)
            if m_chk:
                checks.append(
                    {
                        "source": source,
                        "instance": current_inst,
                        "check_type": m_chk.group(1).upper(),
                        "line": line[:240],
                    }
                )
        return checks
