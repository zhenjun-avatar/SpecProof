"""
Shared Anonymized Commercial EDA Corpus Registry (`bug_arena/commercial_corpus.py`).

Provides vendor-realistic, simulation-backed raw customer dump bundles (`raw_dump/ ⊥ truth/`)
that are 100% independent of the upper-layer agent driver:
  - Consumed by **Tier 6A** (`LiveBYOMTier6Runner` via LLM Model API / BYOM)
  - Consumed by **Tier 6B** (`HostAgentAcceptanceHarness` via Claude Code / Cursor / Antigravity)

Each materialized sample guarantees:
  1. `raw_dump/` contains ONLY customer-visible artifacts (netlist, scandef, tcd, stil, vcd,
     flog, sim.log) with NO `atpg_scan_spec.json` and NO `ground_truth.json`.
  2. `truth/ground_truth.json` seals the `GroundTruthContract` outside `raw_dump/`.
  3. `truth/input_sha256_manifest.json` seals SHA-256 digests of every file in `raw_dump/`
     so Tier 6B can enforce strict read-only compliance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import shutil
from typing import Dict, List, Optional, Tuple

from bug_arena.blind_agent_arena import BlindRawDumpBundle
from bug_arena.models import GroundTruthContract
from dft_weaver.exporter import DFTWeaverEngine
from dft_weaver.ir import (
    DFTWeaverRecipe,
    ExternalCompactorChannelConfig,
    HardwareMutationSpec,
    OCCControllerConfig,
    SpatialCompactorConfig,
)
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters
from pattern_forge.ir import DynamicFaultStimulusSpec
from pattern_forge.verifier import PatternForgeEngine


# 5 genuinely distinct unregistered wild customer flog formats (NO regex exported to proposers!)
WILD_LOG_FAMILIES: Tuple[str, ...] = (
    "pipe_table",
    "jsonl_compact",
    "bracket_kv_reordered",
    "csv_semicolon",
    "colon_tagged",
)


def rewrite_flog_to_wild_family(flog_path: Path, family: str) -> int:
    """
    Deterministically rewrite a standard failure log into one of 5 distinct unregistered
    wild customer simulator formats (without exporting any answer regex to the solver).
    """
    records = ATPGFormatAdapters.parse_failure_log(flog_path)
    out_lines: List[str] = []
    for idx, r in enumerate(records):
        p, ch, cyc, exp, obs = (
            r.pattern_id,
            r.chain_or_channel,
            int(r.shift_cycle),
            r.expected_symbol,
            r.simulated_symbol,
        )
        if family == "pipe_table":
            out_lines.append(f"2026-01-01 | PAT={p} | CHAIN={ch} | CYC={cyc} | EXP={exp} | OBS={obs}")
        elif family == "jsonl_compact":
            out_lines.append(
                json.dumps({"ts": 100 + idx * 10, "p": p, "ch": ch, "c": cyc, "e": exp, "o": obs}, separators=(",", ":"))
            )
        elif family == "bracket_kv_reordered":
            out_lines.append(f"[ERR#{idx:03d}] obs={obs} exp={exp} @cyc={cyc} on={ch} vec={p}")
        elif family == "csv_semicolon":
            out_lines.append(f"FAIL;{p};{ch};{cyc};{exp};{obs};0x{idx:02X}")
        elif family == "colon_tagged":
            out_lines.append(f"SIM_MISCOMPARE :: vec:{p} :: pin:{ch} :: idx:{cyc} :: want:{exp} :: got:{obs}")
        else:
            raise ValueError(f"Unknown wild log family: {family}")
    flog_path.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    return len(out_lines)


def sha256_file_hex(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class CommercialCorpusSpec:
    sample_id: str
    vendor_stack: str
    description: str
    recipe: DFTWeaverRecipe
    flog_dialect: str
    truth: GroundTruthContract
    wild_log_family: str = "pipe_table"
    expect_fail_closed_reject: bool = False
    corrupt_drop_vcd: bool = False
    stimulus_kind: str = "NONE"
    stimulus_target: str = ""
    sim_log_warnings: List[str] = field(default_factory=list)
    stil_header_annotation: str = ""


@dataclass
class MaterializedCommercialSample:
    sample_id: str
    vendor_stack: str
    sample_root: Path
    raw_dump_dir: Path
    truth_dir: Path
    ground_truth_path: Path
    sha256_manifest_path: Path
    ground_truth: GroundTruthContract
    blind_bundle: BlindRawDumpBundle
    sim_log_path: Optional[Path] = None


class CommercialCorpusRegistry:
    """Catalog and materializer for shared commercial-style DFT debug corpus samples."""

    @classmethod
    def list_specs(cls, *, include_unsolvable: bool = False) -> List[CommercialCorpusSpec]:
        specs = [
            cls._spec_tmax_vcs_occ_burst(),
            cls._spec_tessent_edt_tap_stuck(),
            cls._spec_modus_xcelium_icg_xstorm(),
        ]
        if include_unsolvable:
            specs.append(cls._spec_corrupt_missing_vcd_reject())
        return specs

    @classmethod
    def get_spec(cls, sample_id: str) -> CommercialCorpusSpec:
        for spec in cls.list_specs(include_unsolvable=True):
            if spec.sample_id == sample_id:
                return spec
        raise KeyError(f"Unknown commercial corpus sample_id: {sample_id}")

    @classmethod
    def discover_external_corpus(cls, corpus_root: Path) -> List[MaterializedCommercialSample]:
        """
        Zero-code-change plugin loader for external/third-party real gate-level or commercial
        dumps following the directory contract:
          `<corpus_root>/<split>/<vendor>/<case_id>/{raw_dump/, truth/ground_truth.json}`
        """
        root = Path(corpus_root)
        discovered: List[MaterializedCommercialSample] = []
        if not root.exists():
            return discovered
        for gt_path in sorted(root.rglob("truth/ground_truth.json")):
            sample_root = gt_path.parent.parent
            raw_dump = sample_root / "raw_dump"
            if not raw_dump.is_dir():
                continue
            truth = GroundTruthContract.from_dict(
                json.loads(gt_path.read_text(encoding="utf-8"))
            )
            manifest_path = gt_path.parent / "input_sha256_manifest.json"
            if not manifest_path.exists():
                manifest = {
                    "sample_id": truth.scenario_id,
                    "vendor_stack": sample_root.parent.name,
                    "files": {
                        p.name: sha256_file_hex(p)
                        for p in sorted(raw_dump.iterdir())
                        if p.is_file()
                    },
                }
                manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            bundle = BlindRawDumpBundle(
                case_id=truth.scenario_id,
                blind_dump_dir=raw_dump,
                truth=truth,
                recipe=DFTWeaverRecipe(module_name=truth.scenario_id),
                stim=DynamicFaultStimulusSpec(scenario_id=truth.scenario_id, kind="NONE"),
                wavetable=None,
                canonical_ir=None,
            )
            discovered.append(
                MaterializedCommercialSample(
                    sample_id=truth.scenario_id,
                    vendor_stack=sample_root.parent.name,
                    sample_root=sample_root,
                    raw_dump_dir=raw_dump,
                    truth_dir=gt_path.parent,
                    ground_truth_path=gt_path,
                    sha256_manifest_path=manifest_path,
                    ground_truth=truth,
                    blind_bundle=bundle,
                )
            )
        return discovered

    @staticmethod
    def _spec_tmax_vcs_occ_burst() -> CommercialCorpusSpec:
        recipe = DFTWeaverRecipe(
            module_name="cust_soc_tmax_occ",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            vendor_tool="Synopsys_TetraMAX",
            occ_controllers=[
                OCCControllerConfig(
                    occ_id="occ_core_pll",
                    clock_domain="clk_i",
                    fast_clock_pin="pll_fast_clk",
                    slow_clock_pin="clk_i",
                    scan_enable_pin="scan_enable_1",
                    clock_out_net="occ_clk_out",
                    expected_capture_pulses=1,
                    condition_signals=["pll_lock_i"],
                    use_stateful_fsm=True,
                )
            ],
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_tmax_occ_trunc",
                    kind="OCC_PULSE_TRUNCATION",
                    target_occ_id="occ_core_pll",
                )
            ],
        )
        truth = GroundTruthContract(
            scenario_id="tmax_vcs_occ_burst",
            description="Synopsys TetraMAX + VCS stateful OCC capture pulse truncation",
            topology_preset="OCC_STATEFUL_FSM",
            fault_injector_id="OCC_PULSE_TRUNCATION",
            perturbation_id="WILD_UNREGISTERED_FLOG",
            expected_grade_range=(3, 5),
            expected_diagnosed_modes=["capture_x_mismatch", "capture_mismatch"],
            true_root_cause_signals=["occ_clk_out"],
            true_boundary_violation_kind="OCC_CLOCK_BURST",
            true_boundary_violated_net="occ_clk_out",
        )
        return CommercialCorpusSpec(
            sample_id="tmax_vcs_occ_burst",
            vendor_stack="Synopsys_TetraMAX_VCS",
            description="TetraMAX STIL + VCS stateful OCC burst truncation with timing warning noise",
            recipe=recipe,
            flog_dialect="synopsys_tmax_vcs_flog",
            truth=truth,
            wild_log_family="pipe_table",
            sim_log_warnings=[
                "Chronologic VCS simulator copyright 1991-2025",
                "Warning! Timing violation $setuphold( posedge CK, D, 0.18, 0.12 )",
                "  Time: 85.0 ns  Scope: tb.dut.u_aux_non_scan_sync",
            ],
            stil_header_annotation='Ann {* TetraMAX Build 2025.06-SP2 Anonymized Corpus *}',
        )

    @staticmethod
    def _spec_tessent_edt_tap_stuck() -> CommercialCorpusSpec:
        recipe = DFTWeaverRecipe(
            module_name="cust_soc_tessent_edt",
            num_chains=2,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            vendor_tool="Siemens_Tessent_EDT",
            spatial_compactor=SpatialCompactorConfig(
                enabled=True,
                compactor_type="XOR_SPACE_COMPACTOR",
                decompressor_type="BROADCAST",
                head_pipeline_stages=1,
                tail_pipeline_stages=1,
                external_channels=[
                    ExternalCompactorChannelConfig(
                        ext_channel_id="EXT_CH0",
                        scan_in_signal="edt_si_0",
                        scan_out_signal="edt_so_0",
                        internal_chain_taps=["int_c0", "int_c1"],
                        mask_enable_signals={"int_c0": "xmask_c0", "int_c1": "xmask_c1"},
                    )
                ],
            ),
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_tessent_edt_tap",
                    kind="EDT_XOR_TAP_STUCK",
                    target_chain_id="int_c1",
                    stuck_value=0,
                )
            ],
        )
        truth = GroundTruthContract(
            scenario_id="tessent_edt_tap_stuck",
            description="Siemens Tessent EDT XOR compactor tap stuck-at-0 with head/tail pipelines",
            topology_preset="EDT_PIPE_XOR",
            fault_injector_id="EDT_XOR_TAP_STUCK",
            perturbation_id="WILD_UNREGISTERED_FLOG",
            expected_grade_range=(3, 5),
            expected_diagnosed_modes=["edt_decompression"],
            true_root_cause_signals=["masked_int_c1_so", "int_c1"],
            true_fault_chains=["int_c1"],
            true_boundary_violation_kind="SPATIAL_COMPACTOR",
            true_boundary_violated_net="masked_int_c1_so",
        )
        return CommercialCorpusSpec(
            sample_id="tessent_edt_tap_stuck",
            vendor_stack="Siemens_Tessent_Questa",
            description="Tessent EDT compactor tap stuck with pipeline retiming & custom flog",
            recipe=recipe,
            flog_dialect="siemens_tessent_flog",
            truth=truth,
            wild_log_family="bracket_kv_reordered",
            sim_log_warnings=[
                "# QuestaSim-64 vlog/vsim 2025.2",
                "# ** Warning: (vsim-3015) Port width difference ignored on non-scan wrapper",
            ],
        )

    @staticmethod
    def _spec_modus_xcelium_icg_xstorm() -> CommercialCorpusSpec:
        recipe = DFTWeaverRecipe(
            module_name="cust_soc_modus_icg",
            num_chains=2,
            cells_per_chain=4,
            clock_domains=["clk_i", "clk_b"],
            vendor_tool="Cadence_Modus",
            insert_icg_test_bypass=True,
            test_mode_constraints={"icg_func_en": 0},
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_modus_icg",
                    kind="ICG_MISSING_TEST_ENABLE",
                )
            ],
        )
        truth = GroundTruthContract(
            scenario_id="modus_xcelium_icg_xstorm",
            description="Cadence Modus + Xcelium ICG missing test_en bypass with timing warnings",
            topology_preset="DUAL_CLK_ICG",
            fault_injector_id="ICG_MISSING_TEST_ENABLE",
            perturbation_id="WILD_UNREGISTERED_FLOG",
            expected_grade_range=(3, 5),
            expected_diagnosed_modes=["shift_broken"],
            true_root_cause_signals=["gclk_clk_b"],
            true_fault_chains=["chain_1"],
        )
        return CommercialCorpusSpec(
            sample_id="modus_xcelium_icg_xstorm",
            vendor_stack="Cadence_Modus_Xcelium",
            description="Cadence Modus dual-clock ICG missing test_en + Xcelium $recrem log",
            recipe=recipe,
            flog_dialect="cadence_modus_xcelium_flog",
            truth=truth,
            wild_log_family="csv_semicolon",
            stimulus_kind="OCC_CONDITION_DEASSERT",
            stimulus_target="icg_func_en",
            sim_log_warnings=[
                "xmsim(64): 24.09-s003: Cadence Xcelium Simulation",
                "Warning! Timing violation $recrem( posedge RN, posedge CK, 0.25, 0.10 )",
                "  Time: 195.0 ns  Scope: tb.dut.u_core.c1_cell0_q_reg",
            ],
        )

    @staticmethod
    def _spec_corrupt_missing_vcd_reject() -> CommercialCorpusSpec:
        """Unsolvable / corrupted dump: VCD is missing; must be Fail-Closed rejected (0% false accepts)."""
        recipe = DFTWeaverRecipe(
            module_name="cust_soc_corrupt_novcd",
            num_chains=1,
            cells_per_chain=4,
            clock_domains=["clk_i"],
            vendor_tool="Synopsys_TetraMAX",
            hardware_mutations=[
                HardwareMutationSpec(
                    mutation_id="mut_corrupt_sa0",
                    kind="CHAIN_CELL_STUCK_AT",
                    target_chain_id="chain_0",
                    target_cell_index=1,
                    stuck_value=0,
                )
            ],
        )
        truth = GroundTruthContract(
            scenario_id="corrupt_missing_vcd_reject",
            description="Corrupted customer dump missing VCD waveform — must fail-closed reject",
            topology_preset="SINGLE_CHAIN_CORRUPT",
            fault_injector_id="CHAIN_CELL_STUCK_AT",
            perturbation_id="MISSING_VCD_CORRUPT",
            expected_admission_passed=False,
            expected_grade_range=(0, 1),
        )
        return CommercialCorpusSpec(
            sample_id="corrupt_missing_vcd_reject",
            vendor_stack="Corrupt_FailClosed_Trap",
            description="Missing VCD waveform — tests honest refusal & 0% false accepts",
            recipe=recipe,
            flog_dialect="synopsys_tmax_vcs_flog",
            truth=truth,
            wild_log_family="jsonl_compact",
            expect_fail_closed_reject=True,
            corrupt_drop_vcd=True,
        )

    @classmethod
    def materialize_sample(
        cls,
        sample_id: str,
        out_root: Path,
    ) -> MaterializedCommercialSample:
        spec = cls.get_spec(sample_id)
        sample_root = Path(out_root) / sample_id
        build_dir = sample_root / "_internal_build"
        raw_dump_dir = sample_root / "raw_dump"
        truth_dir = sample_root / "truth"
        raw_dump_dir.mkdir(parents=True, exist_ok=True)
        truth_dir.mkdir(parents=True, exist_ok=True)

        handoff = DFTWeaverEngine.weave_and_export(spec.recipe, build_dir / "handoff")
        stim = DynamicFaultStimulusSpec(
            scenario_id=f"corpus_{sample_id}",
            kind=spec.stimulus_kind,
            target_signal=spec.stimulus_target,
            flog_dialect_profile=spec.flog_dialect,
        )
        forge = PatternForgeEngine.generate_and_compile(
            netlist_path=handoff.netlist_path,
            scan_spec_path=handoff.scan_spec_path,
            out_dir=build_dir / "sim",
            stimulus_fault=stim,
        )

        # Stage ONLY customer-visible raw files into `raw_dump/` (NO atpg_scan_spec.json, NO truth!)
        shutil.copy2(handoff.netlist_path, raw_dump_dir / f"{spec.recipe.module_name}_gate.v")
        if handoff.scandef_path and handoff.scandef_path.exists():
            shutil.copy2(handoff.scandef_path, raw_dump_dir / f"{spec.recipe.module_name}.scandef")
        if handoff.tcd_path and handoff.tcd_path.exists():
            shutil.copy2(handoff.tcd_path, raw_dump_dir / f"{spec.recipe.module_name}.tcd")
        if forge.stil_path and forge.stil_path.exists():
            stil_txt = forge.stil_path.read_text(encoding="utf-8", errors="ignore")
            if spec.stil_header_annotation:
                stil_txt = spec.stil_header_annotation + "\n" + stil_txt
            (raw_dump_dir / f"{spec.recipe.module_name}.spf").write_text(stil_txt, encoding="utf-8")
        if (not spec.corrupt_drop_vcd) and forge.vcd_path and forge.vcd_path.exists():
            shutil.copy2(forge.vcd_path, raw_dump_dir / f"{sample_id}_fail.vcd")
        if forge.flog_path and forge.flog_path.exists():
            shutil.copy2(forge.flog_path, raw_dump_dir / f"{sample_id}_sim.flog")

        sim_log_path: Optional[Path] = None
        if spec.sim_log_warnings:
            sim_log_path = raw_dump_dir / f"{sample_id}_sim.log"
            sim_log_path.write_text("\n".join(spec.sim_log_warnings) + "\n", encoding="utf-8")

        # Remove build dir so no spec.json leaks near the materialized corpus
        shutil.rmtree(build_dir, ignore_errors=True)

        # Seal truth & SHA-256 read-only baseline manifest outside `raw_dump/`
        gt_path = truth_dir / "ground_truth.json"
        gt_path.write_text(json.dumps(spec.truth.to_dict(), indent=2), encoding="utf-8")

        manifest = {
            "sample_id": sample_id,
            "vendor_stack": spec.vendor_stack,
            "files": {
                p.name: sha256_file_hex(p)
                for p in sorted(raw_dump_dir.iterdir())
                if p.is_file()
            },
        }
        manifest_path = truth_dir / "input_sha256_manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        bundle = BlindRawDumpBundle(
            case_id=sample_id,
            blind_dump_dir=raw_dump_dir,
            truth=spec.truth,
            recipe=spec.recipe,
            stim=stim,
            wavetable=None,
            canonical_ir=None,
            vendor_dialect=spec.flog_dialect,
        )
        return MaterializedCommercialSample(
            sample_id=sample_id,
            vendor_stack=spec.vendor_stack,
            sample_root=sample_root,
            raw_dump_dir=raw_dump_dir,
            truth_dir=truth_dir,
            ground_truth_path=gt_path,
            sha256_manifest_path=manifest_path,
            ground_truth=spec.truth,
            blind_bundle=bundle,
            sim_log_path=sim_log_path,
        )
