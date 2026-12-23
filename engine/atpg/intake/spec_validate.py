"""ATPG scan spec and multi-source input/protocol consistency gate."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from engine.atpg.input_consistency_checker import InputConsistencyChecker
from engine.atpg.protocol_consistency_checker import ProtocolConsistencyChecker
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from frontend_passes.gate_liberty_compiler import GateLibertyCompiler
from frontend_passes.hierarchy_elaborator import HierarchyElaborator


def validate_spec(
    spec_path: Path,
    rtl_or_filelist: Path,
    liberty_path: Optional[Path] = None,
    scandef_path: Optional[Path] = None,
    stil_path: Optional[Path] = None,
    tcd_path: Optional[Path] = None,
    vcd_path: Optional[Path] = None,
    flog_path: Optional[Path] = None,
    dialect_profile_path: Optional[Path] = None,
    golden_vcd_path: Optional[Path] = None,
    tb_path: Optional[Path] = None,
    golden_tb_path: Optional[Path] = None,
) -> dict:
    errors: List[str] = []
    warnings: List[str] = []

    if not spec_path.exists():
        return {
            "status": "FAIL",
            "admission_status": "INPUT_INCONSISTENT",
            "admission_statuses": ["INPUT_INCONSISTENT"],
            "errors": [f"Spec file not found: {spec_path}"],
            "warnings": [],
        }

    ir = ATPGFormatAdapters.load_canonical_ir(
        scan_spec_json=spec_path,
        stil_path=stil_path,
        scandef_path=scandef_path,
        tcd_report_path=tcd_path,
        failure_log_path=flog_path,
        dialect_profile_path=dialect_profile_path,
    )

    scan_inst_meta = {}
    if rtl_or_filelist.suffix.lower() in (".f", ".flist"):
        parsed, _ = HierarchyElaborator.elaborate_filelist(rtl_or_filelist)
    else:
        parsed, scan_inst_meta = GateLibertyCompiler.compile_gate_netlist(
            rtl_or_filelist, liberty_path=liberty_path
        )
        design_ir = scan_inst_meta.pop("__design_ir__", None)
        if design_ir is not None:
            ir.design_ir = design_ir

    input_report = InputConsistencyChecker.check_all(
        ir=ir,
        parsed=parsed,
        scan_inst_meta=scan_inst_meta,
        scandef_path=scandef_path,
        vcd_path=vcd_path,
        flog_path=flog_path,
    )
    errors.extend(input_report.errors)
    warnings.extend(input_report.warnings)

    admission_statuses: List[str] = list(input_report.admission_statuses)

    protocol_report_dict = None
    if vcd_path is not None or tb_path is not None or golden_vcd_path is not None:
        total_vcd_cycles = 0
        if vcd_path is not None and vcd_path.exists():
            clk_cands = tuple(
                c
                for c in (ir.shift_clock, ir.capture_clock, "clk_i", "clk")
                if c and c != "UNKNOWN"
            )
            total_vcd_cycles = ProtocolConsistencyChecker._count_vcd_clock_cycles(
                vcd_path, clk_cands
            )
        proto_report = ProtocolConsistencyChecker.check_all(
            ir=ir,
            vcd_path=vcd_path,
            total_cycles=total_vcd_cycles if total_vcd_cycles > 0 else None,
            golden_vcd_path=golden_vcd_path,
            tb_path=tb_path,
            golden_tb_path=golden_tb_path,
        )
        protocol_report_dict = proto_report.to_dict()
        errors.extend(proto_report.discrepancies)
        for st in proto_report.admission_statuses:
            if st != "INPUT_VALIDATED" and st not in admission_statuses:
                admission_statuses.append(st)

    non_valid = [s for s in admission_statuses if s != "INPUT_VALIDATED"]
    if non_valid:
        admission_statuses = non_valid
    else:
        admission_statuses = ["INPUT_VALIDATED"]

    if "UNSUPPORTED_SEMANTICS" in admission_statuses:
        primary_admission = "UNSUPPORTED_SEMANTICS"
    elif "INPUT_INCONSISTENT" in admission_statuses:
        primary_admission = "INPUT_INCONSISTENT"
    elif "PROTOCOL_MISMATCH" in admission_statuses:
        primary_admission = "PROTOCOL_MISMATCH"
    elif "REFERENCE_MISMATCH" in admission_statuses:
        primary_admission = "REFERENCE_MISMATCH"
    else:
        primary_admission = "INPUT_VALIDATED"

    passed = len(errors) == 0 and primary_admission == "INPUT_VALIDATED"
    result = {
        "status": "PASS" if passed else "FAIL",
        "admission_status": primary_admission,
        "admission_statuses": admission_statuses,
        "chains_checked": len(ir.scan_chains),
        "cells_checked": sum(len(c.cells) for c in ir.scan_chains.values()),
        "errors": errors,
        "warnings": warnings,
        "input_consistency": input_report.to_dict(),
    }
    if protocol_report_dict is not None:
        result["protocol_consistency"] = protocol_report_dict
    return result
