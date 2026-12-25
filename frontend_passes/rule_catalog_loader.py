"""
Layer 2: Modular Declarative Rule Catalog Loader & 5-Tier Provenance Tracker
(`frontend_passes/rule_catalog_loader.py`).

Implements the Layer-2 rule hierarchy and provenance architecture from
`docs/ATPG_ARCHITECTURE_RELIABILITY_UNIVERSALITY.md`:
  - Modular Rule Directories under `rules/`:
      * `rules/dialects/` (`failure_log_dialects.json`, `scan_report_dialects.json`)
      * `rules/cell_libraries/` (`generic_stdcells.json`, `sky130_stdcells.json`)
      * `rules/protocols/` (`scan_shift_capture.json`)
      * `rules/compression/` (`xor_edt_compactor.json`)
      * `rules/diagnostics/` (`dft_violation_signatures.json`)
      * `rules/remediation/` (`vendor_remediation_templates.json`)
  - Strict 5-Tier Precedence Order:
      `builtin (1) -> vendor (2) -> foundry (3) -> project (4) -> runtime (5)`
  - Tracks exact rule provenance (`rule_key -> {source_file, catalog_id, tier, version}`)
    and records override conflicts (`override_history`) so customer A's overrides never
    silently pollute customer B!
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Dict, List, Optional


PRECEDENCE_RANK = {
    "builtin": 1,
    "vendor": 2,
    "foundry": 3,
    "project": 4,
    "runtime": 5,
}


@dataclass
class RuleProvenanceEntry:
    rule_key: str
    active_catalog_id: str
    active_tier: str
    source_file: str
    schema_version: str = "1.0.0"
    overridden_sources: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "rule_key": self.rule_key,
            "active_catalog_id": self.active_catalog_id,
            "active_tier": self.active_tier,
            "source_file": self.source_file,
            "schema_version": self.schema_version,
            "overridden_sources": self.overridden_sources,
        }


@dataclass
class RuleProvenanceReport:
    precedence_order: List[str] = field(
        default_factory=lambda: ["builtin", "vendor", "foundry", "project", "runtime"]
    )
    loaded_catalogs: List[Dict[str, str]] = field(default_factory=list)
    rule_provenance: Dict[str, RuleProvenanceEntry] = field(default_factory=dict)
    override_conflicts: List[Dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "precedence_order": self.precedence_order,
            "loaded_catalogs": self.loaded_catalogs,
            "rule_provenance": {k: v.to_dict() for k, v in self.rule_provenance.items()},
            "override_conflicts": self.override_conflicts,
        }


class RuleCatalogLoader:
    """Loads and merges modular DFT/ATPG rule catalogs with 5-tier precedence & provenance."""

    @classmethod
    def load_merged_rules(
        cls,
        rules_root: Optional[Path] = None,
        project_override_paths: Optional[List[Path]] = None,
        runtime_override_dict: Optional[ dict ] = None,
    ) -> Tuple[dict, RuleProvenanceReport]:
        if rules_root is None:
            try:
                from rules import rules_dir

                rules_root = rules_dir()
            except Exception:
                rules_root = Path(__file__).resolve().parents[1] / "rules"

        prov = RuleProvenanceReport()
        candidate_files: List[Path] = []

        # 1. Legacy monolithic catalog (fallback / base builtin)
        legacy_path = rules_root / "dft_atpg_rules_catalog.json"
        if legacy_path.exists():
            candidate_files.append(legacy_path)

        # 2. Modular subdirectories
        for subdir in (
            "cell_libraries",
            "protocols",
            "compression",
            "dft_structures",
            "diagnostics",
            "remediation",
            "dialects",
        ):
            d_path = rules_root / subdir
            if d_path.exists():
                candidate_files.extend(sorted(d_path.glob("*.json")))

        if project_override_paths:
            for p in project_override_paths:
                if p and p.exists():
                    candidate_files.append(p)

        # Parse all JSON payloads and sort by 5-tier precedence rank
        loaded_items: List[tuple[int, str, Path, dict]] = []
        for f_path in candidate_files:
            try:
                data = json.loads(f_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            tier = data.get("precedence_tier", "builtin")
            if project_override_paths and f_path in project_override_paths and tier == "builtin":
                tier = "project"
            rank = PRECEDENCE_RANK.get(tier, 1)
            loaded_items.append((rank, tier, f_path, data))

        if runtime_override_dict:
            r_tier = runtime_override_dict.get("precedence_tier", "runtime")
            loaded_items.append(
                (PRECEDENCE_RANK.get(r_tier, 5), r_tier, Path("<runtime_override>"), runtime_override_dict)
            )

        loaded_items.sort(key=lambda x: x[0])

        merged: Dict[str, object] = {
            "schema_version": "1.0.0",
            "scan_cell_primitives": [],
            "lockup_latch_primitives": [],
            "combinational_cell_types": [],
            "rtl_scan_mux_inference": {},
            "dft_violation_signatures": {},
            "compression_architectures": {},
            "occ_profiles": {},
            "fabric_profiles": {},
        }

        for rank, tier, f_path, data in loaded_items:
            cat_id = data.get("catalog_id", f_path.stem)
            ver = data.get("schema_version", "1.0.0")
            rel_name = f_path.name if f_path.name != "<runtime_override>" else "<runtime_override>"
            prov.loaded_catalogs.append(
                {
                    "catalog_id": cat_id,
                    "tier": tier,
                    "source_file": rel_name,
                    "schema_version": ver,
                }
            )

            # Merge scan_cell_primitives by `family`
            for prim in data.get("scan_cell_primitives", []):
                fam = prim.get("family", "unnamed_family")
                rule_k = f"scan_cell_primitives.{fam}"
                cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                existing_list: List[dict] = merged["scan_cell_primitives"]  # type: ignore[assignment]
                replaced = False
                for idx, ex in enumerate(existing_list):
                    if ex.get("family") == fam:
                        existing_list[idx] = prim
                        replaced = True
                        break
                if not replaced:
                    existing_list.append(prim)

            # Merge lockup_latch_primitives by `family`
            for l_prim in data.get("lockup_latch_primitives", []):
                fam = l_prim.get("family", "unnamed_lockup")
                rule_k = f"lockup_latch_primitives.{fam}"
                cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                existing_l: List[dict] = merged["lockup_latch_primitives"]  # type: ignore[assignment]
                existing_l.append(l_prim)

            # Merge rtl_scan_mux_inference keys
            if "rtl_scan_mux_inference" in data and isinstance(data["rtl_scan_mux_inference"], dict):
                mux_dst: dict = merged["rtl_scan_mux_inference"]  # type: ignore[assignment]
                for k, v in data["rtl_scan_mux_inference"].items():
                    rule_k = f"rtl_scan_mux_inference.{k}"
                    cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                    mux_dst[k] = v

            # Merge dft_violation_signatures
            if "dft_violation_signatures" in data and isinstance(data["dft_violation_signatures"], dict):
                sig_dst: dict = merged["dft_violation_signatures"]  # type: ignore[assignment]
                for sig_id, sig_body in data["dft_violation_signatures"].items():
                    rule_k = f"dft_violation_signatures.{sig_id}"
                    cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                    cur_entry = sig_dst.setdefault(sig_id, {})
                    cur_entry.update(sig_body)

            # Merge remediation_templates into dft_violation_signatures for backward compatibility
            if "remediation_templates" in data and isinstance(data["remediation_templates"], dict):
                sig_dst = merged["dft_violation_signatures"]  # type: ignore[assignment]
                for sig_id, rem_body in data["remediation_templates"].items():
                    rule_k = f"remediation_templates.{sig_id}"
                    cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                    cur_entry = sig_dst.setdefault(sig_id, {})
                    cur_entry.update(rem_body)

            # Merge compression_architectures
            if "compression_architectures" in data and isinstance(data["compression_architectures"], dict):
                comp_dst: dict = merged["compression_architectures"]  # type: ignore[assignment]
                for c_id, c_body in data["compression_architectures"].items():
                    rule_k = f"compression_architectures.{c_id}"
                    cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                    comp_dst[c_id] = c_body

            # Merge occ_profiles (On-Chip Clock Controller profiles)
            if "occ_profiles" in data and isinstance(data["occ_profiles"], dict):
                occ_dst: dict = merged["occ_profiles"]  # type: ignore[assignment]
                for o_id, o_body in data["occ_profiles"].items():
                    rule_k = f"occ_profiles.{o_id}"
                    cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                    cur_o = occ_dst.setdefault(o_id, {})
                    if isinstance(o_body, dict):
                        cur_o.update(o_body)

            # Merge fabric_profiles (SSN / IEEE 1500 / IEEE 1687 IJTAG transport profiles)
            if "fabric_profiles" in data and isinstance(data["fabric_profiles"], dict):
                fab_dst: dict = merged["fabric_profiles"]  # type: ignore[assignment]
                for f_id, f_body in data["fabric_profiles"].items():
                    rule_k = f"fabric_profiles.{f_id}"
                    cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)
                    cur_f = fab_dst.setdefault(f_id, {})
                    if isinstance(f_body, dict):
                        cur_f.update(f_body)

            # Merge combinational_cell_types (Liberty compile / inventory noise filter)
            if "combinational_cell_types" in data and isinstance(
                data["combinational_cell_types"], list
            ):
                combo_dst: List[str] = merged["combinational_cell_types"]  # type: ignore[assignment]
                seen = set(combo_dst)
                for t in data["combinational_cell_types"]:
                    if not isinstance(t, str) or not t or t in seen:
                        continue
                    seen.add(t)
                    combo_dst.append(t)
                rule_k = "combinational_cell_types"
                cls._record_provenance(prov, rule_k, cat_id, tier, rel_name, ver)

        merged["__provenance__"] = prov.to_dict()
        return merged, prov

    @staticmethod
    def _record_provenance(
        prov: RuleProvenanceReport,
        rule_k: str,
        cat_id: str,
        tier: str,
        rel_name: str,
        ver: str,
    ) -> None:
        if rule_k in prov.rule_provenance:
            prev = prov.rule_provenance[rule_k]
            if prev.active_catalog_id != cat_id:
                prev.overridden_sources.append(f"{prev.active_catalog_id}({prev.active_tier}:{prev.source_file})")
                if prev.active_tier == tier:
                    prov.override_conflicts.append(
                        {
                            "rule_key": rule_k,
                            "tier": tier,
                            "previous_source": f"{prev.active_catalog_id} ({prev.source_file})",
                            "overriding_source": f"{cat_id} ({rel_name})",
                        }
                    )
            prev.active_catalog_id = cat_id
            prev.active_tier = tier
            prev.source_file = rel_name
            prev.schema_version = ver
        else:
            prov.rule_provenance[rule_k] = RuleProvenanceEntry(
                rule_key=rule_k,
                active_catalog_id=cat_id,
                active_tier=tier,
                source_file=rel_name,
                schema_version=ver,
            )
