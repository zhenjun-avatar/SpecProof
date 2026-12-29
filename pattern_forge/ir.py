"""
Core IR Models for Engine 2: `PatternForge` (`pattern_forge/ir.py`).

Decouples Core ATPG Test Cube generation from Outer DFT Protocol Lifting and Multi-Format Emission:
  1. `CoreTestCube`: Three-valued (`'0'`, `'1'`, `'X'`) scan load/unload & primary input cube
     defined purely over canonical internal scan chains (`chain_id`, `cell_index`).
  2. `LiftedChannelStream`: Outer pin/channel cycle-accurate stream produced after lifting
     `CoreTestCube` through the `dft_transform_stack` (OCC -> EDT/OPMISR -> Pipeline -> 1500 -> SSN).
  3. `WaveTableIR`: Single Source of Truth (SSOT) cycle waveform table driving STIL (`.spf`),
     WGL (`.wgl`), and self-checking Verilog Testbenches (`tb_*.sv`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class ATPGFaultSite:
    """
    Canonical representation of a target structural or transition fault for SAT-ATPG.
    Supported `fault_model` values:
      - `"STUCK_AT_0"`     (K=1 single stuck-at-0)
      - `"STUCK_AT_1"`     (K=1 single stuck-at-1)
      - `"X_PROPAGATION"`  (K=1 sensitize X-source to observation scan cell)
      - `"TRANSITION_STR"` (K=2 At-Speed LOC Slow-to-Rise 0->1 transition)
      - `"TRANSITION_STF"` (K=2 At-Speed LOC Slow-to-Fall 1->0 transition)
    """

    fault_id: str
    fault_model: str
    target_signal: str
    observation_cell_signal: str
    observation_chain_id: str
    observation_cell_index: int
    stuck_bool: bool  # False for SA0/STR-capture, True for SA1/STF-capture


@dataclass
class ATPGCoverageSummary:
    """Fault coverage and fault-dropping report produced by Z3 Miter SAT-ATPG."""

    total_faults: int = 0
    detected_faults: int = 0
    untestable_faults: int = 0
    fault_coverage_ratio: float = 1.0
    detected_fault_ids: List[str] = field(default_factory=list)
    untestable_fault_ids: List[str] = field(default_factory=list)
    per_pattern_detected: Dict[str, List[str]] = field(default_factory=dict)


@dataclass
class CoreTestCube:
    """
    DFT-shell-agnostic test cube over internal scan chains.
    `load_bits[chain_id][cell_index]` is `'0'`, `'1'`, or `'X'` (after X-filling).
    `care_bits[chain_id][cell_index]` preserves pre-fill `'0'`, `'1'`, or `'X'` (don't-care).
    `expected_unload_bits[chain_id][cell_index]` is `'L'`, `'H'`, or `'X'`.
    """

    pattern_id: str
    load_bits: Dict[str, List[str]]
    expected_unload_bits: Dict[str, List[str]]
    pi_stimulus: Dict[str, str] = field(default_factory=dict)
    pi_second_frame_stimulus: Dict[str, str] = field(default_factory=dict)
    capture_pulses: int = 1
    time_frames: int = 1  # 1 = Stuck-at / Capture-X; 2 = At-Speed LOC / LOS
    mask_overrides: Dict[str, int] = field(default_factory=dict)
    target_fault_desc: str = ""
    care_bits: Dict[str, List[str]] = field(default_factory=dict)
    detected_fault_ids: List[str] = field(default_factory=list)


@dataclass
class LiftedPatternWave:
    """
    Outer pin/channel bitstreams for a single pattern after passing through all
    `ProtocolLifterPlugin` stages (`OCC -> EDT/OPMISR -> Pipeline -> 1500/1687 -> SSN`).
    """

    pattern_id: str
    shift_cycles: int
    capture_pulses: int
    # External scan_in port -> bitstring of length `shift_cycles` ('0'/'1')
    scan_in_streams: Dict[str, str] = field(default_factory=dict)
    # External scan_out port/channel -> expected bitstring of length `shift_cycles` ('L'/'H'/'X')
    scan_out_streams: Dict[str, str] = field(default_factory=dict)
    # External channel ID (e.g. "CH0" or "chain_0") -> scan_out port name
    channel_id_to_port: Dict[str, str] = field(default_factory=dict)
    # Static/per-pattern control constraints during load/capture/unload (e.g. mask enables, WIR, OCC cond)
    control_pins: Dict[str, int] = field(default_factory=dict)
    pi_stimulus: Dict[str, str] = field(default_factory=dict)
    pi_second_frame_stimulus: Dict[str, str] = field(default_factory=dict)
    head_pipeline_stages: int = 0
    tail_pipeline_stages: int = 0
    edt_configuration_cycles: int = 0
    is_temporal_signature: bool = False


@dataclass
class DynamicFaultStimulusSpec:
    """
    Optional dynamic testbench-level stimulus fault for generating failure dumps
    (kept separate from clean golden replay testbenches).
    """

    scenario_id: str = "u0_clean"
    kind: str = "NONE"
    # Supported kinds:
    # - "NONE" (Golden zero-mismatch simulation)
    # - "ASYNC_RESET_GLITCH_DURING_SHIFT"
    # - "SCAN_ENABLE_DROP_DURING_SHIFT"
    # - "PRIMARY_INPUT_X_AT_CAPTURE"
    # - "SECONDARY_CLOCK_HOLD"
    # - "OCC_CONDITION_DEASSERT"
    # - "SECONDARY_CLOCK_SKEW"
    glitch_shift_cycle: int = 1
    target_signal: str = ""
    flog_dialect_profile: str = "synopsys_tmax_vcs_flog"
    observability_mode: str = "FULL"  # "FULL" | "PASS1_BOUNDARY_ONLY" | "BLIND_UNIFORM_Q"
    waveform_format: str = "vcd"  # "vcd" | "fst"


@dataclass
class WaveTableIR:
    """Single Source of Truth (SSOT) compiled pattern table."""

    module_name: str
    shift_clock: str
    capture_clock: str
    scan_enable_signal: str
    async_reset_signal: str
    async_reset_active_val: int
    patterns: List[LiftedPatternWave] = field(default_factory=list)
    all_input_ports: List[str] = field(default_factory=list)
    all_output_ports: List[str] = field(default_factory=list)
    internal_chain_q_signals: List[str] = field(default_factory=list)
    boundary_recapture_signals: List[str] = field(default_factory=list)


@dataclass
class PatternForgeArtifacts:
    stil_path: Path
    wgl_path: Path
    tb_path: Path
    flog_path: Optional[Path] = None
    vcd_path: Optional[Path] = None
    fst_path: Optional[Path] = None
    algebraic_roundtrip_passed: bool = False
    golden_u0_mismatches: Optional[int] = None
    atpg_coverage: Optional[ATPGCoverageSummary] = None
