"""Sample a failure log and verify it against dialect profiles."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters

SUSPICIOUS_LINE_RE = re.compile(
    r"(?:fail|mismatch|miscomp|error|err\b|scnfail|exp[a-z_]*\s*[=:]\s*[01lhxz]|(?:got|obs|actual)[a-z_]*\s*[=:]\s*[01lhxz])",
    re.I,
)


def sample_failure_log(
    flog: Path,
    *,
    scan_spec: Optional[Path] = None,
    dialect_profile: Optional[Path] = None,
    sample_lines: int = 12,
    sample_suspicious: int = 12,
) -> Dict[str, Any]:
    sampled_lines: List[str] = []
    suspicious_sample_lines: List[Dict[str, Any]] = []
    with Path(flog).open("r", encoding="utf-8", errors="ignore") as fh:
        for line_no, line in enumerate(fh, start=1):
            s = line.strip()
            if not s:
                continue
            if len(sampled_lines) < sample_lines:
                sampled_lines.append(s)
            if (
                len(suspicious_sample_lines) < sample_suspicious
                and SUSPICIOUS_LINE_RE.search(s)
            ):
                suspicious_sample_lines.append({"line": line_no, "text": s})
            if (
                len(sampled_lines) >= sample_lines
                and len(suspicious_sample_lines) >= sample_suspicious
            ):
                break

    recs, val_rep = ATPGFormatAdapters.parse_failure_log_with_validation(
        Path(flog), dialect_profile_path=dialect_profile
    )
    del recs

    mapped_entries: List[Dict[str, Any]] = []
    if scan_spec is not None and Path(scan_spec).exists():
        ir = ATPGFormatAdapters.load_canonical_ir(
            scan_spec_json=Path(scan_spec),
            failure_log_path=Path(flog),
            dialect_profile_path=dialect_profile,
        )
        entries, _ = OnDemandWaveSlicer.map_failure_log_to_scan_cells(
            ir, ir.failure_log_records
        )
        mapped_entries = [e.to_dict() for e in entries]
        if ir.observation_ir.dialect_validation:
            val_rep = ir.observation_ir.dialect_validation

    ok = (
        val_rep.matched_records > 0
        and len(val_rep.unmatched_suspicious_lines) == 0
        and len(val_rep.out_of_range_records) == 0
        and len(val_rep.unmapped_channels) == 0
    )
    return {
        "status": "DIALECT_VERIFIED" if ok else "DIALECT_NEEDS_REFINEMENT",
        "sampled_lines": sampled_lines,
        "suspicious_sample_lines": suspicious_sample_lines,
        "dialect_validation": val_rep.to_dict(),
        "static_inverse_mappings": mapped_entries,
    }
