"""
Step 3: Four-type acceptance contract evaluator.

Reads declarative policy + on-disk artifacts. Never uses handwritten matrix
`note` fields to decide PASS/FAIL. Emits per-target success-type reports.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple


SUCCESS_TYPE_IDS = (
    "S1_TOOL_EXEC",
    "S2_DATA_GEN",
    "S3_GATE_COMPARE",
    "S4_ROOT_CAUSE",
)

# Cross-IP: "SCENARIO u0_clean mismatches=0"
# Case16:   "SCENARIO u0_clean patterns=32 mismatches=0"
_SCENARIO_RE = re.compile(
    r"SCENARIO\s+\S+(?:\s+patterns=\d+)?\s+mismatches=(\d+)",
    re.I,
)
_BUILTIN_ALT_RE = re.compile(
    r"def\s+pattern_bit|pattern_bit\s*\(|\(i\s*\*\s*3\s*\+\s*1\)\s*&\s*1",
    re.I,
)


@dataclass
class SuccessTypeResult:
    status: str  # PASS | FAIL | UNKNOWN | SKIPPED
    detail: str
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "detail": self.detail,
            "evidence": dict(self.evidence),
        }


@dataclass
class TargetContractReport:
    schema_version: str
    target_id: str
    artifact_root: str
    policy_id: str
    success_types: Dict[str, SuccessTypeResult]
    bars: dict
    warnings: List[str]
    evidence_summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "target_id": self.target_id,
            "artifact_root": self.artifact_root,
            "policy_id": self.policy_id,
            "success_types": {k: v.to_dict() for k, v in self.success_types.items()},
            "bars": dict(self.bars),
            "warnings": list(self.warnings),
            "evidence_summary": dict(self.evidence_summary),
        }


class AcceptanceContractEvaluator:
    """Deterministic evaluator: policy + artifacts → four success types."""

    def __init__(self, policy: dict, *, root: Path) -> None:
        self.policy = policy
        self.root = Path(root)
        self.policy_id = str(policy.get("policy_id") or "unnamed")

    @classmethod
    def from_paths(
        cls,
        policy_path: Path,
        *,
        root: Path,
    ) -> "AcceptanceContractEvaluator":
        policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        return cls(policy, root=root)

    def artifact_root_for(self, target_id: str, catalog_entry: Optional[dict] = None) -> Path:
        templates = self.policy.get("artifact_root_templates") or {}
        if catalog_entry and catalog_entry.get("artifacts"):
            rel = str(catalog_entry["artifacts"]).replace("\\", "/")
            return self.root / rel
        if target_id in templates:
            rel = str(templates[target_id]).format(ip=target_id)
            return self.root / rel
        default = str(templates.get("default") or "artifacts/cross_ip_{ip}_out")
        return self.root / default.format(ip=target_id)

    def evaluate_target(
        self,
        target_id: str,
        *,
        catalog_entry: Optional[dict] = None,
        artifact_root: Optional[Path] = None,
    ) -> TargetContractReport:
        art = Path(artifact_root) if artifact_root else self.artifact_root_for(
            target_id, catalog_entry
        )
        facts = self._collect_facts(target_id, art)
        warnings = self._emit_warnings(target_id, facts)
        s1 = self._eval_s1(facts)
        s2 = self._eval_s2(target_id, art, facts)
        s3 = self._eval_s3(target_id, facts, warnings)
        s4 = self._eval_s4(target_id, art, facts)
        types = {
            "S1_TOOL_EXEC": s1,
            "S2_DATA_GEN": s2,
            "S3_GATE_COMPARE": s3,
            "S4_ROOT_CAUSE": s4,
        }
        bars_cfg = self.policy.get("bars") or {}
        gate_req = list(bars_cfg.get("gate_bar_requires") or SUCCESS_TYPE_IDS[:3])
        full_req = list(bars_cfg.get("full_bar_requires") or SUCCESS_TYPE_IDS)
        gate_bar = all(types[k].status == "PASS" for k in gate_req if k in types)
        full_bar = all(types[k].status == "PASS" for k in full_req if k in types)
        return TargetContractReport(
            schema_version="1.0.0",
            target_id=target_id,
            artifact_root=str(art).replace("\\", "/"),
            policy_id=self.policy_id,
            success_types=types,
            bars={"gate_bar": gate_bar, "full_bar": full_bar},
            warnings=warnings,
            evidence_summary=facts,
        )

    def evaluate_matrix_row(
        self,
        row_id: str,
        *,
        targets: Sequence[str],
        catalog_by_id: Optional[Dict[str, dict]] = None,
    ) -> dict:
        """Roll up per-target contracts into a matrix row (no note-based status)."""
        row_policy = (self.policy.get("matrix_rows") or {}).get(row_id) or {}
        progress_bar = str(row_policy.get("ip_progress_bar") or "gate_bar")
        pass_bar = str(row_policy.get("row_pass_bar") or "full_bar")
        catalog_by_id = catalog_by_id or {}

        reports: List[TargetContractReport] = []
        for tid in targets:
            reports.append(
                self.evaluate_target(tid, catalog_entry=catalog_by_id.get(tid))
            )

        progress = [r for r in reports if r.bars.get(progress_bar)]
        full = [r for r in reports if r.bars.get(pass_bar)]
        missing_progress = [r.target_id for r in reports if not r.bars.get(progress_bar)]
        missing_full = [r.target_id for r in reports if not r.bars.get(pass_bar)]

        if targets and len(full) == len(targets):
            status = "PASS"
            detail = (
                f"All {row_id} targets meet {pass_bar} "
                f"(S1–S4 separated): {[r.target_id for r in full]}"
            )
        elif progress:
            status = "PARTIAL"
            detail = (
                f"{progress_bar} PASS={ [r.target_id for r in progress] }; "
                f"still need {pass_bar} for {missing_full}. "
                f"Handwritten catalog notes are ignored."
            )
        elif any(r.success_types["S2_DATA_GEN"].status == "PASS" for r in reports) or any(
            r.evidence_summary.get("rtl_or_sources_hint") for r in reports
        ):
            status = "SCAFFOLD"
            detail = (
                f"Sources/partial data present; {progress_bar} not met for "
                f"{missing_progress}."
            )
        elif any(r.artifact_root and Path(r.artifact_root).exists() for r in reports):
            status = "SCAFFOLD"
            detail = f"Artifact roots exist but required evidence incomplete: {missing_progress}"
        else:
            status = "BLOCKED"
            detail = f"No usable artifacts for {row_id} targets: {list(targets)}"

        blockers: List[str] = []
        for r in reports:
            if r.bars.get(pass_bar):
                continue
            tips = []
            for sid, st in r.success_types.items():
                if st.status != "PASS":
                    tips.append(f"{sid}={st.status}")
            if r.warnings:
                tips.extend(r.warnings[:3])
            blockers.append(f"{r.target_id}: " + ", ".join(tips[:6]))

        return {
            "id": row_id,
            "status": status,
            "detail": detail,
            "blockers": blockers,
            "metrics": {
                "policy_id": self.policy_id,
                "progress_bar": progress_bar,
                "pass_bar": pass_bar,
                "targets": [r.to_dict() for r in reports],
                "progress_pass": [r.target_id for r in progress],
                "full_pass": [r.target_id for r in full],
            },
        }

    def write_target_report(self, report: TargetContractReport, out_dir: Path) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{report.target_id}_success_types.json"
        path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
        return path

    # ------------------------------------------------------------------
    # Fact collection
    # ------------------------------------------------------------------
    def _collect_facts(self, target_id: str, art: Path) -> dict:
        dft = art / "dft"
        sim = art / "sim"
        atpg = art / "atpg"
        clean = dft / f"{target_id}_scan_clean.v"
        # Case16 UART uses uart_scan_clean.v under case16 root — target_id uart.
        if not clean.exists() and target_id == "uart":
            clean = dft / "uart_scan_clean.v"
        scandef = dft / f"{target_id}_scan.scandef"
        if not scandef.exists() and target_id == "uart":
            scandef = dft / "uart_scan.scandef"

        u0_log = sim / "u0_clean.log"
        u0_text = self._read_text(u0_log)
        scenario_m = _SCENARIO_RE.search(u0_text) if u0_text else None
        mismatches = int(scenario_m.group(1)) if scenario_m else None

        pf_path = dft / "preflight_report.json"
        pf = self._load_json(pf_path)
        pf_status = (pf or {}).get("preflight_status") if pf else None

        tb_path = sim / "tb_u0_clean.sv"
        tb_text = self._read_text(tb_path) if tb_path.exists() else ""
        quaigh = (atpg / "patterns.json").exists() or bool(list(atpg.glob("quaigh*.log"))) if atpg.exists() else False
        builtin_alt = bool(tb_text and _BUILTIN_ALT_RE.search(tb_text))

        diag_hits = self._find_diagnosis_reports(art)
        best_diag = self._best_diagnosis(diag_hits)

        return {
            "artifact_root_exists": art.exists(),
            "scan_clean_exists": clean.exists(),
            "scan_clean_path": str(clean).replace("\\", "/") if clean.exists() else None,
            "scan_spec_exists": (dft / "atpg_scan_spec.json").exists(),
            "scandef_exists": scandef.exists(),
            "scan_chain_exists": (dft / "scan_chain.json").exists(),
            "u0_log_exists": u0_log.exists(),
            "u0_compile_log_exists": (sim / "u0_compile.log").exists(),
            "u0_log_has_scenario": scenario_m is not None,
            "u0_mismatches": mismatches,
            "preflight_status": pf_status,
            "preflight_path": str(pf_path).replace("\\", "/") if pf_path.exists() else None,
            "quaigh_patterns_present": quaigh,
            "u0_tb_builtin_alternating": builtin_alt,
            "diagnosis_reports": [str(p).replace("\\", "/") for p in diag_hits[:8]],
            "best_diagnosis": best_diag,
        }

    def _emit_warnings(self, target_id: str, facts: dict) -> List[str]:
        out: List[str] = []
        warn_cfg = self.policy.get("warnings") or {}
        if facts.get("quaigh_patterns_present") and facts.get("u0_tb_builtin_alternating"):
            if "PATTERN_SOURCE_DIVERGENT" in warn_cfg:
                out.append("PATTERN_SOURCE_DIVERGENT")
        if facts.get("preflight_status") == "PREFLIGHT_FAIL":
            if "PREFLIGHT_FAIL" in warn_cfg:
                out.append("PREFLIGHT_FAIL")
        if facts.get("preflight_path") is None and facts.get("scan_spec_exists"):
            if "PREFLIGHT_MISSING" in warn_cfg:
                out.append("PREFLIGHT_MISSING")
        if facts.get("u0_log_exists") and not facts.get("u0_log_has_scenario"):
            if "SCENARIO_INCOMPLETE" in warn_cfg:
                out.append("SCENARIO_INCOMPLETE")
        return out

    def _eval_s1(self, facts: dict) -> SuccessTypeResult:
        if facts.get("u0_log_has_scenario"):
            return SuccessTypeResult(
                "PASS",
                "U0 log contains finished SCENARIO line.",
                {
                    "u0_mismatches": facts.get("u0_mismatches"),
                    "compile_log": facts.get("u0_compile_log_exists"),
                },
            )
        if facts.get("u0_log_exists"):
            return SuccessTypeResult(
                "FAIL",
                "U0 log exists but SCENARIO line missing — tool/script complete is not success.",
                {"warning": "SCENARIO_INCOMPLETE"},
            )
        if facts.get("u0_compile_log_exists"):
            return SuccessTypeResult(
                "FAIL",
                "Compile log present but no U0 SCENARIO record.",
                {},
            )
        return SuccessTypeResult("SKIPPED", "No U0 execution artifacts.", {})

    def _eval_s2(self, target_id: str, art: Path, facts: dict) -> SuccessTypeResult:
        req = list(
            ((self.policy.get("success_types") or {}).get("S2_DATA_GEN") or {}).get(
                "required_relative_paths"
            )
            or []
        )
        missing: List[str] = []
        present: List[str] = []
        for rel in req:
            path = art / rel.format(ip=target_id)
            # uart Case16 filename already handled in facts for clean/scandef
            if not path.exists() and target_id == "uart":
                alt = {
                    f"dft/{target_id}_scan_clean.v": art / "dft" / "uart_scan_clean.v",
                    f"dft/{target_id}_scan.scandef": art / "dft" / "uart_scan.scandef",
                }.get(rel.format(ip=target_id))
                if alt is not None and alt.exists():
                    present.append(rel)
                    continue
            if path.exists():
                present.append(rel)
            else:
                missing.append(rel)
        if not missing and req:
            return SuccessTypeResult(
                "PASS",
                f"All {len(present)} required data artifacts present.",
                {"present": present, "quaigh_patterns_present": facts.get("quaigh_patterns_present")},
            )
        if present:
            return SuccessTypeResult(
                "FAIL",
                f"Partial data artifacts; missing={missing}",
                {"present": present, "missing": missing},
            )
        if facts.get("artifact_root_exists"):
            return SuccessTypeResult("FAIL", "Artifact root exists but required DFT files missing.", {"missing": missing or req})
        return SuccessTypeResult("SKIPPED", "Artifact root missing.", {})

    def _eval_s3(
        self, target_id: str, facts: dict, warnings: Sequence[str]
    ) -> SuccessTypeResult:
        s3_cfg = (self.policy.get("success_types") or {}).get("S3_GATE_COMPARE") or {}
        if facts.get("preflight_status") == "PREFLIGHT_FAIL":
            return SuccessTypeResult(
                "FAIL",
                "Preflight FAIL voids gate-compare PASS even if a mismatch count is claimed.",
                {"preflight_status": "PREFLIGHT_FAIL"},
            )
        # Missing Preflight: fail-closed unless target allowlisted (e.g. legacy Case16 UART).
        if facts.get("preflight_path") is None and facts.get("scan_spec_exists"):
            missing_mode = str(s3_cfg.get("preflight_missing") or "fail")
            allow = set(s3_cfg.get("preflight_missing_allowlist_targets") or [])
            if missing_mode == "fail" and target_id not in allow:
                return SuccessTypeResult(
                    "FAIL",
                    "Missing preflight_report.json — cannot silently treat gate compare as PASS.",
                    {"warning": "PREFLIGHT_MISSING"},
                )
        if not facts.get("u0_log_has_scenario"):
            if facts.get("u0_log_exists"):
                return SuccessTypeResult(
                    "FAIL",
                    "Incomplete SCENARIO — cannot claim gate compare success.",
                    {"warning": "SCENARIO_INCOMPLETE"},
                )
            return SuccessTypeResult("SKIPPED", "No U0 SCENARIO to compare.", {})
        mism = facts.get("u0_mismatches")
        if mism == 0:
            ev = {
                "u0_mismatches": 0,
                "preflight_status": facts.get("preflight_status"),
            }
            detail = "U0 mismatches=0 with complete SCENARIO."
            if "PATTERN_SOURCE_DIVERGENT" in warnings:
                detail += " Warning: PATTERN_SOURCE_DIVERGENT (ATPG patterns ≠ U0 TB pattern)."
                ev["pattern_source_divergent"] = True
                if bool(s3_cfg.get("pattern_source_divergent_blocks_s3")):
                    return SuccessTypeResult(
                        "FAIL",
                        "PATTERN_SOURCE_DIVERGENT blocks S3 under strict policy.",
                        ev,
                    )
            return SuccessTypeResult("PASS", detail, ev)
        return SuccessTypeResult(
            "FAIL",
            f"U0 mismatches={mism} (complete SCENARIO).",
            {"u0_mismatches": mism},
        )

    def _scenario_manifest_path(self, target_id: str, art: Path) -> Optional[Path]:
        """Resolve scenario_manifest: artifact override, then policy template."""
        for rel in (
            "scenarios/scenario_manifest.json",
            "dft/scenario_manifest.json",
            "scenario_manifest.json",
        ):
            p = art / rel
            if p.exists():
                return p
        templates = self.policy.get("scenario_manifest_templates") or {}
        rel = templates.get(target_id) or templates.get("default")
        if not rel:
            return None
        path = self.root / str(rel).format(ip=target_id)
        return path if path.exists() else None

    def _eval_s4(self, target_id: str, art: Path, facts: dict) -> SuccessTypeResult:
        s4_cfg = (self.policy.get("success_types") or {}).get("S4_ROOT_CAUSE") or {}
        mode = str(s4_cfg.get("mode") or "scenario_expectation_match")
        if mode != "scenario_expectation_match":
            return self._eval_s4_legacy_l5(art, facts)

        man_path = self._scenario_manifest_path(target_id, art)
        if man_path is None:
            return SuccessTypeResult(
                "SKIPPED",
                "No scenario_manifest — S4 option A cannot evaluate (full_bar blocked).",
                {
                    "warning": "SCENARIO_MANIFEST_MISSING",
                    "artifact_root": str(art).replace("\\", "/"),
                },
            )
        manifest = self._load_json(man_path) or {}
        scenarios = [
            s
            for s in (manifest.get("scenarios") or [])
            if isinstance(s, dict) and s.get("counts_toward_s4", True)
        ]
        if not scenarios:
            return SuccessTypeResult(
                "SKIPPED",
                f"scenario_manifest empty for S4: {man_path.as_posix()}",
                {"manifest": str(man_path).replace("\\", "/")},
            )

        per: List[dict] = []
        all_ok = True
        for sc in scenarios:
            row = self._match_scenario_expectation(art, sc)
            per.append(row)
            if not row.get("ok"):
                all_ok = False
        evidence = {
            "manifest": str(man_path).replace("\\", "/"),
            "mode": mode,
            "scenarios": per,
        }
        if all_ok:
            return SuccessTypeResult(
                "PASS",
                f"All {len(per)} declared scenario(s) match expected grades (option A).",
                evidence,
            )
        failed = [r["id"] for r in per if not r.get("ok")]
        return SuccessTypeResult(
            "FAIL",
            f"Scenario expectation mismatch: {failed}",
            evidence,
        )

    def _match_scenario_expectation(self, art: Path, sc: dict) -> dict:
        sid = str(sc.get("id") or "")
        expected = sc.get("expected") or {}
        glob_pat = str(sc.get("diagnosis_glob") or "diag*/**/atpg_diagnosis*.json")
        hits = sorted(art.glob(glob_pat))
        hits = [p for p in hits if "negatives" not in p.parts]
        if not hits:
            return {
                "id": sid,
                "ok": False,
                "reason": "diagnosis_report_missing",
                "diagnosis_glob": glob_pat,
            }
        # Prefer newest report if multiple
        report_path = hits[-1]
        data = self._load_json(report_path) or {}
        status = str(data.get("status") or "")
        grade = str(data.get("evidence_grade") or "")
        try:
            level = int(data.get("evidence_grade_level")) if data.get("evidence_grade_level") is not None else None
        except (TypeError, ValueError):
            level = None
        # Legacy reports may lack grade fields — derive level from status when possible.
        if level is None:
            from engine.atpg.evidence_grade import GRADE_LEVEL

            if grade in GRADE_LEVEL:
                level = GRADE_LEVEL[grade]
            elif status in GRADE_LEVEL:
                level = GRADE_LEVEL[status]
                grade = status

        dims = data.get("evidence_dimensions") or {}
        mech = str(dims.get("mechanism_confidence") or "")

        status_in = list(expected.get("status_in") or [])
        grade_in = list(expected.get("evidence_grade_in") or [])
        forbid = list(expected.get("forbid_status") or [])
        mech_in = list(expected.get("mechanism_confidence_in") or [])

        reasons: List[str] = []
        if status_in and status not in status_in:
            reasons.append(f"status={status} not in {status_in}")
        if grade_in and grade and grade not in grade_in:
            reasons.append(f"grade={grade} not in {grade_in}")
        if forbid and status in forbid:
            reasons.append(f"status={status} forbidden")
        if expected.get("evidence_grade_level") is not None:
            want = int(expected["evidence_grade_level"])
            if level != want:
                reasons.append(f"level={level} != {want}")
        if expected.get("evidence_grade_level_min") is not None:
            if level is None or level < int(expected["evidence_grade_level_min"]):
                reasons.append(f"level={level} < min {expected['evidence_grade_level_min']}")
        if expected.get("evidence_grade_level_max") is not None:
            if level is None or level > int(expected["evidence_grade_level_max"]):
                reasons.append(f"level={level} > max {expected['evidence_grade_level_max']}")
        if mech_in and mech and mech not in mech_in:
            reasons.append(f"mechanism_confidence={mech} not in {mech_in}")

        return {
            "id": sid,
            "ok": not reasons,
            "reason": "; ".join(reasons) if reasons else "match",
            "report": str(report_path).replace("\\", "/"),
            "status": status,
            "evidence_grade": grade,
            "evidence_grade_level": level,
            "mechanism_confidence": mech or None,
        }

    def _eval_s4_legacy_l5(self, art: Path, facts: dict) -> SuccessTypeResult:
        best = facts.get("best_diagnosis")
        if not best:
            return SuccessTypeResult(
                "SKIPPED",
                "No diagnosis report found under artifact root.",
                {"searched": str(art).replace("\\", "/")},
            )
        status = str(best.get("status") or "")
        level = best.get("evidence_grade_level")
        try:
            level_i = int(level) if level is not None else -1
        except (TypeError, ValueError):
            level_i = -1
        if status == "DIAGNOSED_ROOT_CAUSE" and level_i >= 5:
            return SuccessTypeResult(
                "PASS",
                f"DIAGNOSED_ROOT_CAUSE with evidence_grade_level={level_i}.",
                best,
            )
        return SuccessTypeResult(
            "FAIL",
            f"Diagnosis present but not proven root cause (status={status}, level={level_i}).",
            best,
        )

    @staticmethod
    def _read_text(path: Path) -> str:
        if not path.exists():
            return ""
        try:
            return path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return ""

    @staticmethod
    def _load_json(path: Path) -> Optional[dict]:
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _find_diagnosis_reports(self, art: Path) -> List[Path]:
        s4 = (self.policy.get("success_types") or {}).get("S4_ROOT_CAUSE") or {}
        pattern = str(s4.get("diagnosis_glob") or "diag*/**/atpg_diagnosis*.json")
        if not art.exists():
            return []
        hits = sorted(art.glob(pattern))
        # Also accept top-level diag folders used by Case16.
        if not hits:
            hits = sorted(art.glob("**/atpg_diagnosis*.json"))
        # Exclude negative control fixtures.
        return [p for p in hits if "negatives" not in p.parts][:20]

    def _best_diagnosis(self, paths: Sequence[Path]) -> Optional[dict]:
        best: Optional[dict] = None
        best_score = -10
        for p in paths:
            data = self._load_json(p)
            if not data:
                continue
            status = str(data.get("status") or "")
            try:
                level = int(data.get("evidence_grade_level") or -1)
            except (TypeError, ValueError):
                level = -1
            score = level
            if status == "DIAGNOSED_ROOT_CAUSE":
                score += 100
            elif status == "NO_FAILURE_DETECTED":
                score += 0
            if score > best_score:
                best_score = score
                best = {
                    "path": str(p).replace("\\", "/"),
                    "status": status,
                    "evidence_grade": data.get("evidence_grade"),
                    "evidence_grade_level": level,
                }
        return best


def load_default_policy(root: Path) -> dict:
    path = (
        root
        / "benchmarks"
        / "cross_ip_validation"
        / "acceptance_policy.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))
