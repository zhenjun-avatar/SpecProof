"""
Plane 2: 8 Stateless Deterministic Proof Kernel Functions (`F1..F8`)
(`engine/atpg/tools/kernel_tools.py`).

Decouples Agentic Semantic Lifting & Orchestration (Plane 3) from Mathematical
Verification (Plane 2). Every function:
  - Accepts explicit paths / declarative specs (zero hidden global state).
  - Returns a typed, JSON-serializable `ToolResponse`.
  - Enforces deterministic fail-closed checks so LLM-synthesized specs
    (`atpg_scan_spec.json`, `dialect_profile.json`, custom OCC/MBFF specs) are
    mathematically audited against netlist connectivity & waveform edges before
    any root-cause promotion is permitted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.dft_transform_pipeline import DFTTransformPipeline
from engine.atpg.evidence_grade import EvidenceGradeClassifier
from engine.atpg.input_consistency_checker import InputConsistencyChecker
from engine.atpg.multi_fault_diagnosis import MultiFaultDiagnosisSolver
from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from engine.atpg.protocol_consistency_checker import ProtocolConsistencyChecker
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from engine.atpg.shift_divergence_locator import ShiftDivergenceLocator
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters, FailureLogRecord
from frontend_passes.canonical_atpg_ir import DesignIR, EvidenceIR
from frontend_passes.gate_liberty_compiler import GateLibertyCompiler


@dataclass
class ToolResponse:
    tool_name: str
    ok: bool
    status: str
    payload: Dict[str, Any] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "ok": self.ok,
            "status": self.status,
            "payload": dict(self.payload),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


# ======================================================================
# F1: Deterministic Raw Artifact Header & Content Probe (Blind Intake)
# ======================================================================

def inspect_raw_artifacts(workspace_dir: Path, *, max_flog_samples: int = 20) -> ToolResponse:
    """
    F1: Content-based blind discovery of customer dump artifacts (zero filename assumptions).
    Returns classified file roles, VCD `$scope` hierarchy prefix, unresolved cells, and
    suspicious failure-log lines for Agentic Dialect / Spec Synthesis.
    """
    root = Path(workspace_dir)
    if not root.exists():
        return ToolResponse(
            tool_name="inspect_raw_artifacts",
            ok=False,
            status="WORKSPACE_NOT_FOUND",
            errors=[f"Directory not found: {root}"],
        )

    roles: Dict[str, List[str]] = {
        "rtl": [],
        "liberty": [],
        "stil": [],
        "scandef": [],
        "tcd": [],
        "flog": [],
        "vcd": [],
        "fst": [],
        "sdf": [],
        "upf": [],
        "scan_spec": [],
    }
    vcd_scopes: List[str] = []
    suspicious_flog_samples: List[str] = []
    unresolved_cells: List[Dict[str, Any]] = []

    mismatch_kw_re = re.compile(
        r"(miscompare|mismatch|FAIL_PAT|SCNFAIL|SSN_FAIL|expected\s+[01LHXZ]|EXP=[01LHXZ]|exp=[01LHXZ])",
        re.I,
    )

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        suf = p.suffix.lower()
        if suf == ".fst":
            roles["fst"].append(str(p))
            continue
        try:
            head = p.read_text(encoding="utf-8", errors="ignore")[:4096]
        except Exception:
            continue

        if suf == ".json" and '"scan_chains"' in head and '"test_protocol"' in head:
            roles["scan_spec"].append(str(p))
        elif "$timescale" in head or "$enddefinitions" in head:
            roles["vcd"].append(str(p))
            if not vcd_scopes:
                for ln in head.splitlines():
                    m = re.match(r"^\s*\$scope\s+\S+\s+(\S+)\s+\$end", ln)
                    if m:
                        vcd_scopes.append(m.group(1))
        elif "SCANCHAINS" in head and "DESIGN" in head:
            roles["scandef"].append(str(p))
        elif re.search(r"\bSTIL\s+1\.", head) or ("ScanStructures" in head and "Signals" in head):
            roles["stil"].append(str(p))
        elif "(DELAYFILE" in head and "(SDFVERSION" in head:
            roles["sdf"].append(str(p))
        elif "create_power_domain" in head or "set_isolation" in head:
            roles["upf"].append(str(p))
        elif re.search(r"\blibrary\s*\(", head) and "cell (" in head:
            roles["liberty"].append(str(p))
        elif "ScanChain" in head and "CellIndex" in head:
            roles["tcd"].append(str(p))
        elif re.search(r"\bmodule\s+[A-Za-z_]", head):
            roles["rtl"].append(str(p))
        elif mismatch_kw_re.search(head):
            roles["flog"].append(str(p))
            if len(suspicious_flog_samples) < max_flog_samples:
                for ln in head.splitlines():
                    if mismatch_kw_re.search(ln):
                        suspicious_flog_samples.append(ln.strip())
                        if len(suspicious_flog_samples) >= max_flog_samples:
                            break

    # If RTL netlist was discovered, probe unresolved/blackbox cells deterministically
    if roles["rtl"]:
        try:
            lib_p = Path(roles["liberty"][0]) if roles["liberty"] else None
            _, meta = GateLibertyCompiler.compile_gate_netlist(Path(roles["rtl"][0]), liberty_path=lib_p)
            d_ir = meta.get("__design_ir__")
            if isinstance(d_ir, DesignIR):
                unresolved_cells = [u.to_dict() for u in d_ir.unresolved_cells[:32]]
        except Exception:
            pass

    tb_hier_prefix = ".".join(vcd_scopes[:-1]) if len(vcd_scopes) >= 2 else ""
    return ToolResponse(
        tool_name="inspect_raw_artifacts",
        ok=True,
        status="DISCOVERED",
        payload={
            "workspace_dir": str(root),
            "classified_files": roles,
            "vcd_scope_chain": vcd_scopes,
            "inferred_tb_hierarchy_prefix": tb_hier_prefix,
            "suspicious_flog_samples": suspicious_flog_samples,
            "unresolved_cells": unresolved_cells,
            "has_preexisting_scan_spec": bool(roles["scan_spec"]),
        },
    )


# ======================================================================
# F2: Agent Hallucination Firewall — Deterministic Spec & Admission Gate
# ======================================================================

def verify_spec_and_admission(
    *,
    netlist_path: Path,
    scan_spec_path: Path,
    vcd_path: Optional[Path] = None,
    flog_path: Optional[Path] = None,
    scandef_path: Optional[Path] = None,
    stil_path: Optional[Path] = None,
    liberty_path: Optional[Path] = None,
    dialect_profile_path: Optional[Path] = None,
    golden_vcd_path: Optional[Path] = None,
) -> ToolResponse:
    """
    F2: Deterministically audits Agent-authored or extracted specs (`atpg_scan_spec.json`,
    `dialect_profile.json`, custom OCC / MBFF declarations) against the real netlist,
    ScanDEF, STIL, flog, and VCD. Rejects hallucinated pins, invalid MBFF groupings,
    or nonexistent OCC clock nets with exact counterexample diagnostics.
    """
    errors: List[str] = []
    warnings: List[str] = []

    netlist_path = Path(netlist_path)
    scan_spec_path = Path(scan_spec_path)
    if not netlist_path.exists():
        errors.append(f"Netlist not found: {netlist_path}")
    if not scan_spec_path.exists():
        errors.append(f"Scan spec not found: {scan_spec_path}")
    if errors:
        return ToolResponse(
            tool_name="verify_spec_and_admission",
            ok=False,
            status="INPUT_INCONSISTENT",
            errors=errors,
        )

    ir = ATPGFormatAdapters.load_canonical_ir(
        scan_spec_json=scan_spec_path,
        stil_path=stil_path,
        scandef_path=scandef_path,
    )
    parsed, meta = GateLibertyCompiler.compile_gate_netlist(netlist_path, liberty_path=liberty_path)
    design_ir = meta.get("__design_ir__") if isinstance(meta.get("__design_ir__"), DesignIR) else DesignIR(module_name=parsed.module_name)

    flog_records: List[FailureLogRecord] = []
    if flog_path and Path(flog_path).exists():
        flog_records = ATPGFormatAdapters.parse_failure_log(
            Path(flog_path),
            dialect_profile_path=dialect_profile_path,
        )

    ic_rep = InputConsistencyChecker.check_all(
        parsed=parsed,
        ir=ir,
        scan_inst_meta=meta,
        scandef_path=Path(scandef_path) if scandef_path else None,
        vcd_path=Path(vcd_path) if vcd_path else None,
        flog_path=Path(flog_path) if flog_path else None,
    )
    errors.extend(ic_rep.errors)
    warnings.extend(ic_rep.warnings)

    # Extra Agent-Hallucination Audit 1: Declared OCC / Custom Clock Controller nets must exist in netlist
    import difflib as _difflib

    known_nets = (
        set(getattr(parsed, "signals", {}) or {})
        | set(getattr(parsed, "ports", {}) or {})
        | set(getattr(parsed, "input_ports", []) or [])
        | set(getattr(parsed, "output_ports", []) or [])
        | set(getattr(parsed, "inputs", {}) or {})
        | set(getattr(parsed, "outputs", {}) or {})
        | set(getattr(parsed, "wires", {}) or {})
        | set(getattr(parsed, "regs", {}) or {})
        | set(getattr(parsed, "assigns", {}) or {})
        | set(getattr(parsed, "seq_updates", {}) or {})
    )
    actionable_counterexamples: List[Dict[str, Any]] = []
    known_nets_sorted = sorted(known_nets)
    for occ in getattr(ir, "clock_controllers", []) or []:
        if not isinstance(occ, dict):
            continue
        for key in ("fast_clock_pin", "slow_clock_pin", "clock_out_net"):
            net = str(occ.get(key) or "").strip()
            if net and net not in known_nets:
                nearest = _difflib.get_close_matches(net, known_nets_sorted, n=3, cutoff=0.4)
                errors.append(
                    f"AGENT_SPEC_HALLUCINATION: OCC '{occ.get('occ_id', '?')}' declares {key}='{net}', "
                    f"which does not exist in netlist '{parsed.module_name}'."
                )
                actionable_counterexamples.append(
                    {
                        "kind": "OCC_HALLUCINATED_NET",
                        "occ_id": str(occ.get("occ_id", "?")),
                        "field": key,
                        "bad_net": net,
                        "nearest_netlist_candidates": nearest,
                    }
                )

    # Extra Agent-Dialect Audit: if flog exists with non-empty lines but 0 records parsed,
    # surface unmatched sample lines as an actionable counterexample for dialect synthesis.
    if flog_path and Path(flog_path).exists() and len(flog_records) == 0:
        raw_lines = [
            ln.strip()
            for ln in Path(flog_path).read_text(encoding="utf-8", errors="ignore").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if raw_lines:
            errors.append(
                f"DIALECT_NEEDS_REFINEMENT: failure log '{Path(flog_path).name}' has {len(raw_lines)} "
                f"non-empty line(s) but 0 matched records."
            )
            actionable_counterexamples.append(
                {
                    "kind": "UNMATCHED_FLOG_DIALECT",
                    "flog_path": str(flog_path),
                    "sample_lines": raw_lines[:5],
                    "required_named_groups": [
                        "pattern_id",
                        "channel",
                        "shift_cycle",
                        "expected",
                        "simulated",
                    ],
                }
            )

    # Extra Agent-Hallucination Audit 2: MBFF group consistency (contiguous bit indices & shared clock/SE)
    mbff_groups: Dict[str, List[Any]] = {}
    for ch in ir.scan_chains.values():
        for cell in ch.cells:
            gid = str(getattr(cell, "mbff_group_id", "") or "").strip()
            if gid:
                mbff_groups.setdefault(gid, []).append(cell)
    for gid, members in mbff_groups.items():
        widths = {int(getattr(m, "mbff_width", 1)) for m in members}
        clks = {m.clock_domain for m in members}
        ses = {m.se_signal for m in members}
        bits = sorted(int(getattr(m, "mbff_bit_index", 0)) for m in members)
        if len(widths) > 1 or (widths and len(members) != next(iter(widths))):
            errors.append(
                f"MBFF_CONTRACT_ERROR: group '{gid}' has {len(members)} cells but declared widths={sorted(widths)}."
            )
        if bits != list(range(len(members))):
            errors.append(
                f"MBFF_CONTRACT_ERROR: group '{gid}' bit indices {bits} are not contiguous 0..{len(members)-1}."
            )
        if len(clks) > 1 or len(ses) > 1:
            errors.append(
                f"MBFF_CONTRACT_ERROR: group '{gid}' members must share clock_domain ({clks}) and se_signal ({ses})."
            )

    # Protocol & Golden Reference Consistency Audit
    proto_rep = ProtocolConsistencyChecker.check_all(
        ir=ir,
        vcd_path=Path(vcd_path) if vcd_path else None,
        golden_vcd_path=Path(golden_vcd_path) if golden_vcd_path else None,
    )
    if not proto_rep.passed:
        errors.extend(proto_rep.discrepancies)

    passed = (len(errors) == 0) and ic_rep.passed and proto_rep.passed
    status = "INPUT_VALIDATED" if passed else (
        proto_rep.admission_status if not proto_rep.passed else "INPUT_INCONSISTENT"
    )
    return ToolResponse(
        tool_name="verify_spec_and_admission",
        ok=passed,
        status=status,
        payload={
            "admission_status": status,
            "input_consistency": ic_rep.to_dict(),
            "protocol_consistency": proto_rep.to_dict(),
            "mbff_groups_verified": len(mbff_groups),
            "flog_records_parsed": len(flog_records),
            "actionable_counterexamples": actionable_counterexamples,
        },
        errors=errors,
        warnings=warnings,
    )


# ======================================================================
# F3: Outer DFT Shell Stack Health & Coordinate Projection
# ======================================================================

def evaluate_dft_shell_stack(
    *,
    scan_spec_path: Path,
    vcd_path: Optional[Path] = None,
    flog_path: Optional[Path] = None,
    dialect_profile_path: Optional[Path] = None,
) -> ToolResponse:
    """
    F3: Evaluates outer DFT hardware shells (SSN / IEEE 1500 / Pipeline / EDT / OCC)
    and projects external failure coordinates inward to canonical internal scan chains.
    """
    ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=Path(scan_spec_path))
    flog_records: List[FailureLogRecord] = []
    if flog_path and Path(flog_path).exists():
        flog_records = ATPGFormatAdapters.parse_failure_log(
            Path(flog_path), dialect_profile_path=dialect_profile_path
        )
    val_snaps: List[Dict[str, int]] = []
    if vcd_path and Path(vcd_path).exists():
        try:
            clk = ir.shift_clock or "clk_i"
            wl = {
                s
                for s in (
                    {ir.scan_enable_signal, clk}
                    | {str(o.get("clock_out_net", "")) for o in (ir.clock_controllers or []) if isinstance(o, dict)}
                )
                if s
            }
            snaps, _, _ = OnDemandWaveSlicer.stream_vcd_window_for_coi(
                vcd_path=Path(vcd_path),
                coi_whitelist=wl,
                clock_names=(clk,),
                center_cycle=None,
            )
            val_snaps = snaps
        except Exception:
            val_snaps = []

    pipeline = DFTTransformPipeline.from_ir(ir)
    stack_rep = pipeline.to_summary_dict(
        ir=ir,
        val_snaps=val_snaps,
        vcd_clock_trace={},
    )
    status = (
        "NO_OUTER_SHELLS"
        if pipeline.is_empty()
        else ("BOUNDARY_VIOLATION_DETECTED" if stack_rep.get("boundary_violations") else "BOUNDARY_HEALTHY")
    )
    return ToolResponse(
        tool_name="evaluate_dft_shell_stack",
        ok=True,
        status=status,
        payload=stack_rep,
    )


# ======================================================================
# F4: First-Divergence Localization (P2 — Never Prematurely Claims Root Cause)
# ======================================================================

def locate_first_divergence(
    *,
    scan_spec_path: Path,
    vcd_path: Path,
    flog_path: Optional[Path] = None,
    stil_path: Optional[Path] = None,
    dialect_profile_path: Optional[Path] = None,
) -> ToolResponse:
    """F4: Localizes earliest causal divergence cycle and scan cell coordinate (L1)."""
    ir = ATPGFormatAdapters.load_canonical_ir(
        scan_spec_json=Path(scan_spec_path),
        stil_path=Path(stil_path) if stil_path else None,
    )
    flog_records = (
        ATPGFormatAdapters.parse_failure_log(Path(flog_path), dialect_profile_path=dialect_profile_path)
        if (flog_path and Path(flog_path).exists())
        else []
    )
    target_sigs = [ir.shift_clock or "clk_i", ir.scan_enable_signal or "scan_enable_1"]
    for ch in ir.scan_chains.values():
        if ch.scan_in_port and ch.scan_in_port != "UNKNOWN":
            target_sigs.append(ch.scan_in_port)
        if ch.scan_out_port and ch.scan_out_port != "UNKNOWN":
            target_sigs.append(ch.scan_out_port)
        for c in ch.cells:
            if c.rtl_signal:
                target_sigs.append(c.rtl_signal)
            if c.async_reset_signal:
                target_sigs.append(c.async_reset_signal)
    clk = ir.shift_clock or "clk_i"
    val_snaps, xmask_snaps, _ = OnDemandWaveSlicer.stream_vcd_window_for_coi(
        vcd_path=Path(vcd_path),
        coi_whitelist=set(target_sigs),
        clock_names=(clk,),
        center_cycle=None,
    )
    div = ShiftDivergenceLocator.locate_divergence(
        ir=ir,
        val_snaps=val_snaps,
        xmask_snaps=xmask_snaps,
    )
    return ToolResponse(
        tool_name="locate_first_divergence",
        ok=bool(div.detected_failure),
        status="DIVERGENCE_LOCATED" if div.detected_failure else "NO_DIVERGENCE_FOUND",
        payload=dict(div.__dict__),
    )


# ======================================================================
# F5: Local COI Formal Proof Kernel (SAT / MaxSAT / Dual-Rail / COI Timing)
# ======================================================================

def prove_local_coi_sat(
    *,
    netlist_path: Path,
    vcd_path: Path,
    scan_spec_path: Path,
    out_dir: Path,
    flog_path: Optional[Path] = None,
    stil_path: Optional[Path] = None,
    scandef_path: Optional[Path] = None,
    tcd_path: Optional[Path] = None,
    liberty_path: Optional[Path] = None,
    dialect_profile_path: Optional[Path] = None,
    sdf_path: Optional[Path] = None,
    timing_log_path: Optional[Path] = None,
    upf_path: Optional[Path] = None,
    golden_vcd_path: Optional[Path] = None,
    tb_hierarchy_prefix: str = "",
    scenario_tag: str = "kernel_f5",
) -> ToolResponse:
    """F5: Executes formal local COI proof engines and returns structured proof evidence."""
    rep = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=Path(netlist_path),
        vcd_path=Path(vcd_path),
        output_dir=Path(out_dir),
        scan_spec_json=Path(scan_spec_path),
        stil_path=Path(stil_path) if stil_path else None,
        scandef_path=Path(scandef_path) if scandef_path else None,
        tcd_report_path=Path(tcd_path) if tcd_path else None,
        failure_log_path=Path(flog_path) if flog_path else None,
        liberty_path=Path(liberty_path) if liberty_path else None,
        dialect_profile_path=Path(dialect_profile_path) if dialect_profile_path else None,
        sdf_path=Path(sdf_path) if sdf_path else None,
        timing_log_path=Path(timing_log_path) if timing_log_path else None,
        upf_path=Path(upf_path) if upf_path else None,
        golden_vcd_path=Path(golden_vcd_path) if golden_vcd_path else None,
        tb_hierarchy_prefix=tb_hierarchy_prefix,
        scenario_tag=scenario_tag,
    )
    return ToolResponse(
        tool_name="prove_local_coi_sat",
        ok=True,
        status=str(rep.get("status", "DIVERGENCE_LOCATED")),
        payload=rep,
    )


# ======================================================================
# F6: Cross-Pattern & Multi-Fault Joint Coverage MaxSAT
# ======================================================================

def solve_joint_coverage_maxsat(
    *,
    report: Dict[str, Any],
    flog_path: Optional[Path] = None,
    dialect_profile_path: Optional[Path] = None,
) -> ToolResponse:
    """F6: Computes verified failure explanation coverage & multi-fault peeling via MaxSAT."""
    flog_records = (
        ATPGFormatAdapters.parse_failure_log(Path(flog_path), dialect_profile_path=dialect_profile_path)
        if (flog_path and Path(flog_path).exists())
        else []
    )
    mf = MultiFaultDiagnosisSolver.diagnose_from_report_context(
        failure_log_records=flog_records,
        report=report,
    )
    mf_d = mf.to_dict()
    cov = float((mf_d.get("explanation_coverage_report") or {}).get("explanation_coverage", 0.0) or 0.0)
    return ToolResponse(
        tool_name="solve_joint_coverage_maxsat",
        ok=True,
        status="COVERED" if cov >= 0.99 else "PARTIAL_COVERAGE",
        payload=mf_d,
    )


# ======================================================================
# F7: Minimal Information-Gain Recapture Signal Planner (Pass-1 -> Pass-2)
# ======================================================================

def plan_minimal_recapture_signals(
    *,
    report: Dict[str, Any],
    tb_hierarchy_prefix: str = "tb.dut",
    max_signals: int = 24,
) -> ToolResponse:
    """
    F7: Computes the minimal differentiating internal signal set needed for Pass-2
    waveform recapture and emits a ready-to-run Verilog `$dumpvars` / `fsdb2vcd` snippet.
    """
    ordered: List[str] = []
    seen = set()

    def _add(sig: Any) -> None:
        s = str(sig or "").strip()
        if s and s not in seen and len(ordered) < max_signals:
            seen.add(s)
            ordered.append(s)

    for s in report.get("suggested_recapture_signals") or []:
        _add(s)
    b_rep = report.get("dft_boundary_transform_report") or {}
    for s in b_rep.get("recommended_boundary_recapture_signals") or []:
        _add(s)
    sb = report.get("shift_broken_analysis") or {}
    for comp in sb.get("competing_diagnoses") or []:
        if isinstance(comp, dict):
            for s in comp.get("suggested_missing_signals") or []:
                _add(s)
    fc = report.get("failure_coordinates") or {}
    _add(fc.get("broken_cell_rtl_signal"))

    pref = tb_hierarchy_prefix.rstrip(".")
    hier_refs = [f"{pref}.{s}" if pref and "." not in s else s for s in ordered]
    dumpvars_snippet = f"$dumpvars(0, {', '.join(hier_refs)});" if hier_refs else ""
    fsdb2vcd_cmd = (
        f"fsdb2vcd dump.fsdb -o pass2_slice.vcd -s {' '.join(hier_refs)}" if hier_refs else ""
    )
    return ToolResponse(
        tool_name="plan_minimal_recapture_signals",
        ok=True,
        status="RECAPTURE_PLANNED" if ordered else "NO_RECAPTURE_NEEDED",
        payload={
            "requested_signals": ordered,
            "hierarchical_refs": hier_refs,
            "verilog_dumpvars_snippet": dumpvars_snippet,
            "fsdb2vcd_command": fsdb2vcd_cmd,
        },
    )


# ======================================================================
# F8: Sole Authoritative Evidence Grade Sealer & Certificate Emitter
# ======================================================================

def seal_evidence_grade_certificate(report: Dict[str, Any]) -> ToolResponse:
    """
    F8: Sole authoritative pure function minting the `L0..L5` Evidence Grade and a
    tamper-evident SHA-256 certificate digest over the formal proof artifacts.
    """
    ev_ir = EvidenceIR(
        admission_status=str(report.get("admission_status") or "INPUT_VALIDATED"),
        admission_statuses=list(report.get("admission_statuses") or ["INPUT_VALIDATED"]),
        evidence_status=str(report.get("evidence_status") or "DIVERGENCE_LOCATED"),
    )
    grade_rep = EvidenceGradeClassifier.classify(ev_ir, report=report)
    cert_body = {
        "evidence_grade": grade_rep.evidence_grade,
        "evidence_grade_level": grade_rep.evidence_grade_level,
        "report_status": grade_rep.report_status,
        "diagnosed_mode": report.get("diagnosed_mode"),
        "local_cause_signals": grade_rep.local_cause_signals,
        "dimensions": grade_rep.dimensions.to_dict(),
    }
    digest = hashlib.sha256(
        json.dumps(cert_body, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    cert_body["certificate_sha256"] = digest
    return ToolResponse(
        tool_name="seal_evidence_grade_certificate",
        ok=True,
        status=grade_rep.evidence_grade,
        payload=cert_body,
    )


# ======================================================================
# Machine-Readable Agent / MCP Tool Schemas
# ======================================================================

def get_agent_tool_schemas() -> List[Dict[str, Any]]:
    """Returns JSON schemas for F1..F8 so any LLM/MCP Agent can bind them directly."""
    return [
        {
            "name": "inspect_raw_artifacts",
            "description": "F1: Content-based blind discovery of customer dump files, VCD hierarchy prefix, unresolved cells, and flog samples.",
            "parameters": {
                "type": "object",
                "properties": {"workspace_dir": {"type": "string"}, "max_flog_samples": {"type": "integer"}},
                "required": ["workspace_dir"],
            },
        },
        {
            "name": "verify_spec_and_admission",
            "description": "F2: Deterministic Agent Hallucination Firewall (IC1-IC5, OCC net existence, MBFF contract, and protocol consistency).",
            "parameters": {
                "type": "object",
                "properties": {
                    "netlist_path": {"type": "string"},
                    "scan_spec_path": {"type": "string"},
                    "vcd_path": {"type": "string"},
                    "flog_path": {"type": "string"},
                    "scandef_path": {"type": "string"},
                    "stil_path": {"type": "string"},
                    "dialect_profile_path": {"type": "string"},
                },
                "required": ["netlist_path", "scan_spec_path"],
            },
        },
        {
            "name": "evaluate_dft_shell_stack",
            "description": "F3: Evaluate outer DFT hardware shells (SSN/1500/Pipeline/EDT/OCC) and project coordinates inward.",
            "parameters": {
                "type": "object",
                "properties": {"scan_spec_path": {"type": "string"}, "vcd_path": {"type": "string"}, "flog_path": {"type": "string"}},
                "required": ["scan_spec_path"],
            },
        },
        {
            "name": "locate_first_divergence",
            "description": "F4: Pinpoint earliest causal divergence cycle and scan cell coordinate (L1).",
            "parameters": {
                "type": "object",
                "properties": {"scan_spec_path": {"type": "string"}, "vcd_path": {"type": "string"}, "flog_path": {"type": "string"}},
                "required": ["scan_spec_path", "vcd_path"],
            },
        },
        {
            "name": "prove_local_coi_sat",
            "description": "F5: Run local COI formal provers (Shift MBD, Dual-Rail Capture-X, EDT MaxSAT, COI Dynamic Timing).",
            "parameters": {
                "type": "object",
                "properties": {
                    "netlist_path": {"type": "string"},
                    "vcd_path": {"type": "string"},
                    "scan_spec_path": {"type": "string"},
                    "out_dir": {"type": "string"},
                },
                "required": ["netlist_path", "vcd_path", "scan_spec_path", "out_dir"],
            },
        },
        {
            "name": "solve_joint_coverage_maxsat",
            "description": "F6: Compute verified cross-pattern and multi-fault explanation coverage via MaxSAT.",
            "parameters": {
                "type": "object",
                "properties": {"report": {"type": "object"}, "flog_path": {"type": "string"}},
                "required": ["report"],
            },
        },
        {
            "name": "plan_minimal_recapture_signals",
            "description": "F7: Compute minimal Pass-2 signal recapture set and emit $dumpvars / fsdb2vcd commands.",
            "parameters": {
                "type": "object",
                "properties": {"report": {"type": "object"}, "tb_hierarchy_prefix": {"type": "string"}},
                "required": ["report"],
            },
        },
        {
            "name": "seal_evidence_grade_certificate",
            "description": "F8: Sole authoritative function sealing L0-L5 Evidence Grade and tamper-evident SHA-256 certificate.",
            "parameters": {
                "type": "object",
                "properties": {"report": {"type": "object"}},
                "required": ["report"],
            },
        },
    ]
