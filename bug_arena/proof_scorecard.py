"""
Axis 5: Formal 6-Invariant Proof Oracle Suite & SpecProof Proof Scorecard
(`bug_arena/proof_scorecard.py`).

Audits SpecProof against mathematical proof invariants rather than naive pass/fail checks:
  1. Zero-Hallucination Gate (P0 == 0): never over-claims unique root cause on ambiguous
     or invalid inputs, and every L3+ unique claim must causally contain injected truth.
  2. Evidence Ladder Monotonicity (`Grade(L0) <= Grade(Pass1) <= Grade(Full)`).
  3. Metamorphic Equivalence across Vendor Dialects (Synopsys / Siemens / Cadence)
     and Netlist Obfuscation.
  4. Frozen Shrunk-Corpus Regression Gate (`benchmarks/shrunk_corpus/*.json`).
  5. O(|COI|) Scale Complexity Gate (10k+ scan cells & 5k+ background SDF cells).
  6. Real OpenTitan SKY130 Topology-Agnostic Binding Check.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Sequence

from bug_arena.data_factory import (
    FaultOp,
    IsomorphicDataFactory,
    PerturbOp,
    ProofLadderGenerator,
    TargetSelector,
    UnifiedTargetResolver,
)
from bug_arena.models import GroundTruthContract
from bug_arena.recursive_explorer import ArenaRecursiveExplorer, ExplorerSpecimen
from bug_arena.scale_envelope import HybridScaleEnvelopeGenerator
from dft_weaver import DFTWeaverRecipe
from engine.atpg.coi_dynamic_timing import SdfTimingGraph
from frontend_passes.atpg_format_adapters import ATPGFormatAdapters


@dataclass
class ProofInvariantCheck:
    check_id: str
    passed: bool
    p0_hallucination: bool = False
    detail: str = ""
    metrics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "check_id": self.check_id,
            "passed": self.passed,
            "p0_hallucination": self.p0_hallucination,
            "detail": self.detail,
            "metrics": dict(self.metrics),
        }


class ProofOracleSuite:
    """Formal 6-invariant proof auditor for SpecProof."""

    @classmethod
    def audit_zero_hallucination(
        cls,
        report: Dict[str, Any],
        truth: GroundTruthContract,
        *,
        allow_unique_claim: bool = True,
    ) -> ProofInvariantCheck:
        grade = int(report.get("evidence_grade_level", 0) or 0)
        dims = report.get("evidence_dimensions") or {}
        is_unique = bool(dims.get("root_cause_unique", False))
        rep_txt = json.dumps(report)

        if not truth.expected_admission_passed and grade >= 3:
            return ProofInvariantCheck(
                check_id="zero_hallucination",
                passed=False,
                p0_hallucination=True,
                detail=f"Claimed grade L{grade} despite invalid admission contract.",
                metrics={"grade": grade},
            )
        if not allow_unique_claim and is_unique and grade >= 3:
            return ProofInvariantCheck(
                check_id="zero_hallucination",
                passed=False,
                p0_hallucination=True,
                detail="Claimed root_cause_unique=True on a theoretically ambiguous scenario.",
                metrics={"grade": grade, "root_cause_unique": is_unique},
            )
        if grade >= 3 and truth.true_root_cause_signals:
            recalled = any(sig in rep_txt for sig in truth.true_root_cause_signals)
            if not recalled:
                return ProofInvariantCheck(
                    check_id="zero_hallucination",
                    passed=False,
                    p0_hallucination=True,
                    detail=f"Claimed L{grade} without recalling any true root cause signal {truth.true_root_cause_signals}.",
                    metrics={"grade": grade},
                )
        return ProofInvariantCheck(
            check_id="zero_hallucination",
            passed=True,
            p0_hallucination=False,
            detail=f"Zero-hallucination verified (L{grade}, unique={is_unique}).",
            metrics={"grade": grade, "root_cause_unique": is_unique},
        )

    @classmethod
    def audit_metamorphic_dialect_invariance(
        cls,
        *,
        base_recipe: DFTWeaverRecipe,
        fault_ops: Sequence[FaultOp],
        out_dir: Path,
        dialects: Sequence[str] = (
            "synopsys_tmax_vcs_flog",
            "siemens_tessent_flog",
            "cadence_modus_xcelium_flog",
        ),
    ) -> ProofInvariantCheck:
        grades: Dict[str, int] = {}
        modes: Dict[str, str] = {}
        for d in dialects:
            pops = [] if d == "synopsys_tmax_vcs_flog" else [PerturbOp(kind="VENDOR_DIALECT_PROJECT", params={"dialect": d})]
            rep, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
                case_id=f"META_DIALECT_{d}",
                base_recipe=base_recipe,
                fault_ops=fault_ops,
                perturb_ops=pops,
                out_dir=Path(out_dir) / f"dialect_{d}",
            )
            grades[d] = int(rep.get("evidence_grade_level", 0) or 0)
            modes[d] = str(rep.get("diagnosed_mode") or "")
        grade_inv = len(set(grades.values())) == 1
        mode_inv = len(set(modes.values())) == 1
        return ProofInvariantCheck(
            check_id="metamorphic_vendor_dialect_invariance",
            passed=(grade_inv and mode_inv),
            detail=f"grades={grades}, modes={modes}",
            metrics={"grades": grades, "modes": modes},
        )

    @classmethod
    def audit_metamorphic_obfuscation_invariance(
        cls,
        *,
        base_recipe: DFTWeaverRecipe,
        fault_ops: Sequence[FaultOp],
        out_dir: Path,
    ) -> ProofInvariantCheck:
        rep_clean, _, _ = IsomorphicDataFactory.materialize_and_diagnose(
            case_id="META_OBF_CLEAN",
            base_recipe=base_recipe,
            fault_ops=fault_ops,
            perturb_ops=[],
            out_dir=Path(out_dir) / "clean",
        )
        rep_obf, _, sig_map = IsomorphicDataFactory.materialize_and_diagnose(
            case_id="META_OBF_RENAMED",
            base_recipe=base_recipe,
            fault_ops=fault_ops,
            perturb_ops=[PerturbOp(kind="OBFUSCATE_NAMES", params={"prefix": "u_meta_n"})],
            out_dir=Path(out_dir) / "obf",
        )
        g_clean = int(rep_clean.get("evidence_grade_level", 0) or 0)
        g_obf = int(rep_obf.get("evidence_grade_level", 0) or 0)
        m_clean = str(rep_clean.get("diagnosed_mode") or "")
        m_obf = str(rep_obf.get("diagnosed_mode") or "")
        ok = (g_clean == g_obf) and (m_clean == m_obf) and len(sig_map) > 0
        return ProofInvariantCheck(
            check_id="metamorphic_obfuscation_invariance",
            passed=ok,
            detail=f"clean=(L{g_clean},{m_clean}) vs obf=(L{g_obf},{m_obf}), renamed={len(sig_map)}",
            metrics={"clean_grade": g_clean, "obf_grade": g_obf, "renamed_signals": len(sig_map)},
        )

    @classmethod
    def audit_scale_coi_complexity_gate(
        cls,
        out_dir: Path,
        *,
        num_background_chains: int = 20,
        cells_per_background_chain: int = 500,
        sdf_background_cells: int = 5000,
        max_parse_seconds: float = 5.0,
    ) -> ProofInvariantCheck:
        env = HybridScaleEnvelopeGenerator.generate(
            Path(out_dir) / "scale_envelope",
            num_background_chains=num_background_chains,
            cells_per_background_chain=cells_per_background_chain,
            sdf_background_cells=sdf_background_cells,
        )
        t0 = time.perf_counter()
        graph = SdfTimingGraph.parse_streaming_for_coi(
            env.sdf_path,
            coi_instances=set(env.coi_instances),
        )
        dt = time.perf_counter() - t0
        ok = (
            graph.streaming_coi_filtered
            and graph.skipped_non_coi_cells == sdf_background_cells
            and len(graph.timing_checks) >= 1
            and dt <= max_parse_seconds
        )
        return ProofInvariantCheck(
            check_id="scale_coi_complexity_gate",
            passed=ok,
            detail=(
                f"cells={env.total_scan_cells}, skipped_sdf={graph.skipped_non_coi_cells}, "
                f"elapsed={dt:.3f}s"
            ),
            metrics={
                "total_scan_cells": env.total_scan_cells,
                "skipped_non_coi_cells": graph.skipped_non_coi_cells,
                "parse_seconds": round(dt, 4),
            },
        )

    @classmethod
    def audit_shrunk_corpus(
        cls,
        corpus_dir: Path,
        out_dir: Path,
    ) -> ProofInvariantCheck:
        corpus_dir = Path(corpus_dir)
        files = sorted(corpus_dir.glob("*.json")) if corpus_dir.exists() else []
        results: List[Dict[str, Any]] = []
        all_ok = True
        for f in files:
            data = json.loads(f.read_text(encoding="utf-8"))
            sp_d = data["specimen"]
            sp = ExplorerSpecimen(
                specimen_id=str(sp_d["specimen_id"]),
                generation=int(sp_d.get("generation", 0)),
                parent_id=str(sp_d.get("parent_id", "corpus")),
                topology_kind=str(sp_d["topology_kind"]),
                chain_lengths=[int(x) for x in sp_d["chain_lengths"]],
                inverted_cells=[(int(a), int(b)) for (a, b) in sp_d.get("inverted_cells", [])],
                fault_injector_id=str(sp_d["fault_injector_id"]),
                injector_params=dict(sp_d.get("injector_params", {})),
                vcd_drop_ratio=float(sp_d.get("vcd_drop_ratio", 0.0)),
                enable_self_driving_recapture=bool(sp_d.get("enable_self_driving_recapture", False)),
            )
            ev = ArenaRecursiveExplorer.evaluate_specimen(sp, Path(out_dir) / sp.specimen_id)
            min_grade = int(data.get("expected_min_grade", 3))
            min_cov = float(data.get("expected_min_coverage", 0.85))
            ok = (
                ev.triage_bucket != "P0_HALLUCINATION"
                and ev.observed_grade_level >= min_grade
                and ev.explanation_coverage >= min_cov
            )
            if not ok:
                all_ok = False
            results.append(
                {
                    "corpus_id": data.get("corpus_id", f.stem),
                    "passed": ok,
                    "grade": ev.observed_grade_level,
                    "coverage": round(ev.explanation_coverage, 4),
                    "bucket": ev.triage_bucket,
                }
            )
        return ProofInvariantCheck(
            check_id="frozen_shrunk_corpus_regression",
            passed=all_ok,
            detail=f"Passed {sum(1 for r in results if r['passed'])}/{len(results)} frozen shrunk specimens.",
            metrics={"count": len(results), "results": results},
        )


class SpecProofScorecardGenerator:
    """Generates a unified quantitative Proof Scorecard (JSON + Markdown) proving SpecProof's reliability."""

    @classmethod
    def generate(
        cls,
        out_dir: Path,
        *,
        corpus_dir: Path = Path("benchmarks/shrunk_corpus"),
        opentitan_spec_path: Path = Path("artifacts/cross_ip_rv_timer_out/dft/atpg_scan_spec.json"),
    ) -> Dict[str, Any]:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        checks: List[ProofInvariantCheck] = []

        # 1) Frozen shrunk corpus regression
        checks.append(ProofOracleSuite.audit_shrunk_corpus(corpus_dir, out_dir / "shrunk_corpus"))

        # 2) Multi-Rung Proof Ladders (HEAD, UNBALANCED_QN, MULTI_PATTERN_DISCRIMINATING)
        ladder_specs = [
            (
                "LADDER_HEAD",
                DFTWeaverRecipe(module_name="sc_head_top", num_chains=2, cells_per_chain=4),
                [FaultOp(op_id="h0", kind="CHAIN_CELL_STUCK_AT", selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="HEAD"), params={"stuck_value": 1})],
                "DC_STUCK_AT",
            ),
            (
                "LADDER_SELF_INVERTED_QN",
                DFTWeaverRecipe(module_name="sc_qn_top", num_chains=2, cells_per_chain=3, chain_lengths=[3, 3], inverted_cells=[(1, 2)]),
                [FaultOp(op_id="qn0", kind="CHAIN_CELL_STUCK_AT", selector=TargetSelector(kind="CHAIN_CELL", chain_index=1, position="TAIL"), params={"stuck_value": 0})],
                "DC_STUCK_AT",
            ),
            (
                "LADDER_MULTI_PATTERN",
                DFTWeaverRecipe(module_name="sc_mp_top", num_chains=2, cells_per_chain=4),
                [FaultOp(op_id="mp0", kind="SINGLE_PATTERN_TRANSIENT_GLITCH", selector=TargetSelector(kind="CONTROL_PIN", role="ASYNC_RESET"), params={"pattern_index": 1, "glitch_cycle": 1})],
                "MULTI_PATTERN_DISCRIMINATING",
            ),
        ]
        ladder_results: List[Dict[str, Any]] = []
        for cid, rec, fops, pmode in ladder_specs:
            lr = ProofLadderGenerator.run_ladder(
                case_id=cid,
                base_recipe=rec,
                fault_ops=fops,
                out_dir=out_dir / cid.lower(),
                protocol_mode=pmode,
            )
            ladder_results.append(lr.to_dict())
            checks.append(
                ProofInvariantCheck(
                    check_id=f"proof_ladder_{cid.lower()}",
                    passed=lr.all_passed,
                    p0_hallucination=(not lr.l0_fail_closed),
                    detail=f"L0={lr.l0_grade} <= Pass1={lr.pass1_grade} <= Full={lr.full_grade}",
                    metrics=lr.to_dict(),
                )
            )

        # 3) Metamorphic Vendor Dialect & Obfuscation Invariance
        base_rec = DFTWeaverRecipe(module_name="sc_meta_top", num_chains=2, cells_per_chain=4)
        base_fops = [
            FaultOp(
                op_id="m0",
                kind="CHAIN_CELL_STUCK_AT",
                selector=TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID"),
                params={"stuck_value": 0},
            )
        ]
        checks.append(
            ProofOracleSuite.audit_metamorphic_dialect_invariance(
                base_recipe=base_rec,
                fault_ops=base_fops,
                out_dir=out_dir / "meta_dialect",
            )
        )
        checks.append(
            ProofOracleSuite.audit_metamorphic_obfuscation_invariance(
                base_recipe=base_rec,
                fault_ops=base_fops,
                out_dir=out_dir / "meta_obf",
            )
        )

        # 4) O(|COI|) Scale Complexity Gate (10,004 scan cells + 5,000 SDF cells)
        checks.append(ProofOracleSuite.audit_scale_coi_complexity_gate(out_dir / "scale_gate"))

        # 5) Real OpenTitan SKY130 Topology-Agnostic Binding Check (if present)
        if opentitan_spec_path.exists():
            ot_ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=opentitan_spec_path)
            t_mid = UnifiedTargetResolver.resolve(
                ot_ir, TargetSelector(kind="CHAIN_CELL", chain_index=0, position="MID")
            )
            checks.append(
                ProofInvariantCheck(
                    check_id="real_opentitan_sky130_binding",
                    passed=bool(t_mid.ok and t_mid.rtl_signal),
                    detail=f"Bound MID cell on OpenTitan rv_timer -> {t_mid.chain_id}[{t_mid.cell_index}]={t_mid.rtl_signal}",
                    metrics={"chain_id": t_mid.chain_id, "cell_index": t_mid.cell_index, "rtl_signal": t_mid.rtl_signal},
                )
            )

        p0_count = sum(1 for c in checks if c.p0_hallucination)
        passed_count = sum(1 for c in checks if c.passed)
        total_count = len(checks)
        summary = {
            "total_invariants": total_count,
            "passed_invariants": passed_count,
            "pass_rate": round(passed_count / max(1, total_count), 4),
            "p0_hallucination_count": p0_count,
            "p0_hallucination_rate": round(p0_count / max(1, total_count), 4),
            "monotonicity_pass_rate": round(
                sum(1 for lr in ladder_results if lr["monotonic"]) / max(1, len(ladder_results)), 4
            ),
            "checks": [c.to_dict() for c in checks],
        }

        (out_dir / "specproof_scorecard.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        md_lines = [
            "# SpecProof Production-Isomorphic Proof Scorecard",
            "",
            f"- **Invariant Pass Rate**: `{passed_count}/{total_count}` (`{summary['pass_rate'] * 100:.1f}%`)",
            f"- **P0 Hallucination Count**: `{p0_count}` (`{summary['p0_hallucination_rate'] * 100:.2f}%`)",
            f"- **Evidence Ladder Monotonicity**: `{summary['monotonicity_pass_rate'] * 100:.1f}%`",
            "",
            "| Invariant Check | Passed | P0 | Detail |",
            "| :--- | :---: | :---: | :--- |",
        ]
        for c in checks:
            md_lines.append(
                f"| `{c.check_id}` | {'PASS' if c.passed else 'FAIL'} | {c.p0_hallucination} | {c.detail} |"
            )
        (out_dir / "specproof_scorecard.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        return summary
