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
    fst_converted_vcd: str = ""
    fst_header_info: Dict[str, object] = field(default_factory=dict)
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
            "fst_converted_vcd": self.fst_converted_vcd,
            "fst_header_info": dict(self.fst_header_info),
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
    def convert_fst_if_needed(cls, waveform: Path, output_dir: Path) -> Path:
        from engine.atpg.io.fst_wave_adapter import convert_fst_to_vcd

        return convert_fst_to_vcd(waveform, output_dir)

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

        # Inspect VCD for `$dumpoff` directives (streamed safely)
        vcd_cand = first_existing(None, (".vcd",))
        if vcd_cand is None:
            for r in roots:
                if r.is_file() and r.suffix.lower() == ".vcd":
                    vcd_cand = r
                    break
        if vcd_cand is not None and vcd_cand.exists() and not ev.dumpoff_seen:
            try:
                with vcd_cand.open("r", encoding="utf-8", errors="ignore") as fh:
                    for raw_ln in fh:
                        if "$dumpoff" in raw_ln:
                            ev.dumpoff_seen = True
                            ev.simulator_notes.append(
                                f"VCD {vcd_cand.name} contains $dumpoff; waveform coverage is incomplete."
                            )
                            break
            except OSError:
                pass

        # Inspect FST header metadata if an `.fst` waveform is present
        fst_cand = first_existing(None, (".fst",))
        if fst_cand is None:
            for r in roots:
                if r.is_file() and r.suffix.lower() == ".fst":
                    fst_cand = r
                    break
        if fst_cand is not None and fst_cand.exists():
            from engine.atpg.io.fst_wave_adapter import inspect_fst_header

            ev.fst_header_info = inspect_fst_header(fst_cand).to_dict()
            if output_dir is not None:
                converted_fst = cls.convert_fst_if_needed(fst_cand, output_dir)
                if converted_fst.suffix.lower() == ".vcd" and converted_fst.exists():
                    ev.fst_converted_vcd = str(converted_fst)
        return ev

    @classmethod
    def _parse_timing_text(cls, text: str, source: str) -> List[Dict[str, object]]:
        """
        Parse timing violation records across commercial & open-source formats:
          - Synopsys VCS (`$setup`/`$hold`/`$recovery`/`$removal`, `Scope:`, `Time:`)
          - Cadence Xcelium (`*W,TCHK`, `Timing violation`)
          - Siemens Questa (`# ** Error: ... $hold(...) ... Instance:`)
          - OpenSTA / PrimeTime (`Endpoint:` + `slack (VIOLATED)`)
        """
        hits: List[Dict[str, object]] = []
        cur_endpoint = ""
        cur_path_type = ""
        for line in text.splitlines():
            low = line.lower()
            ep_m = re.search(r"^\s*Endpoint:\s*([A-Za-z0-9_./\[\]]+)", line, flags=re.I)
            if ep_m:
                cur_endpoint = ep_m.group(1)
            pt_m = re.search(r"^\s*Path\s+Type:\s*(min|max)", line, flags=re.I)
            if pt_m:
                cur_path_type = pt_m.group(1).lower()

            kind = ""
            if "setup" in low or "$setup" in low or "$setuphold" in low:
                kind = "SETUP_HOLD"
            elif "hold" in low or "$hold" in low:
                kind = "SETUP_HOLD"
            elif "recovery" in low or "removal" in low or "$recovery" in low or "$removal" in low or "$recrem" in low:
                kind = "RECOVERY_REMOVAL"
            elif "skew" in low:
                kind = "CLOCK_SKEW"
            elif "slack (violated)" in low or ("violated" in low and "slack" in low):
                kind = "SETUP_HOLD"

            if not kind:
                continue

            time_m = re.search(
                r"(?:time|@|at)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:ns|ps|fs)?",
                line,
                flags=re.I,
            )
            inst_m = re.search(
                r"(?:instance|inst|cell|scope)\s*[:=]?\s*([A-Za-z0-9_./\[\]]+)",
                line,
                flags=re.I,
            )
            slack_m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)\s+slack\s*\(VIOLATED\)", line, flags=re.I)
            rec: Dict[str, object] = {"source": source, "kind": kind, "line": line.strip()[:240]}
            if time_m:
                rec["time"] = float(time_m.group(1))
            if inst_m:
                rec["instance"] = inst_m.group(1)
            elif cur_endpoint:
                rec["instance"] = cur_endpoint
            if slack_m:
                rec["slack"] = float(slack_m.group(1))
                if cur_path_type:
                    rec["sub_kind"] = "HOLD" if cur_path_type == "min" else "SETUP"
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
            m_chk = re.search(
                r"\((SETUPHOLD|RECREM|SETUP|HOLD|RECOVERY|REMOVAL|WIDTH|PERIOD)\b",
                line,
                flags=re.I,
            )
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
