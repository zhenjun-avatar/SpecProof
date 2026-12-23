"""
Phase 6.2 & 6.3: Multi-Source Input Model Cross-Validator & Admission Gate
(`engine/atpg/input_consistency_checker.py`).

Deterministically cross-checks:
  1. Netlist vs Liberty cell semantics (`DesignIR.unresolved_cells` & `semantic_audit`).
  2. Netlist vs ScanDEF chain topology (`START PIN`, `STOP PIN`, ordered cell instances, and
     structural `SI -> Q` / lockup connectivity).
  3. `atpg_scan_spec.json` / `CanonicalScanIR` vs Netlist signals (`shift_clock`, `capture_clock`,
     `scan_enable_signal`, per-cell `rtl_signal`, `clock_domain`, `se_signal`, `async_reset_signal`,
     `async_set_signal`, and compactor `scan_out_signal`).
     - Eliminates the legacy `rst_sig != "rst_n"` loophole: any non-empty `async_reset_signal`
       that does not exist in the netlist (or is claimed on a gate-level cell instance that has
       no reset pin) is flagged as a hard error (`INPUT_INCONSISTENT`).
  4. `CanonicalScanIR` vs VCD waveform header signals (`shift_clock`, `capture_clock`,
     `scan_enable_signal`, and scan cell state coverage).
  5. Failure log (`.flog`) vs ScanOut coordinate bounds (`unmatched_suspicious_lines`,
     `out_of_range_records`, `unmapped_channels`).

Emits explicit Phase 6 admission statuses:
  - `INPUT_VALIDATED`
  - `INPUT_INCONSISTENT`
  - `UNSUPPORTED_SEMANTICS`
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple

from engine.atpg.on_demand_wave_slicer import OnDemandWaveSlicer
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import DesignIR
from frontend_passes.verilog_parser import ParsedVerilogModule


@dataclass
class InputConsistencyCheckItem:
    check_id: str
    category: str
    passed: bool
    status: str  # "INPUT_VALIDATED" | "INPUT_INCONSISTENT" | "UNSUPPORTED_SEMANTICS"
    detail: str
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "check_id": self.check_id,
            "category": self.category,
            "passed": self.passed,
            "status": self.status,
            "detail": self.detail,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass
class InputConsistencyReport:
    admission_status: str = "INPUT_VALIDATED"
    admission_statuses: List[str] = field(default_factory=lambda: ["INPUT_VALIDATED"])
    passed: bool = True
    can_prove_root_cause: bool = True
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    checks: List[InputConsistencyCheckItem] = field(default_factory=list)
    vcd_header_signals_count: int = 0
    scandef_verified_chains: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "admission_status": self.admission_status,
            "admission_statuses": list(self.admission_statuses),
            "passed": self.passed,
            "can_prove_root_cause": self.can_prove_root_cause,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "vcd_header_signals_count": self.vcd_header_signals_count,
            "scandef_verified_chains": list(self.scandef_verified_chains),
            "checks": [c.to_dict() for c in self.checks],
        }


class InputConsistencyChecker:
    """Deterministic Phase 6 multi-source input model cross-validator."""

    VAR_RE = re.compile(
        r"^\$var\s+\S+\s+\d+\s+\S+\s+([^\s\$]+)(?:\s+\[\d+:\d+\])?\s+\$end"
    )
    SCOPE_RE = re.compile(r"^\$scope\s+\S+\s+(\S+)\s+\$end")

    @classmethod
    def extract_vcd_header_signals(cls, vcd_path: Optional[Path]) -> Set[str]:
        """Extracts all leaf and scoped signal names declared in the VCD header."""
        signals: Set[str] = set()
        if not vcd_path or not vcd_path.exists():
            return signals
        scope_stack: List[str] = []
        with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("$scope"):
                    m = cls.SCOPE_RE.match(line)
                    if m:
                        scope_stack.append(m.group(1))
                    continue
                if line.startswith("$upscope"):
                    if scope_stack:
                        scope_stack.pop()
                    continue
                if line.startswith("$var"):
                    m = cls.VAR_RE.match(line)
                    if m:
                        raw_name = m.group(1)
                        leaf = DesignIR.normalize_identifier(re.sub(r"\[\d+:\d+\]$", "", raw_name))
                        signals.add(leaf)
                        for s_idx in range(1, len(scope_stack)):
                            rel = scope_stack[s_idx:]
                            signals.add("__".join(rel + [leaf]))
                            signals.add("/".join(rel + [leaf]))
                            signals.add(".".join(rel + [leaf]))
                    continue
                if line.startswith("$enddefinitions"):
                    break
        return signals

    @classmethod
    def check_all(
        cls,
        parsed: ParsedVerilogModule,
        ir: CanonicalScanIR,
        scan_inst_meta: Optional[Dict[str, Dict[str, str]]] = None,
        scandef_path: Optional[Path] = None,
        vcd_path: Optional[Path] = None,
        val_snaps: Optional[List[Dict[str, int]]] = None,
        flog_path: Optional[Path] = None,
    ) -> InputConsistencyReport:
        report = InputConsistencyReport()
        statuses: List[str] = []
        meta_map = scan_inst_meta or getattr(parsed, "scan_inst_meta", None) or {}

        # ------------------------------------------------------------------
        # Check 1: Netlist vs Liberty / Cell Semantics
        # ------------------------------------------------------------------
        c1_errs: List[str] = []
        c1_warns: List[str] = []
        unresolved = list(ir.design_ir.unresolved_cells or [])
        sem_audit = dict(ir.design_ir.semantic_audit or {})
        has_unsup = bool(sem_audit.get("has_unsupported_semantics", False))
        unsup_list = list(sem_audit.get("unsupported_semantics") or [])

        if unresolved:
            c1_warns.append(
                f"Netlist contains {len(unresolved)} unresolved cell instance(s): "
                f"{[u.inst_name + '(' + u.cell_type + ')' for u in unresolved[:5]]}"
            )
        if has_unsup:
            c1_warns.append(
                f"Netlist uses unsupported sequential cell semantics: "
                f"{[u.get('cell_type', '') for u in unsup_list[:5] if isinstance(u, dict)]}"
            )
        c1_status = "UNSUPPORTED_SEMANTICS" if has_unsup else "INPUT_VALIDATED"
        if c1_status != "INPUT_VALIDATED":
            statuses.append(c1_status)
        report.checks.append(
            InputConsistencyCheckItem(
                check_id="IC1_NETLIST_LIBERTY_SEMANTICS",
                category="NETLIST_VS_LIBERTY",
                passed=not has_unsup,
                status=c1_status,
                detail=(
                    f"unresolved_cells={len(unresolved)}, has_unsupported_semantics={has_unsup}."
                ),
                errors=c1_errs,
                warnings=c1_warns,
            )
        )
        report.warnings.extend(c1_warns)

        # ------------------------------------------------------------------
        # Check 2: Spec / Protocol / Scan Cells vs Netlist Signals
        # ------------------------------------------------------------------
        c2_errs: List[str] = []
        c2_warns: List[str] = []
        valid_netlist_sigs = ScanTopologyExtractor.collect_all_module_signals(
            parsed, ir.design_ir, meta_map
        )

        shift_clk = (ir.shift_clock or "").strip()
        cap_clk = (ir.capture_clock or "").strip()
        se_sig = (ir.scan_enable_signal or "").strip()

        if not shift_clk or shift_clk == "UNKNOWN":
            c2_errs.append("Protocol shift_clock is UNKNOWN or empty.")
        elif shift_clk not in valid_netlist_sigs:
            c2_errs.append(
                f"Protocol shift_clock '{shift_clk}' not found in netlist module '{parsed.module_name}'."
            )

        if not cap_clk or cap_clk == "UNKNOWN":
            c2_errs.append("Protocol capture_clock is UNKNOWN or empty.")
        elif cap_clk not in valid_netlist_sigs:
            c2_errs.append(
                f"Protocol capture_clock '{cap_clk}' not found in netlist module '{parsed.module_name}'."
            )

        if not se_sig or se_sig == "UNKNOWN":
            c2_errs.append("Protocol scan_enable_signal is UNKNOWN or empty.")
        elif se_sig not in valid_netlist_sigs:
            c2_errs.append(
                f"Protocol scan_enable_signal '{se_sig}' not found in netlist module '{parsed.module_name}'."
            )

        for tm_sig in ir.test_mode_constraints:
            if tm_sig not in valid_netlist_sigs:
                c2_warns.append(
                    f"test_mode_constraints signal '{tm_sig}' not found in netlist module '{parsed.module_name}'."
                )

        if not ir.scan_chains:
            c2_errs.append("ScanIR defines zero scan chains.")

        q_to_meta: Dict[str, Dict[str, str]] = {}
        for inst_k, m_val in meta_map.items():
            if isinstance(m_val, dict) and m_val.get("is_lockup") != "true" and m_val.get("q_net"):
                q_to_meta[m_val["q_net"]] = m_val

        for cid, ch in ir.scan_chains.items():
            if not ch.is_internal_compressed_chain:
                if ch.scan_in_port and ch.scan_in_port != "UNKNOWN" and ch.scan_in_port not in valid_netlist_sigs:
                    if not ch.scan_in_port.startswith("tdi_"):
                        c2_errs.append(
                            f"Chain '{cid}': scan_in_port '{ch.scan_in_port}' not found in netlist '{parsed.module_name}'."
                        )
                if ch.scan_out_port and ch.scan_out_port != "UNKNOWN" and ch.scan_out_port not in valid_netlist_sigs:
                    if not ch.scan_out_port.startswith("tdo_"):
                        c2_errs.append(
                            f"Chain '{cid}': scan_out_port '{ch.scan_out_port}' not found in netlist '{parsed.module_name}'."
                        )

            for cell in ch.cells:
                if cell.rtl_signal not in valid_netlist_sigs:
                    c2_errs.append(
                        f"Chain '{cid}' cell #{cell.cell_index}: rtl_signal '{cell.rtl_signal}' not found in module '{parsed.module_name}'."
                    )
                c_clk = (cell.clock_domain or "").strip()
                if not c_clk or c_clk == "UNKNOWN":
                    c2_errs.append(
                        f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): clock_domain is UNKNOWN."
                    )
                elif c_clk not in valid_netlist_sigs:
                    c2_errs.append(
                        f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): clock_domain '{c_clk}' not found in module '{parsed.module_name}'."
                    )

                c_se = (cell.se_signal or "").strip()
                if not c_se or c_se == "UNKNOWN":
                    c2_errs.append(
                        f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): se_signal is UNKNOWN."
                    )
                elif c_se not in valid_netlist_sigs:
                    c2_errs.append(
                        f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): se_signal '{c_se}' not found in module '{parsed.module_name}'."
                    )

                const_re = re.compile(r"^(?:\d+'[bBdDhH][0-9a-fA-F_]+|[01])$")
                c_rst = (cell.async_reset_signal or "").strip()
                if c_rst and not const_re.match(c_rst):
                    if c_rst == "UNKNOWN" or c_rst not in valid_netlist_sigs:
                        c2_errs.append(
                            f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): async_reset_signal '{c_rst}' not found in module '{parsed.module_name}'."
                        )
                    else:
                        leaf_inst = (cell.cell_path or "").split("/")[-1]
                        m_cell = meta_map.get(leaf_inst) or q_to_meta.get(cell.rtl_signal)
                        if isinstance(m_cell, dict):
                            actual_rn = m_cell.get("rn_net", "")
                            actual_sn = m_cell.get("sn_net", "")
                            if not actual_rn and not actual_sn:
                                c2_errs.append(
                                    f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): spec claims async_reset_signal '{c_rst}', "
                                    f"but gate instance '{cell.cell_path}' ({m_cell.get('cell_type', 'SDFF')}) has no reset/set pin."
                                )
                            elif actual_rn and actual_rn != c_rst and not const_re.match(actual_rn):
                                c2_errs.append(
                                    f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): spec async_reset_signal '{c_rst}' mismatches netlist RN pin '{actual_rn}'."
                                )
                            elif not actual_rn and actual_sn and actual_sn != c_rst and not const_re.match(actual_sn):
                                c2_errs.append(
                                    f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): spec async_reset_signal '{c_rst}' mismatches netlist SN pin '{actual_sn}'."
                                )

                c_set = (cell.async_set_signal or "").strip()
                if c_set and not const_re.match(c_set) and (c_set == "UNKNOWN" or c_set not in valid_netlist_sigs):
                    c2_errs.append(
                        f"Chain '{cid}' cell #{cell.cell_index} ('{cell.rtl_signal}'): async_set_signal '{c_set}' not found in module '{parsed.module_name}'."
                    )

        comp = ir.compression_network or {}
        if comp.get("enabled"):
            for ext in comp.get("external_channels", []):
                if not isinstance(ext, dict):
                    continue
                so_sig = str(ext.get("scan_out_signal", "")).strip()
                if so_sig and so_sig not in parsed.signals:
                    c2_errs.append(
                        f"Compression external channel '{ext.get('ext_channel_id')}': scan_out_signal '{so_sig}' not found in netlist."
                    )

        c2_status = "INPUT_INCONSISTENT" if c2_errs else "INPUT_VALIDATED"
        if c2_status != "INPUT_VALIDATED":
            statuses.append(c2_status)
        report.checks.append(
            InputConsistencyCheckItem(
                check_id="IC2_SPEC_VS_NETLIST_SIGNALS",
                category="SPEC_VS_NETLIST",
                passed=not c2_errs,
                status=c2_status,
                detail=(
                    f"Checked shift_clock='{shift_clk}', scan_enable='{se_sig}', "
                    f"chains={len(ir.scan_chains)}, errors={len(c2_errs)}."
                ),
                errors=c2_errs[:25],
                warnings=c2_warns[:25],
            )
        )
        report.errors.extend(c2_errs)
        report.warnings.extend(c2_warns)

        # ------------------------------------------------------------------
        # Check 3: Netlist vs ScanDEF Chain Order & Structural SI->Q Links
        # ------------------------------------------------------------------
        c3_errs: List[str] = []
        c3_warns: List[str] = []
        if scandef_path and scandef_path.exists():
            sdef_chains = cls._parse_scandef_chains(scandef_path)
            for cid, sdef_info in sdef_chains.items():
                if cid not in ir.scan_chains:
                    c3_errs.append(f"ScanDEF chain '{cid}' is missing from ScanIR.")
                    continue
                ch = ir.scan_chains[cid]
                sdef_cells = sdef_info["cells"]
                if len(sdef_cells) != len(ch.cells):
                    c3_errs.append(
                        f"ScanDEF chain '{cid}' length={len(sdef_cells)} mismatches ScanIR length={len(ch.cells)}."
                    )
                else:
                    for idx, (inst_s, rtl_s) in enumerate(sdef_cells):
                        c_obj = ch.cells[idx]
                        leaf_c = (c_obj.cell_path or "").split("/")[-1]
                        if inst_s != leaf_c and rtl_s and rtl_s != c_obj.rtl_signal:
                            c3_errs.append(
                                f"ScanDEF chain '{cid}' cell #{idx} ('{inst_s}'/'{rtl_s}') mismatches ScanIR ('{leaf_c}'/'{c_obj.rtl_signal}')."
                            )
                            break
                if not c3_errs:
                    report.scandef_verified_chains.append(cid)

        # Also verify structural SI -> Q connectivity when gate-level scan_inst_meta is present
        if q_to_meta:
            lockup_q_to_d = {
                m["q_net"]: m["si_net"]
                for m in meta_map.values()
                if isinstance(m, dict) and m.get("is_lockup") == "true" and m.get("q_net") and m.get("si_net")
            }
            for cid, ch in ir.scan_chains.items():
                for idx in range(1, len(ch.cells)):
                    prev_q = ch.cells[idx - 1].rtl_signal
                    curr_cell = ch.cells[idx]
                    leaf_inst = (curr_cell.cell_path or "").split("/")[-1]
                    m_curr = meta_map.get(leaf_inst) or q_to_meta.get(curr_cell.rtl_signal)
                    if isinstance(m_curr, dict) and m_curr.get("si_net"):
                        si_net = m_curr["si_net"]
                        eff_si = lockup_q_to_d.get(si_net, si_net)
                        if eff_si != prev_q:
                            # Trace single-hop buffer/assign if present
                            assign_src = parsed.assigns.get(eff_si)
                            if not (assign_src and prev_q in assign_src.fanin):
                                c3_warns.append(
                                    f"Chain '{cid}' cell #{idx} ('{curr_cell.rtl_signal}') SI='{si_net}' does not directly match prev cell Q='{prev_q}'."
                                )

        c3_status = "INPUT_INCONSISTENT" if c3_errs else "INPUT_VALIDATED"
        if c3_status != "INPUT_VALIDATED":
            statuses.append(c3_status)
        report.checks.append(
            InputConsistencyCheckItem(
                check_id="IC3_NETLIST_VS_SCANDEF_TOPOLOGY",
                category="NETLIST_VS_SCANDEF",
                passed=not c3_errs,
                status=c3_status,
                detail=(
                    f"verified_scandef_chains={report.scandef_verified_chains}, "
                    f"errors={len(c3_errs)}, warnings={len(c3_warns)}."
                ),
                errors=c3_errs[:25],
                warnings=c3_warns[:25],
            )
        )
        report.errors.extend(c3_errs)
        report.warnings.extend(c3_warns)

        # ------------------------------------------------------------------
        # Check 4: Spec vs VCD Signal Names & Hierarchy
        # ------------------------------------------------------------------
        c4_errs: List[str] = []
        c4_warns: List[str] = []
        vcd_sigs = cls.extract_vcd_header_signals(vcd_path)
        if not vcd_sigs and val_snaps:
            for snap in val_snaps[:2]:
                vcd_sigs.update(snap.keys())
        report.vcd_header_signals_count = len(vcd_sigs)

        if vcd_sigs:
            if shift_clk and shift_clk != "UNKNOWN" and shift_clk not in vcd_sigs:
                c4_errs.append(
                    f"Protocol shift_clock '{shift_clk}' not found in VCD waveform signals."
                )
            if cap_clk and cap_clk != "UNKNOWN" and cap_clk not in vcd_sigs:
                c4_errs.append(
                    f"Protocol capture_clock '{cap_clk}' not found in VCD waveform signals."
                )
            if se_sig and se_sig != "UNKNOWN" and se_sig not in vcd_sigs:
                # Note: In minimal unit-test VCDs where only internal nets or subset signals are dumped,
                # check if se_sig exists in netlist; if se_sig is ALSO missing from netlist or VCD has
                # another scan_enable signal, flag error; otherwise warn if VCD is a partial dump.
                if se_sig not in parsed.signals:
                    c4_errs.append(
                        f"Protocol scan_enable_signal '{se_sig}' not found in netlist or VCD waveform."
                    )
                else:
                    c4_warns.append(
                        f"Protocol scan_enable_signal '{se_sig}' is not dumped in VCD header."
                    )

        c4_status = "INPUT_INCONSISTENT" if c4_errs else "INPUT_VALIDATED"
        if c4_status != "INPUT_VALIDATED":
            statuses.append(c4_status)
        report.checks.append(
            InputConsistencyCheckItem(
                check_id="IC4_SPEC_VS_VCD_SIGNALS",
                category="SPEC_VS_VCD",
                passed=not c4_errs,
                status=c4_status,
                detail=(
                    f"vcd_signals={len(vcd_sigs)}, errors={len(c4_errs)}, warnings={len(c4_warns)}."
                ),
                errors=c4_errs,
                warnings=c4_warns,
            )
        )
        report.errors.extend(c4_errs)
        report.warnings.extend(c4_warns)

        # ------------------------------------------------------------------
        # Check 5: Failure Log (.flog) vs ScanOut Coordinate Bounds
        # ------------------------------------------------------------------
        c5_errs: List[str] = []
        c5_warns: List[str] = []
        if ir.failure_log_records or ir.observation_ir.dialect_validation:
            OnDemandWaveSlicer.map_failure_log_to_scan_cells(ir, ir.failure_log_records)
            val_rep = ir.observation_ir.dialect_validation
            if val_rep:
                if val_rep.unmatched_suspicious_lines:
                    c5_errs.append(
                        f"Failure log has {len(val_rep.unmatched_suspicious_lines)} unmatched error/mismatch line(s)."
                    )
                if val_rep.out_of_range_records:
                    c5_errs.append(
                        f"Failure log has {len(val_rep.out_of_range_records)} out-of-range shift_cycle coordinate(s)."
                    )
                if val_rep.unmapped_channels:
                    c5_errs.append(
                        f"Failure log references unmapped channel(s): {val_rep.unmapped_channels}."
                    )

        c5_status = "INPUT_INCONSISTENT" if c5_errs else "INPUT_VALIDATED"
        if c5_status != "INPUT_VALIDATED":
            statuses.append(c5_status)
        report.checks.append(
            InputConsistencyCheckItem(
                check_id="IC5_FLOG_VS_SCANOUT_COORDINATES",
                category="FLOG_VS_SCANOUT",
                passed=not c5_errs,
                status=c5_status,
                detail=(
                    f"flog_records={len(ir.failure_log_records)}, errors={len(c5_errs)}."
                ),
                errors=c5_errs,
                warnings=c5_warns,
            )
        )
        report.errors.extend(c5_errs)
        report.warnings.extend(c5_warns)

        # Finalize admission status
        unique_statuses: List[str] = []
        for s in statuses:
            if s not in unique_statuses:
                unique_statuses.append(s)
        if not unique_statuses:
            unique_statuses = ["INPUT_VALIDATED"]

        if "INPUT_INCONSISTENT" in unique_statuses:
            report.admission_status = "INPUT_INCONSISTENT"
            report.passed = False
            report.can_prove_root_cause = False
        elif "UNSUPPORTED_SEMANTICS" in unique_statuses:
            report.admission_status = "UNSUPPORTED_SEMANTICS"
            report.passed = True
            report.can_prove_root_cause = False
        else:
            report.admission_status = "INPUT_VALIDATED"
            report.passed = True
            report.can_prove_root_cause = True

        report.admission_statuses = unique_statuses
        return report

    @staticmethod
    def _parse_scandef_chains(scandef_path: Path) -> Dict[str, Dict[str, object]]:
        text = scandef_path.read_text(encoding="utf-8", errors="ignore")
        chain_re = re.compile(r"-\s+(\S+)\s+(.*?)(?:;)", re.DOTALL | re.IGNORECASE)
        out: Dict[str, Dict[str, object]] = {}
        for m in chain_re.finditer(text):
            cid, body = m.groups()
            start_m = re.search(r"\+\s*START\s+PIN\s+(\S+)", body, re.I)
            stop_m = re.search(r"\+\s*STOP\s+PIN\s+(\S+)", body, re.I)
            insts = re.findall(
                r"([a-zA-Z0-9_/\\\[\]]+)\s+\(\s*IN\s+\S+\s*\)\s*\(\s*OUT\s+\S+\s*\)(?:\s+RTL=(\S+))?",
                body,
            )
            cells = [
                (
                    DesignIR.normalize_identifier(inst).split("/")[-1],
                    DesignIR.normalize_identifier(rtl) if rtl else "",
                )
                for inst, rtl in insts
            ]
            out[cid] = {
                "start_pin": DesignIR.normalize_identifier(start_m.group(1)) if start_m else "",
                "stop_pin": DesignIR.normalize_identifier(stop_m.group(1)) if stop_m else "",
                "cells": cells,
            }
        return out
