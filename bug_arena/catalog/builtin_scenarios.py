"""
Builtin Catalog of Production-Grade Bug Arena Scenarios (`bug_arena/catalog/builtin_scenarios.py`).

Covers all 5 Orthogonal DFT Primitives, Evidence Grades L0–L5, Vendor Failure-Log Dialects,
VCS Log Noise, Pass-1 -> Pass-2 Boundary Recapture Loops, true K=2 capture transitions, and a
shift-healthy combinational D-cone stuck-at capture fault.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

from bug_arena.models import ArenaScenarioSpec
from dft_weaver.ir import (
    DFTWeaverRecipe,
    FabricShellConfig,
    OCCControllerConfig,
    RealCoreWrapConfig,
    SSHNodeConfig,
    SpatialCompactorConfig,
)


def _real_cross_ip_paths(ip_name: str) -> RealCoreWrapConfig:
    repo_root = Path(__file__).resolve().parents[2]
    dft_dir = repo_root / "artifacts" / f"cross_ip_{ip_name}_out" / "dft"
    return RealCoreWrapConfig(
        core_netlist_path=dft_dir / f"{ip_name}_scan_clean.v",
        core_scan_spec_path=dft_dir / "atpg_scan_spec.json",
        core_scandef_path=dft_dir / f"{ip_name}_scan.scandef",
    )


def build_topology_preset(preset_id: str, module_name: str) -> DFTWeaverRecipe:
    """Axis D: Reusable DFT Hardware Topology Presets."""
    if preset_id == "BARE_MULTI_CHAIN":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=2,
            cells_per_chain=4,
            clock_domains=["clk_i"],
        )
    if preset_id == "DUAL_CLK_ICG_LOCKUP":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=2,
            cells_per_chain=4,
            clock_domains=["clk_i", "clk_aux_i"],
            insert_cross_domain_lockup=True,
            insert_icg_test_bypass=True,
        )
    if preset_id == "EDT_COMPRESSED_PIPE":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=4,
            cells_per_chain=4,
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="TESSENT_EDT_MASKED_XOR",
                head_pipeline_stages=0,
                tail_pipeline_stages=1,
            ),
        )
    if preset_id == "OCC_EDT_COMPRESSED":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=4,
            cells_per_chain=4,
            occ_controllers=[
                OCCControllerConfig(
                    occ_id="u_occ_0",
                    clock_domain="clk_i",
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin="clk_i",
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=1,
                    condition_signals=["occ_cond_en"],
                )
            ],
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="TESSENT_EDT_MASKED_XOR",
                head_pipeline_stages=0,
                tail_pipeline_stages=1,
            ),
        )
    if preset_id == "IEEE_1500_WRAPPER_SCAN":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=2,
            cells_per_chain=4,
            fabric_shell=FabricShellConfig(
                enabled=True,
                fabric_type="IEEE_1500_WRAPPER",
            ),
        )
    if preset_id == "IEEE_1687_IJTAG_SIB_SCAN":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=2,
            cells_per_chain=4,
            fabric_shell=FabricShellConfig(
                enabled=True,
                fabric_type="IEEE_1687_IJTAG",
                ijtag_sib_select_signals=["ijtag_sib_sel_0"],
                use_stateful_fabric=True,
            ),
        )
    if preset_id == "SSN_EDT_OCC_SOC":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=4,
            cells_per_chain=4,
            occ_controllers=[
                OCCControllerConfig(
                    occ_id="u_occ_0",
                    clock_domain="clk_i",
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin="clk_i",
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=1,
                    condition_signals=["occ_cond_en"],
                )
            ],
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="TESSENT_EDT_MASKED_XOR",
                head_pipeline_stages=1,
                tail_pipeline_stages=1,
            ),
            fabric_shell=FabricShellConfig(
                enabled=True,
                fabric_type="SSN_PACKET_FABRIC",
                bus_clock="ssn_bus_clk",
                bus_width=2,
                ssh_nodes=[SSHNodeConfig(ssh_id="ssh_core0")],
            ),
        )
    if preset_id == "OPMISR_TEMPORAL_COMP":
        return DFTWeaverRecipe(
            module_name=module_name,
            num_chains=2,
            cells_per_chain=4,
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="OPMISR",
                head_pipeline_stages=0,
                tail_pipeline_stages=1,
            ),
        )
    if preset_id == "REAL_OPENTITAN_RV_TIMER_BARE":
        return DFTWeaverRecipe(
            module_name=module_name,
            vendor_tool="Generic_IEEE1450",
            capture_pulse_count=0,
            real_core_wrap=_real_cross_ip_paths("rv_timer"),
        )
    if preset_id == "REAL_OPENTITAN_RV_TIMER_OCC":
        return DFTWeaverRecipe(
            module_name=module_name,
            vendor_tool="Siemens_Tessent_EDT",
            capture_pulse_count=0,
            occ_controllers=[
                OCCControllerConfig(
                    occ_id="u_occ_0",
                    clock_domain="clk_i",
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin="clk_i",
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=0,
                    condition_signals=["occ_cond_en"],
                )
            ],
            real_core_wrap=_real_cross_ip_paths("rv_timer"),
        )
    if preset_id == "REAL_OPENTITAN_RV_TIMER_EDT_PIPE":
        return DFTWeaverRecipe(
            module_name=module_name,
            vendor_tool="Siemens_Tessent_EDT",
            capture_pulse_count=0,
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="TESSENT_EDT_MASKED_XOR",
                head_pipeline_stages=0,
                tail_pipeline_stages=1,
            ),
            real_core_wrap=_real_cross_ip_paths("rv_timer"),
        )
    if preset_id == "REAL_OPENTITAN_PATTGEN_BARE":
        return DFTWeaverRecipe(
            module_name=module_name,
            vendor_tool="Generic_IEEE1450",
            capture_pulse_count=0,
            real_core_wrap=_real_cross_ip_paths("pattgen"),
        )
    raise ValueError(f"Unknown topology preset: {preset_id!r}")


SEED_ARENA_SCENARIOS: List[ArenaScenarioSpec] = [
    ArenaScenarioSpec(
        scenario_id="ARENA_00_CLEAN_BASELINE",
        description="Golden zero-mismatch full stack (SSN + EDT + Pipeline + OCC)",
        topology_preset="SSN_EDT_OCC_SOC",
        fault_injector_id="NONE_CLEAN",
        perturbation_id="CLEAN_FULL",
        tags=["baseline", "u0", "ssn", "edt", "occ"],
        perturbation_params={"dialect": "siemens_tessent_flog"},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_01_L0_CYCLE_OUT_OF_RANGE",
        description="Negative L0 admission case: out-of-range shift cycle in failure log",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="NONE_CLEAN",
        perturbation_id="L0_CYCLE_OUT_OF_RANGE",
        tags=["l0", "negative", "admission"],
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_02_L0_UNMAPPED_CHANNEL",
        description="Negative L0 admission case: unmapped ghost channel in failure log",
        topology_preset="EDT_COMPRESSED_PIPE",
        fault_injector_id="NONE_CLEAN",
        perturbation_id="L0_UNMAPPED_CHANNEL",
        tags=["l0", "negative", "admission", "edt"],
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_03_SHIFT_STUCK_AT_0",
        description="Single scan cell stuck-at-0 on chain_1 cell_2 with VCS log noise",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="SCAN_CELL_STUCK_AT",
        perturbation_id="VCS_LOG_NOISE",
        tags=["shift", "stuck_at", "dirty_log"],
        injector_params={"chain_index": 1, "cell_index": 2, "stuck_value": 0},
        perturbation_params={"dialect": "synopsys_tmax_vcs_flog"},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_04_ASYNC_RESET_GLITCH",
        description="Async reset glitch mid-shift wiping scan chains (Cadence Modus dialect)",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="ASYNC_RESET_GLITCH",
        perturbation_id="VCS_LOG_NOISE",
        tags=["shift", "reset_glitch", "modus"],
        injector_params={"glitch_cycle": 1},
        perturbation_params={"dialect": "cadence_modus_xcelium_flog"},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_05_SE_DROP_DURING_SHIFT",
        description="Scan enable drops during shift causing premature functional capture",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="SCAN_ENABLE_DROP",
        perturbation_id="CLEAN_FULL",
        tags=["shift", "se_drop"],
        injector_params={"glitch_cycle": 1},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_06_ICG_MISSING_TE",
        description="Integrated clock gate missing test_enable bypass freezing secondary domain",
        topology_preset="DUAL_CLK_ICG_LOCKUP",
        fault_injector_id="ICG_MISSING_TE",
        perturbation_id="CLEAN_FULL",
        tags=["clock", "icg", "dual_clk"],
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_07_SECONDARY_CLK_HOLD",
        description="Secondary shift clock domain held low during scan load/unload",
        topology_preset="DUAL_CLK_ICG_LOCKUP",
        fault_injector_id="SECONDARY_CLK_HOLD",
        perturbation_id="CLEAN_FULL",
        tags=["clock", "dual_clk"],
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_08_CAPTURE_X_SRAM",
        description="Uninitialized SRAM macro propagating 'X' into scan chain at capture",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="CAPTURE_X_SRAM",
        perturbation_id="CLEAN_FULL",
        tags=["capture_x", "sram"],
        injector_params={"x_signal": "sram_rdata_x"},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_09_EDT_SINGLE_CHAIN_FAULT",
        description="Internal compressed sub-chain int_c2 stuck-at corrupting CH0 and CH1 simultaneously",
        topology_preset="EDT_COMPRESSED_PIPE",
        fault_injector_id="SCAN_CELL_STUCK_AT",
        perturbation_id="VCS_LOG_NOISE",
        tags=["edt", "maxsat", "pipeline"],
        injector_params={"chain_index": 2, "cell_index": 1, "stuck_value": 1},
        perturbation_params={"dialect": "siemens_tessent_flog"},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_10_EDT_PASS1_BLIND_RECAPTURE",
        description="Pass-1 boundary-only VCD under EDT+Pipeline: must cap grade and suggest internal chain recapture",
        topology_preset="EDT_COMPRESSED_PIPE",
        fault_injector_id="SCAN_CELL_STUCK_AT",
        perturbation_id="PASS1_BOUNDARY_CULL",
        tags=["edt", "pass1", "recapture"],
        injector_params={"chain_index": 1, "cell_index": 1, "stuck_value": 0},
        perturbation_params={"dialect": "siemens_tessent_flog", "enable_pass2": True},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_11_OCC_PULSE_TRUNCATION_PASS1_TO_2",
        description="Two-Pass OCC capture pulse truncation: Pass-1 requests occ_clk_out -> Pass-2 proves OCC boundary fault",
        topology_preset="OCC_EDT_COMPRESSED",
        fault_injector_id="OCC_PULSE_TRUNCATION",
        perturbation_id="PASS1_BOUNDARY_CULL",
        tags=["occ", "pass1", "pass2", "boundary"],
        perturbation_params={"dialect": "siemens_tessent_flog", "enable_pass2": True},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_12_1500_WRAPPER_STUCK_BYPASS",
        description="IEEE 1500 Core Wrapper WIR stuck in BYPASS instead of INTEST",
        topology_preset="IEEE_1500_WRAPPER_SCAN",
        fault_injector_id="WRAPPER_1500_BYPASS_STUCK",
        perturbation_id="CLEAN_FULL",
        tags=["1500", "wrapper", "boundary"],
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_13_SSN_PACKET_VALID_DROP",
        description="Siemens SSN Streaming Scan Host (SSH) packet_valid dropped during shift",
        topology_preset="SSN_EDT_OCC_SOC",
        fault_injector_id="SSN_PACKET_VALID_DROP",
        perturbation_id="CLEAN_FULL",
        tags=["ssn", "boundary"],
        perturbation_params={"dialect": "siemens_tessent_ssn_core_flog"},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_14_OPMISR_SIGNATURE_FAULT",
        description="Temporal OPMISR signature compactor mismatch from internal chain fault",
        topology_preset="OPMISR_TEMPORAL_COMP",
        fault_injector_id="SCAN_CELL_STUCK_AT",
        perturbation_id="CLEAN_FULL",
        tags=["opmisr", "edt"],
        injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 1},
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_15_AT_SPEED_K2_TRANSITION",
        description="At-Speed K=2 two-frame LOC capture fault with multi-chain scan",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="SCAN_CELL_STUCK_AT",
        perturbation_id="CLEAN_FULL",
        tags=["at_speed", "k2"],
        injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
        time_frames=2,
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_16_CAPTURE_STR_TRANSITION",
        description="True at-speed K=2 slow-to-rise: scan shift stays healthy, capture cannot complete 0->1",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="SCAN_CELL_SLOW_TO_RISE",
        perturbation_id="CLEAN_FULL",
        tags=["at_speed", "k2", "transition", "capture"],
        injector_params={"chain_index": 0, "cell_index": 1},
        time_frames=2,
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_17_CAPTURE_STF_TRANSITION",
        description="True at-speed K=2 slow-to-fall: scan shift stays healthy, capture cannot complete 1->0",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="SCAN_CELL_SLOW_TO_FALL",
        perturbation_id="CLEAN_FULL",
        tags=["at_speed", "k2", "transition", "capture"],
        injector_params={"chain_index": 0, "cell_index": 2},
        time_frames=2,
    ),
    ArenaScenarioSpec(
        scenario_id="ARENA_18_CAPTURE_D_CONE_STUCK",
        description="Shift healthy; combinational D of chain_0 cell_1 stuck-at-0; capture H/L mismatch without X",
        topology_preset="BARE_MULTI_CHAIN",
        fault_injector_id="CAPTURE_D_CONE_STUCK_AT",
        perturbation_id="CLEAN_FULL",
        tags=["capture", "combinational", "d_cone", "stuck_at"],
        injector_params={"chain_index": 0, "cell_index": 1, "stuck_value": 0},
        time_frames=1,
    ),
]


from bug_arena.catalog.matrix import (  # noqa: E402
    FULL_TIER,
    REAL_GATE_TIER,
    SMOKE_TIER,
    STRESS_TIER,
    TIMING_TIER,
    expand_matrix_scenarios,
    scenarios_for_tier,
)

_MATRIX_TIERS = expand_matrix_scenarios(SEED_ARENA_SCENARIOS)
SMOKE_ARENA_SCENARIOS: List[ArenaScenarioSpec] = list(_MATRIX_TIERS[SMOKE_TIER])
PROD_ARENA_SCENARIOS: List[ArenaScenarioSpec] = list(_MATRIX_TIERS["prod"])
BUILTIN_ARENA_SCENARIOS: List[ArenaScenarioSpec] = list(_MATRIX_TIERS[FULL_TIER])
REAL_GATE_REPLAY_SCENARIOS: List[ArenaScenarioSpec] = list(_MATRIX_TIERS[REAL_GATE_TIER])
STRESS_ARENA_SCENARIOS: List[ArenaScenarioSpec] = list(_MATRIX_TIERS[STRESS_TIER])
TIMING_ARENA_SCENARIOS: List[ArenaScenarioSpec] = list(_MATRIX_TIERS[TIMING_TIER])


def get_scenario_by_id(scenario_id: str) -> ArenaScenarioSpec:
    for s in (
        BUILTIN_ARENA_SCENARIOS
        + REAL_GATE_REPLAY_SCENARIOS
        + STRESS_ARENA_SCENARIOS
        + TIMING_ARENA_SCENARIOS
    ):
        if s.scenario_id == scenario_id:
            return s
    raise KeyError(f"Unknown Bug Arena scenario_id: {scenario_id!r}")


def filter_scenarios(
    filter_expr: Optional[str] = None,
    *,
    tier: Optional[str] = None,
) -> List[ArenaScenarioSpec]:
    pool = scenarios_for_tier(SEED_ARENA_SCENARIOS, tier or FULL_TIER)
    if not filter_expr or filter_expr.strip().lower() == "all":
        return list(pool)
    tok = filter_expr.strip().lower()
    return [
        s
        for s in pool
        if tok in s.scenario_id.lower() or any(tok in t.lower() for t in s.tags)
    ]
