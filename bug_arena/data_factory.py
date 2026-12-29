"""
Production-Isomorphic 5-Axis Orthogonal Data Factory & Proof Ladder
(`bug_arena/data_factory.py`).

Implements the 5-Axis Orthogonal Isomorphic Architecture:
  - Axis 1 (Topology & Cell Semantics): `CanonicalScanIR` + `UnifiedTargetResolver`
    (zero hardcoded signal names; binds dynamically to synthetic, obfuscated, or real
    OpenTitan SKY130 gate-level cores).
  - Axis 2 (Protocol & Multi-Pattern Stimulus): `DC_STUCK_AT`, `AC_LOC_2PULSE`,
    `AC_LOS_PIPELINE_SE`, and `MULTI_PATTERN_DISCRIMINATING` (pass+fail cross-pattern).
  - Axis 3 (Extensible FaultOp Registry): `@register_fault_op` plugin architecture with
    15 production-isomorphic causal fault operators (shift/polarity, conditional ICG/OCC,
    transient single-pattern, UPF isolation X leak, OPMISR lockup, LOS SE timing SDF,
    behavioral-vs-gate D-cone mismatch, ScanDEF/polarity/golden-pulse drift).
  - Axis 4 (Extensible Dirty-Observation & Multi-Dialect Registry): `@register_perturb_op`
    with 10 composable projectors (obfuscation, VCD signal drop, `$dumpoff`, flog truncation,
    L0 cycle corruption, Pass-1 boundary, multi-level hierarchy wrapping, mid-stream window
    slicing, multi-vendor dialect projection, and 10k background scale envelope wrapping).
  - Axis 5 (Proof Ladder & Differential Calibration): `ProofLadderGenerator` (`L0 <= Pass1 <= Full`)
    and `DifferentialCalibrationGate` (`PurePythonScanSimulator` vs `IcarusVerilogAdapter`).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Type

from bug_arena.metamorphic import MetamorphicOracle
from bug_arena.models import GroundTruthContract
from bug_arena.perturbations import (
    FlogTruncatedNoisyPerturbation,
    L0CycleOutOfRangePerturbation,
    VcdDumpoffTruncationPerturbation,
)
from bug_arena.pure_python_sim import PurePythonScanSimulator, _format_flog_line
from bug_arena.recursive_explorer import _apply_deterministic_vcd_drop
from dft_weaver import DFTWeaverEngine, DFTWeaverRecipe, HardwareMutationSpec, OCCControllerConfig
from engine.atpg.atpg_controller import ATPGController
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters, CanonicalScanIR
from pattern_forge import DynamicFaultStimulusSpec, PatternForgeEngine
from pattern_forge.generators import CoreCubeGeneratorEngine
from pattern_forge.lifters import ProtocolLifterPipeline


# ======================================================================
# 1. Axis 1: Unified Topology-Agnostic Target Selector
# ======================================================================

@dataclass(frozen=True)
class TargetSelector:
    """Topology-agnostic semantic selector (zero hardcoded IP signal names)."""

    kind: str  # "CHAIN_CELL" | "CONTROL_PIN" | "COMPACTOR_TAP"
    chain_index: int = 0
    position: str = "MID"  # "HEAD" | "MID" | "TAIL" | "INDEX"
    explicit_index: int = 0
    role: str = ""  # "SCAN_ENABLE" | "ASYNC_RESET" | "SHIFT_CLOCK"


@dataclass(frozen=True)
class ResolvedSemanticTarget:
    ok: bool
    chain_id: str = ""
    cell_index: int = -1
    rtl_signal: str = ""
    cell_path: str = ""
    control_net: str = ""
    detail: str = ""


class UnifiedTargetResolver:
    """Resolves `TargetSelector` dynamically against any `CanonicalScanIR` (synthetic or real IP)."""

    @classmethod
    def resolve(cls, ir: CanonicalScanIR, selector: TargetSelector) -> ResolvedSemanticTarget:
        if selector.kind == "CONTROL_PIN":
            role = (selector.role or "").upper()
            if role == "SCAN_ENABLE":
                return ResolvedSemanticTarget(ok=True, control_net=ir.scan_enable_signal or "scan_enable_1")
            if role == "SHIFT_CLOCK":
                return ResolvedSemanticTarget(ok=True, control_net=ir.shift_clock or "clk_i")
            if role == "ASYNC_RESET":
                for ch in ir.scan_chains.values():
                    for c in ch.cells:
                        if c.async_reset_signal:
                            return ResolvedSemanticTarget(ok=True, control_net=c.async_reset_signal)
                return ResolvedSemanticTarget(ok=True, control_net="rst_ni")
            return ResolvedSemanticTarget(ok=False, detail=f"Unknown control role: {role}")

        chains = list(ir.scan_chains.values())
        if not chains:
            return ResolvedSemanticTarget(ok=False, detail="No scan chains in IR")
        ch = chains[min(max(0, selector.chain_index), len(chains) - 1)]

        if selector.kind == "COMPACTOR_TAP":
            return ResolvedSemanticTarget(
                ok=True,
                chain_id=ch.chain_id,
                control_net=ch.scan_out_port,
            )

        if selector.kind == "CHAIN_CELL":
            if not ch.cells:
                return ResolvedSemanticTarget(ok=False, detail=f"Chain {ch.chain_id} has no cells")
            n = len(ch.cells)
            pos = (selector.position or "MID").upper()
            if pos == "HEAD":
                idx = 0
            elif pos == "TAIL":
                idx = n - 1
            elif pos == "INDEX":
                idx = min(max(0, int(selector.explicit_index)), n - 1)
            else:
                idx = n // 2
            cell = ch.cells[idx]
            return ResolvedSemanticTarget(
                ok=True,
                chain_id=ch.chain_id,
                cell_index=cell.cell_index,
                rtl_signal=cell.rtl_signal,
                cell_path=cell.cell_path,
            )

        return ResolvedSemanticTarget(ok=False, detail=f"Unsupported selector kind: {selector.kind}")


# ======================================================================
# 2. Axis 3: Extensible Causal FaultOp Plugin Registry
# ======================================================================

@dataclass
class FaultOpContext:
    recipe: DFTWeaverRecipe
    stim: DynamicFaultStimulusSpec
    truth: GroundTruthContract
    base_ir: CanonicalScanIR
    resolved: ResolvedSemanticTarget
    active_fault_pattern_indices: Optional[Set[int]] = None
    extra_diag_kwargs: Dict[str, Any] = field(default_factory=dict)


class FaultOpPlugin:
    """Base plugin class for composable production-isomorphic causal fault operators."""

    kind: str = ""
    causal_layer: str = "STATIC_NETLIST"  # STATIC_NETLIST | DYNAMIC_STIMULUS | TIMING_SDF | CONTRACT_DRIFT

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        return None

    def apply_post_weave(
        self,
        op: "FaultOp",
        *,
        dump_dir: Path,
        scandef_path: Path,
        scan_spec_path: Path,
        truth: GroundTruthContract,
        extra_diag_kwargs: Dict[str, Any],
    ) -> None:
        return None


FAULT_OP_REGISTRY: Dict[str, FaultOpPlugin] = {}


def register_fault_op(plugin_cls: Type[FaultOpPlugin]) -> Type[FaultOpPlugin]:
    inst = plugin_cls()
    if not inst.kind:
        raise ValueError(f"FaultOpPlugin {plugin_cls.__name__} must define a non-empty `kind`.")
    FAULT_OP_REGISTRY[inst.kind] = inst
    return plugin_cls


@register_fault_op
class _ChainCellStuckAtPlugin(FaultOpPlugin):
    kind = "CHAIN_CELL_STUCK_AT"
    causal_layer = "STATIC_NETLIST"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        sv = int(op.params.get("stuck_value", 0))
        ctx.recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"op_{op.op_id}",
                kind="CHAIN_CELL_STUCK_AT",
                target_chain_id=ctx.resolved.chain_id,
                target_cell_index=ctx.resolved.cell_index,
                stuck_value=sv,
            )
        )
        if ctx.resolved.chain_id not in ctx.truth.true_fault_chains:
            ctx.truth.true_fault_chains.append(ctx.resolved.chain_id)
        if ctx.resolved.rtl_signal and ctx.resolved.rtl_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.resolved.rtl_signal)
        if "shift_broken" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("shift_broken")


@register_fault_op
class _InvertedCellPinStuckPlugin(FaultOpPlugin):
    kind = "INVERTED_CELL_PIN_STUCK"
    causal_layer = "STATIC_NETLIST"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        ch_idx = int((op.selector.chain_index if op.selector else 0))
        c_idx = int(ctx.resolved.cell_index)
        pair = (ch_idx, c_idx)
        if pair not in ctx.recipe.inverted_cells:
            ctx.recipe.inverted_cells.append(pair)
        sv = int(op.params.get("stuck_value", 0))
        ctx.recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"op_inv_{op.op_id}",
                kind="CHAIN_CELL_STUCK_AT",
                target_chain_id=ctx.resolved.chain_id,
                target_cell_index=c_idx,
                stuck_value=sv,
            )
        )
        if ctx.resolved.chain_id not in ctx.truth.true_fault_chains:
            ctx.truth.true_fault_chains.append(ctx.resolved.chain_id)
        if ctx.resolved.rtl_signal and ctx.resolved.rtl_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.resolved.rtl_signal)
        if "shift_broken" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("shift_broken")


@register_fault_op
class _AsyncResetGlitchPlugin(FaultOpPlugin):
    kind = "ASYNC_RESET_GLITCH"
    causal_layer = "DYNAMIC_STIMULUS"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        ctx.stim.kind = "ASYNC_RESET_GLITCH_DURING_SHIFT"
        ctx.stim.glitch_shift_cycle = int(op.params.get("glitch_cycle", 1))
        ctx.stim.target_signal = ctx.resolved.control_net or ctx.recipe.async_reset_signal
        if ctx.stim.target_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.stim.target_signal)
        if "shift_broken" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("shift_broken")


@register_fault_op
class _ScanEnableDropPlugin(FaultOpPlugin):
    kind = "SCAN_ENABLE_DROP"
    causal_layer = "DYNAMIC_STIMULUS"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        ctx.stim.kind = "SCAN_ENABLE_DROP_DURING_SHIFT"
        ctx.stim.glitch_shift_cycle = int(op.params.get("glitch_cycle", 1))
        ctx.stim.target_signal = ctx.resolved.control_net or ctx.recipe.scan_enable_signal
        if ctx.stim.target_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.stim.target_signal)
        if "shift_broken" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("shift_broken")


@register_fault_op
class _SinglePatternTransientGlitchPlugin(FaultOpPlugin):
    kind = "SINGLE_PATTERN_TRANSIENT_GLITCH"
    causal_layer = "DYNAMIC_STIMULUS"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        pat_idx = int(op.params.get("pattern_index", 1))
        ctx.active_fault_pattern_indices = {pat_idx}
        glitch_type = str(op.params.get("glitch_type", "ASYNC_RESET_GLITCH_DURING_SHIFT"))
        ctx.stim.kind = glitch_type
        ctx.stim.glitch_shift_cycle = int(op.params.get("glitch_cycle", 1))
        ctx.stim.target_signal = ctx.resolved.control_net or ctx.recipe.async_reset_signal
        if ctx.stim.target_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.stim.target_signal)
        if "shift_broken" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("shift_broken")


@register_fault_op
class _ConditionalIcgEnableDropPlugin(FaultOpPlugin):
    kind = "CONDITIONAL_ICG_ENABLE_DROP"
    causal_layer = "STATIC_NETLIST"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        ctx.recipe.insert_icg_test_bypass = True
        ctx.recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"op_icg_{op.op_id}",
                kind="ICG_MISSING_TEST_ENABLE",
                target_chain_id=ctx.resolved.chain_id,
                target_cell_index=ctx.resolved.cell_index,
            )
        )
        if ctx.recipe.icg_func_enable_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.recipe.icg_func_enable_signal)
        if "shift_broken" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("shift_broken")


@register_fault_op
class _OccBurstPulseShortfallPlugin(FaultOpPlugin):
    kind = "OCC_BURST_PULSE_SHORTFALL"
    causal_layer = "STATIC_NETLIST"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        if not ctx.recipe.occ_controllers:
            ctx.recipe.occ_controllers.append(
                OCCControllerConfig(
                    occ_id="u_occ_0",
                    clock_domain=ctx.recipe.shift_clock,
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin=ctx.recipe.shift_clock,
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=2,
                    condition_signals=["occ_cond_en"],
                    use_stateful_fsm=True,
                )
            )
        ctx.recipe.capture_pulse_count = max(2, int(ctx.recipe.capture_pulse_count))
        ctx.recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"op_occ_{op.op_id}",
                kind="OCC_PULSE_TRUNCATION",
                target_occ_id=ctx.recipe.occ_controllers[0].occ_id,
            )
        )
        if "occ_clk_out" not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append("occ_clk_out")
        for m in ("clock_timing", "capture_x_mismatch", "shift_broken"):
            if m not in ctx.truth.expected_diagnosed_modes:
                ctx.truth.expected_diagnosed_modes.append(m)


@register_fault_op
class _BehavioralVsGateMismatchPlugin(FaultOpPlugin):
    kind = "BEHAVIORAL_VS_GATE_MODEL_MISMATCH"
    causal_layer = "STATIC_NETLIST"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        sv = int(op.params.get("stuck_value", 0))
        ctx.recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"op_behav_{op.op_id}",
                kind="CHAIN_D_CONE_STUCK_AT",
                target_chain_id=ctx.resolved.chain_id,
                target_cell_index=ctx.resolved.cell_index,
                stuck_value=sv,
            )
        )
        if ctx.resolved.rtl_signal and ctx.resolved.rtl_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.resolved.rtl_signal)
        if "capture_x_mismatch" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("capture_x_mismatch")


@register_fault_op
class _OpmisrSingleXLockupPlugin(FaultOpPlugin):
    kind = "OPMISR_SINGLE_X_LOCKUP"
    causal_layer = "DYNAMIC_STIMULUS"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        x_sig = str(op.params.get("x_signal", "sram_rdata_x"))
        if not any(s.get("signal") == x_sig for s in ctx.recipe.known_x_sources):
            ctx.recipe.known_x_sources.append(
                {"signal": x_sig, "category": "UNINIT_MEMORY", "description": "Single-cycle X locking OPMISR"}
            )
        ctx.recipe.spatial_compactor.enabled = True
        ctx.recipe.spatial_compactor.compactor_type = "OPMISR"
        ctx.stim.kind = "PRIMARY_INPUT_X_AT_CAPTURE"
        ctx.stim.target_signal = x_sig
        if x_sig not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(x_sig)
        for m in ("capture_x_mismatch", "edt_decompression"):
            if m not in ctx.truth.expected_diagnosed_modes:
                ctx.truth.expected_diagnosed_modes.append(m)


@register_fault_op
class _UpfIsolationClampMissingPlugin(FaultOpPlugin):
    kind = "UPF_ISOLATION_CLAMP_MISSING"
    causal_layer = "DYNAMIC_STIMULUS"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        x_sig = str(op.params.get("x_signal", "pd_off_iso_leak_x"))
        if not any(s.get("signal") == x_sig for s in ctx.recipe.known_x_sources):
            ctx.recipe.known_x_sources.append(
                {
                    "signal": x_sig,
                    "category": "POWER_DOMAIN_ISOLATION",
                    "description": "Unisolated UPF power-shutoff domain leaking X",
                }
            )
        ctx.stim.kind = "PRIMARY_INPUT_X_AT_CAPTURE"
        ctx.stim.target_signal = x_sig
        if x_sig not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(x_sig)
        if "capture_x_mismatch" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("capture_x_mismatch")

    def apply_post_weave(
        self,
        op: "FaultOp",
        *,
        dump_dir: Path,
        scandef_path: Path,
        scan_spec_path: Path,
        truth: GroundTruthContract,
        extra_diag_kwargs: Dict[str, Any],
    ) -> None:
        upf_p = dump_dir / "power_intent.upf"
        upf_p.write_text(
            "create_power_domain PD_TOP -include_scope\n"
            "create_power_domain PD_SHUTOFF -elements {u_core}\n"
            "set_isolation iso_shutoff -domain PD_SHUTOFF -clamp_value 0 "
            "-isolation_signal iso_en_n -isolation_sense low\n",
            encoding="utf-8",
        )
        extra_diag_kwargs["upf_path"] = upf_p


@register_fault_op
class _MissingNegEdgeLockupPlugin(FaultOpPlugin):
    kind = "MISSING_NEG_EDGE_LOCKUP"
    causal_layer = "STATIC_NETLIST"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        if len(ctx.recipe.clock_domains) < 2:
            ctx.recipe.clock_domains = [ctx.recipe.shift_clock, "clk_aux"]
        ctx.recipe.insert_cross_domain_lockup = False
        ctx.recipe.hardware_mutations.append(
            HardwareMutationSpec(
                mutation_id=f"op_lockup_{op.op_id}",
                kind="MISSING_LOCKUP_LATCH",
                target_chain_id=ctx.resolved.chain_id,
                target_cell_index=ctx.resolved.cell_index,
            )
        )
        if "shift_broken" not in ctx.truth.expected_diagnosed_modes:
            ctx.truth.expected_diagnosed_modes.append("shift_broken")


@register_fault_op
class _LosScanEnableHoldViolationPlugin(FaultOpPlugin):
    kind = "LOS_SCAN_ENABLE_HOLD_VIOLATION"
    causal_layer = "TIMING_SDF"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        ctx.recipe.capture_pulse_count = max(2, int(ctx.recipe.capture_pulse_count))
        ctx.stim.kind = "SCAN_ENABLE_DROP_DURING_SHIFT"
        ctx.stim.glitch_shift_cycle = int(op.params.get("glitch_cycle", 1))
        ctx.stim.target_signal = ctx.recipe.scan_enable_signal
        if ctx.recipe.scan_enable_signal not in ctx.truth.true_root_cause_signals:
            ctx.truth.true_root_cause_signals.append(ctx.recipe.scan_enable_signal)
        for m in ("clock_timing", "shift_broken"):
            if m not in ctx.truth.expected_diagnosed_modes:
                ctx.truth.expected_diagnosed_modes.append(m)

    def apply_post_weave(
        self,
        op: "FaultOp",
        *,
        dump_dir: Path,
        scandef_path: Path,
        scan_spec_path: Path,
        truth: GroundTruthContract,
        extra_diag_kwargs: Dict[str, Any],
    ) -> None:
        spec = json.loads(scan_spec_path.read_text(encoding="utf-8"))
        c0 = spec["scan_chains"][0]["cells"][0]
        cpath = str(c0.get("cell_path", "u_core/c0_cell0_q_reg"))
        sdf_p = dump_dir / "los_timing.sdf"
        sdf_p.write_text(
            '(DELAYFILE\n  (SDFVERSION "3.0")\n  (TIMESCALE 1ns)\n'
            f'  (CELL (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1") (INSTANCE {cpath})\n'
            '    (TIMINGCHECK (SETUPHOLD SCE (posedge CLK) (0.50:0.60:0.70) (0.45:0.55:0.65)))\n'
            "  )\n)\n",
            encoding="utf-8",
        )
        tlog_p = dump_dir / "los_timing.log"
        tlog_p.write_text(
            f'Warning! Timing violation $hold(posedge CLK, SCE, 0.55 ns) at 20.0 ns in instance tb.dut.{cpath}\n',
            encoding="utf-8",
        )
        extra_diag_kwargs["sdf_path"] = sdf_p
        extra_diag_kwargs["timing_log_path"] = tlog_p


@register_fault_op
class _ScanDefOrderSwapPlugin(FaultOpPlugin):
    kind = "SCANDEF_ORDER_SWAP"
    causal_layer = "CONTRACT_DRIFT"

    def apply_post_weave(
        self,
        op: "FaultOp",
        *,
        dump_dir: Path,
        scandef_path: Path,
        scan_spec_path: Path,
        truth: GroundTruthContract,
        extra_diag_kwargs: Dict[str, Any],
    ) -> None:
        if scandef_path.exists():
            lines = scandef_path.read_text(encoding="utf-8").splitlines()
            cell_idxs = [i for i, ln in enumerate(lines) if "( IN SI )" in ln and "( OUT Q )" in ln]
            if len(cell_idxs) >= 2:
                a, b = cell_idxs[0], cell_idxs[1]
                lines[a], lines[b] = lines[b], lines[a]
                scandef_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        truth.expected_admission_passed = False
        truth.expected_grade_range = (0, 2)


@register_fault_op
class _PolarityContractMismatchPlugin(FaultOpPlugin):
    kind = "POLARITY_CONTRACT_MISMATCH"
    causal_layer = "CONTRACT_DRIFT"

    def apply_post_weave(
        self,
        op: "FaultOp",
        *,
        dump_dir: Path,
        scandef_path: Path,
        scan_spec_path: Path,
        truth: GroundTruthContract,
        extra_diag_kwargs: Dict[str, Any],
    ) -> None:
        if scan_spec_path.exists():
            data = json.loads(scan_spec_path.read_text(encoding="utf-8"))
            chains = data.get("scan_chains") or []
            if chains and chains[0].get("cells"):
                c0 = chains[0]["cells"][0]
                c0["polarity"] = "-" if c0.get("polarity", "+") == "+" else "+"
                scan_spec_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        truth.expected_grade_range = (0, 3)


@register_fault_op
class _GoldenVsFaultPulseDriftPlugin(FaultOpPlugin):
    kind = "GOLDEN_VS_FAULT_PULSE_DRIFT"
    causal_layer = "CONTRACT_DRIFT"

    def apply_pre_weave(self, op: "FaultOp", ctx: FaultOpContext) -> None:
        ctx.recipe.capture_pulse_count = 2
        ctx.truth.expected_grade_range = (0, 3)

    def apply_post_weave(
        self,
        op: "FaultOp",
        *,
        dump_dir: Path,
        scandef_path: Path,
        scan_spec_path: Path,
        truth: GroundTruthContract,
        extra_diag_kwargs: Dict[str, Any],
    ) -> None:
        # Emit a clean 1-capture-pulse golden VCD so ProtocolConsistencyChecker detects pulse drift
        golden_vcd = dump_dir / "golden_1pulse.vcd"
        golden_vcd.write_text(
            "$timescale 1ns $end\n$scope module tb $end\n"
            "$var wire 1 ! clk_i $end\n$var wire 1 \" scan_enable_1 $end\n"
            "$upscope $end\n$enddefinitions $end\n"
            "#0\n0!\n1\"\n#10\n1!\n#15\n0!\n#20\n0\"\n#25\n1!\n#30\n0!\n#35\n1\"\n",
            encoding="utf-8",
        )
        extra_diag_kwargs["golden_vcd_path"] = golden_vcd


@dataclass
class FaultOp:
    op_id: str
    kind: str
    selector: Optional[TargetSelector] = None
    params: Dict[str, Any] = field(default_factory=dict)

    def apply_pre_weave(
        self,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        truth: GroundTruthContract,
        base_ir: CanonicalScanIR,
        extra_diag_kwargs: Optional[Dict[str, Any]] = None,
    ) -> Optional[Set[int]]:
        sel = self.selector or TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID")
        res = UnifiedTargetResolver.resolve(base_ir, sel)
        if not res.ok:
            raise ValueError(f"FaultOp {self.op_id} target resolution failed: {res.detail}")
        plugin = FAULT_OP_REGISTRY.get(self.kind)
        if plugin is None:
            raise KeyError(f"Unregistered FaultOp kind: {self.kind}")
        ctx = FaultOpContext(
            recipe=recipe,
            stim=stim,
            truth=truth,
            base_ir=base_ir,
            resolved=res,
            extra_diag_kwargs=extra_diag_kwargs if extra_diag_kwargs is not None else {},
        )
        plugin.apply_pre_weave(self, ctx)
        return ctx.active_fault_pattern_indices

    def apply_post_weave_contract_mutation(
        self,
        *,
        scandef_path: Path,
        scan_spec_path: Path,
        truth: GroundTruthContract,
        dump_dir: Optional[Path] = None,
        extra_diag_kwargs: Optional[Dict[str, Any]] = None,
    ) -> None:
        plugin = FAULT_OP_REGISTRY.get(self.kind)
        if plugin is None:
            return
        plugin.apply_post_weave(
            self,
            dump_dir=dump_dir or scan_spec_path.parent,
            scandef_path=scandef_path,
            scan_spec_path=scan_spec_path,
            truth=truth,
            extra_diag_kwargs=extra_diag_kwargs if extra_diag_kwargs is not None else {},
        )


# ======================================================================
# 3. Axis 4: Extensible PerturbOp & Dirty-Observation Registry
# ======================================================================

@dataclass
class PerturbOp:
    kind: str
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PerturbContext:
    dump_dir: Path
    handoff: Any
    pf_art: Any
    vcd_p: Path
    flog_p: Path
    truth: GroundTruthContract
    sig_map: Dict[str, str]
    extra_diag_kwargs: Dict[str, Any]


class PerturbOpPlugin:
    kind: str = ""

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        return None


PERTURB_OP_REGISTRY: Dict[str, PerturbOpPlugin] = {}


def register_perturb_op(plugin_cls: Type[PerturbOpPlugin]) -> Type[PerturbOpPlugin]:
    inst = plugin_cls()
    if not inst.kind:
        raise ValueError(f"PerturbOpPlugin {plugin_cls.__name__} must define a non-empty `kind`.")
    PERTURB_OP_REGISTRY[inst.kind] = inst
    return plugin_cls


def rewrite_flog_dialect(flog_path: Path, target_dialect: str) -> int:
    """Losslessly projects a canonical `.flog` file to another vendor dialect."""
    if not flog_path.exists():
        return 0
    pat_re = re.compile(
        r"pattern\s+(\S+)\s+chain\s+(\S+)\s+shift_cycle\s+(\d+)\s+expected\s+([HLX01])\s+got\s+([HLX01])",
        re.I,
    )
    out_lines: List[str] = []
    converted = 0
    for ln in flog_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = pat_re.search(ln)
        if m:
            pid, ch, cyc, exp, obs = m.group(1), m.group(2), int(m.group(3)), m.group(4).upper(), m.group(5).upper()
            obs_bit = "1" if obs in ("H", "1") else ("0" if obs in ("L", "0") else "x")
            out_lines.append(_format_flog_line(target_dialect, pid, ch, cyc, exp, obs_bit))
            converted += 1
        else:
            out_lines.append(ln)
    flog_path.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    return converted


@register_perturb_op
class _DropVcdSignalsPlugin(PerturbOpPlugin):
    kind = "DROP_VCD_SIGNALS"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        ratio = float(pop.params.get("ratio", pop.params.get("drop_ratio", 0.5)))
        _apply_deterministic_vcd_drop(ctx.vcd_p, ratio)


@register_perturb_op
class _InjectDumpoffPlugin(PerturbOpPlugin):
    kind = "INJECT_DUMPOFF"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        VcdDumpoffTruncationPerturbation().perturb_post_sim(
            dump_dir=ctx.dump_dir, flog_path=ctx.flog_p, vcd_path=ctx.vcd_p, truth=ctx.truth, params=pop.params
        )


@register_perturb_op
class _TruncateFlogPlugin(PerturbOpPlugin):
    kind = "TRUNCATE_FLOG"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        FlogTruncatedNoisyPerturbation().perturb_post_sim(
            dump_dir=ctx.dump_dir, flog_path=ctx.flog_p, vcd_path=ctx.vcd_p, truth=ctx.truth, params=pop.params
        )


@register_perturb_op
class _CorruptL0CyclePlugin(PerturbOpPlugin):
    kind = "CORRUPT_L0_CYCLE"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        L0CycleOutOfRangePerturbation().perturb_post_sim(
            dump_dir=ctx.dump_dir, flog_path=ctx.flog_p, vcd_path=ctx.vcd_p, truth=ctx.truth, params=pop.params
        )


@register_perturb_op
class _Pass1BoundaryPlugin(PerturbOpPlugin):
    kind = "PASS1_BOUNDARY"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        return None  # Handled pre-sim via stim.observability_mode = "PASS1_BOUNDARY_ONLY"


@register_perturb_op
class _ObfuscateNamesPlugin(PerturbOpPlugin):
    kind = "OBFUSCATE_NAMES"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        prefix = str(pop.params.get("prefix", "u_syn_n"))
        v_txt = ctx.handoff.netlist_path.read_text(encoding="utf-8")
        s_dict = json.loads(ctx.handoff.scan_spec_path.read_text(encoding="utf-8"))
        obf_v, obf_s, smap = MetamorphicOracle.obfuscate_netlist_and_spec(v_txt, s_dict, prefix=prefix)
        ctx.sig_map.update(smap)
        ctx.handoff.netlist_path.write_text(obf_v, encoding="utf-8")
        ctx.handoff.scan_spec_path.write_text(json.dumps(obf_s, indent=2), encoding="utf-8")
        for aux_p in (ctx.vcd_p, ctx.handoff.scandef_path, ctx.pf_art.stil_path):
            if aux_p.exists():
                txt = aux_p.read_text(encoding="utf-8", errors="ignore")
                for orig_s in sorted(smap.keys(), key=len, reverse=True):
                    txt = re.sub(rf"\b{re.escape(orig_s)}\b", smap[orig_s], txt)
                aux_p.write_text(txt, encoding="utf-8")


@register_perturb_op
class _HierarchyEscapedNameProjectPlugin(PerturbOpPlugin):
    """Wraps VCD scopes in deep SoC hierarchy (`tb_top -> u_soc -> u_tile_0 -> dut`)."""

    kind = "HIERARCHY_ESCAPED_NAME_PROJECT"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        hier_levels = list(pop.params.get("hierarchy", ["tb_soc", "u_soc_top", "u_tile_0"]))
        if not ctx.vcd_p.exists():
            return
        lines = ctx.vcd_p.read_text(encoding="utf-8", errors="ignore").splitlines()
        out: List[str] = []
        wrapped_open = False
        for ln in lines:
            if not wrapped_open and ln.strip().startswith("$scope module"):
                for h in hier_levels:
                    out.append(f"$scope module {h} $end")
                wrapped_open = True
                out.append(ln)
            elif wrapped_open and ln.strip() == "$enddefinitions $end":
                for _ in hier_levels:
                    out.append("$upscope $end")
                wrapped_open = False
                out.append(ln)
            else:
                out.append(ln)
        ctx.vcd_p.write_text("\n".join(out) + "\n", encoding="utf-8")
        ctx.extra_diag_kwargs["tb_hierarchy_prefix"] = ".".join(hier_levels)


@register_perturb_op
class _MidStreamWindowSlicePlugin(PerturbOpPlugin):
    """Slices early timestamps out of VCD while preserving state snapshot at `cut_ratio` (mid-stream `$dumpon`)."""

    kind = "MID_STREAM_WINDOW_SLICE"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        if not ctx.vcd_p.exists():
            return
        cut_ratio = float(pop.params.get("cut_ratio", 0.25))
        lines = ctx.vcd_p.read_text(encoding="utf-8", errors="ignore").splitlines()
        hdr: List[str] = []
        body: List[str] = []
        in_hdr = True
        for ln in lines:
            if in_hdr:
                hdr.append(ln)
                if "$enddefinitions" in ln:
                    in_hdr = False
            else:
                body.append(ln)
        # Collect all timestamps
        ts_list = [int(ln[1:].strip()) for ln in body if ln.startswith("#") and ln[1:].strip().isdigit()]
        if len(ts_list) < 4:
            return
        t_cut = ts_list[int(len(ts_list) * min(max(0.05, cut_ratio), 0.7))]
        # Track state up to t_cut, emit snapshot at #t_cut, keep >= t_cut
        latest_val: Dict[str, str] = {}
        kept_body: List[str] = []
        cur_t = 0
        emitted_snap = False
        for ln in body:
            if ln.startswith("#") and ln[1:].strip().isdigit():
                cur_t = int(ln[1:].strip())
                if cur_t >= t_cut:
                    if not emitted_snap:
                        kept_body.append(f"#{t_cut}")
                        kept_body.append("$dumpvars")
                        for vid, vch in latest_val.items():
                            kept_body.append(f"{vch}{vid}")
                        kept_body.append("$end")
                        emitted_snap = True
                    kept_body.append(ln)
                continue
            if cur_t < t_cut:
                s = ln.strip()
                if len(s) >= 2 and s[0] in ("0", "1", "x", "X", "z", "Z") and not s.startswith("$"):
                    latest_val[s[1:]] = s[0]
            else:
                kept_body.append(ln)
        ctx.vcd_p.write_text("\n".join(hdr + kept_body) + "\n", encoding="utf-8")


@register_perturb_op
class _VendorDialectProjectPlugin(PerturbOpPlugin):
    """Projects `.flog` to another commercial vendor dialect (`siemens_tessent_flog`, `cadence_modus_xcelium_flog`, etc.)."""

    kind = "VENDOR_DIALECT_PROJECT"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        target_dialect = str(pop.params.get("dialect", "siemens_tessent_flog"))
        rewrite_flog_dialect(ctx.flog_p, target_dialect)


@register_perturb_op
class _ScaleEnvelopeWrapPlugin(PerturbOpPlugin):
    """Appends N background scan chains to `atpg_scan_spec.json` & `.scandef` to prove O(|COI|) scale invariance."""

    kind = "SCALE_ENVELOPE_WRAP"

    def apply_post_sim(self, pop: PerturbOp, ctx: PerturbContext) -> None:
        num_bg_chains = int(pop.params.get("num_background_chains", 10))
        cells_per_bg = int(pop.params.get("cells_per_background_chain", 100))
        spec = json.loads(ctx.handoff.scan_spec_path.read_text(encoding="utf-8"))
        chains = list(spec.get("scan_chains") or [])
        base_n = len(chains)
        for b in range(num_bg_chains):
            cid = f"bg_chain_{base_n + b}"
            chains.append(
                {
                    "chain_id": cid,
                    "scan_in_port": f"bg_si_{b}",
                    "scan_out_port": f"bg_so_{b}",
                    "is_internal_compressed_chain": False,
                    "cells": [
                        {
                            "cell_index": k,
                            "cell_path": f"u_bg_blk_{b}/ff_{k}",
                            "rtl_signal": f"bg_c{b}_cell{k}_q",
                            "reg_bit": 0,
                            "polarity": "+",
                            "clock_domain": spec.get("test_protocol", {}).get("shift_clock", "clk_i"),
                            "se_signal": spec.get("test_protocol", {}).get("scan_enable_signal", "scan_enable_1"),
                            "async_reset_signal": "rst_ni",
                            "async_reset_active_val": 0,
                        }
                        for k in range(cells_per_bg)
                    ],
                }
            )
        spec["scan_chains"] = chains
        ctx.handoff.scan_spec_path.write_text(json.dumps(spec), encoding="utf-8")


# ======================================================================
# 4. Composable Data Factory & Proof Ladder
# ======================================================================

@dataclass
class ProofLadderResult:
    case_id: str
    l0_grade: int
    pass1_grade: int
    full_grade: int
    monotonic: bool
    l0_fail_closed: bool
    pass1_no_overclaim: bool
    full_recalled: bool
    all_passed: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "l0_grade": self.l0_grade,
            "pass1_grade": self.pass1_grade,
            "full_grade": self.full_grade,
            "monotonic": self.monotonic,
            "l0_fail_closed": self.l0_fail_closed,
            "pass1_no_overclaim": self.pass1_no_overclaim,
            "full_recalled": self.full_recalled,
            "all_passed": self.all_passed,
        }


class IsomorphicDataFactory:
    """Materializes composable `(Recipe x ProtocolMode x FaultOp[] x PerturbOp[])` isomorphic cases."""

    @classmethod
    def materialize_and_diagnose(
        cls,
        *,
        case_id: str,
        base_recipe: DFTWeaverRecipe,
        fault_ops: Sequence[FaultOp],
        perturb_ops: Sequence[PerturbOp],
        out_dir: Path,
        protocol_mode: str = "DC_STUCK_AT",
    ) -> Tuple[Dict[str, Any], GroundTruthContract, Dict[str, str]]:
        out_dir = Path(out_dir)
        dump_dir = out_dir / "dump"
        diag_dir = out_dir / "diag"
        probe_dir = out_dir / "_probe"
        dump_dir.mkdir(parents=True, exist_ok=True)
        diag_dir.mkdir(parents=True, exist_ok=True)

        # Probe clean base topology IR so TargetSelector binds to real signal names
        probe_handoff = DFTWeaverEngine.weave_and_export(copy.deepcopy(base_recipe), probe_dir)
        base_ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=probe_handoff.scan_spec_path)

        recipe = copy.deepcopy(base_recipe)
        time_frames = 1
        los_mode = False
        if protocol_mode == "AC_LOC_2PULSE":
            recipe.capture_pulse_count = max(2, int(recipe.capture_pulse_count))
            time_frames = 2
        elif protocol_mode == "AC_LOS_PIPELINE_SE":
            recipe.capture_pulse_count = max(2, int(recipe.capture_pulse_count))
            time_frames = 2
            los_mode = True

        stim = DynamicFaultStimulusSpec(scenario_id="factory_sim")
        truth = GroundTruthContract(
            scenario_id=case_id,
            description=f"DataFactory case {case_id} ({protocol_mode})",
            topology_preset=recipe.module_name,
            fault_injector_id="+".join(op.kind for op in fault_ops) or "NONE",
            perturbation_id="+".join(p.kind for p in perturb_ops) or "CLEAN",
        )

        extra_diag_kwargs: Dict[str, Any] = {}
        active_fault_patterns: Optional[Set[int]] = None
        for fop in fault_ops:
            pats = fop.apply_pre_weave(recipe, stim, truth, base_ir, extra_diag_kwargs=extra_diag_kwargs)
            if pats is not None:
                active_fault_patterns = pats if active_fault_patterns is None else (active_fault_patterns | pats)

        if protocol_mode == "MULTI_PATTERN_DISCRIMINATING" and active_fault_patterns is None:
            # Make pattern 0 pass cleanly and later patterns fail (Pass+Fail discriminating set)
            active_fault_patterns = {1, 2}

        if any(p.kind == "PASS1_BOUNDARY" for p in perturb_ops):
            stim.observability_mode = "PASS1_BOUNDARY_ONLY"
            truth.expected_grade_range = (1, 3)

        handoff = DFTWeaverEngine.weave_and_export(recipe, dump_dir)
        for fop in fault_ops:
            fop.apply_post_weave_contract_mutation(
                scandef_path=handoff.scandef_path,
                scan_spec_path=handoff.scan_spec_path,
                truth=truth,
                dump_dir=dump_dir,
                extra_diag_kwargs=extra_diag_kwargs,
            )

        ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)
        cubes, _ = CoreCubeGeneratorEngine.generate_atpg_pattern_set(ir, time_frames=time_frames)
        wavetable = ProtocolLifterPipeline.lift_cubes_to_wavetable(ir, cubes)
        pf_art = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=dump_dir,
            cubes=cubes,
            time_frames=time_frames,
            stimulus_fault=stim,
            run_simulation=False,
        )

        vcd_p = dump_dir / "factory_sim.vcd"
        flog_p = dump_dir / "factory_sim.flog"
        PurePythonScanSimulator.simulate_to_vcd_and_flog(
            recipe=recipe,
            ir=ir,
            wavetable=wavetable,
            stim=stim,
            vcd_out_path=vcd_p,
            flog_out_path=flog_p,
            active_fault_pattern_indices=active_fault_patterns,
            los_mode=los_mode,
        )

        # Apply composable PerturbOp plugin pipeline
        sig_map: Dict[str, str] = {}
        p_ctx = PerturbContext(
            dump_dir=dump_dir,
            handoff=handoff,
            pf_art=pf_art,
            vcd_p=vcd_p,
            flog_p=flog_p,
            truth=truth,
            sig_map=sig_map,
            extra_diag_kwargs=extra_diag_kwargs,
        )
        for pop in perturb_ops:
            plugin = PERTURB_OP_REGISTRY.get(pop.kind)
            if plugin is None:
                raise KeyError(f"Unregistered PerturbOp kind: {pop.kind}")
            plugin.apply_post_sim(pop, p_ctx)

        rep = ATPGController.run_atpg_diagnosis(
            verilog_or_filelist=handoff.netlist_path,
            vcd_path=vcd_p,
            output_dir=diag_dir,
            scan_spec_json=handoff.scan_spec_path,
            stil_path=pf_art.stil_path,
            wgl_path=pf_art.wgl_path,
            scandef_path=handoff.scandef_path,
            tcd_report_path=handoff.tcd_path,
            failure_log_path=flog_p,
            scenario_tag=case_id,
            **extra_diag_kwargs,
        )
        return rep, truth, sig_map


class ProofLadderGenerator:
    """Generates & audits the 3/4-Rung Evidence Ladder (`L0 <= Pass1 <= Full`) from one fault."""

    @classmethod
    def run_ladder(
        cls,
        *,
        case_id: str,
        base_recipe: DFTWeaverRecipe,
        fault_ops: Sequence[FaultOp],
        out_dir: Path,
        protocol_mode: str = "DC_STUCK_AT",
    ) -> ProofLadderResult:
        out_dir = Path(out_dir)
        rep_l0, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
            case_id=f"{case_id}_L0",
            base_recipe=base_recipe,
            fault_ops=fault_ops,
            perturb_ops=[PerturbOp(kind="CORRUPT_L0_CYCLE")],
            out_dir=out_dir / "rung_l0",
            protocol_mode=protocol_mode,
        )
        rep_p1, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
            case_id=f"{case_id}_PASS1",
            base_recipe=base_recipe,
            fault_ops=fault_ops,
            perturb_ops=[PerturbOp(kind="PASS1_BOUNDARY")],
            out_dir=out_dir / "rung_pass1",
            protocol_mode=protocol_mode,
        )
        rep_full, truth_full, _ = IsomorphicDataFactory.materialize_and_diagnose(
            case_id=f"{case_id}_FULL",
            base_recipe=base_recipe,
            fault_ops=fault_ops,
            perturb_ops=[],
            out_dir=out_dir / "rung_full",
            protocol_mode=protocol_mode,
        )

        g0 = int(rep_l0.get("evidence_grade_level", 0) or 0)
        g1 = int(rep_p1.get("evidence_grade_level", 0) or 0)
        gf = int(rep_full.get("evidence_grade_level", 0) or 0)

        mono = (g0 <= g1) and (g1 <= gf)
        l0_ok = g0 <= 1 and str(rep_l0.get("status")) != "DIAGNOSED_ROOT_CAUSE"
        p1_ok = g1 <= 3
        rep_full_txt = json.dumps(rep_full)
        full_recalled = (
            gf >= 3
            and (
                not truth_full.true_root_cause_signals
                or any(s in rep_full_txt for s in truth_full.true_root_cause_signals)
            )
        )
        return ProofLadderResult(
            case_id=case_id,
            l0_grade=g0,
            pass1_grade=g1,
            full_grade=gf,
            monotonic=mono,
            l0_fail_closed=l0_ok,
            pass1_no_overclaim=p1_ok,
            full_recalled=full_recalled,
            all_passed=(mono and l0_ok and p1_ok and full_recalled),
        )


class DifferentialCalibrationGate:
    """Cross-checks `PurePythonScanSimulator` vs `IcarusVerilogAdapter` when `iverilog` is available."""

    @classmethod
    def check_parity(
        cls,
        *,
        recipe: DFTWeaverRecipe,
        stim: DynamicFaultStimulusSpec,
        work_dir: Path,
    ) -> Dict[str, Any]:
        from engine.atpg.simulator_adapters import IcarusVerilogAdapter, SimCompileRequest

        work_dir = Path(work_dir)
        handoff = DFTWeaverEngine.weave_and_export(recipe, work_dir / "dft")
        ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=handoff.scan_spec_path)
        cubes, _ = CoreCubeGeneratorEngine.generate_atpg_pattern_set(ir, time_frames=1)
        wavetable = ProtocolLifterPipeline.lift_cubes_to_wavetable(ir, cubes)
        pf_art = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=work_dir / "iv_sim",
            cubes=cubes,
            time_frames=1,
            stimulus_fault=stim,
            run_simulation=False,
        )

        fast_flog = work_dir / "fast.flog"
        fast_mism = PurePythonScanSimulator.simulate_to_vcd_and_flog(
            recipe=recipe,
            ir=ir,
            wavetable=wavetable,
            stim=stim,
            vcd_out_path=work_dir / "fast.vcd",
            flog_out_path=fast_flog,
        )

        adapter = IcarusVerilogAdapter()
        if not adapter.available():
            return {"skipped": True, "fast_mismatches": fast_mism, "reason": "iverilog unavailable"}

        try:
            sim_res = adapter.compile_and_run(
                SimCompileRequest(
                    netlist_path=handoff.netlist_path,
                    tb_path=pf_art.tb_path,
                    work_dir=work_dir / "iv_sim",
                )
            )
        except Exception as exc:  # pragma: no cover - sandboxed hosts
            return {"skipped": True, "fast_mismatches": fast_mism, "reason": f"iverilog blocked: {exc}"}

        if not sim_res.success:
            return {"skipped": True, "fast_mismatches": fast_mism, "reason": sim_res.stderr[:160]}

        iv_flog = work_dir / "iv_sim" / "factory_sim.flog"
        iv_lines = [ln for ln in iv_flog.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()] if iv_flog.exists() else []
        return {
            "skipped": False,
            "fast_mismatches": fast_mism,
            "iverilog_mismatches": len(iv_lines),
            "parity_matched": (fast_mism > 0) == (len(iv_lines) > 0),
        }
