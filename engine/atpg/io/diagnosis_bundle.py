"""
M1 diagnosis input bundle: single JSON describing all diagnose inputs + hashes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


def _file_sha256(path: Optional[Path]) -> Optional[str]:
    if path is None or not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class DiagnosisBundle:
    """Resolved paths for `ATPGController.run_atpg_diagnosis`."""

    rtl_or_filelist: Path
    vcd_path: Path
    fsdb_path: Optional[Path] = None
    scan_spec: Optional[Path] = None
    stil: Optional[Path] = None
    wgl: Optional[Path] = None
    scandef: Optional[Path] = None
    tcd: Optional[Path] = None
    flog: Optional[Path] = None
    sdf: Optional[Path] = None
    liberty: Optional[Path] = None
    dialect_profile: Optional[Path] = None
    golden_vcd: Optional[Path] = None
    tb: Optional[Path] = None
    tb_hierarchy_prefix: str = ""
    cell_semantics_profile: Optional[str] = None
    cell_semantics_catalog_path: Optional[Path] = None
    mode: str = "auto"
    verify_replay: bool = False
    bundle_id: str = ""
    source_hashes: Dict[str, str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.source_hashes is None:
            self.source_hashes = {}


def load_diagnosis_bundle(bundle_path: Path, *, base_dir: Optional[Path] = None) -> DiagnosisBundle:
    """
    Load `specs/diagnosis_input_bundle.schema.json`-shaped JSON.

    Relative paths resolve against `base_dir` (bundle parent by default).
    """
    path = Path(bundle_path).resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"bundle must be a JSON object: {path}")
    base = Path(base_dir) if base_dir else path.parent

    def _p(key: str, *, required: bool = False) -> Optional[Path]:
        raw = data.get(key)
        if raw is None or raw == "":
            if required:
                raise ValueError(f"bundle missing required field: {key}")
            return None
        p = Path(str(raw))
        if not p.is_absolute():
            p = (base / p).resolve()
        return p

    rtl = _p("rtl", required=False) or _p("filelist", required=False)
    if rtl is None:
        raise ValueError("bundle requires rtl or filelist")
    vcd = _p("vcd", required=False)
    fsdb = _p("fsdb", required=False)
    fst = _p("fst", required=False)
    if vcd is None and fsdb is None and fst is None:
        raise ValueError("bundle missing required field: vcd (or fst / fsdb)")
    eff_vcd = vcd if vcd is not None else (fst if fst is not None else fsdb)
    assert eff_vcd is not None

    fields = {
        "rtl_or_filelist": rtl,
        "vcd_path": eff_vcd,
        "fsdb_path": fsdb,
        "scan_spec": _p("scan_spec"),
        "stil": _p("stil"),
        "wgl": _p("wgl"),
        "scandef": _p("scandef"),
        "tcd": _p("tcd"),
        "flog": _p("flog"),
        "sdf": _p("sdf"),
        "liberty": _p("liberty"),
        "dialect_profile": _p("dialect_profile"),
        "golden_vcd": _p("golden_vcd"),
        "tb": _p("tb"),
        "cell_semantics_catalog_path": _p("cell_semantics_catalog_path"),
    }
    hashes: Dict[str, str] = {}
    declared = data.get("source_hashes") or {}
    for name, fpath in fields.items():
        if fpath is None:
            continue
        digest = _file_sha256(fpath)
        if digest:
            hashes[name] = digest
            expected = declared.get(name)
            if expected and str(expected) != digest:
                raise ValueError(
                    f"bundle source_hashes mismatch for {name}: "
                    f"declared={expected} actual={digest}"
                )

    return DiagnosisBundle(
        rtl_or_filelist=rtl,
        vcd_path=eff_vcd,
        fsdb_path=fsdb,
        scan_spec=fields["scan_spec"],
        stil=fields["stil"],
        wgl=fields["wgl"],
        scandef=fields["scandef"],
        tcd=fields["tcd"],
        flog=fields["flog"],
        sdf=fields["sdf"],
        liberty=fields["liberty"],
        dialect_profile=fields["dialect_profile"],
        golden_vcd=fields["golden_vcd"],
        tb=fields["tb"],
        tb_hierarchy_prefix=str(data.get("tb_hierarchy_prefix") or ""),
        cell_semantics_profile=(
            str(data["cell_semantics_profile"])
            if data.get("cell_semantics_profile")
            else None
        ),
        cell_semantics_catalog_path=fields["cell_semantics_catalog_path"],
        mode=str(data.get("mode") or "auto"),
        verify_replay=bool(data.get("verify_replay", False)),
        bundle_id=str(data.get("bundle_id") or path.stem),
        source_hashes=hashes,
    )
