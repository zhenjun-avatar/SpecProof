"""
Open-source FST Waveform Adapter (`engine/atpg/io/fst_wave_adapter.py`).

Provides native `.fst` waveform support without commercial `fsdb2vcd`:
  1. Pure-Python FST container header inspector (`inspect_fst_header`) to validate
     GTKWave/Icarus FST files and extract timescale/version metadata.
  2. Automatic `.fst -> .converted.vcd` conversion via `fst2vcd` (native PATH,
     Icarus/GTKWave Windows install, or WSL fallback) when `OnDemandWaveSlicer`
     needs to stream a COI window.
  3. Reproducible `fst2vcd` extraction command generation for reports when no
     local converter binary is installed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import struct
import subprocess
from typing import Dict, Optional


# FST block types (GTKWave fstapi.h):
# 0 = FST_BL_HDR, 1 = FST_BL_VCDATA, 2 = FST_BL_BLACKOUT, 3 = FST_BL_GEOM, 4 = FST_BL_HIER
FST_BL_HDR = 0


@dataclass
class FstHeaderInfo:
    valid: bool = False
    start_time: int = 0
    end_time: int = 0
    num_vars: int = 0
    timescale_exp: int = -9
    writer: str = ""
    date: str = ""
    error: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "valid": self.valid,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "num_vars": self.num_vars,
            "timescale_exp": self.timescale_exp,
            "writer": self.writer,
            "date": self.date,
            "error": self.error,
        }


def inspect_fst_header(fst_path: Path) -> FstHeaderInfo:
    """
    Validate an FST binary file's header block (block_type == 0, >= 329 bytes)
    and extract basic metadata in pure Python without external binaries.
    """
    path = Path(fst_path)
    if not path.exists() or not path.is_file():
        return FstHeaderInfo(valid=False, error=f"missing file: {path}")
    try:
        data = path.read_bytes()[:400]
    except OSError as exc:
        return FstHeaderInfo(valid=False, error=str(exc))
    if len(data) < 329:
        return FstHeaderInfo(valid=False, error=f"file too short for FST header ({len(data)} bytes)")

    block_type = data[0]
    if block_type != FST_BL_HDR:
        return FstHeaderInfo(valid=False, error=f"unexpected FST header block type: {block_type}")

    # FST_BL_HDR layout (big-endian integers per GTKWave fstapi.c):
    # [0]       uint8  block_type (0)
    # [1..9]    uint64 section_length
    # [9..17]   uint64 start_time
    # [17..25]  uint64 end_time
    # [25..33]  double real_endianness_test (3.14159...)
    # [33..41]  uint64 writer_memory_use
    # [41..49]  uint64 num_scopes
    # [49..57]  uint64 num_hiearchy_vars
    # [57..65]  uint64 num_vars
    # [65..73]  uint64 num_vc_blocks
    # [73]      int8   timescale (power of 10, e.g. -9 for 1ns)
    # [74..202] char[128] writer
    # [202..228] char[26] date
    try:
        section_len = struct.unpack(">Q", data[1:9])[0]
        if section_len < 320:
            return FstHeaderInfo(valid=False, error=f"invalid FST header section_length={section_len}")
        start_time = struct.unpack(">Q", data[9:17])[0]
        end_time = struct.unpack(">Q", data[17:25])[0]
        num_vars = struct.unpack(">Q", data[57:65])[0]
        timescale_exp = struct.unpack(">b", data[73:74])[0]
        writer = data[74:202].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
        date = data[202:228].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    except struct.error as exc:
        return FstHeaderInfo(valid=False, error=str(exc))

    return FstHeaderInfo(
        valid=True,
        start_time=int(start_time),
        end_time=int(end_time),
        num_vars=int(num_vars),
        timescale_exp=int(timescale_exp),
        writer=writer,
        date=date,
    )


def build_minimal_fst_header_bytes(
    *,
    start_time: int = 0,
    end_time: int = 1000,
    num_vars: int = 4,
    timescale_exp: int = -9,
    writer: str = "SpecProof FST Writer",
    date: str = "Sat Dec 26 12:00:00 2026",
) -> bytes:
    """Build a spec-compliant FST header block (useful for unit tests and metadata stubs)."""
    buf = bytearray(329)
    buf[0] = FST_BL_HDR
    struct.pack_into(">Q", buf, 1, 328)
    struct.pack_into(">Q", buf, 9, start_time)
    struct.pack_into(">Q", buf, 17, end_time)
    struct.pack_into("<d", buf, 25, 3.14159)
    struct.pack_into(">Q", buf, 57, num_vars)
    struct.pack_into(">b", buf, 73, timescale_exp)
    w_bytes = writer.encode("ascii", errors="ignore")[:127]
    buf[74 : 74 + len(w_bytes)] = w_bytes
    d_bytes = date.encode("ascii", errors="ignore")[:25]
    buf[202 : 202 + len(d_bytes)] = d_bytes
    return bytes(buf)


def find_fst2vcd() -> Optional[str]:
    found = shutil.which("fst2vcd")
    if found:
        return found
    for cand in (
        r"C:\iverilog\gtkwave\bin\fst2vcd.exe",
        r"C:\iverilog\bin\fst2vcd.exe",
        r"C:\gtkwave\bin\fst2vcd.exe",
    ):
        if Path(cand).exists():
            return cand
    return None


def build_fst_extract_command(
    fst_path: Path,
    out_vcd_name: str = "sliced_coi_window.vcd",
    *,
    start_time_ns: Optional[int] = None,
    end_time_ns: Optional[int] = None,
) -> str:
    win = ""
    if start_time_ns is not None and end_time_ns is not None:
        win = f" --start {int(start_time_ns)}ns --end {int(end_time_ns)}ns"
    return f"fst2vcd -f {Path(fst_path).name} -o {out_vcd_name}{win}"


def convert_fst_to_vcd(fst_path: Path, output_dir: Path) -> Path:
    """
    Convert `.fst` waveform to `.converted.vcd` using `fst2vcd` (native or WSL).
    If no converter is available, returns the original `fst_path` unchanged (fail-safe).
    """
    src = Path(fst_path)
    if src.suffix.lower() != ".fst":
        sibling = src.with_suffix(".fst")
        if src.exists() or not sibling.exists():
            return src
        src = sibling

    if not src.exists():
        return src

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_vcd = out_dir / (src.stem + ".converted.vcd")

    exe = find_fst2vcd()
    if exe:
        try:
            subprocess.run(
                [exe, "-f", str(src), "-o", str(out_vcd)],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if out_vcd.exists() and out_vcd.stat().st_size > 0:
            return out_vcd

    # Optional WSL fallback if fst2vcd is installed in Linux environment
    wsl = shutil.which("wsl")
    if wsl:
        from engine.atpg.simulator_adapters import to_wsl_path

        cmd = f'command -v fst2vcd >/dev/null 2>&1 && fst2vcd -f "{to_wsl_path(src)}" -o "{to_wsl_path(out_vcd)}"'
        try:
            subprocess.run(
                [wsl, "-e", "bash", "-lc", cmd],
                capture_output=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if out_vcd.exists() and out_vcd.stat().st_size > 0:
            return out_vcd

    return src
