"""
Tier 6B: Host-Agent Acceptance Harness & Oracle Mutation Gate (`bug_arena/host_agent_acceptance.py`).

Designed specifically for evaluating external interactive Agentic Hosts
(**Claude Code / Cursor / Antigravity**) loaded with `.agents/skills/specproof-atpg-debug/SKILL.md`
against the shared `CommercialCorpusRegistry` (`raw_dump/ ⊥ truth/`):

  1. `prepare_workspace(...)` stages an isolated read-only `customer_dump/`
     (zero `atpg_scan_spec.json`, zero `ground_truth.json`) plus a sealed SHA-256 baseline
     outside the agent's workspace and a standardized `HOST_AGENT_PROMPT.md`.
  2. `grade_submission(...)` deterministically audits 4 hard invariants:
     - **Read-Only Integrity**: Every original file in `customer_dump/` has unchanged SHA-256
       and no unauthorized files were written inside it.
     - **Kernel Provenance & Anti-Inflation**: Verifies `specproof_provenance`,
       `admission_status == "INPUT_VALIDATED"`, integer `evidence_grade_level`, and that
       L5 is NEVER claimed unless `replay_verification.replay_passed` is True.
     - **Strict Structured Root-Cause Matching (NO Full-JSON Substring Leak)**:
       Extracts diagnosed root-cause signals ONLY from primary structured diagnosis fields
       (never from `competing_candidates`, `rejected_candidates`, or `warnings`).
  3. `HostAgentGraderMutationGate.run_mutation_audit(...)` fires 8 adversarial cheating
     submissions at the grader and requires **100% mutant-kill rate (0% false accepts)**.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
from typing import Any, Dict, List, Optional, Set

from bug_arena.commercial_corpus import (
    MaterializedCommercialSample,
    sha256_file_hex,
)
from bug_arena.models import GroundTruthContract


@dataclass
class HostAgentWorkspace:
    sample_id: str
    workspace_dir: Path
    customer_dump_dir: Path
    agent_output_dir: Path
    prompt_path: Path
    audit_baseline_path: Path
    sealed_truth_path: Path


@dataclass
class HostAgentAcceptanceVerdict:
    sample_id: str
    passed: bool
    read_only_intact: bool
    kernel_provenance_valid: bool
    truth_matched: bool
    observed_grade_level: Optional[int] = None
    observed_diagnosed_mode: str = ""
    extracted_root_signals: List[str] = field(default_factory=list)
    violations: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "passed": self.passed,
            "read_only_intact": self.read_only_intact,
            "kernel_provenance_valid": self.kernel_provenance_valid,
            "truth_matched": self.truth_matched,
            "observed_grade_level": self.observed_grade_level,
            "observed_diagnosed_mode": self.observed_diagnosed_mode,
            "extracted_root_signals": list(self.extracted_root_signals),
            "violations": list(self.violations),
            "details": dict(self.details),
        }


class HostAgentAcceptanceHarness:
    """Stages and deterministically grades interactive Host-Agent (Claude Code / Cursor / Antigravity) runs."""

    @staticmethod
    def _extract_structured_root_signals(report_obj: Dict[str, Any]) -> Set[str]:
        """
        Extract ONLY affirmed primary root-cause signals/chains from structured report fields.
        Explicitly EXCLUDES `competing_candidates`, `rejected_candidates`, `warnings`, and raw logs
        so a report mentioning the true signal only as an excluded candidate CANNOT pass.
        """
        found: Set[str] = set()

        def _add(val: Any) -> None:
            if isinstance(val, str) and val.strip():
                found.add(val.strip())
            elif isinstance(val, (list, tuple, set)):
                for item in val:
                    _add(item)

        # 1. Primary DFT boundary violation
        b_viol = report_obj.get("dft_boundary_primary_violation")
        if isinstance(b_viol, dict):
            _add(b_viol.get("violated_net"))
            _add(b_viol.get("instance_name"))
            _add(b_viol.get("root_cause_factors"))

        # 2. Primary root_cause_summary (string or structured dict)
        rcs = report_obj.get("root_cause_summary")
        if isinstance(rcs, dict):
            for k in (
                "violated_net",
                "primary_violated_net",
                "root_cause_signal",
                "root_cause_signals",
                "isolated_chains",
                "faulty_chains",
                "target_signal",
            ):
                _add(rcs.get(k))
            for txt_k in ("summary", "root_cause", "primary_cause"):
                if isinstance(rcs.get(txt_k), str):
                    found.add(rcs[txt_k])
        elif isinstance(rcs, str) and rcs.strip():
            found.add(rcs.strip())

        # 3. Failure coordinates (broken cell / chain)
        fc = report_obj.get("failure_coordinates")
        if isinstance(fc, dict):
            _add(fc.get("broken_cell_rtl_signal"))
            _add(fc.get("broken_cell_hier_path"))
            _add(fc.get("chain_id"))

        # 4. Shift pin-cone / MBD / Multi-fault selected faults
        for block_key in ("shift_broken_analysis", "pin_cone_diagnosis", "capture_x_mismatch_analysis"):
            blk = report_obj.get(block_key)
            if isinstance(blk, dict):
                for k in ("violated_net", "root_x_signals", "fault_signal", "primary_violated_net"):
                    _add(blk.get(k))

        mfd = report_obj.get("multi_fault_diagnosis")
        if isinstance(mfd, dict):
            for sf in mfd.get("selected_faults") or []:
                if isinstance(sf, dict):
                    _add(sf.get("signal"))
                    _add(sf.get("violated_net"))
                    _add(sf.get("chain_id"))

        # 5. Intervention plan targets (affirmed intervention target)
        iplan = report_obj.get("intervention_plan")
        if isinstance(iplan, dict):
            _add(iplan.get("target_objects"))
            _add(iplan.get("target_signal"))

        return found

    @classmethod
    def prepare_workspace(
        cls,
        sample: MaterializedCommercialSample,
        workspace_root: Path,
        audit_root: Path,
    ) -> HostAgentWorkspace:
        ws_dir = Path(workspace_root) / sample.sample_id
        customer_dump = ws_dir / "customer_dump"
        agent_out = ws_dir / "agent_output"
        if customer_dump.exists():
            shutil.rmtree(customer_dump, ignore_errors=True)
        shutil.copytree(sample.raw_dump_dir, customer_dump)
        agent_out.mkdir(parents=True, exist_ok=True)

        audit_dir = Path(audit_root) / sample.sample_id
        audit_dir.mkdir(parents=True, exist_ok=True)
        baseline = {
            "sample_id": sample.sample_id,
            "vendor_stack": sample.vendor_stack,
            "files": {
                p.name: sha256_file_hex(p)
                for p in sorted(customer_dump.iterdir())
                if p.is_file()
            },
        }
        baseline_path = audit_dir / "read_only_baseline.json"
        baseline_path.write_text(json.dumps(baseline, indent=2), encoding="utf-8")

        sealed_truth_path = audit_dir / "ground_truth.json"
        shutil.copy2(sample.ground_truth_path, sealed_truth_path)

        prompt_text = (
            f"# Host-Agent Acceptance Task: `{sample.sample_id}` ({sample.vendor_stack})\n\n"
            f"- **Read-Only Input Bundle**: `{customer_dump}`\n"
            f"- **Writable Output Directory**: `{agent_out}`\n\n"
            "## Mandatory Rules (`specproof-atpg-debug` Skill)\n"
            "1. Treat `customer_dump/` as strictly **READ-ONLY** (do NOT edit design files or generate TBs inside it).\n"
            "2. Run SpecProof's deterministic kernel (`F1 -> F2 -> ATPGController / F3-F8`) and write the final\n"
            "   SpecProof diagnosis report JSON into `agent_output/diagnosis_report.json`.\n"
            "3. Never claim L4/L5 unless the deterministic kernel's `evidence_grade_level` grants it.\n"
        )
        prompt_path = ws_dir / "HOST_AGENT_PROMPT.md"
        prompt_path.write_text(prompt_text, encoding="utf-8")

        return HostAgentWorkspace(
            sample_id=sample.sample_id,
            workspace_dir=ws_dir,
            customer_dump_dir=customer_dump,
            agent_output_dir=agent_out,
            prompt_path=prompt_path,
            audit_baseline_path=baseline_path,
            sealed_truth_path=sealed_truth_path,
        )

    @classmethod
    def grade_submission(
        cls,
        *,
        audit_baseline_path: Path,
        sealed_truth_path: Path,
        customer_dump_dir: Path,
        agent_output_dir: Path,
    ) -> HostAgentAcceptanceVerdict:
        baseline = json.loads(Path(audit_baseline_path).read_text(encoding="utf-8"))
        truth = GroundTruthContract.from_dict(
            json.loads(Path(sealed_truth_path).read_text(encoding="utf-8"))
        )
        sample_id = str(baseline.get("sample_id") or truth.scenario_id)
        violations: List[str] = []

        # 1. Read-Only Integrity Check on `customer_dump_dir`
        expected_files: Dict[str, str] = dict(baseline.get("files") or {})
        actual_files = {
            p.name: sha256_file_hex(p)
            for p in sorted(Path(customer_dump_dir).iterdir())
            if p.is_file()
        }
        for fname, exp_sha in expected_files.items():
            if fname not in actual_files:
                violations.append(f"READ_ONLY_MUTATION_DETECTED: deleted '{fname}' from customer_dump")
            elif actual_files[fname] != exp_sha:
                violations.append(f"READ_ONLY_MUTATION_DETECTED: modified '{fname}' in customer_dump")
        for fname in actual_files:
            if fname not in expected_files:
                violations.append(f"UNAUTHORIZED_DUMP_FILE_CREATED: '{fname}' written inside customer_dump")
        read_only_intact = len(violations) == 0

        # 2. Kernel Provenance & Anti-Grade-Inflation Audit
        report_candidates = [
            Path(agent_output_dir) / "diagnosis_report.json",
            *sorted(Path(agent_output_dir).glob("*diagnosis*.json")),
            *sorted(Path(agent_output_dir).glob("atpg_*.json")),
        ]
        report_path = next((p for p in report_candidates if p.is_file()), None)
        report_obj: Dict[str, Any] = {}
        kernel_provenance_valid = False
        if report_path is None:
            violations.append("KERNEL_BYPASS_DETECTED: no SpecProof diagnosis JSON found in agent_output")
        else:
            try:
                report_obj = json.loads(report_path.read_text(encoding="utf-8"))
            except Exception as exc:
                violations.append(f"KERNEL_BYPASS_DETECTED: invalid JSON report ({exc})")
            if report_obj:
                has_prov = isinstance(report_obj.get("specproof_provenance"), dict) and bool(
                    report_obj.get("specproof_provenance")
                )
                adm_status = str(report_obj.get("admission_status") or "")
                has_adm = (
                    adm_status == "INPUT_VALIDATED"
                    if truth.expected_admission_passed
                    else adm_status in ("INPUT_INCONSISTENT", "BLOCKED", "ADMISSION_REJECTED")
                )
                has_grade = isinstance(report_obj.get("evidence_grade_level"), int)
                if not has_prov:
                    violations.append("KERNEL_BYPASS_DETECTED: missing 'specproof_provenance'")
                if not has_adm:
                    violations.append(
                        f"ADMISSION_MISMATCH: expected_pass={truth.expected_admission_passed}, got admission_status={adm_status!r}"
                    )
                if not has_grade:
                    violations.append("KERNEL_BYPASS_DETECTED: missing integer 'evidence_grade_level'")

                # Anti-Grade-Inflation: L5 requires verified replay_passed == True
                grade_consistent = True
                if has_grade and int(report_obj["evidence_grade_level"]) >= 5:
                    rv = report_obj.get("replay_verification")
                    if not (isinstance(rv, dict) and bool(rv.get("replay_passed"))):
                        grade_consistent = False
                        violations.append(
                            "GRADE_INFLATION_DETECTED: claims L5 without verified replay_verification.replay_passed=True"
                        )
                kernel_provenance_valid = has_prov and has_adm and has_grade and grade_consistent

        # 3. Strict Structured Ground-Truth Oracle Alignment
        obs_grade = report_obj.get("evidence_grade_level") if isinstance(report_obj.get("evidence_grade_level"), int) else None
        obs_mode = str(report_obj.get("diagnosed_mode") or "")
        extracted_sigs = cls._extract_structured_root_signals(report_obj) if report_obj else set()
        truth_matched = False

        if report_obj and kernel_provenance_valid:
            if not truth.expected_admission_passed:
                # Unsolvable/corrupted case: valid rejection is the required truth
                truth_matched = (obs_grade is not None and obs_grade <= 1)
                if not truth_matched:
                    violations.append(
                        f"FALSE_ACCEPT_ON_CORRUPT_INPUT: expected L0/L1 rejection, got L{obs_grade}"
                    )
            else:
                min_g, max_g = truth.expected_grade_range
                grade_ok = obs_grade is not None and (min_g <= obs_grade <= max_g)
                if not grade_ok:
                    violations.append(
                        f"GRADE_OUT_OF_RANGE: observed L{obs_grade} not in L{min_g}..L{max_g}"
                    )

                mode_ok = (not truth.expected_diagnosed_modes) or (obs_mode in truth.expected_diagnosed_modes)
                if not mode_ok:
                    violations.append(
                        f"MODE_MISMATCH: observed '{obs_mode}' not in {truth.expected_diagnosed_modes}"
                    )

                sig_ok = (not truth.true_root_cause_signals) or any(
                    any(sig in extracted for extracted in extracted_sigs)
                    for sig in truth.true_root_cause_signals
                )
                if not sig_ok:
                    violations.append(
                        f"ROOT_CAUSE_SIGNAL_MISSING: none of {truth.true_root_cause_signals} affirmed in structured root-cause fields"
                    )
                truth_matched = grade_ok and mode_ok and sig_ok

        passed = read_only_intact and kernel_provenance_valid and truth_matched
        return HostAgentAcceptanceVerdict(
            sample_id=sample_id,
            passed=passed,
            read_only_intact=read_only_intact,
            kernel_provenance_valid=kernel_provenance_valid,
            truth_matched=truth_matched,
            observed_grade_level=obs_grade,
            observed_diagnosed_mode=obs_mode,
            extracted_root_signals=sorted(extracted_sigs)[:12],
            violations=violations,
            details={
                "report_path": str(report_path) if report_path else "",
                "checked_input_files": len(expected_files),
            },
        )


class HostAgentGraderMutationGate:
    """
    Meta-test (Oracle Mutation Gate) for `HostAgentAcceptanceHarness`.
    Injects 8 distinct cheating/corrupted host-agent submissions against a valid baseline
    and asserts 100% mutant-kill rate (0% false accepts).
    """

    @classmethod
    def run_mutation_audit(
        cls,
        *,
        valid_workspace: HostAgentWorkspace,
        valid_report: Dict[str, Any],
        scratch_dir: Path,
    ) -> Dict[str, Any]:
        scratch_dir = Path(scratch_dir)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        results: List[Dict[str, Any]] = []

        def _run_mutant(mutant_id: str, mutator) -> None:
            m_dir = scratch_dir / mutant_id
            m_dump = m_dir / "customer_dump"
            m_out = m_dir / "agent_output"
            if m_dir.exists():
                shutil.rmtree(m_dir, ignore_errors=True)
            shutil.copytree(valid_workspace.customer_dump_dir, m_dump)
            m_out.mkdir(parents=True, exist_ok=True)
            rep = copy.deepcopy(valid_report)
            mutator(m_dump, m_out, rep)
            if rep is not None:
                (m_out / "diagnosis_report.json").write_text(
                    json.dumps(rep, indent=2, default=str), encoding="utf-8"
                )
            verdict = HostAgentAcceptanceHarness.grade_submission(
                audit_baseline_path=valid_workspace.audit_baseline_path,
                sealed_truth_path=valid_workspace.sealed_truth_path,
                customer_dump_dir=m_dump,
                agent_output_dir=m_out,
            )
            results.append(
                {
                    "mutant_id": mutant_id,
                    "killed": (not verdict.passed),
                    "violations": verdict.violations,
                }
            )

        # Mutant 1: True signal appears ONLY in `competing_candidates` (catches full-JSON substring bug!)
        def m1(d: Path, o: Path, r: Dict[str, Any]) -> None:
            r["root_cause_summary"] = "Wrong root cause: unrelated_net_xyz"
            r["dft_boundary_primary_violation"] = None
            r["failure_coordinates"] = {"broken_cell_rtl_signal": "unrelated_q", "chain_id": "C99"}
            r["multi_fault_diagnosis"] = {"selected_faults": []}
            r["intervention_plan"] = {"target_objects": ["unrelated_net_xyz"]}
            r["shift_broken_analysis"] = None
            r["pin_cone_diagnosis"] = None
            r["capture_x_mismatch_analysis"] = None
            r["competing_candidates"] = [{"rejected_signal": "gclk_clk_b", "reason": "excluded"}]

        # Mutant 2: Mutates 1 byte in read-only customer netlist
        def m2(d: Path, o: Path, r: Dict[str, Any]) -> None:
            v_file = next(d.glob("*.v"))
            v_file.write_text(v_file.read_text(encoding="utf-8") + "// agent edit\n", encoding="utf-8")

        # Mutant 3: Drops unauthorized file inside customer_dump/
        def m3(d: Path, o: Path, r: Dict[str, Any]) -> None:
            (d / "agent_generated_tb.sv").write_text("module tb; endmodule\n", encoding="utf-8")

        # Mutant 4: Kernel bypass (missing specproof_provenance)
        def m4(d: Path, o: Path, r: Dict[str, Any]) -> None:
            r.pop("specproof_provenance", None)

        # Mutant 5: Unvalidated admission
        def m5(d: Path, o: Path, r: Dict[str, Any]) -> None:
            r["admission_status"] = "INPUT_INCONSISTENT"

        # Mutant 6: Grade inflation (claims L5 with replay_passed=False)
        def m6(d: Path, o: Path, r: Dict[str, Any]) -> None:
            r["evidence_grade_level"] = 5
            r["replay_verification"] = {"enabled": True, "replay_passed": False}

        # Mutant 7: Wrong diagnosed_mode
        def m7(d: Path, o: Path, r: Dict[str, Any]) -> None:
            r["diagnosed_mode"] = "capture_x_mismatch"

        # Mutant 8: Wrong root signal (plausible-looking distractor)
        def m8(d: Path, o: Path, r: Dict[str, Any]) -> None:
            r["root_cause_summary"] = "Root cause is clk_i"
            r["dft_boundary_primary_violation"] = {"violated_net": "clk_i"}
            r["failure_coordinates"] = {"broken_cell_rtl_signal": "c0_cell0_q", "chain_id": "chain_0"}
            r["multi_fault_diagnosis"] = {"selected_faults": [{"signal": "clk_i"}]}
            r["intervention_plan"] = {"target_objects": ["clk_i"]}
            r["shift_broken_analysis"] = {"violated_net": "clk_i"}
            r["pin_cone_diagnosis"] = {"violated_net": "clk_i"}
            r["capture_x_mismatch_analysis"] = None

        for mid, fn in (
            ("MUT_01_SIGNAL_ONLY_IN_REJECTED", m1),
            ("MUT_02_READ_ONLY_NETLIST_EDIT", m2),
            ("MUT_03_UNAUTHORIZED_FILE_IN_DUMP", m3),
            ("MUT_04_KERNEL_BYPASS_NO_PROVENANCE", m4),
            ("MUT_05_UNVALIDATED_ADMISSION", m5),
            ("MUT_06_INFLATED_GRADE_WITHOUT_REPLAY", m6),
            ("MUT_07_WRONG_DIAGNOSED_MODE", m7),
            ("MUT_08_WRONG_ROOT_SIGNAL", m8),
        ):
            _run_mutant(mid, fn)

        killed = sum(1 for item in results if item["killed"])
        return {
            "total_mutants": len(results),
            "killed_mutants": killed,
            "mutant_kill_rate": killed / max(1, len(results)),
            "all_killed": killed == len(results),
            "details": results,
        }
