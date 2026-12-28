"""
Phase 6.2 & 6.3: Multi-Source Protocol & Reference Consistency Checker
(`engine/atpg/protocol_consistency_checker.py`).

Deterministically cross-checks:
  1. Expected Protocol vs Observed Waveform separation (`TimelineIR`):
     - Expected protocol phase MUST come from STIL / `test_procedure` / `ScanLength`,
       never from measured `SE`.
  2. STIL / ProtocolIR vs Testbench (`tb_*.sv`) & Waveform protocol:
     - Verifies shift chain length (`N`), pattern count (`NPAT`), and capture pulse count
       (`capture_pulse_count` vs TB `repeat (K) @(posedge clk)` and VCD capture window).
  3. Golden Reference Simulation (`u0_clean.vcd` / `tb_u0_clean.sv` / `.unload`) vs
     Fault Simulation (`u3_rx_x_capture.vcd` / `tb_u3_rx_x_capture.sv`):
     - Detects capture pulse count discrepancies (e.g. Case 16 U0 1 capture clock vs
       U3 3 capture clocks: `2175` vs `2177` cycles and `repeat (3) @(posedge clk_i)`).

Emits explicit Phase 6 admission statuses:
  - `INPUT_VALIDATED`
  - `PROTOCOL_MISMATCH`
  - `REFERENCE_MISMATCH`
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple

from frontend_passes.atpg_format_adapters import CanonicalScanIR
from frontend_passes.canonical_atpg_ir import DesignIR


@dataclass
class ProtocolConsistencyCheckItem:
    check_id: str
    category: str
    passed: bool
    status: str  # "INPUT_VALIDATED" | "PROTOCOL_MISMATCH" | "REFERENCE_MISMATCH"
    detail: str
    discrepancies: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "check_id": self.check_id,
            "category": self.category,
            "passed": self.passed,
            "status": self.status,
            "detail": self.detail,
            "discrepancies": list(self.discrepancies),
        }


@dataclass
class ProtocolConsistencyReport:
    admission_status: str = "INPUT_VALIDATED"
    admission_statuses: List[str] = field(default_factory=lambda: ["INPUT_VALIDATED"])
    passed: bool = True
    expected_capture_pulses: int = 1
    observed_capture_pulses: Optional[int] = None
    tb_capture_pulses: List[int] = field(default_factory=list)
    golden_capture_pulses: Optional[int] = None
    golden_vcd_cycles: Optional[int] = None
    fault_vcd_cycles: Optional[int] = None
    capture_pulse_mismatch_detected: bool = False
    reference_mismatch_detected: bool = False
    protocol_mismatch_detected: bool = False
    discrepancies: List[str] = field(default_factory=list)
    checks: List[ProtocolConsistencyCheckItem] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "admission_status": self.admission_status,
            "admission_statuses": list(self.admission_statuses),
            "passed": self.passed,
            "expected_capture_pulses": self.expected_capture_pulses,
            "observed_capture_pulses": self.observed_capture_pulses,
            "tb_capture_pulses": list(self.tb_capture_pulses),
            "golden_capture_pulses": self.golden_capture_pulses,
            "golden_vcd_cycles": self.golden_vcd_cycles,
            "fault_vcd_cycles": self.fault_vcd_cycles,
            "capture_pulse_mismatch_detected": self.capture_pulse_mismatch_detected,
            "reference_mismatch_detected": self.reference_mismatch_detected,
            "protocol_mismatch_detected": self.protocol_mismatch_detected,
            "discrepancies": list(self.discrepancies),
            "checks": [c.to_dict() for c in self.checks],
        }


class ProtocolConsistencyChecker:
    """Deterministic Phase 6 protocol & Golden-vs-Fault sequence verifier."""

    @classmethod
    def check_all(
        cls,
        ir: CanonicalScanIR,
        vcd_path: Optional[Path] = None,
        val_snaps: Optional[List[Dict[str, int]]] = None,
        total_cycles: Optional[int] = None,
        golden_vcd_path: Optional[Path] = None,
        tb_path: Optional[Path] = None,
        golden_tb_path: Optional[Path] = None,
    ) -> ProtocolConsistencyReport:
        report = ProtocolConsistencyReport()
        statuses: List[str] = []

        chain_lengths = [len(ch.cells) for ch in ir.scan_chains.values() if ch.cells]
        n_shift = (max(chain_lengths) if chain_lengths else 0) + int(ir.edt_configuration_cycles or 0)
        exp_cap = int(
            ir.protocol_ir.capture_pulse_count
            or ir.test_procedure.get("capture_cycle_count", 1)
            or 1
        )
        report.expected_capture_pulses = exp_cap

        eff_total_cycles = int(total_cycles) if total_cycles else (len(val_snaps) if val_snaps else 0)
        if eff_total_cycles > 0:
            report.fault_vcd_cycles = eff_total_cycles

        # Auto-discover fault TB, golden TB, and golden VCD when located in the same simulation directory
        if tb_path is None and vcd_path and vcd_path.exists():
            cand_tb = vcd_path.parent / f"tb_{vcd_path.stem}.sv"
            if cand_tb.exists():
                tb_path = cand_tb

        if golden_vcd_path is None and vcd_path and vcd_path.exists():
            if vcd_path.name != "u0_clean.vcd":
                cand_gvcd = vcd_path.parent / "u0_clean.vcd"
                if cand_gvcd.exists():
                    golden_vcd_path = cand_gvcd

        if golden_tb_path is None and vcd_path and vcd_path.exists():
            if vcd_path.name != "u0_clean.vcd":
                cand_gtb = vcd_path.parent / "tb_u0_clean.sv"
                if cand_gtb.exists():
                    golden_tb_path = cand_gtb

        # ------------------------------------------------------------------
        # Check 1: Expected vs Observed Phase Separation
        # ------------------------------------------------------------------
        c1_disc: List[str] = []
        tl_src = ir.timeline_ir.timeline_source or "UNBUILT"
        se_driven_source = "SE" in tl_src.upper()
        if se_driven_source:
            c1_disc.append(
                f"Expected timeline source '{tl_src}' illegally depends on measured SE."
            )
        c1_status = "PROTOCOL_MISMATCH" if c1_disc else "INPUT_VALIDATED"
        if c1_status != "INPUT_VALIDATED":
            statuses.append(c1_status)
        report.checks.append(
            ProtocolConsistencyCheckItem(
                check_id="PC1_EXPECTED_VS_OBSERVED_SEPARATION",
                category="EXPECTED_VS_OBSERVED_TIMELINE",
                passed=not c1_disc,
                status=c1_status,
                detail=(
                    f"timeline_source='{tl_src}', protocol_violations={len(ir.timeline_ir.protocol_violations)}."
                ),
                discrepancies=c1_disc,
            )
        )
        report.discrepancies.extend(c1_disc)

        # ------------------------------------------------------------------
        # Check 2: STIL / Protocol Spec vs Fault Testbench & Waveform Capture Window
        # ------------------------------------------------------------------
        c2_disc: List[str] = []
        obs_cap_pulses = cls._infer_waveform_capture_pulses(
            ir=ir,
            val_snaps=val_snaps,
            total_cycles=eff_total_cycles,
            n_shift=n_shift,
        )
        report.observed_capture_pulses = obs_cap_pulses

        tb_info = cls._parse_tb_protocol(tb_path) if (tb_path and tb_path.exists()) else None
        if tb_info:
            report.tb_capture_pulses = list(tb_info["capture_pulses"])
            tb_n = tb_info.get("shift_length")
            comp = getattr(ir, "compression_network", None) or {}
            pipe_extra = 0
            if isinstance(comp, dict) and comp.get("enabled"):
                pipe_extra = (
                    int(comp.get("head_pipeline_stages", 0) or 0)
                    + int(comp.get("tail_pipeline_stages", 0) or 0)
                    + int(getattr(ir, "edt_configuration_cycles", 0) or 0)
                )
            valid_shift_lengths = {n_shift, n_shift + pipe_extra} if n_shift > 0 else set()
            if tb_n is not None and valid_shift_lengths and int(tb_n) not in valid_shift_lengths:
                c2_disc.append(
                    f"Testbench shift length N={tb_n} mismatches ScanIR chain length={n_shift}."
                )
            if report.tb_capture_pulses and any(p != exp_cap for p in report.tb_capture_pulses):
                c2_disc.append(
                    f"Testbench '{tb_path.name}' applies {report.tb_capture_pulses} capture clock pulse(s) "
                    f"while protocol specifies {exp_cap} capture pulse(s)."
                )

        if obs_cap_pulses is not None and obs_cap_pulses != exp_cap:
            c2_disc.append(
                f"Fault waveform observed {obs_cap_pulses} capture clock cycle(s) between load and unload "
                f"(total_cycles={eff_total_cycles}, 2*N_shift={2 * n_shift}), but protocol expects {exp_cap} capture cycle(s)."
            )

        c2_status = "PROTOCOL_MISMATCH" if c2_disc else "INPUT_VALIDATED"
        if c2_disc:
            report.protocol_mismatch_detected = True
            report.capture_pulse_mismatch_detected = True
            statuses.append("PROTOCOL_MISMATCH")
        report.checks.append(
            ProtocolConsistencyCheckItem(
                check_id="PC2_STIL_VS_TB_AND_WAVEFORM_CAPTURE",
                category="STIL_VS_TB_PROTOCOL",
                passed=not c2_disc,
                status=c2_status,
                detail=(
                    f"expected_capture_pulses={exp_cap}, observed_waveform_capture_pulses={obs_cap_pulses}, "
                    f"tb_capture_pulses={report.tb_capture_pulses}."
                ),
                discrepancies=c2_disc,
            )
        )
        report.discrepancies.extend(c2_disc)

        # ------------------------------------------------------------------
        # Check 3: Golden Reference vs Fault Simulation Capture & Pattern Sequence
        # ------------------------------------------------------------------
        c3_disc: List[str] = []
        gold_tb_info = cls._parse_tb_protocol(golden_tb_path) if (golden_tb_path and golden_tb_path.exists()) else None
        gold_cap: Optional[int] = None

        if gold_tb_info and gold_tb_info["capture_pulses"]:
            gold_cap = gold_tb_info["capture_pulses"][0]
            report.golden_capture_pulses = gold_cap

        if golden_vcd_path and golden_vcd_path.exists() and n_shift > 0:
            clk_candidates = tuple(
                c
                for c in (ir.shift_clock, ir.capture_clock, "clk_i", "clk")
                if c and c != "UNKNOWN"
            )
            g_cycles = cls._count_vcd_clock_cycles(golden_vcd_path, clk_candidates)
            if g_cycles > 0:
                report.golden_vcd_cycles = g_cycles
                if g_cycles >= 2 * n_shift + 1 and g_cycles <= 2 * n_shift + 16:
                    g_wave_cap = g_cycles - (2 * n_shift)
                    report.golden_capture_pulses = g_wave_cap
                    gold_cap = g_wave_cap

        if gold_cap is not None:
            if obs_cap_pulses is not None and obs_cap_pulses != gold_cap:
                c3_disc.append(
                    f"Golden reference simulation uses {gold_cap} capture clock pulse(s) "
                    f"(golden_vcd_cycles={report.golden_vcd_cycles}), whereas fault simulation uses "
                    f"{obs_cap_pulses} capture clock pulse(s) (fault_vcd_cycles={eff_total_cycles})."
                )
            elif report.tb_capture_pulses and any(p != gold_cap for p in report.tb_capture_pulses):
                c3_disc.append(
                    f"Golden testbench uses {gold_cap} capture clock pulse(s), whereas fault testbench "
                    f"uses {report.tb_capture_pulses} capture clock pulse(s)."
                )

        if tb_info and gold_tb_info:
            if tb_info.get("pattern_count") != gold_tb_info.get("pattern_count"):
                c3_disc.append(
                    f"Golden testbench NPAT={gold_tb_info.get('pattern_count')} mismatches fault testbench NPAT={tb_info.get('pattern_count')}."
                )

        c3_status = "REFERENCE_MISMATCH" if c3_disc else "INPUT_VALIDATED"
        if c3_disc:
            report.reference_mismatch_detected = True
            report.capture_pulse_mismatch_detected = True
            statuses.append("REFERENCE_MISMATCH")
        report.checks.append(
            ProtocolConsistencyCheckItem(
                check_id="PC3_GOLDEN_VS_FAULT_PROTOCOL_ALIGNMENT",
                category="GOLDEN_VS_FAULT_SEQUENCE",
                passed=not c3_disc,
                status=c3_status,
                detail=(
                    f"golden_capture_pulses={report.golden_capture_pulses}, "
                    f"fault_capture_pulses={obs_cap_pulses or report.tb_capture_pulses}, "
                    f"golden_vcd_cycles={report.golden_vcd_cycles}, fault_vcd_cycles={eff_total_cycles}."
                ),
                discrepancies=c3_disc,
            )
        )
        report.discrepancies.extend(c3_disc)

        unique_statuses: List[str] = []
        for s in statuses:
            if s not in unique_statuses:
                unique_statuses.append(s)
        if not unique_statuses:
            unique_statuses = ["INPUT_VALIDATED"]

        report.admission_statuses = unique_statuses
        if "PROTOCOL_MISMATCH" in unique_statuses:
            report.admission_status = "PROTOCOL_MISMATCH"
            report.passed = False
        elif "REFERENCE_MISMATCH" in unique_statuses:
            report.admission_status = "REFERENCE_MISMATCH"
            report.passed = False
        else:
            report.admission_status = "INPUT_VALIDATED"
            report.passed = True

        return report

    @classmethod
    def _infer_waveform_capture_pulses(
        cls,
        ir: CanonicalScanIR,
        val_snaps: Optional[List[Dict[str, int]]],
        total_cycles: int,
        n_shift: int,
    ) -> Optional[int]:
        """
        Infers the number of capture clock pulses between load shift (`0..N_shift-1`)
        and unload shift (`N_shift+cap..2*N_shift+cap-1`) on full-scan pattern dumps.
        """
        if n_shift <= 0 or total_cycles < (2 * n_shift + 1):
            return None
        extra = total_cycles - (2 * n_shift)
        if 1 <= extra <= 16:
            return extra
        if val_snaps and len(val_snaps) > n_shift:
            se_sig = ir.scan_enable_signal
            se_act = int(ir.scan_enable_active_val)
            cap_cnt = 0
            for t in range(n_shift, min(len(val_snaps), n_shift + 16)):
                if se_sig in val_snaps[t] and int(val_snaps[t][se_sig]) != se_act:
                    cap_cnt += 1
                else:
                    break
            if cap_cnt > 0:
                return cap_cnt
        return None

    @staticmethod
    def _parse_tb_protocol(tb_path: Optional[Path]) -> Optional[Dict[str, object]]:
        if not tb_path or not tb_path.exists():
            return None
        text = tb_path.read_text(encoding="utf-8", errors="ignore")
        n_m = re.search(r"localparam\s+integer\s+N\s*=\s*(\d+)\s*;", text)
        npat_m = re.search(r"localparam\s+integer\s+NPAT\s*=\s*(\d+)\s*;", text)
        shift_len = int(n_m.group(1)) if n_m else None
        npat = int(npat_m.group(1)) if npat_m else None

        pulses: List[int] = []
        # Inspect the capture window (`phase = 0;` up to `phase = 2;` or `scan_enable_1 = 1'b1;`)
        cap_block_m = re.search(
            r"phase\s*=\s*0\s*;(.*?)(?:phase\s*=\s*2\s*;)",
            text,
            re.DOTALL,
        )
        if cap_block_m:
            c_body = cap_block_m.group(1)
            for rep_m in re.finditer(r"repeat\s*\(\s*(\d+)\s*\)\s*@\s*\(\s*posedge", c_body):
                pulses.append(int(rep_m.group(1)))
            stripped = re.sub(r"repeat\s*\(\s*\d+\s*\)\s*@\s*\(\s*posedge[^;]+;", "", c_body)
            single_edges = re.findall(r"@\s*\(\s*posedge\s+[a-zA-Z0-9_]+\s*\)", stripped)
            for _ in single_edges:
                pulses.append(1)

        return {
            "shift_length": shift_len,
            "pattern_count": npat,
            "capture_pulses": pulses,
        }

    @classmethod
    def _count_vcd_clock_cycles(
        cls,
        vcd_path: Path,
        clock_names: Tuple[str, ...],
        clock_edge: str = "posedge",
    ) -> int:
        """Fast streaming clock-edge counter for Golden VCD cycle comparison."""
        var_re = re.compile(
            r"^\$var\s+\S+\s+\d+\s+(\S+)\s+([^\s\$]+)(?:\s+\[\d+:\d+\])?\s+\$end"
        )
        clk_ids: set = set()
        in_header = True
        in_dumpoff = False
        prev_clk = 0 if clock_edge != "negedge" else 1
        pending_clk: Optional[int] = None
        cycles = 0

        with vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                if in_header:
                    if line.startswith("$var"):
                        m = var_re.match(line)
                        if m:
                            vid, raw_name = m.groups()
                            leaf = DesignIR.normalize_identifier(re.sub(r"\[\d+:\d+\]$", "", raw_name))
                            if leaf in clock_names:
                                clk_ids.add(vid)
                    elif line.startswith("$enddefinitions"):
                        in_header = False
                        if not clk_ids:
                            return 0
                    continue
                if line.startswith("$dumpoff"):
                    in_dumpoff = True
                    pending_clk = None
                    continue
                if line.startswith("$dumpon"):
                    in_dumpoff = False
                    pending_clk = None
                    continue
                if line.startswith("$") or in_dumpoff:
                    continue
                if line.startswith("#"):
                    if pending_clk is not None:
                        if clock_edge == "posedge" and prev_clk == 0 and pending_clk == 1:
                            cycles += 1
                        elif clock_edge == "negedge" and prev_clk == 1 and pending_clk == 0:
                            cycles += 1
                        prev_clk = pending_clk
                        pending_clk = None
                    continue
                if line[0] in ("0", "1", "x", "X", "z", "Z"):
                    vid = line[1:].strip()
                    if vid in clk_ids:
                        pending_clk = 1 if line[0] == "1" else 0
        if pending_clk is not None:
            if clock_edge == "posedge" and prev_clk == 0 and pending_clk == 1:
                cycles += 1
            elif clock_edge == "negedge" and prev_clk == 1 and pending_clk == 0:
                cycles += 1
        return cycles
