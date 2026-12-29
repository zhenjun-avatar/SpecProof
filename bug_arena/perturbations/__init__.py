"""
Axis P: Pluggable Production Dump Perturbations (`bug_arena/perturbations/__init__.py`).

Applies realistic production-world "dirtiness" and observability constraints to
materialized dumps:
  - `CLEAN_FULL`: Full internal VCD visibility, clean vendor dialect `.flog`
  - `PASS1_BOUNDARY_CULL`: Strips internal scan chain & OCC nets from VCD (simulates
    Pass-1 chip-boundary-only dump; forces SpecProof to request Pass-2 recapture)
  - `VCS_LOG_NOISE`: Wraps `.flog` records inside realistic VCS/Xcelium simulation headers,
    timestamps, and compiler warnings
  - `L0_CYCLE_OUT_OF_RANGE`: Corrupts `.flog` shift cycle indices out of bounds (tests L0 admission)
  - `L0_UNMAPPED_CHANNEL`: Corrupts `.flog` channel names to non-existent channels (tests L0 admission)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
import re
from typing import Dict, List, Type

from bug_arena.models import GroundTruthContract
from dft_weaver.ir import DFTWeaverRecipe
from pattern_forge.ir import DynamicFaultStimulusSpec


class DumpPerturbationPlugin(ABC):
    perturbation_id: str = "CLEAN_FULL"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        """Optional pre-simulation hook (e.g. setting VCD observability mode or dialect)."""

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        """Optional post-simulation hook to mutate `.flog`, `.vcd`, or `.scandef` files in `dump/`."""


PERTURBATION_REGISTRY: Dict[str, Type[DumpPerturbationPlugin]] = {}


def register_perturbation(cls: Type[DumpPerturbationPlugin]) -> Type[DumpPerturbationPlugin]:
    PERTURBATION_REGISTRY[cls.perturbation_id] = cls
    return cls


@register_perturbation
class CleanFullPerturbation(DumpPerturbationPlugin):
    perturbation_id = "CLEAN_FULL"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        stim.observability_mode = "FULL"
        if params.get("dialect"):
            stim.flog_dialect_profile = str(params["dialect"])


@register_perturbation
class Pass1BoundaryCullPerturbation(DumpPerturbationPlugin):
    perturbation_id = "PASS1_BOUNDARY_CULL"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        stim.observability_mode = "PASS1_BOUNDARY_ONLY"
        if params.get("dialect"):
            stim.flog_dialect_profile = str(params["dialect"])

        # Under Pass-1 boundary-only observability, internal signals are absent from VCD:
        # Engine MUST NOT claim L4/L5 root-cause proof, and MUST suggest boundary recapture signals!
        truth.expected_grade_range = (1, 3)
        req_sigs: List[str] = []
        for occ in recipe.occ_controllers:
            if occ.clock_out_net:
                req_sigs.append(occ.clock_out_net)
        if recipe.spatial_compactor.enabled and truth.true_fault_chains:
            for cid in truth.true_fault_chains:
                req_sigs.append(f"int_so_{cid.split('int_c')[-1]}")
        truth.required_recapture_signals = req_sigs
        truth.supports_pass2_recapture = bool(params.get("enable_pass2", False))


@register_perturbation
class VcsLogNoisePerturbation(DumpPerturbationPlugin):
    perturbation_id = "VCS_LOG_NOISE"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if params.get("dialect"):
            stim.flog_dialect_profile = str(params["dialect"])

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if not flog_path.exists():
            return
        raw_lines = flog_path.read_text(encoding="utf-8").splitlines()
        noisy_lines = [
            "Chronologic VCS simulator copyright 1991-2026",
            "Compiler version U-2025.06_Full64; Runtime version U-2025.06_Full64",
            "[INFO] Loading SDF annotation disabled (zero-delay mode)",
            "Warning-[PLL_LOCK_WAIT] Waiting for OCC fast clock lock at 10ns",
        ]
        for idx, line in enumerate(raw_lines):
            noisy_lines.append(f"[SIM_TIME={(idx + 1) * 100}ns] Status OK")
            noisy_lines.append(line)
        noisy_lines.append("VCS S I M U L A T I O N   R E P O R T : Finished")
        flog_path.write_text("\n".join(noisy_lines) + "\n", encoding="utf-8")


@register_perturbation
class L0CycleOutOfRangePerturbation(DumpPerturbationPlugin):
    perturbation_id = "L0_CYCLE_OUT_OF_RANGE"

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        # Inject an out-of-range shift cycle (e.g. shift_cycle 999) into .flog
        flog_path.write_text(
            "pattern pat_0 chain chain_0 shift_cycle 999 expected H got L\n",
            encoding="utf-8",
        )
        truth.expected_admission_passed = False
        truth.expected_grade_range = (0, 1)


@register_perturbation
class L0UnmappedChannelPerturbation(DumpPerturbationPlugin):
    perturbation_id = "L0_UNMAPPED_CHANNEL"

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        flog_path.write_text(
            "FAIL_PAT=pat_0 | CH=NON_EXISTENT_CH99 | SHIFT_CYCLE=1 | EXP=H | OBS=L\n",
            encoding="utf-8",
        )
        truth.expected_admission_passed = False
        truth.expected_grade_range = (0, 1)


@register_perturbation
class VcdDumpoffTruncationPerturbation(DumpPerturbationPlugin):
    """Injects a `$dumpoff` ... `$dumpon` silence gap into the VCD to simulate partial customer capture."""

    perturbation_id = "VCD_DUMPOFF_TRUNCATION"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if params.get("dialect"):
            stim.flog_dialect_profile = str(params["dialect"])
        # Under truncated VCD observability, engine must never hallucinate L5
        truth.expected_grade_range = (1, 4)

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if not vcd_path.exists():
            return
        lines = vcd_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        out_lines: List[str] = []
        ts_seen = 0
        dumpoff_at = int(params.get("dumpoff_after_timestamps", 6))
        dumpon_at = int(params.get("dumpon_after_timestamps", 12))
        in_gap = False
        for line in lines:
            if line.startswith("#"):
                ts_seen += 1
                if ts_seen == dumpoff_at and not in_gap:
                    out_lines.append("$dumpoff")
                    in_gap = True
                elif ts_seen == dumpon_at and in_gap:
                    out_lines.append("$dumpon")
                    in_gap = False
            if not in_gap or line.startswith("#"):
                out_lines.append(line)
        if in_gap:
            out_lines.append("$dumpon")
        vcd_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


@register_perturbation
class VcdPartialSignalDropPerturbation(DumpPerturbationPlugin):
    """Drops a subset of internal scan-cell signals from VCD header/body to simulate incomplete dumps."""

    perturbation_id = "VCD_PARTIAL_SIGNAL_DROP"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if params.get("dialect"):
            stim.flog_dialect_profile = str(params["dialect"])
        truth.expected_grade_range = (1, 4)

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if not vcd_path.exists():
            return
        drop_pattern = str(params.get("drop_regex", r"_cell[23]_q"))
        rx = re.compile(drop_pattern)
        var_re = re.compile(r"^\$var\s+\S+\s+\d+\s+(\S+)\s+([^\s\$]+)")
        dropped_ids = set()
        kept: List[str] = []
        in_header = True
        for line in vcd_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if in_header:
                m = var_re.match(line.strip())
                if m and rx.search(m.group(2)):
                    dropped_ids.add(m.group(1))
                    continue
                if "$enddefinitions" in line:
                    in_header = False
                kept.append(line)
                continue
            stripped = line.strip()
            if stripped and stripped[0] in "01xXzZ" and stripped[1:] in dropped_ids:
                continue
            if stripped.startswith(("b", "B", "r", "R")):
                parts = stripped.split()
                if len(parts) == 2 and parts[1] in dropped_ids:
                    continue
            kept.append(line)
        vcd_path.write_text("\n".join(kept) + "\n", encoding="utf-8")


@register_perturbation
class FlogTruncatedNoisyPerturbation(DumpPerturbationPlugin):
    """Wraps `.flog` with simulator warnings, optional truncation, and a trailing malformed line."""

    perturbation_id = "FLOG_TRUNCATED_NOISY"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if params.get("dialect"):
            stim.flog_dialect_profile = str(params["dialect"])

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        if not flog_path.exists():
            return
        raw = [ln for ln in flog_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        max_keep = int(params.get("max_valid_lines", max(1, len(raw) // 2 or 1)))
        kept = raw[:max_keep]
        noisy = [
            "xcelium> run",
            "xmsim: *W,SDFCOM: SDF annotation skipped in functional mode.",
            *kept,
            "xmsim: *W,TRUNC: Output log truncated after max mismatch limit",
            "pattern pat_0 chain ??? shift_cycle",  # malformed truncated trailing line
        ]
        flog_path.write_text("\n".join(noisy) + "\n", encoding="utf-8")


@register_perturbation
class FstWaveformDumpPerturbation(DumpPerturbationPlugin):
    """Switches PatternForge testbench dump format to open-source compressed `.fst`."""

    perturbation_id = "FST_WAVEFORM_DUMP"

    def configure_pre_sim(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        stim.waveform_format = "fst"
        if params.get("dialect"):
            stim.flog_dialect_profile = str(params["dialect"])


@register_perturbation
class SdfTimingAnnotationPerturbation(DumpPerturbationPlugin):
    """
    Emits an OpenSTA-compatible IEEE 1497 `.sdf` + `.sta` timing report into `dump/`
    for `SETUP_HOLD`, `RECOVERY_REMOVAL`, or `CLOCK_SKEW` COI dynamic timing verification.
    """

    perturbation_id = "SDF_TIMING_ANNOTATION"

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        target_inst = str(params.get("target_instance", "u_core/c0_cell1_ff"))
        hold_ns = float(params.get("hold_limit_ns", 0.35))
        setup_ns = float(params.get("setup_limit_ns", 0.40))
        rec_ns = float(params.get("recovery_limit_ns", 0.50))
        rem_ns = float(params.get("removal_limit_ns", 0.30))
        clk_ic_ns = float(params.get("clk_interconnect_ns", 0.45))
        data_ic_ns = float(params.get("data_interconnect_ns", 0.10))
        sdf_text = "\n".join(
            [
                "(DELAYFILE",
                '  (SDFVERSION "3.0")',
                '  (DESIGN "dut_timing")',
                "  (DIVIDER /)",
                "  (TIMESCALE 1ns)",
                "  (CELL",
                '    (CELLTYPE "dut_timing")',
                "    (INSTANCE)",
                "    (DELAY",
                "      (ABSOLUTE",
                f"        (INTERCONNECT clk_i {target_inst}/CLK ({clk_ic_ns:.3f}:{clk_ic_ns:.3f}:{clk_ic_ns:.3f}))",
                f"        (INTERCONNECT si_net {target_inst}/SCD ({data_ic_ns:.3f}:{data_ic_ns:.3f}:{data_ic_ns:.3f}))",
                "      )",
                "    )",
                "  )",
                "  (CELL",
                '    (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1")',
                f"    (INSTANCE {target_inst})",
                "    (DELAY",
                "      (ABSOLUTE",
                "        (IOPATH (posedge CLK) Q (0.200:0.250:0.300) (0.200:0.250:0.300))",
                "      )",
                "    )",
                "    (TIMINGCHECK",
                f"      (SETUPHOLD SCD (posedge CLK) ({setup_ns:.3f}:{setup_ns:.3f}:{setup_ns:.3f}) ({hold_ns:.3f}:{hold_ns:.3f}:{hold_ns:.3f}))",
                f"      (RECREM (posedge RESET_B) (posedge CLK) ({rec_ns:.3f}:{rec_ns:.3f}:{rec_ns:.3f}) ({rem_ns:.3f}:{rem_ns:.3f}:{rem_ns:.3f}))",
                "    )",
                "  )",
                ")",
                "",
            ]
        )
        (dump_dir / "design_timing.sdf").write_text(sdf_text, encoding="utf-8")
        sta_kind = str(params.get("sta_path_type", "min"))
        sta_text = "\n".join(
            [
                f"Startpoint: u_core/c0_cell0_ff (rising edge-triggered flip-flop clocked by clk_i)",
                f"Endpoint: {target_inst} (rising edge-triggered flip-flop clocked by clk_i)",
                f"Path Type: {sta_kind}",
                "  -0.1800 slack (VIOLATED)",
                "",
            ]
        )
        (dump_dir / "opensta_checks.sta").write_text(sta_text, encoding="utf-8")


@register_perturbation
class TimingLogNoSdfPerturbation(DumpPerturbationPlugin):
    """Writes a simulator timing-violation log WITHOUT any `.sdf` (tests fail-closed UNSUPPORTED_FEATURE)."""

    perturbation_id = "TIMING_LOG_NO_SDF"

    def perturb_post_sim(
        self,
        dump_dir: Path,
        flog_path: Path,
        vcd_path: Path,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        target_inst = str(params.get("target_instance", "u_core/c0_cell1_ff"))
        tlog = (
            f'Warning! Timing violation $hold( posedge CLK, SCD, 0.35ns ) '
            f'Scope: {target_inst} Time: 25ns\n'
        )
        (dump_dir / "sim_timing.log").write_text(tlog, encoding="utf-8")
