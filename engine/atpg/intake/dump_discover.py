"""Classify customer dump files by suffix and header signatures."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROLE_KEYS = (
    "rtl",
    "filelist",
    "liberty",
    "stil",
    "scandef",
    "tcd",
    "flog",
    "vcd",
    "fsdb",
    "tb",
    "scan_spec",
    "dialect_profile",
    "golden_vcd",
)

SENSITIVE_BODY_SUFFIXES = {".v", ".sv", ".vg", ".lib", ".vcd", ".fsdb", ".sdf"}
SKIP_DIR_NAMES = {".git", "__pycache__", ".cursor", ".agents", ".claude"}

_MODULE_RE = re.compile(r"^\s*module\s+(\w+)", re.I | re.M)
_TB_NAME_RE = re.compile(r"(?:^|[._-])(tb|testbench|harness)(?:[._-]|$)", re.I)
_MISMATCH_RE = re.compile(
    r"(?:fail|mismatch|miscomp|scnfail|expected|simulated)",
    re.I,
)


def _read_header_lines(path: Path, limit: int = 24) -> List[str]:
    lines: List[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                text = line.rstrip("\n")
                if text.strip():
                    lines.append(text[:240])
                if len(lines) >= limit:
                    break
    except OSError:
        return []
    return lines


def _header_blob(lines: Iterable[str]) -> str:
    return "\n".join(lines)


def _score_role(path: Path, header: List[str]) -> Dict[str, int]:
    suffix = path.suffix.lower()
    name = path.name.lower()
    blob = _header_blob(header)
    scores: Dict[str, int] = {role: 0 for role in ROLE_KEYS}

    if suffix in {".v", ".sv", ".vg"}:
        if _TB_NAME_RE.search(path.stem) or "testbench" in blob.lower():
            scores["tb"] = 80
        else:
            scores["rtl"] = 80
    elif suffix in {".f", ".flist"}:
        scores["filelist"] = 90
    elif suffix == ".lib":
        scores["liberty"] = 90
    elif suffix in {".stil", ".spf"}:
        scores["stil"] = 90
    elif suffix == ".scandef" or (suffix == ".def" and "SCANCHAINS" in blob):
        scores["scandef"] = 90
    elif suffix == ".tcd":
        scores["tcd"] = 90
    elif suffix in {".flog", ".diag"}:
        scores["flog"] = 90
    elif suffix == ".vcd":
        if "golden" in name:
            scores["golden_vcd"] = 85
        else:
            scores["vcd"] = 85
    elif suffix == ".fsdb":
        scores["fsdb"] = 90
    elif suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict):
            if "scan_chains" in data:
                scores["scan_spec"] = 90
            elif "profiles" in data and "line_regex" in json.dumps(data):
                scores["dialect_profile"] = 90
            elif "bundle_id" in data:
                scores["bundle"] = 90

    if "STIL 1.0" in blob or ("Signals" in blob and "ScanStructures" in blob):
        scores["stil"] = max(scores["stil"], 95)
    if "SCANCHAINS" in blob:
        scores["scandef"] = max(scores["scandef"], 95)
    if "library (" in blob or blob.lstrip().startswith("library"):
        scores["liberty"] = max(scores["liberty"], 95)
    if "$timescale" in blob or "$scope" in blob or "$enddefinitions" in blob:
        if "golden" in name:
            scores["golden_vcd"] = max(scores["golden_vcd"], 95)
        else:
            scores["vcd"] = max(scores["vcd"], 95)
    if suffix in {".log", ".txt", ".out"} and _MISMATCH_RE.search(blob):
        scores["flog"] = max(scores["flog"], 70)
    if _MODULE_RE.search(blob) and suffix in {".v", ".sv", ".vg"}:
        if scores["tb"] > scores["rtl"]:
            scores["tb"] = max(scores["tb"], 85)
        else:
            scores["rtl"] = max(scores["rtl"], 85)
    return scores


def _best_role(scores: Dict[str, int]) -> Tuple[Optional[str], int]:
    role = None
    best = 0
    for key, value in scores.items():
        if value > best:
            role = key
            best = value
    if best < 60:
        return None, best
    return role, best


def classify_dump_dir(dump_dir: Path) -> Dict[str, Any]:
    root = Path(dump_dir).resolve()
    files: List[Dict[str, Any]] = []
    assigned: Dict[str, List[str]] = {role: [] for role in ROLE_KEYS}
    assigned["bundle"] = []
    ambiguous: List[str] = []

    if not root.is_dir():
        raise FileNotFoundError(f"dump directory not found: {root}")

    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIR_NAMES for part in path.parts):
            continue
        header = _read_header_lines(path)
        scores = _score_role(path, header)
        role, score = _best_role(scores)
        rel = str(path.relative_to(root)).replace("\\", "/")
        entry = {
            "path": rel,
            "name": path.name,
            "suffix": path.suffix.lower(),
            "size_bytes": path.stat().st_size,
            "role": role,
            "score": score,
            "header_preview": header[:8] if path.suffix.lower() not in SENSITIVE_BODY_SUFFIXES else header[:2],
        }
        files.append(entry)
        if role is None:
            ambiguous.append(rel)
            continue
        assigned.setdefault(role, []).append(rel)

    chosen: Dict[str, str] = {}
    conflicts: Dict[str, List[str]] = {}
    for role, paths in assigned.items():
        if not paths:
            continue
        if len(paths) == 1:
            chosen[role] = paths[0]
        else:
            conflicts[role] = paths

    missing_required = []
    if "rtl" not in chosen and "filelist" not in chosen and "rtl" not in conflicts and "filelist" not in conflicts:
        missing_required.append("rtl_or_filelist")
    if "vcd" not in chosen and "fsdb" not in chosen and "vcd" not in conflicts and "fsdb" not in conflicts:
        missing_required.append("vcd_or_fsdb")

    status = "DISCOVERED"
    if missing_required or conflicts or ambiguous:
        status = "DISCOVERY_NEEDS_REVIEW"

    return {
        "status": status,
        "dump_dir": str(root),
        "chosen": chosen,
        "conflicts": conflicts,
        "ambiguous": ambiguous,
        "missing_required": missing_required,
        "files": files,
    }


def read_module_ports(rtl_path: Path, max_lines: int = 80) -> List[str]:
    """Return top-level port names from the module header only."""
    ports: List[str] = []
    try:
        text = Path(rtl_path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ports
    match = re.search(
        r"module\s+\w+\s*(?:#\s*\(.*?\))?\s*\((.*?)\)\s*;",
        text,
        flags=re.S,
    )
    if not match:
        return ports
    body = match.group(1)
    for raw in re.split(r",|\n", body):
        token = re.sub(r"\b(input|output|inout|wire|reg|logic|signed)\b", " ", raw)
        token = re.sub(r"\[[^\]]*\]", " ", token)
        names = re.findall(r"\b[A-Za-z_]\w*\b", token)
        for name in names:
            if name not in ports:
                ports.append(name)
        if len(ports) >= max_lines:
            break
    return ports


def extract_tb_hierarchy_prefix(vcd_path: Path, dut_module: str = "") -> str:
    scopes: List[str] = []
    stack: List[str] = []
    try:
        with Path(vcd_path).open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                s = line.strip()
                if s.startswith("$scope"):
                    parts = s.split()
                    if len(parts) >= 3:
                        stack.append(parts[2])
                        scopes.append(".".join(stack))
                elif s.startswith("$upscope"):
                    if stack:
                        stack.pop()
                elif s.startswith("$enddefinitions"):
                    break
    except OSError:
        return ""
    if dut_module:
        for item in scopes:
            if item.split(".")[-1] == dut_module:
                return item
    if len(scopes) >= 2:
        return scopes[1]
    return scopes[0] if scopes else ""


def stil_protocol_excerpt(stil_path: Path, max_lines: int = 80) -> List[str]:
    keep: List[str] = []
    interesting = re.compile(
        r"(Signals|SignalGroups|ScanStructures|Procedures|MacroDefs|ScanIn|ScanOut|Capture|Shift)",
        re.I,
    )
    try:
        with Path(stil_path).open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                if interesting.search(s) or len(keep) < 12:
                    keep.append(s[:240])
                if len(keep) >= max_lines:
                    break
    except OSError:
        return []
    return keep
