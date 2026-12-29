"""
Axis F: Pluggable Production Fault Injectors (`bug_arena/injectors/__init__.py`).

Each `FaultInjectorPlugin` takes a base `DFTWeaverRecipe` and `DynamicFaultStimulusSpec`,
applies a realistic hardware mutation or protocol/stimulus defect, and populates the
corresponding `GroundTruthContract` expectations.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Dict, Type

from bug_arena.models import GroundTruthContract
from dft_weaver.ir import DFTWeaverRecipe, HardwareMutationSpec
from pattern_forge.ir import DynamicFaultStimulusSpec


class FaultInjectorPlugin(ABC):
    injector_id: str = "BASE"

    @abstractmethod
    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        """Mutates `recipe` and/or `stim` and records exact expectations in `truth`."""


INJECTOR_REGISTRY: Dict[str, Type[FaultInjectorPlugin]] = {}


def register_injector(cls: Type[FaultInjectorPlugin]) -> Type[FaultInjectorPlugin]:
    INJECTOR_REGISTRY[cls.injector_id] = cls
    return cls


@register_injector
class CleanBaselineInjector(FaultInjectorPlugin):
    injector_id = "NONE_CLEAN"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        truth.expect_zero_failure = True
        truth.expected_grade_range = (0, 5)


@register_injector
class ScanCellStuckAtInjector(FaultInjectorPlugin):
    injector_id = "SCAN_CELL_STUCK_AT"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        chain_idx = int(params.get("chain_index", 0))
        cell_idx = int(params.get("cell_index", 1))
        stuck_val = int(params.get("stuck_value", 0))
        is_comp = bool(recipe.spatial_compactor.enabled)
        chain_id = f"int_c{chain_idx}" if is_comp else f"chain_{chain_idx}"
        sig_name = f"c{chain_idx}_cell{cell_idx}_q"

        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_{chain_id}_{cell_idx}_sa{stuck_val}",
                kind="CHAIN_CELL_STUCK_AT",
                target_chain_id=chain_id,
                target_cell_index=cell_idx,
                stuck_value=stuck_val,
            )
        )
        if is_comp:
            truth.expected_diagnosed_modes = ["edt_decompression", "shift_broken"]
            truth.true_fault_chains = [chain_id]
            truth.true_root_cause_signals = [sig_name, chain_id]
            truth.expected_grade_range = (2, 5)
        else:
            truth.expected_diagnosed_modes = ["shift_broken"]
            truth.true_root_cause_signals = [sig_name]
            truth.true_fault_chains = [chain_id]
            truth.expected_grade_range = (2, 5)


@register_injector
class AsyncResetGlitchInjector(FaultInjectorPlugin):
    injector_id = "ASYNC_RESET_GLITCH"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        stim.kind = "ASYNC_RESET_GLITCH_DURING_SHIFT"
        stim.glitch_shift_cycle = int(params.get("glitch_cycle", 1))
        truth.expected_diagnosed_modes = ["shift_broken"]
        truth.true_root_cause_signals = [recipe.async_reset_signal]
        truth.expected_grade_range = (2, 5)


@register_injector
class ScanEnableDropInjector(FaultInjectorPlugin):
    injector_id = "SCAN_ENABLE_DROP"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        stim.kind = "SCAN_ENABLE_DROP_DURING_SHIFT"
        stim.glitch_shift_cycle = int(params.get("glitch_cycle", 1))
        truth.expected_diagnosed_modes = ["shift_broken"]
        truth.true_root_cause_signals = [recipe.scan_enable_signal]
        truth.expected_grade_range = (2, 5)


@register_injector
class ICGMissingTestEnableInjector(FaultInjectorPlugin):
    injector_id = "ICG_MISSING_TE"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        recipe.insert_icg_test_bypass = True
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id="mut_icg_no_te",
                kind="ICG_MISSING_TEST_ENABLE",
            )
        )
        # In TB, hold functional enable low so missing TE freezes gated clock during shift
        stim.kind = "OCC_CONDITION_DEASSERT"
        stim.target_signal = recipe.icg_func_enable_signal
        target_dom = recipe.clock_domains[-1] if recipe.clock_domains else recipe.shift_clock
        truth.expected_diagnosed_modes = ["shift_broken"]
        truth.true_root_cause_signals = [f"gclk_{target_dom}", target_dom, recipe.icg_func_enable_signal]
        truth.expected_grade_range = (1, 5)


@register_injector
class SecondaryClockHoldInjector(FaultInjectorPlugin):
    injector_id = "SECONDARY_CLK_HOLD"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        sec_clk = recipe.clock_domains[-1] if len(recipe.clock_domains) > 1 else "clk_aux_i"
        stim.kind = "SECONDARY_CLOCK_HOLD"
        stim.target_signal = sec_clk
        truth.expected_diagnosed_modes = ["shift_broken"]
        truth.true_root_cause_signals = [sec_clk]
        truth.expected_grade_range = (1, 5)


@register_injector
class UninitSramCaptureXInjector(FaultInjectorPlugin):
    injector_id = "CAPTURE_X_SRAM"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        x_sig = str(params.get("x_signal", "sram_rdata_x"))
        recipe.known_x_sources = [{"signal": x_sig, "category": "UNINIT_MEMORY"}]
        stim.kind = "PRIMARY_INPUT_X_AT_CAPTURE"
        stim.target_signal = x_sig
        is_comp = bool(recipe.spatial_compactor.enabled)
        truth.expected_diagnosed_modes = (
            ["capture_x_mismatch", "capture_x", "edt_decompression", "shift_broken"]
            if is_comp
            else ["capture_x_mismatch", "capture_x", "shift_broken"]
        )
        truth.true_root_cause_signals = [x_sig, "c0_cell0_q"]
        if is_comp:
            truth.true_fault_chains = ["int_c0"]
        truth.expected_grade_range = (1, 5)


@register_injector
class OCCPulseTruncationInjector(FaultInjectorPlugin):
    injector_id = "OCC_PULSE_TRUNCATION"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        occ_id = recipe.occ_controllers[0].occ_id if recipe.occ_controllers else "u_occ_0"
        clk_out = recipe.occ_controllers[0].clock_out_net if recipe.occ_controllers else "occ_clk_out"
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id="mut_occ_trunc",
                kind="OCC_PULSE_TRUNCATION",
                target_occ_id=occ_id,
            )
        )
        truth.expected_diagnosed_modes = ["edt_decompression", "shift_broken"]
        truth.true_boundary_violation_kind = "OCC_CLOCK_BURST"
        truth.true_boundary_violated_net = clk_out
        truth.true_root_cause_signals = [clk_out]
        truth.expected_grade_range = (1, 5)


@register_injector
class Wrapper1500StuckBypassInjector(FaultInjectorPlugin):
    injector_id = "WRAPPER_1500_BYPASS_STUCK"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id="mut_1500_bypass",
                kind="WRAPPER_1500_BYPASS_STUCK",
            )
        )
        truth.expected_diagnosed_modes = ["shift_broken", "edt_decompression"]
        truth.true_boundary_violation_kind = "IEEE_1500_WRAPPER"
        truth.true_boundary_violated_net = "wir_intest_active"
        truth.expected_grade_range = (1, 5)


@register_injector
class IJTAGSIBClosedStuckInjector(FaultInjectorPlugin):
    injector_id = "IJTAG_SIB_CLOSED_STUCK"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id="mut_ijtag_sib_closed",
                kind="IJTAG_SIB_CLOSED_STUCK",
            )
        )
        truth.expected_diagnosed_modes = ["shift_broken", "edt_decompression"]
        truth.true_boundary_violation_kind = "IEEE_1687_IJTAG"
        truth.true_boundary_violated_net = "ijtag_sib_active"
        truth.true_root_cause_signals = ["ijtag_sib_active"]
        truth.expected_grade_range = (1, 5)


@register_injector
class SSNPacketValidDropInjector(FaultInjectorPlugin):
    injector_id = "SSN_PACKET_VALID_DROP"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        ssh_id = recipe.fabric_shell.ssh_nodes[0].ssh_id if recipe.fabric_shell.ssh_nodes else "ssh_core0"
        pkt_sig = (
            recipe.fabric_shell.ssh_nodes[0].packet_valid_signal
            if recipe.fabric_shell.ssh_nodes
            else "ssh_pkt_valid"
        )
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id="mut_ssn_pkt_drop",
                kind="SSN_PACKET_VALID_DROP",
                target_ssh_id=ssh_id,
            )
        )
        truth.expected_diagnosed_modes = ["edt_decompression", "shift_broken"]
        truth.true_boundary_violation_kind = "SSN_PACKET_DEMUX"
        truth.true_boundary_violated_net = pkt_sig
        truth.expected_grade_range = (1, 5)


@register_injector
class ScanCellSlowToRiseInjector(FaultInjectorPlugin):
    injector_id = "SCAN_CELL_SLOW_TO_RISE"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        chain_idx = int(params.get("chain_index", 0))
        cell_idx = int(params.get("cell_index", 1))
        is_comp = bool(recipe.spatial_compactor.enabled)
        chain_id = f"int_c{chain_idx}" if is_comp else f"chain_{chain_idx}"
        sig_name = f"c{chain_idx}_cell{cell_idx}_q"

        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_{chain_id}_{cell_idx}_str",
                kind="CHAIN_CELL_SLOW_TO_RISE",
                target_chain_id=chain_id,
                target_cell_index=cell_idx,
            )
        )
        # Shift remains healthy; the defect is a capture 0->1 transition miss.
        # Residual MBD must recall the true cell, not only the downstream observe point.
        truth.expected_diagnosed_modes = (
            ["capture_x_mismatch", "edt_decompression"] if is_comp else ["capture_x_mismatch"]
        )
        truth.true_root_cause_signals = [sig_name]
        truth.true_fault_chains = [chain_id]
        truth.expected_grade_range = (3, 5)


@register_injector
class ScanCellSlowToFallInjector(FaultInjectorPlugin):
    injector_id = "SCAN_CELL_SLOW_TO_FALL"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        chain_idx = int(params.get("chain_index", 0))
        cell_idx = int(params.get("cell_index", 1))
        is_comp = bool(recipe.spatial_compactor.enabled)
        chain_id = f"int_c{chain_idx}" if is_comp else f"chain_{chain_idx}"
        sig_name = f"c{chain_idx}_cell{cell_idx}_q"

        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_{chain_id}_{cell_idx}_stf",
                kind="CHAIN_CELL_SLOW_TO_FALL",
                target_chain_id=chain_id,
                target_cell_index=cell_idx,
            )
        )
        truth.expected_diagnosed_modes = (
            ["capture_x_mismatch", "edt_decompression"] if is_comp else ["capture_x_mismatch"]
        )
        truth.true_root_cause_signals = [sig_name]
        truth.true_fault_chains = [chain_id]
        truth.expected_grade_range = (3, 5)


@register_injector
class CaptureDConeStuckAtInjector(FaultInjectorPlugin):
    injector_id = "CAPTURE_D_CONE_STUCK_AT"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        chain_idx = int(params.get("chain_index", 0))
        cell_idx = int(params.get("cell_index", 1))
        stuck_val = int(params.get("stuck_value", 0))
        is_comp = bool(recipe.spatial_compactor.enabled)
        chain_id = f"int_c{chain_idx}" if is_comp else f"chain_{chain_idx}"
        d_sig = f"c{chain_idx}_cell{cell_idx}_d"
        q_sig = f"c{chain_idx}_cell{cell_idx}_q"

        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_{chain_id}_{cell_idx}_d_sa{stuck_val}",
                kind="CHAIN_D_CONE_STUCK_AT",
                target_chain_id=chain_id,
                target_cell_index=cell_idx,
                stuck_value=stuck_val,
            )
        )
        # Shift stays healthy; the flop still captures whatever D it sees.
        # Residual MBD must recall the combinational D site, not only the observe cell.
        truth.expected_diagnosed_modes = (
            ["capture_x_mismatch", "edt_decompression"] if is_comp else ["capture_x_mismatch"]
        )
        truth.true_root_cause_signals = [d_sig, q_sig, chain_id] if is_comp else [d_sig, q_sig]
        truth.true_fault_chains = [chain_id]
        truth.expected_grade_range = (3, 5)


@register_injector
class MissingLockupLatchInjector(FaultInjectorPlugin):
    injector_id = "MISSING_LOCKUP_LATCH"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        chain_idx = int(params.get("chain_index", 0))
        chain_id = f"chain_{chain_idx}"
        recipe.insert_cross_domain_lockup = True
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_{chain_id}_missing_lockup",
                kind="MISSING_LOCKUP_LATCH",
                target_chain_id=chain_id,
            )
        )
        sec_clk = recipe.clock_domains[-1] if len(recipe.clock_domains) > 1 else "clk_aux_i"
        stim.kind = "SECONDARY_CLOCK_SKEW"
        stim.target_signal = sec_clk
        truth.expected_diagnosed_modes = ["shift_broken"]
        truth.true_root_cause_signals = [sec_clk, chain_id, "MISSING_LOCKUP_LATCH"]
        truth.true_fault_chains = [chain_id]
        truth.expected_grade_range = (2, 5)


@register_injector
class EdtXorTapStuckInjector(FaultInjectorPlugin):
    injector_id = "EDT_XOR_TAP_STUCK"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        chain_idx = int(params.get("chain_index", 0))
        stuck_val = int(params.get("stuck_value", 0))
        chain_id = f"int_c{chain_idx}"
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_{chain_id}_tap_sa{stuck_val}",
                kind="EDT_XOR_TAP_STUCK",
                target_chain_id=chain_id,
                stuck_value=stuck_val,
            )
        )
        truth.expected_diagnosed_modes = ["edt_decompression", "shift_broken"]
        truth.true_fault_chains = [chain_id]
        truth.true_root_cause_signals = [chain_id, f"masked_{chain_id}_so", f"int_so_{chain_idx}"]
        truth.expected_grade_range = (2, 5)


@register_injector
class TestPointControl0Injector(FaultInjectorPlugin):
    injector_id = "TEST_POINT_CONTROL_0"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        from dft_weaver.ir import TestPointSpec

        target = str(params.get("target_signal", "func_pi_1"))
        recipe.test_points.append(
            TestPointSpec(tp_id="tp_ctrl0_0", kind="CONTROL_0", target_signal=target)
        )
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id="mut_tp_ctrl0_stuck",
                kind="TEST_POINT_ENABLE_STUCK",
            )
        )
        truth.expected_diagnosed_modes = ["capture_x_mismatch"]
        truth.true_root_cause_signals = [
            f"{target}_tp_ctrl0",
            target,
            "c0_cell1_d",
            "c0_cell1_q",
        ]
        truth.true_fault_chains = ["chain_0"]
        truth.expected_grade_range = (2, 5)


@register_injector
class DualChainStuckAtInjector(FaultInjectorPlugin):
    injector_id = "DUAL_CHAIN_STUCK_AT"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        cell_idx = int(params.get("cell_index", 1))
        stuck_val = int(params.get("stuck_value", 0))
        is_comp = bool(recipe.spatial_compactor.enabled)
        chains = []
        sigs = []
        for chain_idx in (0, 1):
            chain_id = f"int_c{chain_idx}" if is_comp else f"chain_{chain_idx}"
            sig_name = f"c{chain_idx}_cell{cell_idx}_q"
            recipe.hardware_mutations.append(
                HardwareMutationSpec(
                    mutation_id=f"mut_{chain_id}_{cell_idx}_sa{stuck_val}",
                    kind="CHAIN_CELL_STUCK_AT",
                    target_chain_id=chain_id,
                    target_cell_index=cell_idx,
                    stuck_value=stuck_val,
                )
            )
            chains.append(chain_id)
            sigs.append(sig_name)
        truth.expected_diagnosed_modes = (
            ["edt_decompression", "shift_broken"] if is_comp else ["shift_broken"]
        )
        truth.true_fault_chains = chains
        truth.true_root_cause_signals = sigs
        truth.require_all_fault_chains = True
        truth.require_all_root_cause_signals = True
        truth.expected_grade_range = (2, 5)


@register_injector
class ConcurrentSeDropAndCellStuckInjector(FaultInjectorPlugin):
    """Concurrent multi-fault: dynamic `SCAN_ENABLE_DROP` + structural `CHAIN_CELL_STUCK_AT`."""

    injector_id = "CONCURRENT_SE_DROP_AND_CELL_STUCK"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        glitch_cyc = int(params.get("glitch_cycle", 1))
        chain_idx = int(params.get("chain_index", 0))
        cell_idx = int(params.get("cell_index", 2))
        stuck_val = int(params.get("stuck_value", 0))
        is_comp = bool(recipe.spatial_compactor.enabled)
        chain_id = f"int_c{chain_idx}" if is_comp else f"chain_{chain_idx}"
        sig_name = f"c{chain_idx}_cell{cell_idx}_q"

        stim.kind = "SCAN_ENABLE_DROP_DURING_SHIFT"
        stim.glitch_shift_cycle = glitch_cyc
        stim.target_signal = recipe.scan_enable_signal

        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_concurrent_{chain_id}_{cell_idx}_sa{stuck_val}",
                kind="CHAIN_CELL_STUCK_AT",
                target_chain_id=chain_id,
                target_cell_index=cell_idx,
                stuck_value=stuck_val,
            )
        )
        truth.expected_diagnosed_modes = ["shift_broken", "edt_decompression"]
        truth.true_fault_chains = [chain_id]
        truth.true_root_cause_signals = [recipe.scan_enable_signal, sig_name]
        truth.expected_grade_range = (1, 5)


@register_injector
class ConcurrentIcgAndCellStuckInjector(FaultInjectorPlugin):
    """Concurrent multi-fault on dual-clock DUT: `ICG_MISSING_TEST_ENABLE` + `CHAIN_CELL_STUCK_AT`."""

    injector_id = "CONCURRENT_ICG_AND_CELL_STUCK"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        recipe.insert_icg_test_bypass = True
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id="mut_concurrent_icg_missing_te",
                kind="ICG_MISSING_TEST_ENABLE",
            )
        )
        chain_idx = int(params.get("chain_index", 0))
        cell_idx = int(params.get("cell_index", 1))
        stuck_val = int(params.get("stuck_value", 0))
        chain_id = f"chain_{chain_idx}"
        sig_name = f"c{chain_idx}_cell{cell_idx}_q"
        recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"mut_concurrent_{chain_id}_{cell_idx}_sa{stuck_val}",
                kind="CHAIN_CELL_STUCK_AT",
                target_chain_id=chain_id,
                target_cell_index=cell_idx,
                stuck_value=stuck_val,
            )
        )
        target_dom = recipe.clock_domains[-1] if recipe.clock_domains else recipe.shift_clock
        truth.expected_diagnosed_modes = ["shift_broken"]
        truth.true_fault_chains = [chain_id, "chain_1"]
        truth.true_root_cause_signals = [f"gclk_{target_dom}", sig_name]
        truth.expected_grade_range = (1, 5)


@register_injector
class EdtXmaskMisconfigCaptureXInjector(FaultInjectorPlugin):
    """Production EDT X-masking misconfiguration: unmasked SRAM X leaks through XOR compactor."""

    injector_id = "EDT_XMASK_MISCONFIG_WITH_CAPTURE_X"

    def apply(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        params: Dict[str, object],
    ) -> None:
        x_sig = str(params.get("x_signal", "sram_rdata_x"))
        if not any(s.get("signal") == x_sig for s in recipe.known_x_sources):
            recipe.known_x_sources.append(
                {
                    "signal": x_sig,
                    "category": "UNINIT_MEMORY",
                    "description": "Unmasked SRAM capture X leaking into EDT XOR compactor",
                }
            )
        stim.kind = "PRIMARY_INPUT_X_AT_CAPTURE"
        stim.target_signal = x_sig
        truth.expected_diagnosed_modes = ["capture_x_mismatch", "edt_decompression"]
        truth.true_root_cause_signals = [x_sig]
        truth.expected_grade_range = (1, 5)
