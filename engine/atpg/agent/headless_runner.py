"""Deterministic headless agent FSM for customer dump diagnosis.

Python owns the workflow. The LLM may only fill bounded JSON slots:
file-role mapping, dialect profile, and protocol-field alignment.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from engine.atpg.agent.byom_client import (
    BYOMClient,
    LLMCallError,
    LLMNotConfigured,
    resolve_llm_settings,
)
from engine.atpg.agent.redaction import bound_payload, clip_lines, redact_discovery_files
from engine.atpg.intake.dialect_sample import sample_failure_log
from engine.atpg.intake.dump_discover import (
    classify_dump_dir,
    extract_tb_hierarchy_prefix,
    read_module_ports,
    stil_protocol_excerpt,
)
from engine.atpg.intake.spec_validate import validate_spec
from engine.atpg.io.diagnosis_bundle import load_diagnosis_bundle
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor

DISCOVERY_SYSTEM = (
    "You map semiconductor dump files to SpecProof roles. "
    "Return JSON only with keys: rtl, filelist, liberty, stil, scandef, tcd, "
    "flog, vcd, fsdb, tb, scan_spec, dialect_profile, golden_vcd, tb_hierarchy_prefix. "
    "Values must be filenames from the provided list or empty strings. "
    "Do not invent files. Classify by content headers, not filename folklore."
)
DIALECT_SYSTEM = (
    "You synthesize a SpecProof failure-log dialect profile. "
    "Return JSON only matching: "
    '{"schema_version":"1.0.0","catalog_id":"...","precedence_tier":"runtime",'
    '"profiles":[{"profile_id":"...","vendor_family":"...","record_type":"scan_mismatch",'
    '"coordinate_type":"PATTERN_SHIFT","cycle_index_base":0,"line_regex":"..."}]}. '
    "line_regex must use Python named groups pattern_id, channel, shift_cycle, expected, simulated. "
    "Do not claim a root cause."
)
PROTOCOL_SYSTEM = (
    "You align ATPG protocol fields for a scan spec. "
    "Return JSON only with optional keys: shift_clock, capture_clock, "
    "scan_enable_signal, scan_enable_active_val, test_mode_constraints, "
    "clock_controllers, fabric_network, dft_transform_stack, "
    "tb_hierarchy_prefix. Use names from the provided port list and STIL excerpt. "
    "Never rewrite scan chain order or fabricate cells."
)

ALLOWED_PROTOCOL_KEYS = {
    "shift_clock",
    "capture_clock",
    "scan_enable_signal",
    "scan_enable_active_val",
    "test_mode_constraints",
    "clock_controllers",
    "fabric_network",
    "dft_transform_stack",
}


class HeadlessAgentError(RuntimeError):
    def __init__(self, status: str, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.status = status
        self.exit_code = exit_code


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _abs_under(root: Path, rel: str) -> Path:
    path = Path(rel)
    if path.is_absolute():
        return path.resolve()
    return (root / path).resolve()


def _maybe_client(args: Any, audit_path: Path) -> Optional[BYOMClient]:
    if getattr(args, "no_llm", False):
        return None
    settings = resolve_llm_settings(
        base_url=getattr(args, "llm_base_url", None),
        api_key=getattr(args, "llm_api_key", None),
        model=getattr(args, "llm_model", None),
    )
    if not settings["configured"]:
        return None
    return BYOMClient(
        base_url=str(settings["base_url"]),
        api_key=str(settings["api_key"]),
        model=str(settings["model"]),
        timeout_s=float(settings["timeout_s"]),
        audit_path=audit_path,
    )


def _call_slot(
    client: Optional[BYOMClient],
    *,
    slot: str,
    system_prompt: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    if client is None:
        raise LLMNotConfigured(f"LLM slot {slot} required but BYOM is not configured")
    return client.complete_json(
        slot=slot,
        system_prompt=system_prompt,
        user_payload=bound_payload(payload),
    )


def _apply_discovery_mapping(
    discovery: Dict[str, Any],
    mapping: Dict[str, Any],
    dump_dir: Path,
) -> Dict[str, str]:
    known = {item["name"]: item["path"] for item in discovery.get("files") or []}
    known.update({item["path"]: item["path"] for item in discovery.get("files") or []})
    chosen = dict(discovery.get("chosen") or {})
    for role, value in mapping.items():
        if role == "tb_hierarchy_prefix":
            continue
        if not value:
            continue
        key = str(value).replace("\\", "/")
        if key not in known and Path(key).name in known:
            key = known[Path(key).name]
        elif key in known:
            key = known[key]
        else:
            continue
        chosen[role] = key
        abs_path = _abs_under(dump_dir, key)
        if not abs_path.exists():
            chosen.pop(role, None)
    prefix = mapping.get("tb_hierarchy_prefix")
    if prefix:
        chosen["tb_hierarchy_prefix"] = str(prefix)
    return chosen


def _admission_repairable(admission: Dict[str, Any]) -> bool:
    blob = " ".join(str(x) for x in (admission.get("errors") or [])).lower()
    if "zero scan chains" in blob or "unsupported" in blob:
        return False
    keys = ("clock", "scan_enable", "scan enable", "port", "vcd", "protocol", "channel", "cycle", "flog")
    return any(key in blob for key in keys) or bool(admission.get("errors"))


def _scan_chain_count(spec: Dict[str, Any]) -> int:
    chains = spec.get("scan_chains")
    if isinstance(chains, list):
        return len(chains)
    if isinstance(chains, dict):
        return len(chains)
    return 0


def _protocol_unknown(spec: Dict[str, Any]) -> bool:
    proto = spec.get("test_protocol") or {}
    for key in ("shift_clock", "scan_enable_signal"):
        value = str(proto.get(key) or spec.get(key) or "UNKNOWN")
        if value in {"", "UNKNOWN"}:
            return True
    return False


def _patch_protocol(spec_path: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    proto = dict(spec.get("test_protocol") or {})
    for key in ALLOWED_PROTOCOL_KEYS:
        if key not in patch:
            continue
        value = patch[key]
        if key == "scan_enable_active_val":
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if value not in (0, 1):
                continue
        if key == "test_mode_constraints" and not isinstance(value, dict):
            continue
        if key in ("clock_controllers", "dft_transform_stack") and not isinstance(value, list):
            continue
        if key == "fabric_network" and not isinstance(value, dict):
            continue
        if key in ("clock_controllers", "fabric_network", "dft_transform_stack"):
            spec[key] = value
            if key == "clock_controllers":
                proto[key] = value
            continue
        proto[key] = value
        spec[key] = value
    spec["test_protocol"] = proto
    _write_json(spec_path, spec)
    return spec


def _normalize_dialect_profile(data: Dict[str, Any]) -> Dict[str, Any]:
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        if data.get("line_regex"):
            profiles = [data]
        else:
            raise HeadlessAgentError("DIALECT_NEEDS_REFINEMENT", "LLM dialect JSON missing profiles")
    cleaned = []
    for item in profiles:
        if not isinstance(item, dict) or not item.get("line_regex"):
            continue
        cleaned.append(
            {
                "profile_id": str(item.get("profile_id") or "llm_runtime_dialect"),
                "vendor_family": str(item.get("vendor_family") or "Custom"),
                "record_type": str(item.get("record_type") or "scan_mismatch"),
                "coordinate_type": str(item.get("coordinate_type") or "PATTERN_SHIFT"),
                "cycle_index_base": int(item.get("cycle_index_base") or 0),
                "line_regex": str(item["line_regex"]),
            }
        )
    if not cleaned:
        raise HeadlessAgentError("DIALECT_NEEDS_REFINEMENT", "LLM dialect JSON had no usable profile")
    return {
        "schema_version": "1.0.0",
        "catalog_id": str(data.get("catalog_id") or "llm_runtime_dialect"),
        "precedence_tier": "runtime",
        "profiles": cleaned,
    }


def _bundle_from_roles(
    *,
    bundle_id: str,
    roles: Dict[str, str],
    dump_dir: Path,
    spec_path: Path,
    dialect_path: Optional[Path],
) -> Dict[str, Any]:
    bundle: Dict[str, Any] = {
        "schema_version": "1.0.0",
        "bundle_id": bundle_id,
        "mode": "auto",
        "verify_replay": False,
        "scan_spec": str(spec_path),
    }
    mapping = {
        "rtl": "rtl",
        "filelist": "filelist",
        "vcd": "vcd",
        "fsdb": "fsdb",
        "stil": "stil",
        "scandef": "scandef",
        "tcd": "tcd",
        "flog": "flog",
        "liberty": "liberty",
        "tb": "tb",
        "golden_vcd": "golden_vcd",
    }
    for role, field in mapping.items():
        rel = roles.get(role)
        if rel:
            bundle[field] = str(_abs_under(dump_dir, rel))
    if dialect_path is not None:
        bundle["dialect_profile"] = str(dialect_path)
    if roles.get("tb_hierarchy_prefix"):
        bundle["tb_hierarchy_prefix"] = roles["tb_hierarchy_prefix"]
    return bundle


def _fail_report(out_dir: Path, tag: str, status: str, detail: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    report = {
        "status": status,
        "tag": tag,
        "detail": detail,
        "evidence_grade": "INPUT_INVALID",
        "llm_used": False,
    }
    if extra:
        report.update(extra)
    _write_json(out_dir / f"agent_run_{tag}.json", report)
    return report


def run_headless_agent(args: Any) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = str(getattr(args, "tag", None) or "agent_run")
    audit_path = out_dir / "audit" / "llm_audit.jsonl"
    client = _maybe_client(args, audit_path)
    max_retries = max(1, int(getattr(args, "max_llm_retries", 3) or 3))
    steps: List[Dict[str, Any]] = []
    llm_calls = 0

    try:
        roles: Dict[str, str] = {}
        dump_dir: Optional[Path] = None
        discovery: Dict[str, Any] = {}

        if getattr(args, "bundle", None) is not None:
            bundle_path = Path(args.bundle).resolve()
            loaded = load_diagnosis_bundle(bundle_path)
            dump_dir = bundle_path.parent
            roles = {
                "rtl": str(loaded.rtl_or_filelist),
                "vcd": str(loaded.vcd_path) if loaded.fsdb_path is None or loaded.vcd_path != loaded.fsdb_path else "",
                "fsdb": str(loaded.fsdb_path) if loaded.fsdb_path else "",
                "stil": str(loaded.stil) if loaded.stil else "",
                "scandef": str(loaded.scandef) if loaded.scandef else "",
                "tcd": str(loaded.tcd) if loaded.tcd else "",
                "flog": str(loaded.flog) if loaded.flog else "",
                "liberty": str(loaded.liberty) if loaded.liberty else "",
                "tb": str(loaded.tb) if loaded.tb else "",
                "golden_vcd": str(loaded.golden_vcd) if loaded.golden_vcd else "",
                "scan_spec": str(loaded.scan_spec) if loaded.scan_spec else "",
                "dialect_profile": str(loaded.dialect_profile) if loaded.dialect_profile else "",
                "tb_hierarchy_prefix": loaded.tb_hierarchy_prefix or "",
            }
            if loaded.rtl_or_filelist.suffix.lower() in {".f", ".flist"}:
                roles["filelist"] = str(loaded.rtl_or_filelist)
                roles["rtl"] = ""
            steps.append({"step": "0A", "status": "BUNDLE_LOADED", "bundle": str(bundle_path)})
        else:
            dump_dir = Path(args.dump_dir).resolve()
            discovery = classify_dump_dir(dump_dir)
            _write_json(out_dir / "discovery.json", discovery)
            roles = dict(discovery.get("chosen") or {})
            needs_llm = bool(
                discovery.get("missing_required")
                or discovery.get("conflicts")
                or discovery.get("ambiguous")
            )
            if needs_llm:
                payload = {
                    "slot": "discovery",
                    "task": "map dump files to canonical roles",
                    "missing_required": discovery.get("missing_required"),
                    "conflicts": discovery.get("conflicts"),
                    "files": redact_discovery_files(discovery.get("files") or []),
                }
                mapping = _call_slot(
                    client,
                    slot="discovery",
                    system_prompt=DISCOVERY_SYSTEM,
                    payload=payload,
                )
                llm_calls += 1
                roles = _apply_discovery_mapping(discovery, mapping, dump_dir)
            if not roles.get("rtl") and not roles.get("filelist"):
                raise HeadlessAgentError("INPUT_INVALID", "dump discovery could not identify rtl/filelist")
            if not roles.get("vcd") and not roles.get("fsdb"):
                raise HeadlessAgentError("INPUT_INVALID", "dump discovery could not identify vcd/fsdb")
            if roles.get("fsdb") and not roles.get("vcd"):
                recapture = {
                    "status": "REQUEST_RECAPTURE",
                    "detail": "FSDB present without VCD; convert or slice with customer fsdb2vcd first",
                    "fsdb": roles.get("fsdb"),
                    "tb_hierarchy_prefix": roles.get("tb_hierarchy_prefix") or "",
                }
                _write_json(out_dir / f"agent_run_{tag}.json", recapture)
                print(json.dumps(recapture, indent=2, ensure_ascii=False))
                return 2
            steps.append({"step": "0A", "status": discovery.get("status"), "roles": roles})

        assert dump_dir is not None
        rtl_path = Path(roles.get("filelist") or roles.get("rtl") or "")
        if not rtl_path.is_absolute():
            rtl_path = _abs_under(dump_dir, str(rtl_path))
        vcd_path = Path(roles.get("vcd") or "")
        if roles.get("vcd") and not vcd_path.is_absolute():
            vcd_path = _abs_under(dump_dir, roles["vcd"])

        spec_path = out_dir / "atpg_scan_spec.json"
        dialect_path: Optional[Path] = None
        reused = bool(getattr(args, "reuse_work", False))

        flog_rel = roles.get("flog") or ""
        flog_path = Path(flog_rel) if flog_rel else None
        if flog_path is not None and not flog_path.is_absolute():
            flog_path = _abs_under(dump_dir, flog_rel)

        existing_dialect = out_dir / "custom_dialect.json"
        if roles.get("dialect_profile"):
            dialect_path = Path(roles["dialect_profile"])
            if not dialect_path.is_absolute():
                dialect_path = _abs_under(dump_dir, roles["dialect_profile"])
        elif reused and existing_dialect.is_file():
            dialect_path = existing_dialect

        if flog_path is not None:
            sample = sample_failure_log(flog_path, dialect_profile=dialect_path)
            _write_json(out_dir / "dialect_sample.json", sample)
            val = sample.get("dialect_validation") or {}
            no_mismatch_records = (
                int(val.get("matched_records") or 0) == 0
                and not (sample.get("suspicious_sample_lines") or [])
                and not (val.get("unmatched_suspicious_lines") or [])
            )
            if no_mismatch_records:
                sample["status"] = "DIALECT_VERIFIED"
                sample["note"] = "no mismatch records in failure log"
                _write_json(out_dir / "dialect_sample.json", sample)
            retries = 0
            while sample.get("status") != "DIALECT_VERIFIED" and retries < max_retries:
                payload = {
                    "slot": "dialect",
                    "task": "synthesize dialect profile",
                    "attempt": retries + 1,
                    "sampled_lines": clip_lines(sample.get("sampled_lines") or []),
                    "suspicious_sample_lines": clip_lines(sample.get("suspicious_sample_lines") or [], limit=20),
                    "dialect_validation": {
                        "matched_records": (sample.get("dialect_validation") or {}).get("matched_records"),
                        "unmatched_suspicious_lines": clip_lines(
                            (sample.get("dialect_validation") or {}).get("unmatched_suspicious_lines") or [],
                            limit=12,
                        ),
                        "out_of_range_records": (sample.get("dialect_validation") or {}).get("out_of_range_records"),
                    },
                }
                raw_profile = _call_slot(
                    client,
                    slot="dialect",
                    system_prompt=DIALECT_SYSTEM,
                    payload=payload,
                )
                llm_calls += 1
                profile = _normalize_dialect_profile(raw_profile)
                dialect_path = existing_dialect
                _write_json(dialect_path, profile)
                sample = sample_failure_log(flog_path, dialect_profile=dialect_path)
                _write_json(out_dir / "dialect_sample.json", sample)
                retries += 1
            if sample.get("status") != "DIALECT_VERIFIED":
                raise HeadlessAgentError(
                    "DIALECT_NEEDS_REFINEMENT",
                    "failure-log dialect was not verified; refusing diagnosis",
                )
            steps.append({"step": "0B", "status": "DIALECT_VERIFIED", "profile": str(dialect_path) if dialect_path else None})
        else:
            steps.append({"step": "0B", "status": "NO_FLOG"})

        liberty = Path(roles["liberty"]) if roles.get("liberty") else None
        if liberty is not None and not liberty.is_absolute():
            liberty = _abs_under(dump_dir, roles["liberty"])
        stil = Path(roles["stil"]) if roles.get("stil") else None
        if stil is not None and not stil.is_absolute():
            stil = _abs_under(dump_dir, roles["stil"])
        scandef = Path(roles["scandef"]) if roles.get("scandef") else None
        if scandef is not None and not scandef.is_absolute():
            scandef = _abs_under(dump_dir, roles["scandef"])
        tcd = Path(roles["tcd"]) if roles.get("tcd") else None
        if tcd is not None and not tcd.is_absolute():
            tcd = _abs_under(dump_dir, roles["tcd"])
        tb = Path(roles["tb"]) if roles.get("tb") else None
        if tb is not None and not tb.is_absolute():
            tb = _abs_under(dump_dir, roles["tb"])

        if reused and spec_path.is_file():
            pass
        elif roles.get("scan_spec"):
            src_spec = Path(roles["scan_spec"])
            if not src_spec.is_absolute():
                src_spec = _abs_under(dump_dir, roles["scan_spec"])
            spec_path.write_text(src_spec.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            ScanTopologyExtractor.extract_from_netlist(
                verilog_or_filelist=rtl_path,
                stil_path=stil,
                scandef_path=scandef,
                tcd_report_path=tcd,
                output_spec_path=spec_path,
                liberty_path=liberty,
                dialect_profile_path=dialect_path,
            )
        spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
        if _scan_chain_count(spec_data) == 0:
            raise HeadlessAgentError(
                "INPUT_INCONSISTENT",
                "scan spec has zero scan chains; refusing to invent topology",
            )
        module_name = str(spec_data.get("module") or "")
        if not roles.get("tb_hierarchy_prefix") and vcd_path.is_file():
            roles["tb_hierarchy_prefix"] = extract_tb_hierarchy_prefix(vcd_path, module_name)

        if _protocol_unknown(spec_data):
            ports = read_module_ports(rtl_path) if rtl_path.suffix.lower() not in {".f", ".flist"} else []
            payload = {
                "slot": "protocol",
                "task": "align protocol fields",
                "ports": ports,
                "current_protocol": spec_data.get("test_protocol") or {},
                "stil_excerpt": stil_protocol_excerpt(stil) if stil is not None else [],
            }
            patch = _call_slot(
                client,
                slot="protocol",
                system_prompt=PROTOCOL_SYSTEM,
                payload=payload,
            )
            llm_calls += 1
            spec_data = _patch_protocol(spec_path, patch)
            if patch.get("tb_hierarchy_prefix"):
                roles["tb_hierarchy_prefix"] = str(patch["tb_hierarchy_prefix"])
        steps.append({"step": "1", "status": "SPEC_READY", "spec": str(spec_path)})

        admission = validate_spec(
            spec_path=spec_path,
            rtl_or_filelist=rtl_path,
            liberty_path=liberty,
            scandef_path=scandef,
            stil_path=stil,
            tcd_path=tcd,
            vcd_path=vcd_path if vcd_path.is_file() else None,
            flog_path=flog_path,
            dialect_profile_path=dialect_path,
            tb_path=tb,
        )
        retries = 0
        while (
            admission.get("status") != "PASS"
            and retries < max_retries
            and _admission_repairable(admission)
        ):
            ports = read_module_ports(rtl_path) if rtl_path.suffix.lower() not in {".f", ".flist"} else []
            payload = {
                "slot": "admission",
                "task": "repair protocol mapping after IC1-IC5",
                "attempt": retries + 1,
                "ports": ports,
                "errors": clip_lines(admission.get("errors") or [], limit=12),
                "warnings": clip_lines(admission.get("warnings") or [], limit=8),
                "admission_status": admission.get("admission_status"),
                "current_protocol": spec_data.get("test_protocol") or {},
                "stil_excerpt": stil_protocol_excerpt(stil) if stil is not None else [],
            }
            patch = _call_slot(
                client,
                slot="admission",
                system_prompt=PROTOCOL_SYSTEM,
                payload=payload,
            )
            llm_calls += 1
            spec_data = _patch_protocol(spec_path, patch)
            admission = validate_spec(
                spec_path=spec_path,
                rtl_or_filelist=rtl_path,
                liberty_path=liberty,
                scandef_path=scandef,
                stil_path=stil,
                tcd_path=tcd,
                vcd_path=vcd_path if vcd_path.is_file() else None,
                flog_path=flog_path,
                dialect_profile_path=dialect_path,
                tb_path=tb,
            )
            retries += 1
        _write_json(out_dir / "admission.json", admission)
        if admission.get("status") != "PASS":
            raise HeadlessAgentError(
                str(admission.get("admission_status") or "INPUT_INCONSISTENT"),
                "admission gate failed; refusing diagnosis",
            )
        steps.append({"step": "2", "status": "INPUT_VALIDATED"})

        bundle = _bundle_from_roles(
            bundle_id=tag,
            roles=roles,
            dump_dir=dump_dir,
            spec_path=spec_path,
            dialect_path=dialect_path,
        )
        bundle["verify_replay"] = bool(getattr(args, "verify_replay", False))
        bundle_path = out_dir / "bundle.json"
        _write_json(bundle_path, bundle)

        report: Dict[str, Any] = {
            "status": "INTAKE_READY",
            "tag": tag,
            "bundle": str(bundle_path),
            "steps": steps,
            "llm_calls": llm_calls,
            "audit_log": str(audit_path) if audit_path.exists() else "",
        }
        if getattr(args, "intake_only", False):
            _write_json(out_dir / f"agent_run_{tag}.json", report)
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0

        from engine.atpg.atpg_controller import ATPGController

        loaded = load_diagnosis_bundle(bundle_path)
        diag_dir = out_dir / "diag"
        diag = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=loaded.rtl_or_filelist,
            vcd_path=loaded.vcd_path,
            output_dir=diag_dir,
            scan_spec_json=loaded.scan_spec,
            stil_path=loaded.stil,
            scandef_path=loaded.scandef,
            tcd_report_path=loaded.tcd,
            failure_log_path=loaded.flog,
            liberty_path=loaded.liberty,
            dialect_profile_path=loaded.dialect_profile,
            fsdb_path=loaded.fsdb_path,
            golden_vcd_path=loaded.golden_vcd,
            design_tb_path=loaded.tb,
            verify_replay=bool(getattr(args, "verify_replay", False) or loaded.verify_replay),
            mode=loaded.mode or "auto",
            scenario_tag=tag,
            tb_hierarchy_prefix=loaded.tb_hierarchy_prefix,
        )
        report.update(
            {
                "status": diag.get("status"),
                "evidence_grade": diag.get("evidence_grade") or diag.get("evidence_status"),
                "diagnosis_report": str(diag_dir / f"atpg_diagnosis_{tag}.json"),
                "root_cause_summary": diag.get("root_cause_summary"),
                "suggested_recapture_signals": diag.get("suggested_recapture_signals"),
            }
        )
        _write_json(out_dir / f"agent_run_{tag}.json", report)
        print(
            f"[SpecProof agent-run] status={report.get('status')} "
            f"evidence={report.get('evidence_grade')} llm_calls={llm_calls}"
        )
        print(f"  bundle={bundle_path}")
        print(f"  report={out_dir / f'agent_run_{tag}.json'}")
        return 0

    except LLMNotConfigured as exc:
        report = _fail_report(
            out_dir,
            tag,
            "LLM_REQUIRED",
            str(exc),
            extra={"steps": steps, "llm_calls": llm_calls},
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 2
    except (HeadlessAgentError, LLMCallError, ValueError, FileNotFoundError) as exc:
        status = getattr(exc, "status", "AGENT_RUN_FAILED")
        code = getattr(exc, "exit_code", 2)
        report = _fail_report(
            out_dir,
            tag,
            str(status),
            str(exc),
            extra={"steps": steps, "llm_calls": llm_calls},
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return int(code)
