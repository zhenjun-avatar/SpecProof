"""
Phase 2 Versioned ATPG Project Manifest Loader, Provenance Tracker & Coordinate Remapper
(`frontend_passes/project_manifest_loader.py`).

Implements the Phase 2 portability contract (`docs/ATPG_PRODUCTION_GENERALIZATION_PLAN.md` lines 189-193):
  1. Loads and validates a versioned project manifest (`specs/atpg_project_manifest.schema.json`) covering:
     - `netlist` (Verilog / SystemVerilog / `.f` filelist)
     - `library` (Liberty `.lib` + declarative `cell_semantics_profile`)
     - `timebase` (`time_unit`, `time_precision`, `shift_clock`, `clock_active_edge`)
     - `chain_direction` (`"SI_TO_SO"` vs `"SO_TO_SI"`)
     - `patterns` (STIL `.spf`, ScanDEF `.def`, `.tcd`, or `scan_spec_json`)
     - `sampling_points` (`shift_sample_edge`, `strobe_offset_ns`, `tb_hierarchy_prefix`)
     - `log_dialect` (`failure_log_path`, custom `dialect_profile_path`, `profile_id`)
     - `waveform` (`vcd_path`, `fsdb_path`, `golden_vcd_path`)
     - `simulator` (`tool`, `zero_delay_mode`)
     - `resource_budgets` (`solver_timeout_ms`, `wall_timeout_ms`, `peak_memory_mb`, `replay_timeout_s`, `max_solutions`, `window_radius`, `enable_on_demand_slicing`)
  2. Tracks adapter input provenance (`InputProvenanceRecord` with SHA256 digest, existence, and role)
     and identifies missing critical inputs (`missing_critical_inputs`) for mandatory proof downgrade.
  3. Remaps diagnosed failure coordinates, violated nets, and causal paths back to canonical reference
     coordinates (`remap_report_to_canonical_coordinates`) so isomorphic changes to hierarchy, signal names,
     failure-log column order, or testbench organization produce identical canonical diagnosis outputs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class InputProvenanceRecord:
    role: str
    path: str
    exists: bool
    critical: bool
    sha256: str = ""
    size_bytes: int = 0

    def to_dict(self) -> dict:
        return {
            "role": self.role,
            "path": self.path,
            "exists": self.exists,
            "critical": self.critical,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


@dataclass
class ATPGProjectManifest:
    schema_version: str
    project_id: str
    manifest_dir: Path
    netlist_path: Optional[Path] = None
    top_module: str = ""
    liberty_path: Optional[Path] = None
    cell_semantics_profile: str = "generic_foundry_v1"
    cell_semantics_catalog_path: Optional[Path] = None
    time_unit: str = "1ns"
    time_precision: str = "1ps"
    shift_clock: str = ""
    capture_clock: str = ""
    clock_active_edge: str = "posedge"
    shift_clock_period_ns: float = 10.0
    chain_direction: str = "SI_TO_SO"
    stil_path: Optional[Path] = None
    scandef_path: Optional[Path] = None
    tcd_report_path: Optional[Path] = None
    scan_spec_json: Optional[Path] = None
    shift_sample_edge: str = "posedge"
    strobe_offset_ns: float = 9.0
    tb_hierarchy_prefix: str = "tb.dut"
    failure_log_path: Optional[Path] = None
    dialect_profile_path: Optional[Path] = None
    dialect_profile_id: str = ""
    vcd_path: Optional[Path] = None
    fsdb_path: Optional[Path] = None
    golden_vcd_path: Optional[Path] = None
    simulator_tool: str = "iverilog"
    zero_delay_mode: bool = True
    tb_path: Optional[Path] = None
    expected_result_version: str = ""
    solver_timeout_ms: Optional[int] = 5000
    wall_timeout_ms: Optional[int] = None
    peak_memory_mb: Optional[float] = None
    replay_timeout_s: Optional[int] = None
    max_solutions: int = 12
    window_radius: int = 8
    enable_on_demand_slicing: bool = True
    portable_scope: Dict[str, bool] = field(
        default_factory=lambda: {
            "single_clock": True,
            "non_compressed": True,
            "zero_delay_shift": True,
            "covers_reset_and_se": True,
        }
    )
    signal_to_canonical: Dict[str, str] = field(default_factory=dict)
    hier_prefix_to_canonical: Dict[str, str] = field(default_factory=dict)
    chain_to_canonical: Dict[str, str] = field(default_factory=dict)
    provenance_records: List[InputProvenanceRecord] = field(default_factory=list)
    missing_critical_inputs: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "netlist_path": str(self.netlist_path) if self.netlist_path else "",
            "top_module": self.top_module,
            "library": {
                "liberty_path": str(self.liberty_path) if self.liberty_path else "",
                "cell_semantics_profile": self.cell_semantics_profile,
                "cell_semantics_catalog_path": (
                    str(self.cell_semantics_catalog_path) if self.cell_semantics_catalog_path else ""
                ),
            },
            "timebase": {
                "time_unit": self.time_unit,
                "time_precision": self.time_precision,
                "shift_clock": self.shift_clock,
                "capture_clock": self.capture_clock,
                "clock_active_edge": self.clock_active_edge,
                "shift_clock_period_ns": self.shift_clock_period_ns,
            },
            "chain_direction": self.chain_direction,
            "sampling_points": {
                "shift_sample_edge": self.shift_sample_edge,
                "strobe_offset_ns": self.strobe_offset_ns,
                "tb_hierarchy_prefix": self.tb_hierarchy_prefix,
            },
            "simulator": {
                "tool": self.simulator_tool,
                "zero_delay_mode": self.zero_delay_mode,
                "tb_path": str(self.tb_path) if self.tb_path else "",
                "expected_result_version": self.expected_result_version,
            },
            "resource_budgets": {
                "solver_timeout_ms": self.solver_timeout_ms,
                "wall_timeout_ms": self.wall_timeout_ms,
                "peak_memory_mb": self.peak_memory_mb,
                "replay_timeout_s": self.replay_timeout_s,
                "max_solutions": self.max_solutions,
                "window_radius": self.window_radius,
                "enable_on_demand_slicing": self.enable_on_demand_slicing,
            },
            "portable_scope": dict(self.portable_scope),
            "input_provenance": [r.to_dict() for r in self.provenance_records],
            "missing_critical_inputs": list(self.missing_critical_inputs),
        }


class ProjectManifestLoader:
    """Loads versioned ATPG project manifests, records provenance, and remaps canonical coordinates."""

    @staticmethod
    def _resolve_optional_path(base_dir: Path, raw: Optional[str]) -> Optional[Path]:
        if not raw or not str(raw).strip():
            return None
        p = Path(str(raw).strip())
        if not p.is_absolute():
            p = (base_dir / p).resolve()
        return p

    @staticmethod
    def _build_provenance(role: str, path: Optional[Path], critical: bool) -> InputProvenanceRecord:
        if path is None:
            return InputProvenanceRecord(role=role, path="", exists=False, critical=critical)
        exists = path.exists() and path.is_file()
        sha = ""
        size = 0
        if exists:
            data = path.read_bytes()
            sha = hashlib.sha256(data).hexdigest()[:16]
            size = len(data)
        return InputProvenanceRecord(
            role=role,
            path=str(path),
            exists=exists,
            critical=critical,
            sha256=sha,
            size_bytes=size,
        )

    @classmethod
    def load_manifest(cls, manifest_path: Path) -> ATPGProjectManifest:
        raw_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return cls.from_dict(raw_data, base_dir=manifest_path.resolve().parent)

    @classmethod
    def from_dict(cls, data: dict, base_dir: Path) -> ATPGProjectManifest:
        net_sec = data.get("netlist", {}) or {}
        lib_sec = data.get("library", {}) or {}
        tb_sec = data.get("timebase", {}) or {}
        pat_sec = data.get("patterns", {}) or {}
        samp_sec = data.get("sampling_points", {}) or {}
        log_sec = data.get("log_dialect", {}) or {}
        wav_sec = data.get("waveform", {}) or {}
        sim_sec = data.get("simulator", {}) or {}
        bud_sec = data.get("resource_budgets", {}) or {}
        remap_sec = data.get("coordinate_remapping", {}) or {}

        netlist_path = cls._resolve_optional_path(base_dir, net_sec.get("path"))
        liberty_path = cls._resolve_optional_path(base_dir, lib_sec.get("liberty_path"))
        cat_path = cls._resolve_optional_path(base_dir, lib_sec.get("cell_semantics_catalog_path"))
        stil_path = cls._resolve_optional_path(base_dir, pat_sec.get("stil_path"))
        scandef_path = cls._resolve_optional_path(base_dir, pat_sec.get("scandef_path"))
        tcd_path = cls._resolve_optional_path(base_dir, pat_sec.get("tcd_report_path"))
        spec_json = cls._resolve_optional_path(base_dir, pat_sec.get("scan_spec_json"))
        flog_path = cls._resolve_optional_path(base_dir, log_sec.get("failure_log_path"))
        dialect_path = cls._resolve_optional_path(base_dir, log_sec.get("dialect_profile_path"))
        vcd_path = cls._resolve_optional_path(base_dir, wav_sec.get("vcd_path"))
        fsdb_path = cls._resolve_optional_path(base_dir, wav_sec.get("fsdb_path"))
        golden_vcd = cls._resolve_optional_path(base_dir, wav_sec.get("golden_vcd_path"))

        clk_edge = str(
            tb_sec.get("clock_active_edge", samp_sec.get("shift_sample_edge", "posedge"))
        ).lower()
        if clk_edge not in ("posedge", "negedge", "both"):
            clk_edge = "posedge"

        manifest = ATPGProjectManifest(
            schema_version=str(data.get("schema_version", "2.0.0")),
            project_id=str(data.get("project_id", "atpg_project")),
            manifest_dir=base_dir,
            netlist_path=netlist_path,
            top_module=str(net_sec.get("top_module", "")),
            liberty_path=liberty_path,
            cell_semantics_profile=str(lib_sec.get("cell_semantics_profile", "generic_foundry_v1")),
            cell_semantics_catalog_path=cat_path,
            time_unit=str(tb_sec.get("time_unit", "1ns")),
            time_precision=str(tb_sec.get("time_precision", "1ps")),
            shift_clock=str(tb_sec.get("shift_clock", "")),
            capture_clock=str(tb_sec.get("capture_clock", tb_sec.get("shift_clock", ""))),
            clock_active_edge=clk_edge,
            shift_clock_period_ns=float(tb_sec.get("shift_clock_period_ns", 10.0)),
            chain_direction=str(data.get("chain_direction", "SI_TO_SO")).upper(),
            stil_path=stil_path,
            scandef_path=scandef_path,
            tcd_report_path=tcd_path,
            scan_spec_json=spec_json,
            shift_sample_edge=str(samp_sec.get("shift_sample_edge", clk_edge)).lower(),
            strobe_offset_ns=float(samp_sec.get("strobe_offset_ns", 9.0)),
            tb_hierarchy_prefix=str(samp_sec.get("tb_hierarchy_prefix", "tb.dut")),
            failure_log_path=flog_path,
            dialect_profile_path=dialect_path,
            dialect_profile_id=str(log_sec.get("profile_id", "")),
            vcd_path=vcd_path,
            fsdb_path=fsdb_path,
            golden_vcd_path=golden_vcd,
            simulator_tool=str(sim_sec.get("tool", "iverilog")),
            zero_delay_mode=bool(sim_sec.get("zero_delay_mode", True)),
            tb_path=cls._resolve_optional_path(
                base_dir, sim_sec.get("tb_path") or pat_sec.get("tb_path")
            ),
            expected_result_version=str(sim_sec.get("expected_result_version") or ""),
            solver_timeout_ms=(
                int(bud_sec["solver_timeout_ms"])
                if bud_sec.get("solver_timeout_ms") is not None
                else None
            ),
            wall_timeout_ms=(
                int(bud_sec["wall_timeout_ms"])
                if bud_sec.get("wall_timeout_ms") is not None
                else None
            ),
            peak_memory_mb=(
                float(bud_sec["peak_memory_mb"])
                if bud_sec.get("peak_memory_mb") is not None
                else None
            ),
            replay_timeout_s=(
                int(bud_sec["replay_timeout_s"])
                if bud_sec.get("replay_timeout_s") is not None
                else None
            ),
            max_solutions=int(bud_sec.get("max_solutions", 12)),
            window_radius=int(bud_sec.get("window_radius", 8)),
            enable_on_demand_slicing=bool(bud_sec.get("enable_on_demand_slicing", True)),
            portable_scope=dict(
                data.get(
                    "portable_scope",
                    {
                        "single_clock": True,
                        "non_compressed": True,
                        "zero_delay_shift": True,
                        "covers_reset_and_se": True,
                    },
                )
            ),
            signal_to_canonical={
                str(k): str(v) for k, v in (remap_sec.get("signal_to_canonical") or {}).items()
            },
            hier_prefix_to_canonical={
                str(k): str(v) for k, v in (remap_sec.get("hier_prefix_to_canonical") or {}).items()
            },
            chain_to_canonical={
                str(k): str(v) for k, v in (remap_sec.get("chain_to_canonical") or {}).items()
            },
        )

        # Build provenance records and detect missing critical inputs
        prov_specs = [
            ("netlist", netlist_path, True),
            ("waveform_vcd", vcd_path, True),
            ("stil_pattern", stil_path, stil_path is not None),
            ("scandef", scandef_path, scandef_path is not None),
            ("tcd_report", tcd_path, tcd_path is not None),
            ("scan_spec_json", spec_json, spec_json is not None),
            ("liberty_library", liberty_path, liberty_path is not None),
            ("failure_log", flog_path, flog_path is not None),
            ("dialect_profile", dialect_path, dialect_path is not None),
        ]
        has_any_pattern_source = any(
            p is not None and p.exists()
            for p in (stil_path, scandef_path, tcd_path, spec_json)
        )
        for role, p_obj, is_crit in prov_specs:
            if p_obj is None and not is_crit:
                continue
            rec = cls._build_provenance(role, p_obj, critical=is_crit)
            manifest.provenance_records.append(rec)
            if is_crit and not rec.exists:
                manifest.missing_critical_inputs.append(f"{role}:{p_obj or '<UNSPECIFIED>'}")

        if not has_any_pattern_source:
            manifest.missing_critical_inputs.append("patterns:<NO_VALID_PATTERN_OR_SPEC_SOURCE>")

        return manifest

    @classmethod
    def remap_report_to_canonical_coordinates(
        cls,
        report: dict,
        manifest: ATPGProjectManifest,
    ) -> dict:
        """
        Maps failure coordinates, violated nets, and prime implicants back to canonical reference
        coordinates using `manifest.signal_to_canonical`, `manifest.hier_prefix_to_canonical`, and
        `manifest.chain_to_canonical`.
        """
        sig_map = manifest.signal_to_canonical
        hier_map = manifest.hier_prefix_to_canonical
        chain_map = manifest.chain_to_canonical

        def map_sig(s: str) -> str:
            if not s:
                return s
            if s in sig_map:
                return sig_map[s]
            for src_p, dst_p in sorted(hier_map.items(), key=lambda kv: -len(kv[0])):
                if s.startswith(src_p):
                    cand = dst_p + s[len(src_p) :]
                    return sig_map.get(cand, cand)
            return s

        def map_hier(h: str) -> str:
            if not h:
                return h
            for src_p, dst_p in sorted(hier_map.items(), key=lambda kv: -len(kv[0])):
                if h.startswith(src_p):
                    h = dst_p + h[len(src_p) :]
                    break
            parts = h.split("/")
            if parts and parts[-1] in sig_map:
                parts[-1] = sig_map[parts[-1]]
            return "/".join(parts)

        fc = report.get("failure_coordinates", {}) or {}
        sba = report.get("shift_broken_analysis", {}) or {}

        raw_chain = str(fc.get("chain_id", ""))
        raw_cell_sig = str(fc.get("broken_cell_rtl_signal", ""))
        raw_hier = str(fc.get("broken_cell_hier_path", ""))
        raw_v_net = str(sba.get("violated_net", ""))
        raw_pi = sba.get("sat_prime_implicant", {}) or {}

        canonical_coords = {
            "phase": fc.get("phase", ""),
            "pattern_id": fc.get("pattern_id", ""),
            "chain_id": chain_map.get(raw_chain, raw_chain),
            "first_fail_cycle": fc.get("first_fail_cycle", -1),
            "broken_cell_index": fc.get("broken_cell_index", -1),
            "broken_cell_rtl_signal": map_sig(raw_cell_sig),
            "broken_cell_hier_path": map_hier(raw_hier),
            "violated_pin_type": sba.get("violated_pin_type", ""),
            "violated_net": map_sig(raw_v_net),
            "sat_prime_implicant": {map_sig(str(k)): v for k, v in raw_pi.items()},
        }
        report["canonical_remapped_coordinates"] = canonical_coords
        return report
