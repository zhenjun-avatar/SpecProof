"""
Bug Arena coverage matrix (`bug_arena/catalog/matrix.py`).

Keeps ARENA_00..ARENA_18 frozen as the smoke seed, then expands legal
`D x F x P x K` cells for the prod and full tiers. Illegal topology/injector
pairs are never emitted.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from bug_arena.models import ArenaScenarioSpec

SMOKE_TIER = "smoke"
PROD_TIER = "prod"
FULL_TIER = "full"
REAL_GATE_TIER = "real_gate"
STRESS_TIER = "stress"
TIMING_TIER = "timing"
VALID_TIERS = (SMOKE_TIER, PROD_TIER, FULL_TIER, REAL_GATE_TIER, STRESS_TIER, TIMING_TIER)

# Injectors that may legally land on each topology preset.
LEGAL_INJECTORS_BY_TOPOLOGY: Dict[str, Set[str]] = {
    "BARE_MULTI_CHAIN": {
        "NONE_CLEAN",
        "SCAN_CELL_STUCK_AT",
        "ASYNC_RESET_GLITCH",
        "SCAN_ENABLE_DROP",
        "CAPTURE_X_SRAM",
        "SCAN_CELL_SLOW_TO_RISE",
        "SCAN_CELL_SLOW_TO_FALL",
        "CAPTURE_D_CONE_STUCK_AT",
        "TEST_POINT_CONTROL_0",
        "DUAL_CHAIN_STUCK_AT",
    },
    "DUAL_CLK_ICG_LOCKUP": {
        "NONE_CLEAN",
        "SCAN_CELL_STUCK_AT",
        "ASYNC_RESET_GLITCH",
        "ICG_MISSING_TE",
        "SECONDARY_CLK_HOLD",
        "MISSING_LOCKUP_LATCH",
    },
    "EDT_COMPRESSED_PIPE": {
        "NONE_CLEAN",
        "SCAN_CELL_STUCK_AT",
        "CAPTURE_X_SRAM",
        "SCAN_CELL_SLOW_TO_RISE",
        "SCAN_CELL_SLOW_TO_FALL",
        "CAPTURE_D_CONE_STUCK_AT",
        "EDT_XOR_TAP_STUCK",
        "DUAL_CHAIN_STUCK_AT",
    },
    "OCC_EDT_COMPRESSED": {
        "NONE_CLEAN",
        "SCAN_CELL_STUCK_AT",
        "OCC_PULSE_TRUNCATION",
        "SCAN_CELL_SLOW_TO_RISE",
        "CAPTURE_D_CONE_STUCK_AT",
        "EDT_XOR_TAP_STUCK",
    },
    "IEEE_1500_WRAPPER_SCAN": {
        "NONE_CLEAN",
        "SCAN_CELL_STUCK_AT",
        "WRAPPER_1500_BYPASS_STUCK",
    },
    "SSN_EDT_OCC_SOC": {
        "NONE_CLEAN",
        "SCAN_CELL_STUCK_AT",
        "OCC_PULSE_TRUNCATION",
        "SSN_PACKET_VALID_DROP",
        "EDT_XOR_TAP_STUCK",
    },
    "OPMISR_TEMPORAL_COMP": {
        "NONE_CLEAN",
        "SCAN_CELL_STUCK_AT",
        "EDT_XOR_TAP_STUCK",
    },
}

_DEFAULT_INJECTOR_PARAMS: Dict[str, Dict[str, object]] = {
    "SCAN_CELL_STUCK_AT": {"chain_index": 0, "cell_index": 1, "stuck_value": 0},
    "ASYNC_RESET_GLITCH": {"glitch_cycle": 1},
    "SCAN_ENABLE_DROP": {"glitch_cycle": 1},
    "CAPTURE_X_SRAM": {"x_signal": "sram_rdata_x"},
    "SCAN_CELL_SLOW_TO_RISE": {"chain_index": 0, "cell_index": 1},
    "SCAN_CELL_SLOW_TO_FALL": {"chain_index": 0, "cell_index": 2},
    "CAPTURE_D_CONE_STUCK_AT": {"chain_index": 0, "cell_index": 1, "stuck_value": 0},
    "MISSING_LOCKUP_LATCH": {"chain_index": 0},
    "EDT_XOR_TAP_STUCK": {"chain_index": 0, "stuck_value": 0},
    "TEST_POINT_CONTROL_0": {"target_signal": "func_pi_1"},
    "DUAL_CHAIN_STUCK_AT": {"cell_index": 1, "stuck_value": 0},
}

_K2_INJECTORS = {
    "SCAN_CELL_SLOW_TO_RISE",
    "SCAN_CELL_SLOW_TO_FALL",
    "CAPTURE_D_CONE_STUCK_AT",
}

_TOPO_SHORT = {
    "BARE_MULTI_CHAIN": "BARE",
    "DUAL_CLK_ICG_LOCKUP": "DUAL",
    "EDT_COMPRESSED_PIPE": "EDT",
    "OCC_EDT_COMPRESSED": "OCC",
    "IEEE_1500_WRAPPER_SCAN": "W1500",
    "SSN_EDT_OCC_SOC": "SSN",
    "OPMISR_TEMPORAL_COMP": "OPMISR",
}

_INJ_SHORT = {
    "NONE_CLEAN": "CLEAN",
    "SCAN_CELL_STUCK_AT": "SA",
    "ASYNC_RESET_GLITCH": "RST",
    "SCAN_ENABLE_DROP": "SE",
    "CAPTURE_X_SRAM": "CAPX",
    "SCAN_CELL_SLOW_TO_RISE": "STR",
    "SCAN_CELL_SLOW_TO_FALL": "STF",
    "CAPTURE_D_CONE_STUCK_AT": "DCONE",
    "ICG_MISSING_TE": "ICG",
    "SECONDARY_CLK_HOLD": "CLKHOLD",
    "MISSING_LOCKUP_LATCH": "LOCKUP",
    "OCC_PULSE_TRUNCATION": "OCCPULSE",
    "WRAPPER_1500_BYPASS_STUCK": "WRAP",
    "SSN_PACKET_VALID_DROP": "SSNPKT",
    "EDT_XOR_TAP_STUCK": "TAP",
    "TEST_POINT_CONTROL_0": "TP0",
    "DUAL_CHAIN_STUCK_AT": "DUALSA",
}


def is_legal_pair(topology_preset: str, fault_injector_id: str) -> bool:
    return fault_injector_id in LEGAL_INJECTORS_BY_TOPOLOGY.get(topology_preset, set())


def phase_a_scenarios() -> List[ArenaScenarioSpec]:
    """Existing-injector hole fills. IDs start at ARENA_19."""
    return [
        ArenaScenarioSpec(
            scenario_id="ARENA_19_BARE_SA1",
            description="Bare-chain stuck-at-1 polarity complement of ARENA_03",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "shift", "stuck_at", "matrix"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 1},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_20_BARE_DCONE_SA1",
            description="D-cone stuck-at-1; shift healthy, capture H/L mismatch",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="CAPTURE_D_CONE_STUCK_AT",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "capture", "d_cone", "matrix"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 1},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_21_BARE_DCONE_K2",
            description="D-cone stuck-at-0 under K=2 at-speed capture",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="CAPTURE_D_CONE_STUCK_AT",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "capture", "d_cone", "k2", "matrix"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
            time_frames=2,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_22_EDT_DCONE",
            description="EDT compressed capture D-cone stuck-at-0 with internal Q visible",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="CAPTURE_D_CONE_STUCK_AT",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "edt", "capture", "d_cone", "matrix"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
            perturbation_params={"dialect": "siemens_tessent_flog"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_23_EDT_STR",
            description="EDT compressed K=2 slow-to-rise on internal chain cell",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="SCAN_CELL_SLOW_TO_RISE",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "edt", "k2", "transition", "matrix"],
            injector_params={"chain_index": 0, "cell_index": 1},
            perturbation_params={"dialect": "siemens_tessent_flog"},
            time_frames=2,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_24_BARE_CLEAN",
            description="Bare multi-chain golden zero-mismatch baseline",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="NONE_CLEAN",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "baseline", "matrix"],
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_25_EDT_CLEAN",
            description="EDT compressed golden zero-mismatch baseline",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="NONE_CLEAN",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "baseline", "edt", "matrix"],
            perturbation_params={"dialect": "siemens_tessent_flog"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_26_DUAL_CLEAN",
            description="Dual-clock ICG+lockup golden zero-mismatch baseline",
            topology_preset="DUAL_CLK_ICG_LOCKUP",
            fault_injector_id="NONE_CLEAN",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "baseline", "dual_clk", "matrix"],
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_27_EDT_CAPTURE_X",
            description="Capture-X from uninitialized SRAM under EDT compression",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="CAPTURE_X_SRAM",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "edt", "capture_x", "matrix"],
            injector_params={"x_signal": "sram_rdata_x"},
            perturbation_params={"dialect": "siemens_tessent_flog"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_28_OCC_STR_PASS1",
            description="OCC+EDT K=2 STR with Pass-1 boundary cull and Pass-2 recapture",
            topology_preset="OCC_EDT_COMPRESSED",
            fault_injector_id="SCAN_CELL_SLOW_TO_RISE",
            perturbation_id="PASS1_BOUNDARY_CULL",
            tags=["prod", "occ", "k2", "pass1", "pass2", "matrix"],
            injector_params={"chain_index": 0, "cell_index": 1},
            perturbation_params={"dialect": "siemens_tessent_flog", "enable_pass2": True},
            time_frames=2,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_29_BARE_SA_TAIL",
            description="Bare-chain stuck-at-0 on tail cell_3 with VCS log noise",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="VCS_LOG_NOISE",
            tags=["prod", "shift", "stuck_at", "dirty_log", "matrix"],
            injector_params={"chain_index": 0, "cell_index": 3, "stuck_value": 0},
            perturbation_params={"dialect": "synopsys_tmax_vcs_flog"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_30_SSN_CLEAN_NOISE",
            description="SSN+EDT+OCC golden baseline with VCS log noise",
            topology_preset="SSN_EDT_OCC_SOC",
            fault_injector_id="NONE_CLEAN",
            perturbation_id="VCS_LOG_NOISE",
            tags=["prod", "baseline", "ssn", "dirty_log", "matrix"],
            perturbation_params={"dialect": "siemens_tessent_ssn_core_flog"},
        ),
    ]


def phase_b_scenarios() -> List[ArenaScenarioSpec]:
    """New injectors for lockup, EDT tap, test-point clamp, and dual stuck-at."""
    return [
        ArenaScenarioSpec(
            scenario_id="ARENA_31_DUAL_MISSING_LOCKUP",
            description="Cross-domain lockup omitted; secondary clock skewed during shift",
            topology_preset="DUAL_CLK_ICG_LOCKUP",
            fault_injector_id="MISSING_LOCKUP_LATCH",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "lockup", "dual_clk", "matrix"],
            injector_params={"chain_index": 0},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_32_EDT_XOR_TAP",
            description="EDT XOR tap stuck-at-0 on int_c0 into the spatial compactor",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="EDT_XOR_TAP_STUCK",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "edt", "tap", "matrix"],
            injector_params={"chain_index": 0, "stuck_value": 0},
            perturbation_params={"dialect": "siemens_tessent_flog"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_33_BARE_TP_CONTROL_0",
            description="Test-point CONTROL_0 enable stuck, clamping func_pi_1 into D-cone",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="TEST_POINT_CONTROL_0",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "capture", "test_point", "matrix"],
            injector_params={"target_signal": "func_pi_1"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_34_BARE_DUAL_STUCK",
            description="Two-chain stuck-at-0; both chains and both cells must be recalled",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="DUAL_CHAIN_STUCK_AT",
            perturbation_id="CLEAN_FULL",
            tags=["prod", "shift", "multi_fault", "matrix"],
            injector_params={"cell_index": 1, "stuck_value": 0},
        ),
    ]


def _pair_key(spec: ArenaScenarioSpec) -> Tuple[str, str]:
    return (spec.topology_preset, spec.fault_injector_id)


def phase_c_scenarios(existing: Sequence[ArenaScenarioSpec]) -> List[ArenaScenarioSpec]:
    """One CLEAN_FULL cell for every remaining legal (D, F) pair, plus dialect samples."""
    covered = {_pair_key(s) for s in existing}
    out: List[ArenaScenarioSpec] = []
    next_id = 35
    for topo, injectors in LEGAL_INJECTORS_BY_TOPOLOGY.items():
        for inj in sorted(injectors):
            if (topo, inj) in covered:
                continue
            if not is_legal_pair(topo, inj):
                continue
            k = 2 if inj in _K2_INJECTORS else 1
            short = f"{_TOPO_SHORT.get(topo, topo)}_{_INJ_SHORT.get(inj, inj)}"
            if k == 2:
                short = f"{short}_K2"
            spec = ArenaScenarioSpec(
                scenario_id=f"ARENA_{next_id:02d}_{short}",
                description=f"Pairwise coverage cell {topo} x {inj}",
                topology_preset=topo,
                fault_injector_id=inj,
                perturbation_id="CLEAN_FULL",
                tags=["full", "pairwise", "matrix", topo.lower(), inj.lower()],
                injector_params=dict(_DEFAULT_INJECTOR_PARAMS.get(inj, {})),
                time_frames=k,
            )
            if topo in ("EDT_COMPRESSED_PIPE", "OCC_EDT_COMPRESSED", "SSN_EDT_OCC_SOC", "OPMISR_TEMPORAL_COMP"):
                spec.perturbation_params = {"dialect": "siemens_tessent_flog"}
            out.append(spec)
            covered.add((topo, inj))
            next_id += 1

    dialect_cells = [
        (
            "ARENA_DIALECT_TMAX_EDT_SA",
            "EDT_COMPRESSED_PIPE",
            "SCAN_CELL_STUCK_AT",
            "synopsys_tmax_vcs_flog",
        ),
        (
            "ARENA_DIALECT_MODUS_BARE_SA",
            "BARE_MULTI_CHAIN",
            "SCAN_CELL_STUCK_AT",
            "cadence_modus_xcelium_flog",
        ),
    ]
    # Dialect samples reuse injectors already covered; they expand P, not D x F.
    for sid, topo, inj, dialect in dialect_cells:
        out.append(
            ArenaScenarioSpec(
                scenario_id=sid,
                description=f"Dialect sample {dialect} on {topo} {inj}",
                topology_preset=topo,
                fault_injector_id=inj,
                perturbation_id="VCS_LOG_NOISE",
                tags=["full", "dialect", "matrix"],
                injector_params=dict(_DEFAULT_INJECTOR_PARAMS.get(inj, {})),
                perturbation_params={"dialect": dialect},
            )
        )
    return out


def real_gate_replay_scenarios() -> List[ArenaScenarioSpec]:
    """
    Phase-1 regression track:
      - Synthetic L5 closed-loop Replay verification (`ARENA_R01`, `ARENA_R02`)
      - Real OpenTitan + OpenROAD gate-level DUT wrapped by `DFTWeaver` (`ARENA_RG01`..`ARENA_RG04`)
        with L5 closed-loop Replay enabled.
    """
    return [
        ArenaScenarioSpec(
            scenario_id="ARENA_R01_REPLAY_ASYNC_RESET_GLITCH",
            description="Synthetic multi-chain async reset glitch with L5 closed-loop Replay audit",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="ASYNC_RESET_GLITCH",
            perturbation_id="CLEAN_FULL",
            tags=["replay", "l5", "shift", "async_reset", "real_gate"],
            injector_params={"glitch_cycle": 1},
            time_frames=1,
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_R02_REPLAY_SCAN_ENABLE_DROP",
            description="Synthetic multi-chain scan-enable drop with L5 closed-loop Replay audit",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_ENABLE_DROP",
            perturbation_id="CLEAN_FULL",
            tags=["replay", "l5", "shift", "scan_enable", "real_gate"],
            injector_params={"glitch_cycle": 1},
            time_frames=1,
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_RG01_RV_TIMER_U0_CLEAN",
            description="Real OpenTitan rv_timer (1,561 SKY130 cells, 238 scan flops) wrapped by DFTWeaver: U0 clean baseline",
            topology_preset="REAL_OPENTITAN_RV_TIMER_BARE",
            fault_injector_id="NONE_CLEAN",
            perturbation_id="CLEAN_FULL",
            tags=["real_gate", "opentitan", "rv_timer", "sky130", "u0"],
            time_frames=0,
            verify_replay=False,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_RG02_RV_TIMER_ASYNC_RESET_REPLAY",
            description="Real OpenTitan rv_timer SKY130 gate DUT: async reset glitch during shift + L5 Replay",
            topology_preset="REAL_OPENTITAN_RV_TIMER_BARE",
            fault_injector_id="ASYNC_RESET_GLITCH",
            perturbation_id="CLEAN_FULL",
            tags=["real_gate", "opentitan", "rv_timer", "sky130", "replay", "l5"],
            injector_params={"glitch_cycle": 10},
            time_frames=0,
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_RG03_RV_TIMER_SCAN_EN_DROP_REPLAY",
            description="Real OpenTitan rv_timer SKY130 gate DUT: scan-enable drop during shift + L5 Replay",
            topology_preset="REAL_OPENTITAN_RV_TIMER_BARE",
            fault_injector_id="SCAN_ENABLE_DROP",
            perturbation_id="CLEAN_FULL",
            tags=["real_gate", "opentitan", "rv_timer", "sky130", "replay", "l5"],
            injector_params={"glitch_cycle": 10},
            time_frames=0,
            verify_replay=True,
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_RG04_RV_TIMER_EDT_U0_CLEAN",
            description="Real OpenTitan rv_timer wrapped by DFTWeaver EDT masked-XOR + tail pipeline shell: U0 clean baseline",
            topology_preset="REAL_OPENTITAN_RV_TIMER_EDT_PIPE",
            fault_injector_id="NONE_CLEAN",
            perturbation_id="CLEAN_FULL",
            tags=["real_gate", "opentitan", "rv_timer", "sky130", "edt", "u0"],
            time_frames=0,
            verify_replay=False,
        ),
    ]


def phase2_stress_scenarios() -> List[ArenaScenarioSpec]:
    """
    Phase-2 stress track:
      - Axis P dirty-data perturbations (`$dumpoff`, partial VCD signal drop, truncated noisy flog, FST dump)
      - Axis F concurrent multi-fault & EDT X-mask misconfiguration scenarios
    """
    return [
        ArenaScenarioSpec(
            scenario_id="ARENA_S01_VCD_DUMPOFF_TRUNCATION",
            description="Dirty VCD with mid-shift $dumpoff/$dumpon silence window",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="VCD_DUMPOFF_TRUNCATION",
            tags=["stress", "phase2", "dirty_vcd", "dumpoff"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_S02_VCD_PARTIAL_SIGNAL_DROP",
            description="Incomplete customer VCD missing internal scan-cell Q signals",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="VCD_PARTIAL_SIGNAL_DROP",
            tags=["stress", "phase2", "dirty_vcd", "partial_drop"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
            perturbation_params={"drop_regex": r"_cell[23]_q"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_S03_FLOG_TRUNCATED_NOISY",
            description="Truncated simulator failure log with warnings and malformed trailing line",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="ASYNC_RESET_GLITCH",
            perturbation_id="FLOG_TRUNCATED_NOISY",
            tags=["stress", "phase2", "dirty_flog", "truncated"],
            injector_params={"glitch_cycle": 1},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_S04_FST_WAVEFORM_DUMP",
            description="Open-source compressed FST waveform dump via PatternForge + SpecProof FST adapter",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="FST_WAVEFORM_DUMP",
            tags=["stress", "phase2", "fst", "waveform"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_S05_CONCURRENT_SE_AND_CELL_STUCK",
            description="Concurrent multi-fault: dynamic SE drop during shift + structural cell stuck-at-0",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="CONCURRENT_SE_DROP_AND_CELL_STUCK",
            perturbation_id="CLEAN_FULL",
            tags=["stress", "phase2", "multi_fault", "concurrent"],
            injector_params={"glitch_cycle": 1, "chain_index": 0, "cell_index": 2, "stuck_value": 0},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_S06_CONCURRENT_ICG_AND_CELL_STUCK",
            description="Concurrent multi-fault on dual-clock DUT: ICG missing TE + chain_0 cell stuck-at-0",
            topology_preset="DUAL_CLK_ICG_LOCKUP",
            fault_injector_id="CONCURRENT_ICG_AND_CELL_STUCK",
            perturbation_id="CLEAN_FULL",
            tags=["stress", "phase2", "multi_fault", "icg"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_S07_EDT_XMASK_MISCONFIG_CAPTURE_X",
            description="EDT X-masking misconfiguration leaking SRAM capture-X through XOR compactor",
            topology_preset="EDT_COMPRESSED_PIPE",
            fault_injector_id="EDT_XMASK_MISCONFIG_WITH_CAPTURE_X",
            perturbation_id="CLEAN_FULL",
            tags=["stress", "phase2", "edt", "xmask", "capture_x"],
            injector_params={"x_signal": "sram_rdata_x"},
        ),
    ]


def phase3_timing_scenarios() -> List[ArenaScenarioSpec]:
    """
    Phase-3 timing track:
      - OpenSTA-compatible SDF + STA timing annotation scenarios (`SETUP_HOLD`,
        `RECOVERY_REMOVAL`, `CLOCK_SKEW`) and fail-closed `TIMING_LOG_NO_SDF`.
    """
    return [
        ArenaScenarioSpec(
            scenario_id="ARENA_T01_HOLD_VIOLATION_SDF",
            description="SDF-annotated hold timing check on shift chain cell with OpenSTA report",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="SDF_TIMING_ANNOTATION",
            tags=["timing", "phase3", "sdf", "hold"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
            perturbation_params={"target_instance": "u_core/c0_cell1_ff", "sta_path_type": "min"},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_T02_RECOVERY_REMOVAL_SDF",
            description="SDF-annotated async reset recovery/removal timing check during shift",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="ASYNC_RESET_GLITCH",
            perturbation_id="SDF_TIMING_ANNOTATION",
            tags=["timing", "phase3", "sdf", "recovery_removal"],
            injector_params={"glitch_cycle": 1},
            perturbation_params={"target_instance": "u_core/c0_cell1_ff", "recovery_limit_ns": 0.50},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_T03_CLOCK_SKEW_SDF",
            description="Dual-clock missing lockup latch with SDF clock-tree skew annotation",
            topology_preset="DUAL_CLK_ICG_LOCKUP",
            fault_injector_id="MISSING_LOCKUP_LATCH",
            perturbation_id="SDF_TIMING_ANNOTATION",
            tags=["timing", "phase3", "sdf", "clock_skew"],
            injector_params={"chain_index": 0},
            perturbation_params={"target_instance": "u_core/c0_cell2_ff", "clk_interconnect_ns": 1.20},
        ),
        ArenaScenarioSpec(
            scenario_id="ARENA_T04_TIMING_NO_SDF_FAIL_CLOSED",
            description="Simulator timing violation log without SDF (verifies fail-closed UNSUPPORTED_FEATURE)",
            topology_preset="BARE_MULTI_CHAIN",
            fault_injector_id="SCAN_CELL_STUCK_AT",
            perturbation_id="TIMING_LOG_NO_SDF",
            tags=["timing", "phase3", "no_sdf", "fail_closed"],
            injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
        ),
    ]


def expand_matrix_scenarios(seed: Sequence[ArenaScenarioSpec]) -> Dict[str, List[ArenaScenarioSpec]]:
    smoke = list(seed)
    prod = smoke + phase_a_scenarios() + phase_b_scenarios()
    full = prod + phase_c_scenarios(prod)
    real_gate = real_gate_replay_scenarios()
    stress = phase2_stress_scenarios()
    timing = phase3_timing_scenarios()
    _assert_unique_ids(full + real_gate + stress + timing)
    _assert_legal(full)
    return {
        SMOKE_TIER: smoke,
        PROD_TIER: prod,
        FULL_TIER: full,
        REAL_GATE_TIER: real_gate,
        STRESS_TIER: stress,
        TIMING_TIER: timing,
    }


def scenarios_for_tier(
    seed: Sequence[ArenaScenarioSpec],
    tier: Optional[str] = None,
) -> List[ArenaScenarioSpec]:
    key = (tier or SMOKE_TIER).strip().lower()
    if key not in VALID_TIERS:
        raise ValueError(f"Unknown arena tier {tier!r}; expected one of {VALID_TIERS}")
    return list(expand_matrix_scenarios(seed)[key])


def coverage_pairs(scenarios: Iterable[ArenaScenarioSpec]) -> Set[Tuple[str, str]]:
    return {_pair_key(s) for s in scenarios}


def _assert_unique_ids(scenarios: Sequence[ArenaScenarioSpec]) -> None:
    seen: Set[str] = set()
    for spec in scenarios:
        if spec.scenario_id in seen:
            raise ValueError(f"Duplicate arena scenario_id: {spec.scenario_id}")
        seen.add(spec.scenario_id)


def _assert_legal(scenarios: Sequence[ArenaScenarioSpec]) -> None:
    for spec in scenarios:
        if spec.fault_injector_id == "NONE_CLEAN":
            continue
        if spec.perturbation_id.startswith("L0_"):
            continue
        if not is_legal_pair(spec.topology_preset, spec.fault_injector_id):
            raise ValueError(
                f"Illegal arena cell {spec.scenario_id}: "
                f"{spec.topology_preset} x {spec.fault_injector_id}"
            )
