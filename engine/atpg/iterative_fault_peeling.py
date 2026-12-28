"""
P0-3: Iterative Multi-Fault Peeling Controller (`engine/atpg/iterative_fault_peeling.py`).

When a chip bring-up failure has 2+ superimposed independent DFT faults (e.g., OCC pulse
truncation + EDT XOR compactor tap stuck, or ICG missing test_en + scan cell stuck-at),
fixing Fault #1 alone leaves residual mismatches (`explanation_coverage < 1.0`).

`IterativeFaultPeelingController` runs a strictly declarative, zero-hardcoding peeling loop:
  - Round 1: Runs `ATPGController.run_atpg_diagnosis(..., verify_replay=True)` on the original
    failing bundle. If `evidence_grade_level == 5`, returns immediately (single fault).
  - Round r (r >= 2): Retains the verified intervention module from Round r-1 (which reduced
    the mismatch count), runs `ATPGController` on the residual `replay_fix_*.vcd` +
    `replay_fix_*.flog`, extracts Fault #r's intervention module, and builds a **Joint Replay**
    combining all accumulated intervention modules (`Fix_1 + Fix_2 + ... + Fix_r`) on the
    original design TB:
      * `orig` (no fixes)    -> reproduces full superimposed mismatch set
      * `joint_fix` (all)    -> 0 mismatches across all patterns/channels
      * `restore` (no fixes) -> exact original mismatch set returns
    -> Grants **Joint L5 (`VERIFIED_BY_REPLAY`)** over the full multi-fault set!
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.design_replay_engine import DesignReplayEngine
from engine.atpg.simulator_adapters import SimCompileRequest, get_simulator_adapter


@dataclass
class PeelingRoundSummary:
    round_index: int
    diagnosed_mode: str
    violated_net: str
    root_cause_summary: str
    orig_diffs: int
    post_fix_diffs: int
    intervention_module_path: str = ""
    evidence_grade_level: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "round_index": self.round_index,
            "diagnosed_mode": self.diagnosed_mode,
            "violated_net": self.violated_net,
            "root_cause_summary": self.root_cause_summary,
            "orig_diffs": self.orig_diffs,
            "post_fix_diffs": self.post_fix_diffs,
            "intervention_module_path": self.intervention_module_path,
            "evidence_grade_level": self.evidence_grade_level,
        }


@dataclass
class IterativeFaultPeelingResult:
    joint_l5_verified: bool
    total_faults_peeled: int
    initial_mismatch_count: int
    final_joint_mismatch_count: int
    restore_matched_initial: bool
    rounds: List[PeelingRoundSummary] = field(default_factory=list)
    peeled_violated_nets: List[str] = field(default_factory=list)
    joint_evidence_grade: str = "LOCAL_CAUSE_PROVEN"
    joint_evidence_grade_level: int = 3
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "joint_l5_verified": self.joint_l5_verified,
            "total_faults_peeled": self.total_faults_peeled,
            "initial_mismatch_count": self.initial_mismatch_count,
            "final_joint_mismatch_count": self.final_joint_mismatch_count,
            "restore_matched_initial": self.restore_matched_initial,
            "rounds": [r.to_dict() for r in self.rounds],
            "peeled_violated_nets": list(self.peeled_violated_nets),
            "joint_evidence_grade": self.joint_evidence_grade,
            "joint_evidence_grade_level": self.joint_evidence_grade_level,
            "detail": self.detail,
        }


class IterativeFaultPeelingController:
    """Declarative multi-round residual fault peeling & joint L5 replay verifier."""

    @staticmethod
    def _rename_intervention_module(sv_text: str, new_mod_name: str) -> str:
        return re.sub(
            r"\bmodule\s+specproof_replay_intervention\b",
            f"module {new_mod_name}",
            sv_text,
            count=1,
        )

    @staticmethod
    def _inject_module_instances(tb_text: str, mod_names: List[str]) -> str:
        inst_lines = "\n".join(f"  {m} u_{m}();" for m in mod_names)
        idx = tb_text.rfind("endmodule")
        if idx < 0:
            return tb_text + "\n" + inst_lines + "\n"
        return tb_text[:idx] + inst_lines + "\n" + tb_text[idx:]

    @classmethod
    def run_peeling(
        cls,
        *,
        verilog_or_filelist: Path,
        vcd_path: Path,
        failure_log_path: Path,
        scan_spec_json: Path,
        output_dir: Path,
        stil_path: Optional[Path] = None,
        design_tb_path: Optional[Path] = None,
        max_peeling_rounds: int = 3,
        simulator_tool: str = "iverilog",
    ) -> IterativeFaultPeelingResult:
        out_root = Path(output_dir)
        out_root.mkdir(parents=True, exist_ok=True)

        cur_vcd = Path(vcd_path)
        cur_flog = Path(failure_log_path)
        cur_tb = Path(design_tb_path) if design_tb_path else DesignReplayEngine.locate_tb(cur_vcd)
        if cur_tb is None or not cur_tb.exists():
            return IterativeFaultPeelingResult(
                joint_l5_verified=False,
                total_faults_peeled=0,
                initial_mismatch_count=0,
                final_joint_mismatch_count=0,
                restore_matched_initial=False,
                detail="Iterative peeling requires a design testbench for residual replay.",
            )

        orig_tb_text = cur_tb.read_text(encoding="utf-8", errors="ignore")
        orig_records = DesignReplayEngine.parse_compare_records(cur_flog)
        initial_count = len(orig_records)

        rounds: List[PeelingRoundSummary] = []
        peeled_nets: List[str] = []
        accumulated_mods: List[tuple[str, Path]] = []

        for r_idx in range(1, max(1, int(max_peeling_rounds)) + 1):
            r_dir = out_root / f"peel_round_{r_idx}"
            diag = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=verilog_or_filelist,
                vcd_path=cur_vcd,
                output_dir=r_dir,
                scan_spec_json=scan_spec_json,
                stil_path=stil_path,
                failure_log_path=cur_flog,
                design_tb_path=cur_tb,
                verify_replay=True,
                scenario_tag=f"peel_r{r_idx}",
            )
            rv = diag.get("replay_verification") or {}
            b_viol = diag.get("dft_boundary_primary_violation") or {}
            iplan = diag.get("intervention_plan") or {}
            vnet = (
                str(b_viol.get("violated_net") or "")
                or (str((iplan.get("target_objects") or [""])[0]))
                or str((diag.get("failure_coordinates") or {}).get("broken_cell_rtl_signal") or "")
            )
            orig_diffs = len(rv.get("unmasked_orig") or [])
            fix_diffs = len(rv.get("unmasked_repaired") or [])
            mod_p_str = str(rv.get("intervention_module_path") or "")

            rounds.append(
                PeelingRoundSummary(
                    round_index=r_idx,
                    diagnosed_mode=str(diag.get("diagnosed_mode") or ""),
                    violated_net=vnet,
                    root_cause_summary=str(diag.get("root_cause_summary") or "")[:300],
                    orig_diffs=orig_diffs,
                    post_fix_diffs=fix_diffs,
                    intervention_module_path=mod_p_str,
                    evidence_grade_level=diag.get("evidence_grade_level"),
                )
            )
            if vnet and vnet not in peeled_nets:
                peeled_nets.append(vnet)

            if mod_p_str and Path(mod_p_str).exists():
                mod_name = f"sp_peel_fix_r{r_idx}"
                renamed_path = out_root / f"{mod_name}.sv"
                renamed_text = cls._rename_intervention_module(
                    Path(mod_p_str).read_text(encoding="utf-8", errors="ignore"),
                    mod_name,
                )
                renamed_path.write_text(renamed_text, encoding="utf-8")
                accumulated_mods.append((mod_name, renamed_path))

            # Single-round full L5?
            if diag.get("evidence_grade_level") == 5 and r_idx == 1:
                return IterativeFaultPeelingResult(
                    joint_l5_verified=True,
                    total_faults_peeled=1,
                    initial_mismatch_count=initial_count,
                    final_joint_mismatch_count=0,
                    restore_matched_initial=True,
                    rounds=rounds,
                    peeled_violated_nets=peeled_nets,
                    joint_evidence_grade="VERIFIED_BY_REPLAY",
                    joint_evidence_grade_level=5,
                    detail="Single-round L5 verified without residuals.",
                )

            if not accumulated_mods:
                break

            # Run a joint simulation with all accumulated fixes so far to check residuals
            joint_dir = out_root / f"joint_after_r{r_idx}"
            joint_dir.mkdir(parents=True, exist_ok=True)
            joint_vcd = joint_dir / f"joint_r{r_idx}.vcd"
            joint_flog = joint_dir / f"joint_r{r_idx}.flog"
            joint_tb_text = DesignReplayEngine._rewrite_tb_outputs(
                orig_tb_text, Path(vcd_path), joint_vcd, joint_flog
            )
            joint_tb_text = cls._inject_module_instances(
                joint_tb_text, [m for m, _ in accumulated_mods]
            )
            # Inline accumulated intervention modules into joint_tb_path so subsequent
            # `DesignReplayEngine` rounds compile it self-contained without missing modules!
            inlined_mods = "\n\n".join(
                p.read_text(encoding="utf-8", errors="ignore") for _, p in accumulated_mods
            )
            joint_tb_text = joint_tb_text + "\n\n" + inlined_mods + "\n"
            joint_tb_path = joint_dir / f"tb_joint_r{r_idx}.sv"
            joint_tb_path.write_text(joint_tb_text, encoding="utf-8")

            adapter = get_simulator_adapter(simulator_tool)
            sim = adapter.compile_and_run(
                SimCompileRequest(
                    netlist_path=verilog_or_filelist,
                    tb_path=joint_tb_path,
                    work_dir=joint_dir,
                    output_stem=f"sim_joint_r{r_idx}",
                )
            )
            residual_recs = DesignReplayEngine.parse_compare_records(joint_flog) if joint_flog.exists() else []
            if sim.compiled and sim.ran and joint_flog.exists() and len(residual_recs) == 0:
                # Restore check: re-run original unmodified TB to prove original mismatches return
                rest_vcd = joint_dir / f"restore_r{r_idx}.vcd"
                rest_flog = joint_dir / f"restore_r{r_idx}.flog"
                rest_tb_path = joint_dir / f"tb_restore_r{r_idx}.sv"
                rest_tb_path.write_text(
                    DesignReplayEngine._rewrite_tb_outputs(
                        orig_tb_text, Path(vcd_path), rest_vcd, rest_flog
                    ),
                    encoding="utf-8",
                )
                rest_sim = adapter.compile_and_run(
                    SimCompileRequest(
                        netlist_path=verilog_or_filelist,
                        tb_path=rest_tb_path,
                        work_dir=joint_dir,
                        output_stem=f"sim_restore_r{r_idx}",
                    )
                )
                rest_recs = DesignReplayEngine.parse_compare_records(rest_flog) if rest_flog.exists() else []
                restore_ok = (
                    rest_sim.compiled
                    and rest_sim.ran
                    and DesignReplayEngine.compare_unmasked_sets(orig_records, rest_recs)
                )
                return IterativeFaultPeelingResult(
                    joint_l5_verified=restore_ok,
                    total_faults_peeled=len(accumulated_mods),
                    initial_mismatch_count=initial_count,
                    final_joint_mismatch_count=0,
                    restore_matched_initial=restore_ok,
                    rounds=rounds,
                    peeled_violated_nets=peeled_nets,
                    joint_evidence_grade="VERIFIED_BY_REPLAY" if restore_ok else "ROOT_CAUSE_PROVEN",
                    joint_evidence_grade_level=5 if restore_ok else 4,
                    detail=(
                        f"Joint L5 verified across {len(accumulated_mods)} peeled faults "
                        f"({peeled_nets}): {initial_count} -> 0 mismatches (restore_ok={restore_ok})."
                    ),
                )

            # Still have residuals: feed the joint_r{r_idx} residual VCD/flog into the next round!
            if joint_vcd.exists() and joint_flog.exists() and len(residual_recs) > 0:
                cur_vcd = joint_vcd
                cur_flog = joint_flog
                cur_tb = joint_tb_path
            else:
                break

        return IterativeFaultPeelingResult(
            joint_l5_verified=False,
            total_faults_peeled=len(accumulated_mods),
            initial_mismatch_count=initial_count,
            final_joint_mismatch_count=rounds[-1].post_fix_diffs if rounds else initial_count,
            restore_matched_initial=False,
            rounds=rounds,
            peeled_violated_nets=peeled_nets,
            detail=f"Peeling did not reach 0 residual mismatches within {max_peeling_rounds} rounds.",
        )
