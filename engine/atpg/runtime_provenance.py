"""
Ruleset / engine provenance stamped onto every diagnosis report (M1 + M4 repro).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Union


def resolve_rules_dir() -> Path:
    """Prefer the importable `rules` package (wheel-safe); fall back to repo layout."""
    try:
        from rules import rules_dir

        return rules_dir()
    except Exception:
        try:
            import rules as rules_pkg

            return Path(rules_pkg.__file__).resolve().parent
        except Exception:
            return Path(__file__).resolve().parents[2] / "rules"


RULES_DIR = resolve_rules_dir()
RUNTIME_POLICY_PATH = RULES_DIR / "runtime_policy.json"
RULESET_MANIFEST_PATH = RULES_DIR / "RULESET_MANIFEST.json"

# Default fingerprint set when RULESET_MANIFEST is missing.
_DEFAULT_RULESET_FILES: Sequence[str] = (
    "runtime_policy.json",
    "cell_semantics.json",
    "fault_models.json",
    "evidence_policy.json",
    "timing_models.json",
    "dft_atpg_rules_catalog.json",
    "RULESET_MANIFEST.json",
)

PathLike = Union[str, Path]


def load_runtime_policy(path: Optional[Path] = None) -> dict:
    p = path or (resolve_rules_dir() / "runtime_policy.json")
    if not p.exists():
        return {
            "policy_id": "missing",
            "schema_version": "0.0.0",
            "engine_semver": "0.0.0",
            "scale_tiers": [],
            "coi": {},
            "report": {},
        }
    return json.loads(p.read_text(encoding="utf-8"))


def load_ruleset_manifest(rules_dir: Optional[Path] = None) -> dict:
    base = rules_dir or resolve_rules_dir()
    path = base / "RULESET_MANIFEST.json"
    if not path.is_file():
        return {
            "ruleset_id": "unversioned",
            "ruleset_version": "0.0.0",
            "fingerprint_files": list(_DEFAULT_RULESET_FILES),
        }
    return json.loads(path.read_text(encoding="utf-8"))


def engine_semver(policy: Optional[dict] = None) -> str:
    pol = policy if policy is not None else load_runtime_policy()
    return str(pol.get("engine_semver") or "0.0.0")


def ruleset_version(rules_dir: Optional[Path] = None) -> str:
    return str(load_ruleset_manifest(rules_dir).get("ruleset_version") or "0.0.0")


def _fingerprint_files(rules_dir: Optional[Path] = None) -> Sequence[str]:
    man = load_ruleset_manifest(rules_dir)
    files = man.get("fingerprint_files") or list(_DEFAULT_RULESET_FILES)
    return [str(x) for x in files]


def ruleset_hash(rules_dir: Optional[Path] = None) -> str:
    base = rules_dir or resolve_rules_dir()
    digest = hashlib.sha256()
    for name in _fingerprint_files(base):
        path = base / name
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        if path.is_file():
            digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def file_sha256(path: Optional[PathLike], *, max_bytes: Optional[int] = None) -> Optional[str]:
    if path is None:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    digest = hashlib.sha256()
    read = 0
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(1 << 16)
            if not chunk:
                break
            if max_bytes is not None and read + len(chunk) > max_bytes:
                digest.update(chunk[: max_bytes - read])
                digest.update(b"\n#truncated")
                break
            digest.update(chunk)
            read += len(chunk)
    return digest.hexdigest()


def collect_input_hashes(
    paths: Mapping[str, Optional[PathLike]],
    *,
    max_bytes_per_file: Optional[int] = None,
) -> Dict[str, str]:
    """Stable role→sha256 map for diagnosis inputs (missing paths omitted)."""
    out: Dict[str, str] = {}
    for role in sorted(paths.keys()):
        digest = file_sha256(paths[role], max_bytes=max_bytes_per_file)
        if digest:
            out[role] = digest
    return out


def build_atpg_reproduce_command(
    *,
    input_paths: Mapping[str, Optional[PathLike]],
    output_dir: Optional[PathLike] = None,
    scenario_tag: Optional[str] = None,
    mode: Optional[str] = None,
    verify_replay: bool = False,
    window_radius: Optional[int] = None,
    center_cycle: Optional[int] = None,
    cell_semantics_profile: Optional[str] = None,
    enable_on_demand_slicing: bool = True,
) -> str:
    """
    Best-effort CLI reconstruction for the written report.

    Prefers `--bundle` when present; otherwise emits flag form.
    Paths are absolute when resolvable.
    """

    def _abs(p: Optional[PathLike]) -> Optional[str]:
        if p is None:
            return None
        try:
            return str(Path(p).resolve())
        except OSError:
            return str(p)

    parts: List[str] = ["specproof", "atpg-diagnose"]
    bundle = input_paths.get("bundle")
    if bundle:
        parts.extend(["--bundle", _abs(bundle) or str(bundle)])
    else:
        manifest = input_paths.get("manifest")
        if manifest:
            parts.extend(["--manifest", _abs(manifest) or str(manifest)])
        else:
            rtl = input_paths.get("rtl_or_filelist") or input_paths.get("rtl")
            if rtl:
                p = Path(rtl)
                flag = "--filelist" if p.suffix.lower() in {".f", ".flist"} else "--rtl"
                parts.extend([flag, _abs(rtl) or str(rtl)])
            vcd = input_paths.get("vcd") or input_paths.get("vcd_path")
            if vcd:
                parts.extend(["--vcd", _abs(vcd) or str(vcd)])
            for role, flag in (
                ("scan_spec", "--scan-spec"),
                ("stil", "--stil"),
                ("scandef", "--scandef"),
                ("flog", "--flog"),
                ("liberty", "--liberty"),
                ("dialect_profile", "--dialect-profile"),
                ("tcd", "--tcd"),
            ):
                val = input_paths.get(role)
                if val:
                    parts.extend([flag, _abs(val) or str(val)])
            # golden_vcd is CLI-supported via --bundle only; keep hash, omit unsupported flag.

    if output_dir is not None:
        parts.extend(["--out-dir", _abs(output_dir) or str(output_dir)])
    if scenario_tag:
        parts.extend(["--tag", str(scenario_tag)])
    if mode and mode != "auto":
        parts.extend(["--mode", str(mode)])
    if verify_replay:
        parts.append("--verify-replay")
    if window_radius is not None:
        parts.extend(["--window-radius", str(int(window_radius))])
    if center_cycle is not None:
        parts.extend(["--center-cycle", str(int(center_cycle))])
    if cell_semantics_profile:
        parts.extend(["--cell-semantics-profile", str(cell_semantics_profile)])
    if not enable_on_demand_slicing:
        parts.append("--no-window-slice")
    return " ".join(parts)


def stamp_report_provenance(
    report: dict,
    *,
    policy: Optional[dict] = None,
    input_paths: Optional[Mapping[str, Optional[PathLike]]] = None,
    reproduce_command: Optional[str] = None,
) -> dict:
    pol = policy if policy is not None else load_runtime_policy()
    report_cfg = pol.get("report") or {}
    man = load_ruleset_manifest()
    prov = {
        "engine_semver": engine_semver(pol) if report_cfg.get("stamp_engine_version", True) else None,
        "runtime_policy_id": pol.get("policy_id"),
        "runtime_policy_schema_version": pol.get("schema_version"),
        "ruleset_id": man.get("ruleset_id"),
        "ruleset_version": ruleset_version() if report_cfg.get("stamp_ruleset_version", True) else None,
        "ruleset_hash": ruleset_hash() if report_cfg.get("stamp_ruleset_hash", True) else None,
    }
    if report_cfg.get("stamp_input_hashes", True):
        paths = dict(input_paths or {})
        # Allow callers to pre-place roles on the report.
        existing = report.get("diagnosis_input_paths")
        if isinstance(existing, dict):
            for k, v in existing.items():
                paths.setdefault(k, v)
        hashes = collect_input_hashes(paths)
        if hashes:
            prov["input_hashes"] = hashes
    if report_cfg.get("stamp_reproduce_command", True):
        cmd = reproduce_command or report.get("reproduce_command")
        if cmd:
            prov["reproduce_command"] = str(cmd)
    report["specproof_provenance"] = {k: v for k, v in prov.items() if v is not None}
    if "schema_version" not in report:
        report["schema_version"] = "1.0.0"
    return report


_REQUIRED_REPORT_FIELDS: List[str] = [
    "schema_version",
    "status",
    "evidence_status",
    "diagnosed_mode",
    "module",
    "failure_coordinates",
    "root_cause_summary",
    "evidence_verification",
    "remediation_actions",
]


def validate_report_required_fields(report: dict) -> Dict[str, object]:
    missing = [k for k in _REQUIRED_REPORT_FIELDS if k not in report]
    return {
        "ok": not missing,
        "missing_required_fields": missing,
        "checked": list(_REQUIRED_REPORT_FIELDS),
    }
