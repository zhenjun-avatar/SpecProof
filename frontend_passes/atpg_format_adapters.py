"""
Layer 3: Multi-Vendor ATPG Format Adapters & Declarative Dialect Profile Engine
(`frontend_passes/atpg_format_adapters.py`).

Decouples multi-vendor DFT/ATPG file formats from the SpecProof deterministic SAT/MaxSAT
diagnosis primitives via the Six-Model `CanonicalScanIR` (`DesignIR`, `ScanIR`, `ProtocolIR`,
`TimelineIR`, `ObservationIR`, `EvidenceIR`):
  1. Rule-Driven Text Formats (Declarative Dialect Profiles with `builtin -> vendor -> project` precedence):
     - Failure Logs (`.flog` / `.diag` across Synopsys TMAX/VCS, Siemens Tessent, Cadence Modus/Xcelium, custom pipe/CSV)
     - Tabular Scan Cell Reports (`.tcd` / `report_scan_cells` / CSV)
     - Tracks unmatched suspicious lines and out-of-range coordinates in `DialectValidationReport`!
  2. Structured Language Formats:
     - IEEE 1450.0 / 1450.1 STIL (`.spf` / `.stil`) including `SignalGroups` bus unpacking,
       `ScanStructures`, `\r<N> <char>` RLE, and multi-pattern `Pattern` / `Call` blocks.
     - DEF 5.8 `SCANCHAINS` (`.def` / `.scandef`).
  3. Streaming Three-Valued IEEE 1364 `.vcd` Waveform Provider:
     - Streams line-by-line preserving `'0'`, `'1'`, `'X'`, `'Z'` per bit across shift and capture clock edges.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple, Union

from frontend_passes.canonical_atpg_ir import (
    CanonicalPatternVector,
    CanonicalScanCell,
    CanonicalScanChain,
    CausalIR,
    DesignIR,
    DialectValidationReport,
    EvidenceIR,
    FailureLogRecord,
    ObservationIR,
    ProtocolIR,
    ScanIR,
    TimelineIR,
)


@dataclass
class CanonicalScanIR:
    """
    Unified Six-Model Canonical ATPG Representation (`DesignIR` + `ScanIR` + `ProtocolIR`
    + `TimelineIR` + `ObservationIR` + `EvidenceIR`) with full property compatibility.
    """

    module: str
    vendor_tool: str = "Generic_IEEE1450"
    shift_clock: str = "UNKNOWN"
    capture_clock: str = "UNKNOWN"
    scan_enable_signal: str = "UNKNOWN"
    scan_enable_active_val: int = 1
    test_mode_constraints: Dict[str, int] = field(default_factory=dict)
    edt_configuration_cycles: int = 0
    test_procedure: Dict[str, object] = field(default_factory=dict)
    scan_chains: Dict[str, CanonicalScanChain] = field(default_factory=dict)
    patterns: List[CanonicalPatternVector] = field(default_factory=list)
    compression_network: Dict[str, object] = field(default_factory=dict)
    known_x_sources: List[Dict[str, str]] = field(default_factory=list)
    failure_log_records: List[FailureLogRecord] = field(default_factory=list)
    signal_groups: Dict[str, List[str]] = field(default_factory=dict)
    clock_gating: Dict[str, object] = field(default_factory=dict)
    clock_controllers: List[Dict[str, object]] = field(default_factory=list)
    fabric_network: Dict[str, object] = field(default_factory=dict)
    dft_transform_stack: List[Dict[str, object]] = field(default_factory=list)
    explicit_protocol_fields: Dict[str, str] = field(default_factory=dict)

    # Explicit 6-layer sub-IR models (+ CausalIR for cross-frame origin chains)
    design_ir: DesignIR = field(default_factory=lambda: DesignIR(module_name="top"))
    scan_ir: ScanIR = field(default_factory=ScanIR)
    protocol_ir: ProtocolIR = field(default_factory=ProtocolIR)
    timeline_ir: TimelineIR = field(default_factory=TimelineIR)
    observation_ir: ObservationIR = field(default_factory=ObservationIR)
    causal_ir: CausalIR = field(default_factory=CausalIR)
    evidence_ir: EvidenceIR = field(default_factory=EvidenceIR)

    def sync_sub_models(self) -> None:
        """Synchronizes top-level fields with the 6 semantic IR sub-models."""
        self.design_ir.module_name = self.module
        self.scan_ir.scan_chains = self.scan_chains
        self.scan_ir.compression_network = self.compression_network or {"enabled": False}
        self.scan_ir.fabric_network = self.fabric_network or {"enabled": False}
        self.scan_ir.dft_transform_stack = list(self.dft_transform_stack)
        self.protocol_ir.vendor_tool = self.vendor_tool
        self.protocol_ir.shift_clock = self.shift_clock
        self.protocol_ir.capture_clock = self.capture_clock
        self.protocol_ir.scan_enable_signal = self.scan_enable_signal
        self.protocol_ir.scan_enable_active_val = self.scan_enable_active_val
        self.protocol_ir.test_mode_constraints = self.test_mode_constraints
        self.protocol_ir.edt_configuration_cycles = self.edt_configuration_cycles
        self.protocol_ir.signal_groups = self.signal_groups
        self.protocol_ir.test_procedure = dict(self.test_procedure)
        self.protocol_ir.clock_controllers = list(self.clock_controllers)
        self.timeline_ir.patterns = self.patterns
        self.timeline_ir.build_pattern_expectations(self.scan_chains)
        # Attach sampling contract early so mapper / grade fail-closed work before wave build.
        if self.test_procedure or self.timeline_ir.sampling_policy is None:
            from engine.atpg.sampling_semantics import SamplingPolicy

            self.timeline_ir.sampling_policy = SamplingPolicy.from_test_procedure(self.test_procedure)
        self.observation_ir.failure_log_records = self.failure_log_records

    def to_spec_dict(self) -> dict:
        self.sync_sub_models()
        spec_out: Dict[str, object] = {
            "schema_version": "1.0.0",
            "module": self.module,
            "vendor_tool": self.vendor_tool,
            "test_protocol": {
                "shift_clock": self.shift_clock,
                "capture_clock": self.capture_clock,
                "scan_enable_signal": self.scan_enable_signal,
                "scan_enable_active_val": self.scan_enable_active_val,
                "test_mode_constraints": self.test_mode_constraints,
                "edt_configuration_cycles": self.edt_configuration_cycles,
                "capture_pulse_count": self.protocol_ir.capture_pulse_count,
                "capture_clock_sequence": list(self.protocol_ir.capture_clock_sequence),
                "signal_groups": self.signal_groups,
                "test_procedure": self.test_procedure,
            },
            "scan_chains": [ch.to_dict() for ch in self.scan_chains.values()],
            "compression_network": self.compression_network or {"enabled": False},
            "known_x_sources": self.known_x_sources,
            "canonical_ir_models": {
                "design_ir": self.design_ir.to_dict(),
                "protocol_ir": self.protocol_ir.to_dict(),
                "observation_ir": self.observation_ir.to_dict(),
            },
        }
        if self.clock_gating:
            spec_out["clock_gating"] = dict(self.clock_gating)
        if self.clock_controllers:
            spec_out["clock_controllers"] = list(self.clock_controllers)
        if self.fabric_network and self.fabric_network.get("enabled"):
            spec_out["fabric_network"] = dict(self.fabric_network)
        if self.dft_transform_stack:
            spec_out["dft_transform_stack"] = list(self.dft_transform_stack)
        return spec_out


class ATPGFormatAdapters:
    """Unified multi-vendor parser, declarative dialect engine, and normalizer into `CanonicalScanIR`."""

    CHAIN_HDR_RE = re.compile(r'ScanChain\s+"([^"]+)"\s*\{', re.IGNORECASE)
    SCAN_IN_RE = re.compile(r'ScanIn\s+"([^"]+)"\s*;', re.IGNORECASE)
    SCAN_OUT_RE = re.compile(r'ScanOut\s+"([^"]+)"\s*;', re.IGNORECASE)
    STIL_CELL_RE = re.compile(
        r'"([^"]+)"\s*([+!])\s*;(?:\s*//\s*RTL=(\S+)\s+BIT=(\d+)(?:\s+CLK=(\S+))?(?:\s+SE=(\S+))?(?:\s+RST=(\S+))?)?'
    )
    SIGNAL_GROUP_RE = re.compile(
        r'"?([a-zA-Z0-9_]+)"?\s*=\s*\'([^\']+)\'\s*;', re.DOTALL
    )
    VEC_ASSIGN_RE = re.compile(r'"?([a-zA-Z0-9_/\[\]]+)"?\s*=\s*([01LHXZPlhxzp\\r\s]+?)\s*;')
    RLE_RE = re.compile(r"\\r(\d+)\s*([01LHXZlhxz])")

    @classmethod
    def expand_stil_rle(cls, raw_vec: str) -> str:
        """Expands IEEE 1450 `\r<count> <char>` run-length repeats and strips whitespace."""
        expanded = cls.RLE_RE.sub(lambda m: m.group(2) * int(m.group(1)), raw_vec)
        return re.sub(r"\s+", "", expanded).upper()

    @classmethod
    def load_dialect_profiles(
        cls,
        record_type: str = "scan_mismatch",
        custom_profile_path: Optional[Path] = None,
    ) -> List[dict]:
        """
        Loads declarative dialect profiles following the precedence order:
          `runtime/custom_profile_path -> project -> vendor -> builtin`
        so project-specific profiles take priority without polluting builtin catalogs.
        """
        profiles: List[dict] = []
        if custom_profile_path and custom_profile_path.exists():
            data = json.loads(custom_profile_path.read_text(encoding="utf-8"))
            if "profiles" in data:
                profiles.extend(
                    p for p in data["profiles"] if p.get("record_type", record_type) == record_type
                )
            elif "line_regex" in data:
                profiles.append(data)

        try:
            from rules import rules_dir

            dialects_dir = rules_dir() / "dialects"
        except Exception:
            dialects_dir = Path(__file__).resolve().parents[1] / "rules" / "dialects"
        builtin_file = (
            dialects_dir / "failure_log_dialects.json"
            if record_type == "scan_mismatch"
            else dialects_dir / "scan_report_dialects.json"
        )
        if builtin_file.exists():
            b_data = json.loads(builtin_file.read_text(encoding="utf-8"))
            profiles.extend(
                p for p in b_data.get("profiles", []) if p.get("record_type") == record_type
            )
        return profiles

    @classmethod
    def load_canonical_ir(
        cls,
        scan_spec_json: Optional[Path] = None,
        stil_path: Optional[Path] = None,
        scandef_path: Optional[Path] = None,
        tcd_report_path: Optional[Path] = None,
        failure_log_path: Optional[Path] = None,
        dialect_profile_path: Optional[Path] = None,
        default_module: str = "top",
    ) -> CanonicalScanIR:
        """Loads and merges any combination of JSON Spec, STIL/SPF, ScanDEF, TCD, and Failure Log."""
        ir = CanonicalScanIR(module=default_module)

        if scan_spec_json and scan_spec_json.exists():
            data = json.loads(scan_spec_json.read_text(encoding="utf-8"))
            ir.module = data.get("module", ir.module)
            ir.vendor_tool = data.get("vendor_tool", ir.vendor_tool)
            tp = data.get("test_protocol", {})
            if "shift_clock" in tp and tp["shift_clock"]:
                ir.shift_clock = str(tp["shift_clock"])
                ir.explicit_protocol_fields["shift_clock"] = ir.shift_clock
            if "capture_clock" in tp and tp["capture_clock"]:
                ir.capture_clock = str(tp["capture_clock"])
                ir.explicit_protocol_fields["capture_clock"] = ir.capture_clock
            elif ir.shift_clock != "UNKNOWN":
                ir.capture_clock = ir.shift_clock
            if "scan_enable_signal" in tp and tp["scan_enable_signal"]:
                ir.scan_enable_signal = str(tp["scan_enable_signal"])
                ir.explicit_protocol_fields["scan_enable_signal"] = ir.scan_enable_signal
            ir.scan_enable_active_val = int(tp.get("scan_enable_active_val", 1))
            ir.edt_configuration_cycles = int(
                tp.get("edt_configuration_cycles", tp.get("edt_Configuration_cycles", 0))
            )
            ir.test_mode_constraints = {
                k: int(v) for k, v in tp.get("test_mode_constraints", {}).items()
            }
            if "signal_groups" in tp and isinstance(tp["signal_groups"], dict):
                ir.signal_groups.update(tp["signal_groups"])
            proc = data.get("test_procedure") or tp.get("test_procedure") or {}
            if isinstance(proc, dict):
                ir.test_procedure = dict(proc)
            cap_cnt = tp.get("capture_pulse_count") or (
                ir.test_procedure.get("capture_cycle_count") if isinstance(ir.test_procedure, dict) else None
            )
            if cap_cnt is not None:
                ir.protocol_ir.capture_pulse_count = int(cap_cnt)
                if not isinstance(ir.test_procedure, dict):
                    ir.test_procedure = {}
                ir.test_procedure.setdefault("capture_pulse_count", int(cap_cnt))
                ir.test_procedure.setdefault("capture_cycle_count", int(cap_cnt))
            cap_seq = tp.get("capture_clock_sequence") or (
                ir.test_procedure.get("capture_clock_sequence") if isinstance(ir.test_procedure, dict) else None
            )
            if isinstance(cap_seq, list):
                ir.protocol_ir.capture_clock_sequence = [str(x) for x in cap_seq]
            ir.compression_network = data.get("compression_network", {"enabled": False})
            ir.known_x_sources = data.get("known_x_sources", [])
            gating = data.get("clock_gating") or {}
            ir.clock_gating = dict(gating) if isinstance(gating, dict) else {}
            occ_list = data.get("clock_controllers") or tp.get("clock_controllers") or []
            if isinstance(occ_list, list):
                ir.clock_controllers = [dict(x) for x in occ_list if isinstance(x, dict)]
            fab = data.get("fabric_network") or {}
            if isinstance(fab, dict):
                ir.fabric_network = dict(fab)
            t_stack = data.get("dft_transform_stack") or []
            if isinstance(t_stack, list):
                ir.dft_transform_stack = [dict(x) for x in t_stack if isinstance(x, dict)]

            for ch_obj in data.get("scan_chains", []):
                cid = ch_obj["chain_id"]
                cells = [
                    CanonicalScanCell(
                        chain_id=cid,
                        cell_index=int(c["cell_index"]),
                        cell_path=c.get("cell_path", f"u_top/{c['rtl_signal']}_reg"),
                        rtl_signal=DesignIR.normalize_identifier(c["rtl_signal"]),
                        reg_bit=int(c.get("reg_bit", 0)),
                        polarity=c.get("polarity", "+"),
                        clock_domain=str(c.get("clock_domain") or ir.shift_clock),
                        clock_active_edge=str(c.get("clock_active_edge", "posedge")),
                        se_signal=str(c.get("se_signal") or ir.scan_enable_signal),
                        se_active_val=int(c.get("se_active_val", ir.scan_enable_active_val)),
                        async_reset_signal=str(c.get("async_reset_signal") or ""),
                        async_reset_active_val=int(c.get("async_reset_active_val", 0)),
                        async_set_signal=str(c.get("async_set_signal", "")),
                        async_set_active_val=int(c.get("async_set_active_val", 0)),
                        data_enable_signal=str(c.get("data_enable_signal", "")),
                        data_enable_active_val=int(c.get("data_enable_active_val", 1)),
                        retention_signal=str(c.get("retention_signal", "")),
                        retention_active_val=int(c.get("retention_active_val", 1)),
                        isolation_signal=str(c.get("isolation_signal", "")),
                        isolation_active_val=int(c.get("isolation_active_val", 1)),
                        isolation_clamp_val=int(c.get("isolation_clamp_val", 0)),
                        has_preceding_lockup_latch=bool(c.get("has_preceding_lockup_latch", False)),
                        preceding_lockup_inst=str(c.get("preceding_lockup_inst", "")),
                        d_expr_override=str(c.get("d_expr_override", "")),
                        mbff_group_id=str(c.get("mbff_group_id", "")),
                        mbff_bit_index=int(c.get("mbff_bit_index", 0)),
                        mbff_width=int(c.get("mbff_width", 1)),
                        cell_semantics_profile=str(c.get("cell_semantics_profile", "generic_foundry_v1")),
                        next_state_priority=tuple(
                            c.get("next_state_priority", ["RN", "SN", "RET", "ISO", "SE", "DE", "D"])
                        ),
                    )
                    for c in ch_obj.get("cells", [])
                ]
                ir.scan_chains[cid] = CanonicalScanChain(
                    chain_id=cid,
                    scan_in_port=str(ch_obj.get("scan_in_port") or "UNKNOWN"),
                    scan_out_port=str(ch_obj.get("scan_out_port") or "UNKNOWN"),
                    cells=cells,
                    is_internal_compressed_chain=bool(ch_obj.get("is_internal_compressed_chain", False)),
                )

        if stil_path and stil_path.exists():
            cls._merge_stil_file(ir, stil_path)

        if scandef_path and scandef_path.exists():
            cls._merge_scandef_file(ir, scandef_path)

        if tcd_report_path and tcd_report_path.exists():
            cls._merge_tabular_scan_report(ir, tcd_report_path, dialect_profile_path=dialect_profile_path)

        if failure_log_path and failure_log_path.exists():
            recs, val_rep = cls.parse_failure_log_with_validation(
                failure_log_path, dialect_profile_path=dialect_profile_path
            )
            ir.failure_log_records.extend(recs)
            ir.observation_ir.dialect_validation = val_rep

        ir.sync_sub_models()
        return ir

    @classmethod
    def _merge_stil_file(cls, ir: CanonicalScanIR, stil_path: Path) -> None:
        text = stil_path.read_text(encoding="utf-8", errors="ignore")

        # 0. Parse STIL `Signals { ... }` block (`"clk_i" In; "scan_enable_1" In; ...`)
        sig_block_m = re.search(r"Signals\s*\{(.*?)\}", text, re.DOTALL | re.I)
        if sig_block_m:
            sig_body = sig_block_m.group(1)
            for m_sig in re.finditer(r'"?([a-zA-Z0-9_/\\\[\]]+)"?\s+(In|Out|InOut)\s*;', sig_body, re.I):
                s_name = DesignIR.normalize_identifier(m_sig.group(1))
                s_dir = m_sig.group(2)
                ir.protocol_ir.stil_signals[s_name] = s_dir

        clk_re = re.compile(r"(?:^|__|_)(?:clk|clock|scan_clk|tck)(?:_[a-zA-Z0-9]+)?$", re.I)
        se_re = re.compile(r"(?:^|__|_)(?:scan_enable|scan_en|se|test_se|dft_se|shift_en|sen)(?:_[a-zA-Z0-9]+)?$", re.I)
        rst_re = re.compile(r"(?:^|__|_)(?:rst_n|rst_ni|async_rst_n|reset_n|rst|clr)(?:_[a-zA-Z0-9]+)?$", re.I)
        if ir.shift_clock in ("", "UNKNOWN"):
            for s_name, s_dir in ir.protocol_ir.stil_signals.items():
                if s_dir.lower() in ("in", "inout") and clk_re.search(s_name):
                    ir.shift_clock = s_name
                    if ir.capture_clock in ("", "UNKNOWN"):
                        ir.capture_clock = s_name
                    break
        if ir.scan_enable_signal in ("", "UNKNOWN"):
            for s_name, s_dir in ir.protocol_ir.stil_signals.items():
                if s_dir.lower() in ("in", "inout") and se_re.search(s_name):
                    ir.scan_enable_signal = s_name
                    break
        if not ir.test_mode_constraints:
            for s_name, s_dir in ir.protocol_ir.stil_signals.items():
                if s_dir.lower() in ("in", "inout") and rst_re.search(s_name):
                    inact_v = 1 if s_name.lower().endswith(("n", "ni", "b")) else 0
                    ir.test_mode_constraints[s_name] = inact_v

        # 1. Parse STIL `SignalGroups` block (`_si_bus = 'si_0 + si_1';`)
        sg_block_m = re.search(r"SignalGroups\s*(?:\"[^\"]*\")?\s*\{(.*?)\n\}", text, re.DOTALL | re.I)
        if sg_block_m:
            sg_body = sg_block_m.group(1)
            for grp_name, expr in cls.SIGNAL_GROUP_RE.findall(sg_body):
                members = [
                    DesignIR.normalize_identifier(tok.strip().strip('"'))
                    for tok in expr.split("+")
                    if tok.strip()
                ]
                if members:
                    ir.signal_groups[grp_name] = members

        # 2. Parse `ScanChain` blocks
        current_chain: Optional[str] = None
        scan_in = ""
        scan_out = ""
        cells: List[CanonicalScanCell] = []
        bit_idx = 0

        for line in text.splitlines():
            m_hdr = cls.CHAIN_HDR_RE.search(line)
            if m_hdr:
                if current_chain and cells and current_chain not in ir.scan_chains:
                    ir.scan_chains[current_chain] = CanonicalScanChain(
                        chain_id=current_chain,
                        scan_in_port=scan_in or "UNKNOWN",
                        scan_out_port=scan_out or "UNKNOWN",
                        cells=list(cells),
                    )
                current_chain = m_hdr.group(1)
                scan_in = ""
                scan_out = ""
                cells = []
                bit_idx = 0
                continue

            if current_chain:
                m_si = cls.SCAN_IN_RE.search(line)
                if m_si:
                    scan_in = m_si.group(1)
                    continue
                m_so = cls.SCAN_OUT_RE.search(line)
                if m_so:
                    scan_out = m_so.group(1)
                    continue
                m_cell = cls.STIL_CELL_RE.search(line)
                if m_cell:
                    c_path, pol, rtl_h, bit_h, clk_h, se_h, rst_h = m_cell.groups()
                    if rtl_h:
                        rtl_sig = DesignIR.normalize_identifier(rtl_h)
                        r_bit = int(bit_h) if bit_h is not None else 0
                    else:
                        leaf = DesignIR.normalize_identifier(c_path.split("/")[-1])
                        m_leaf = re.match(r"^([a-zA-Z0-9_]+?)(?:_reg)?(?:\[(\d+)\])?$", leaf)
                        rtl_sig = m_leaf.group(1) if m_leaf else leaf
                        r_bit = int(m_leaf.group(2)) if (m_leaf and m_leaf.group(2)) else 0
                    cells.append(
                        CanonicalScanCell(
                            chain_id=current_chain,
                            cell_index=bit_idx,
                            cell_path=c_path,
                            rtl_signal=rtl_sig,
                            reg_bit=r_bit,
                            polarity=pol,
                            clock_domain=clk_h or ir.shift_clock,
                            se_signal=se_h or ir.scan_enable_signal,
                            async_reset_signal=rst_h or "",
                        )
                    )
                    bit_idx += 1

        if current_chain and cells and current_chain not in ir.scan_chains:
            ir.scan_chains[current_chain] = CanonicalScanChain(
                chain_id=current_chain,
                scan_in_port=scan_in or "UNKNOWN",
                scan_out_port=scan_out or "UNKNOWN",
                cells=list(cells),
            )
        elif current_chain and current_chain in ir.scan_chains:
            existing_ch = ir.scan_chains[current_chain]
            if existing_ch.scan_in_port in ("", "UNKNOWN") and scan_in:
                existing_ch.scan_in_port = scan_in
            if existing_ch.scan_out_port in ("", "UNKNOWN") and scan_out:
                existing_ch.scan_out_port = scan_out

        # 3. Parse Pattern blocks, V-vectors, and Calls (`load_unload`, `capture`, `edt_unload`)
        pattern_blocks = re.finditer(
            r'Pattern\s+"([^"]+)"\s*\{(.*?)\n\}', text, re.DOTALL | re.IGNORECASE
        )
        found_any = False
        for m_pat in pattern_blocks:
            found_any = True
            pat_id, body = m_pat.groups()
            cls._extract_pattern_calls(ir, pat_id, body)

        if not found_any:
            # Do not match the substring inside titles such as "PatternForge".
            pos = -1
            for token in ('Pattern "', "Pattern '", "Pattern "):
                pos = text.find(token)
                if pos != -1:
                    break
            if pos != -1:
                cls._extract_pattern_calls(ir, "pattern_0", text[pos:])

        # Extract capture pulse count & clock sequence from STIL Procedures/MacroDefs/Patterns
        # Use balanced-brace extraction so nested `V { ... }` blocks inside procedures are preserved.
        cap_procs: List[str] = []
        for m_cap in re.finditer(r'"[^"]*capture[^"]*"\s*\{', text, re.IGNORECASE):
            start_idx = m_cap.end()
            depth = 1
            pos = start_idx
            while pos < len(text) and depth > 0:
                ch = text[pos]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                pos += 1
            if depth == 0:
                cap_procs.append(text[start_idx : pos - 1])
        if cap_procs:
            pulses: List[str] = []
            for p_body in cap_procs:
                for v_m in re.finditer(r"V\s*\{([^}]*)\}", p_body, re.DOTALL | re.IGNORECASE):
                    v_body = v_m.group(1)
                    for k_raw, v_raw in cls.VEC_ASSIGN_RE.findall(v_body):
                        if v_raw.strip().upper() == "P" or clk_re.search(k_raw):
                            pulses.append(DesignIR.normalize_identifier(k_raw))
            if pulses:
                ir.protocol_ir.capture_pulse_count = len(pulses)
                ir.protocol_ir.capture_clock_sequence = pulses
                ir.test_procedure["capture_cycle_count"] = len(pulses)

    @classmethod
    def _extract_pattern_calls(cls, ir: CanonicalScanIR, pat_id: str, body: str) -> None:
        call_re = re.compile(r'(?:Call|Macro)\s+"([^"]+)"\s*\{([^}]*)\}', re.DOTALL | re.IGNORECASE)
        extracted = 0
        for idx, m_call in enumerate(call_re.finditer(body)):
            macro_name, call_body = m_call.groups()
            if macro_name not in ir.protocol_ir.macro_names:
                ir.protocol_ir.macro_names.append(macro_name)
            m_low = macro_name.lower()
            if "edt" in m_low or "compress" in m_low:
                phase = "EDT_COMPRESSED_UNLOAD"
            elif "capture" in m_low:
                phase = "CAPTURE_STROBE"
            else:
                phase = "SHIFT_LOAD_UNLOAD"
            # Inside a single STIL `Pattern "pat_id" { Call "load_unload" {...} Call "*capture*" {...} }`,
            # the capture macro call is the capture step of `pat_id`, NOT a separate ATPG pattern.
            # Appending it as `pat_id_call1` would double the pattern count in TimelineIR and create
            # phantom passing patterns in MultiPatternJointSolver.
            if phase == "CAPTURE_STROBE" and extracted > 0:
                continue
            cls._append_pattern_vectors(
                ir,
                pattern_id=f"{pat_id}_call{extracted}" if extracted > 0 else pat_id,
                phase=phase,
                call_index=extracted,
                vec_body=call_body,
            )
            extracted += 1

        # PatternForge / compact STIL emits `Pattern "id" { V { ... } }` without Call/Macro.
        if extracted == 0:
            v_bodies = [m.group(1) for m in re.finditer(r"V\s*\{([^}]*)\}", body, re.DOTALL | re.IGNORECASE)]
            if v_bodies:
                phase = (
                    "EDT_COMPRESSED_UNLOAD"
                    if (ir.compression_network or {}).get("enabled")
                    else "SHIFT_LOAD_UNLOAD"
                )
                cls._append_pattern_vectors(
                    ir,
                    pattern_id=pat_id,
                    phase=phase,
                    call_index=0,
                    vec_body="\n".join(v_bodies),
                )

    @classmethod
    def _append_pattern_vectors(
        cls,
        ir: CanonicalScanIR,
        *,
        pattern_id: str,
        phase: str,
        call_index: int,
        vec_body: str,
    ) -> None:
        shift_in: Dict[str, str] = {}
        unload: Dict[str, str] = {}
        forces: Dict[str, int] = {}

        for k_raw, v_raw in cls.VEC_ASSIGN_RE.findall(vec_body):
            vec = cls.expand_stil_rle(v_raw)

            # Unpack STIL SignalGroups if `k_raw` is a grouped bus name
            if k_raw in ir.signal_groups:
                members = ir.signal_groups[k_raw]
                if len(vec) == len(members):
                    for m_sig, bit_ch in zip(members, vec):
                        cls._assign_single_stil_vector(
                            ir, m_sig, bit_ch, shift_in, unload, forces
                        )
                    continue
                elif len(members) > 0 and len(vec) % len(members) == 0:
                    # Interleaved or per-member bus slices
                    step = len(vec) // len(members)
                    for m_i, m_sig in enumerate(members):
                        sub_v = vec[m_i * step : (m_i + 1) * step]
                        cls._assign_single_stil_vector(
                            ir, m_sig, sub_v, shift_in, unload, forces
                        )
                    continue

            cls._assign_single_stil_vector(ir, k_raw, vec, shift_in, unload, forces)

        ir.patterns.append(
            CanonicalPatternVector(
                pattern_id=pattern_id,
                phase=phase,
                call_index=call_index,
                shift_in_vectors=shift_in,
                expected_unload_vectors=unload,
                capture_pi_forces=forces,
            )
        )

    @classmethod
    def _assign_single_stil_vector(
        cls,
        ir: CanonicalScanIR,
        k_raw: str,
        vec: str,
        shift_in: Dict[str, str],
        unload: Dict[str, str],
        forces: Dict[str, int],
    ) -> None:
        ext_si = set()
        ext_so = set()
        for ec in (ir.compression_network or {}).get("external_channels") or []:
            if isinstance(ec, dict):
                if ec.get("scan_in_signal"):
                    ext_si.add(str(ec.get("scan_in_signal")))
                if ec.get("scan_out_signal"):
                    ext_so.add(str(ec.get("scan_out_signal")))
        chain_si = {ch.scan_in_port for ch in ir.scan_chains.values() if ch.scan_in_port}
        chain_so = {ch.scan_out_port for ch in ir.scan_chains.values() if ch.scan_out_port}
        is_si = (
            k_raw in ext_si
            or k_raw in chain_si
            or k_raw.startswith("si_")
            or k_raw.startswith("tdi_")
            or k_raw.endswith("_si")
            or "_si_" in k_raw
        )
        is_so = (
            k_raw in ext_so
            or k_raw in chain_so
            or k_raw.startswith("so_")
            or k_raw.startswith("tdo_")
            or k_raw.endswith("_so")
            or "_so_" in k_raw
        )
        if is_si:
            cid = re.sub(r"^(?:si_|tdi_)|_si$", "", k_raw)
            shift_in[cid] = vec
        elif is_so:
            cid = re.sub(r"^(?:so_|tdo_)|_so$", "", k_raw)
            unload[k_raw] = vec
            if cid != k_raw:
                unload[cid] = vec
        elif len(vec) == 1 and k_raw not in ir.scan_chains and not k_raw.startswith("so_"):
            if vec in ("0", "1", "L", "H"):
                forces[k_raw] = 1 if vec in ("1", "H") else 0
            else:
                unload[k_raw] = vec
        else:
            cid = re.sub(r"^(?:so_|tdo_)|_so$", "", k_raw)
            unload[cid] = vec

    @classmethod
    def _merge_scandef_file(cls, ir: CanonicalScanIR, scandef_path: Path) -> None:
        text = scandef_path.read_text(encoding="utf-8", errors="ignore")
        chain_re = re.compile(
            r"-\s+(\S+)\s+(.*?)(?:;)",
            re.DOTALL | re.IGNORECASE,
        )
        for m in chain_re.finditer(text):
            cid, full_body = m.groups()
            start_m = re.search(r"\+\s*START\s+PIN\s+(\S+)", full_body, re.I)
            stop_m = re.search(r"\+\s*STOP\s+PIN\s+(\S+)", full_body, re.I)
            si_pin = DesignIR.normalize_identifier(start_m.group(1)) if start_m else "UNKNOWN"
            so_pin = DesignIR.normalize_identifier(stop_m.group(1)) if stop_m else "UNKNOWN"
            if cid in ir.scan_chains:
                existing = ir.scan_chains[cid]
                if existing.scan_in_port in ("", "UNKNOWN") and si_pin != "UNKNOWN":
                    existing.scan_in_port = si_pin
                if existing.scan_out_port in ("", "UNKNOWN") and so_pin != "UNKNOWN":
                    existing.scan_out_port = so_pin
                continue
            insts = re.findall(
                r"([a-zA-Z0-9_/\\\[\]]+)\s+\(\s*IN\s+\S+\s*\)\s*\(\s*OUT\s+\S+\s*\)(?:\s+RTL=(\S+))?",
                full_body,
            )
            cells = []
            for idx, (inst, rtl_hint) in enumerate(insts):
                clean_inst = DesignIR.normalize_identifier(inst)
                leaf = clean_inst.split("/")[-1]
                rtl = DesignIR.normalize_identifier(rtl_hint) if rtl_hint else re.sub(r"_reg(?:\[\d+\])?$", "", leaf)
                cells.append(
                    CanonicalScanCell(
                        chain_id=cid,
                        cell_index=idx,
                        cell_path=clean_inst,
                        rtl_signal=rtl,
                    )
                )
            if cells:
                if so_pin == "UNKNOWN":
                    so_pin = cells[-1].rtl_signal or "UNKNOWN"
                ir.scan_chains[cid] = CanonicalScanChain(
                    chain_id=cid,
                    scan_in_port=si_pin,
                    scan_out_port=so_pin,
                    cells=cells,
                )

    @classmethod
    def _merge_tabular_scan_report(
        cls,
        ir: CanonicalScanIR,
        report_path: Path,
        dialect_profile_path: Optional[Path] = None,
    ) -> None:
        """Parses tabular or CSV scan cell reports (plus Tessent TCD OCC/SSN/EDT directives) via Declarative Dialect Profiles."""
        profiles = cls.load_dialect_profiles("tabular_scan_cell", dialect_profile_path)
        compiled = [(p["profile_id"], re.compile(p["line_regex"], re.I)) for p in profiles]
        occ_re = re.compile(
            r'^\s*occ_controller\s*\(\s*"?(?P<occ_id>[^",\s]+)"?\s*,\s*"?(?P<clock_domain>[^",\s]+)"?\s*,\s*"?(?P<clock_out_net>[^",\s]+)"?(?:\s*,\s*(?P<pulses>\d+))?(?:\s*,\s*"?(?P<fast_clock>[^",\s\)]+)"?)?\s*\)\s*;?\s*$',
            re.I,
        )
        ssh_re = re.compile(
            r'^\s*ssn_ssh\s*\(\s*"?(?P<ssh_id>[^",\s]+)"?\s*,\s*"?(?P<core_instance>[^",\s]+)"?\s*,\s*(?P<slot_offset>\d+)\s*,\s*(?P<slot_stride>\d+)(?:\s*,\s*"?(?P<ext_channel>[^",\s\)]+)"?)?\s*\)\s*;?\s*$',
            re.I,
        )
        pipe_re = re.compile(
            r'^\s*edt_pipeline\s*\(\s*(?P<head>\d+)\s*,\s*(?P<tail>\d+)\s*\)\s*;?\s*$',
            re.I,
        )

        for line in report_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("//") or s.lower().startswith("chain"):
                continue
            m_occ = occ_re.match(s)
            if m_occ:
                gd = m_occ.groupdict()
                ir.clock_controllers.append(
                    {
                        "occ_id": gd["occ_id"],
                        "clock_domain": gd["clock_domain"],
                        "occ_instance": gd["occ_id"],
                        "clock_out_net": DesignIR.normalize_identifier(gd["clock_out_net"]),
                        "expected_capture_pulses": int(gd["pulses"]) if gd.get("pulses") else int(ir.protocol_ir.capture_pulse_count or 1),
                        "fast_clock_net": DesignIR.normalize_identifier(gd["fast_clock"]) if gd.get("fast_clock") else "",
                    }
                )
                continue
            m_ssh = ssh_re.match(s)
            if m_ssh:
                gd = m_ssh.groupdict()
                ir.fabric_network.setdefault("enabled", True)
                ir.fabric_network.setdefault("fabric_type", "SSN_PACKET_FABRIC")
                nodes = ir.fabric_network.setdefault("ssh_nodes", [])
                if isinstance(nodes, list):
                    ch_map = {}
                    if gd.get("ext_channel"):
                        ch_map["0"] = gd["ext_channel"]
                    nodes.append(
                        {
                            "ssh_id": gd["ssh_id"],
                            "core_instance": gd["core_instance"],
                            "ssh_instance": gd["ssh_id"],
                            "slot_offset": int(gd["slot_offset"]),
                            "slot_stride": int(gd["slot_stride"]),
                            "channel_map": ch_map,
                        }
                    )
                continue
            m_pipe = pipe_re.match(s)
            if m_pipe:
                ir.compression_network.setdefault("enabled", True)
                ir.compression_network["head_pipeline_stages"] = int(m_pipe.group("head"))
                ir.compression_network["tail_pipeline_stages"] = int(m_pipe.group("tail"))
                continue
            for _, rx in compiled:
                m = rx.match(s)
                if m:
                    gd = m.groupdict()
                    cid = gd["chain_id"]
                    idx_s = gd["cell_index"]
                    c_path = DesignIR.normalize_identifier(gd["cell_path"])
                    rtl_sig = DesignIR.normalize_identifier(gd["rtl_signal"])
                    pol = gd.get("polarity") or "+"
                    clk = gd.get("clock_domain") or ir.shift_clock
                    ch = ir.scan_chains.setdefault(
                        cid,
                        CanonicalScanChain(
                            chain_id=cid,
                            scan_in_port=f"tdi_{cid}",
                            scan_out_port=f"tdo_{cid}",
                        ),
                    )
                    ch.cells.append(
                        CanonicalScanCell(
                            chain_id=cid,
                            cell_index=int(idx_s),
                            cell_path=c_path,
                            rtl_signal=rtl_sig,
                            polarity=pol,
                            clock_domain=clk,
                        )
                    )
                    break

    @classmethod
    def parse_failure_log(
        cls,
        flog_path: Path,
        dialect_profile_path: Optional[Path] = None,
    ) -> List[FailureLogRecord]:
        """Backward-compatible wrapper returning parsed `FailureLogRecord` list."""
        recs, _ = cls.parse_failure_log_with_validation(flog_path, dialect_profile_path)
        return recs

    @classmethod
    def parse_failure_log_with_validation(
        cls,
        flog_path: Path,
        dialect_profile_path: Optional[Path] = None,
    ) -> Tuple[List[FailureLogRecord], DialectValidationReport]:
        """
        Parses multi-vendor ATPG failure logs using Declarative Dialect Profiles
        (`rules/dialects/failure_log_dialects.json` + optional custom profile override)
        and validates whether any suspicious error/mismatch lines went unmatched!
        """
        profiles = cls.load_dialect_profiles("scan_mismatch", dialect_profile_path)
        compiled = [
            (
                p["profile_id"],
                p.get("coordinate_type", "PATTERN_SHIFT"),
                int(p.get("cycle_index_base", 0)),
                re.compile(p["line_regex"], re.I),
            )
            for p in profiles
        ]

        records: List[FailureLogRecord] = []
        unmatched_suspicious: List[str] = []
        winning_profile = "none"
        suspicious_kw = re.compile(r"(?:fail|mismatch|error|scnfail|miscompare)", re.I)

        with flog_path.open("r", encoding="utf-8", errors="ignore") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or line.startswith("//"):
                    continue
                matched = False
                for prof_id, coord_type, cyc_base, rx in compiled:
                    m = rx.search(line)
                    if m:
                        gd = m.groupdict()
                        raw_cyc = int(gd["shift_cycle"]) - cyc_base
                        records.append(
                            FailureLogRecord(
                                pattern_id=gd["pattern_id"].strip(",:"),
                                chain_or_channel=gd["channel"].strip(",:"),
                                shift_cycle=raw_cyc,
                                expected_symbol=gd["expected"].upper(),
                                simulated_symbol=gd["simulated"].upper(),
                                dialect_profile_id=prof_id,
                                coordinate_type=coord_type,
                                cycle_index_base=cyc_base,
                            )
                        )
                        if winning_profile == "none":
                            winning_profile = prof_id
                        matched = True
                        break
                if not matched and suspicious_kw.search(line):
                    unmatched_suspicious.append(line)

        val_rep = DialectValidationReport(
            profile_id=winning_profile,
            matched_records=len(records),
            unmatched_suspicious_lines=unmatched_suspicious,
        )
        return records, val_rep

    @classmethod
    def parse_vcd_three_valued_snapshots(
        cls,
        vcd_path: Path,
        clock_names: Tuple[str, ...] = ("clk", "clk_i", "scan_clk", "clock"),
        clock_edge: str = "posedge",
        *,
        with_clock_cycles: bool = False,
    ) -> Union[
        Tuple[List[Dict[str, int]], List[Dict[str, int]]],
        Tuple[List[Dict[str, int]], List[Dict[str, int]], int],
    ]:
        """
        Streams an IEEE 1364 `.vcd` waveform line-by-line into dual-rail cycle snapshots:
          - `val_snapshots[t][sig]`: integer bit-vector of logic 0/1 bits at cycle `t`
          - `xmask_snapshots[t][sig]`: integer bit-vector where bit `b == 1` iff bit `b` is `'x'` or `'z'` at cycle `t`!

        A trailing end-of-dump snapshot may follow the last clock edge; it is not a cycle.
        With `with_clock_cycles=True`, also returns the clock-edge count (excludes that snapshot).
        """
        scope_stack: List[str] = []
        id_to_names: Dict[str, List[str]] = {}
        id_to_width: Dict[str, int] = {}
        clk_ids: set = set()

        var_re = re.compile(
            r"^\$var\s+(\S+)\s+(\d+)\s+(\S+)\s+([^\s\$]+)(?:\s+\[\d+:\d+\])?\s+\$end"
        )
        scope_re = re.compile(r"^\$scope\s+\S+\s+(\S+)\s+\$end")

        val_snaps: List[Dict[str, int]] = []
        xmask_snaps: List[Dict[str, int]] = []
        cur_val: Dict[str, int] = {}
        cur_xmask: Dict[str, int] = {}
        prev_clk = 0 if clock_edge != "negedge" else 1
        pending_changes: List[Tuple[str, int, int]] = []
        in_header = True
        in_dumpoff = False

        def commit_pending() -> Tuple[int, int]:
            old_c = prev_clk
            new_c = prev_clk
            for vid, v_int, x_int in pending_changes:
                if vid in clk_ids:
                    new_c = v_int & 1
                for name in id_to_names.get(vid, ()):
                    cur_val[name] = v_int
                    cur_xmask[name] = x_int
            pending_changes.clear()
            return old_c, new_c

        with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                if in_header:
                    if line.startswith("$scope"):
                        m = scope_re.match(line)
                        if m:
                            scope_stack.append(m.group(1))
                        continue
                    if line.startswith("$upscope"):
                        if scope_stack:
                            scope_stack.pop()
                        continue
                    if line.startswith("$var"):
                        m = var_re.match(line)
                        if m:
                            _, width_s, vcd_id, raw_name = m.groups()
                            id_to_width[vcd_id] = int(width_s)
                            leaf = DesignIR.normalize_identifier(re.sub(r"\[\d+:\d+\]$", "", raw_name))
                            aliases = [leaf]
                            for s_idx in range(1, len(scope_stack)):
                                rel = scope_stack[s_idx:]
                                aliases.append("__".join(rel + [leaf]))
                                aliases.append("/".join(rel + [leaf]))
                            cur_list = id_to_names.setdefault(vcd_id, [])
                            for a in aliases:
                                if a not in cur_list:
                                    cur_list.append(a)
                            if leaf in clock_names and len(scope_stack) <= 3:
                                clk_ids.add(vcd_id)
                        continue
                    if line.startswith("$enddefinitions"):
                        in_header = False
                        if not clk_ids:
                            for vid, names in id_to_names.items():
                                if any(n in clock_names for n in names):
                                    clk_ids.add(vid)
                                    break
                        for names in id_to_names.values():
                            for n in names:
                                cur_val[n] = 0
                                cur_xmask[n] = 0
                        continue
                    continue

                if line.startswith("$dumpoff"):
                    in_dumpoff = True
                    pending_changes.clear()
                    continue
                if line.startswith("$dumpon"):
                    in_dumpoff = False
                    pending_changes.clear()
                    continue
                if line.startswith("$"):
                    continue
                if in_dumpoff:
                    continue
                if line.startswith("#"):
                    old_c, new_c = commit_pending()
                    is_pos = old_c == 0 and new_c == 1
                    is_neg = old_c == 1 and new_c == 0
                    if (
                        (clock_edge == "posedge" and is_pos)
                        or (clock_edge == "negedge" and is_neg)
                        or (clock_edge == "both" and (is_pos or is_neg))
                    ):
                        val_snaps.append(dict(cur_val))
                        xmask_snaps.append(dict(cur_xmask))
                    prev_clk = new_c
                    continue

                if line[0] in ("0", "1", "x", "X", "z", "Z"):
                    ch = line[0].upper()
                    vid = line[1:].strip()
                    if vid in id_to_names:
                        v_b = 1 if ch == "1" else 0
                        x_b = 1 if ch in ("X", "Z") else 0
                        pending_changes.append((vid, v_b, x_b))
                elif line[0] in ("b", "B"):
                    parts = line[1:].split()
                    if len(parts) == 2:
                        bits_s, vid = parts
                        if vid in id_to_names:
                            w = id_to_width.get(vid, len(bits_s))
                            b_up = bits_s.upper()
                            if len(b_up) < w and b_up[0] in ("X", "Z"):
                                b_up = b_up[0] * (w - len(b_up)) + b_up
                            v_int = 0
                            x_int = 0
                            for bit_ch in b_up:
                                v_int = (v_int << 1) | (1 if bit_ch == "1" else 0)
                                x_int = (x_int << 1) | (1 if bit_ch in ("X", "Z") else 0)
                            pending_changes.append((vid, v_int, x_int))

        commit_pending()
        clock_cycles = len(val_snaps)
        if not val_snaps or cur_val != val_snaps[-1] or cur_xmask != xmask_snaps[-1]:
            val_snaps.append(dict(cur_val))
            xmask_snaps.append(dict(cur_xmask))

        if with_clock_cycles:
            return val_snaps, xmask_snaps, clock_cycles
        return val_snaps, xmask_snaps
