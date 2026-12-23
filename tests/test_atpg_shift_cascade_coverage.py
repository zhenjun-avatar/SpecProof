"""
Step 4 — Shift-Cascade subsumption for Phase 9 explanation coverage.

A SHIFT fault at cell[k] explains same-chain flog atoms with
N-1-shift_cycle <= k (mapped_cell_index <= k). Coverage credit still
requires FORWARD_SAT / REPLAY — cascade only expands verified_failure_ids
when the shift candidate is already forward-proven.
"""

from __future__ import annotations

import unittest

from engine.atpg.multi_fault_diagnosis import FailureAtom, MultiFaultDiagnosisSolver
from frontend_passes.canonical_atpg_ir import FailureLogRecord


class TestShiftCascadeCoverage(unittest.TestCase):
    def _atoms_unload_chain(self, n: int, stuck: str = "1") -> list[FailureAtom]:
        """N unload mismatches: shift_cycle sc maps to cell N-1-sc, sim=stuck."""
        atoms = []
        for sc in range(n):
            cell = n - 1 - sc
            atoms.append(
                FailureAtom(
                    failure_id=f"p0|chain_0|{sc}",
                    pattern_id="p0",
                    chain_or_channel="chain_0",
                    shift_cycle=sc,
                    expected_symbol="0" if stuck == "1" else "1",
                    simulated_symbol=stuck,
                    mapped_cell_index=cell,
                )
            )
        return atoms

    def test_tail_stuck_subsumes_all_unload_rows(self) -> None:
        n = 64
        atoms = self._atoms_unload_chain(n, stuck="1")
        k = n - 1  # SO / tail cell
        ids = MultiFaultDiagnosisSolver.shift_cascade_subsumed_ids(
            atoms, k, chain_id="chain_0", chain_length=n, stuck_symbol="1"
        )
        self.assertEqual(len(ids), n)

    def test_mid_chain_subsumes_only_idx_le_k(self) -> None:
        n = 16
        atoms = self._atoms_unload_chain(n, stuck="1")
        k = 4
        ids = MultiFaultDiagnosisSolver.shift_cascade_subsumed_ids(
            atoms, k, chain_id="chain_0", chain_length=n
        )
        # mapped_cell_index <= 4 → cells 0..4 → 5 atoms
        self.assertEqual(len(ids), k + 1)
        for fid in ids:
            sc = int(fid.rsplit("|", 1)[-1])
            self.assertLessEqual(n - 1 - sc, k)

    def test_stuck_value_filters_inconsistent_rows(self) -> None:
        atoms = [
            FailureAtom("a", chain_or_channel="chain_0", shift_cycle=0, simulated_symbol="1", mapped_cell_index=7),
            FailureAtom("b", chain_or_channel="chain_0", shift_cycle=1, simulated_symbol="0", mapped_cell_index=6),
            FailureAtom("c", chain_or_channel="chain_0", shift_cycle=2, simulated_symbol="1", mapped_cell_index=5),
        ]
        ids = MultiFaultDiagnosisSolver.shift_cascade_subsumed_ids(
            atoms, 7, chain_length=8, stuck_symbol="1"
        )
        self.assertEqual(set(ids), {"a", "c"})

    def test_unmapped_uses_n_minus_shift(self) -> None:
        n = 8
        atoms = [
            FailureAtom(
                failure_id=f"sc{sc}",
                chain_or_channel="chain_0",
                shift_cycle=sc,
                simulated_symbol="1",
                mapped_cell_index=-1,
            )
            for sc in range(n)
        ]
        k = n - 1
        ids = MultiFaultDiagnosisSolver.shift_cascade_subsumed_ids(
            atoms, k, chain_length=n
        )
        self.assertEqual(len(ids), n)

    def test_propose_shift_broken_forward_sat_gets_cascade_verified(self) -> None:
        n = 32
        atoms = self._atoms_unload_chain(n, stuck="1")
        cands = MultiFaultDiagnosisSolver.propose_candidates(
            atoms,
            diagnosed_mode="shift_broken",
            shift_broken_analysis={
                "violated_net": "u_tail/Q",
                "broken_cell_index": n - 1,
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
                "chain_id": "chain_0",
                "chain_length": n,
                "simulated_symbol": "1",
            },
            broken_cell_index=n - 1,
            chain_id="chain_0",
            chain_length=n,
            stuck_symbol="1",
        )
        sb = next(c for c in cands if c.kind == "SHIFT_BROKEN")
        self.assertEqual(sb.attribution_method, "FORWARD_SAT")
        self.assertEqual(len(sb.verified_failure_ids), n)
        self.assertEqual(sb.proof_scope.get("cascade_subsumed_count"), n)

        res = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, cands)
        self.assertIsNotNone(res.coverage)
        self.assertEqual(res.coverage.explained_mismatches, n)
        self.assertFalse(res.coverage.incomplete_coverage)
        self.assertAlmostEqual(res.coverage.explanation_coverage, 1.0)

    def test_cascade_without_forward_sat_does_not_credit_coverage(self) -> None:
        n = 16
        atoms = self._atoms_unload_chain(n)
        cands = MultiFaultDiagnosisSolver.propose_candidates(
            atoms,
            diagnosed_mode="shift_broken",
            shift_broken_analysis={
                "violated_net": "u_tail/Q",
                "broken_cell_index": n - 1,
                "forward_reproduction_verified": False,
            },
            broken_cell_index=n - 1,
            chain_length=n,
        )
        sb = next(c for c in cands if c.kind == "SHIFT_BROKEN")
        self.assertEqual(len(sb.claimed_failure_ids), n)
        self.assertEqual(sb.verified_failure_ids, [])
        self.assertEqual(sb.attribution_method, "NONE")
        res = MultiFaultDiagnosisSolver.solve_minimal_explanations(atoms, cands)
        self.assertEqual(res.coverage.explained_mismatches, 0)
        self.assertTrue(res.coverage.incomplete_coverage)

    def test_diagnose_from_report_context_wires_cascade(self) -> None:
        n = 20
        recs = [
            FailureLogRecord("p0", "chain_0", sc, "0", "1") for sc in range(n)
        ]
        mappings = [
            {
                "pattern_id": "p0",
                "chain_or_channel": "chain_0",
                "shift_cycle": sc,
                "mapped_cell_index": n - 1 - sc,
            }
            for sc in range(n)
        ]
        report = {
            "diagnosed_mode": "shift_broken",
            "on_demand_slicing_metrics": {"static_inverse_mappings": mappings},
            "shift_broken_analysis": {
                "violated_net": "so_q",
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
            },
            "failure_coordinates": {
                "phase": "SHIFT_LOAD_UNLOAD",
                "chain_id": "chain_0",
                "broken_cell_index": n - 1,
                "simulated_symbol": "1",
                "chain_length": n,
            },
        }
        result = MultiFaultDiagnosisSolver.diagnose_from_report_context(
            failure_log_records=recs, report=report
        )
        self.assertTrue(result.coverage is not None)
        self.assertEqual(result.coverage.explained_mismatches, n)
        self.assertGreaterEqual(result.coverage.explanation_coverage, 0.99)

    def test_global_shift_control_fault_subsumes_full_chain_and_reaches_l4(self) -> None:
        from engine.atpg.evidence_grade import EvidenceGradeClassifier
        from frontend_passes.canonical_atpg_ir import EvidenceIR

        n = 1014
        # Mismatches at cells 993..1012 (> broken_cell_index=992) with mixed 0/1 symbols
        cells = [1012, 1009, 1003, 1001, 999, 997, 995, 993]
        recs = [
            FailureLogRecord("b2", "chain_0", n - 1 - idx, "0" if i % 2 == 0 else "1", "1" if i % 2 == 0 else "0")
            for i, idx in enumerate(cells)
        ]
        mappings = [
            {
                "pattern_id": "b2",
                "chain_or_channel": "chain_0",
                "shift_cycle": n - 1 - idx,
                "mapped_cell_index": idx,
            }
            for idx in cells
        ]
        report = {
            "diagnosed_mode": "shift_broken",
            "on_demand_slicing_metrics": {"static_inverse_mappings": mappings},
            "shift_broken_analysis": {
                "violated_net": "scan_enable_1",
                "violated_pin_type": "SCAN_ENABLE",
                "observation_provenance": "OBSERVED",
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
            },
            "failure_coordinates": {
                "phase": "SHIFT_LOAD_UNLOAD",
                "chain_id": "chain_0",
                "broken_cell_index": 992,
                "simulated_symbol": "0",
                "chain_length": n,
            },
        }
        result = MultiFaultDiagnosisSolver.diagnose_from_report_context(
            failure_log_records=recs, report=report
        )
        self.assertIsNotNone(result.coverage)
        self.assertEqual(result.coverage.explained_mismatches, len(cells))
        self.assertEqual(result.coverage.unexplained_mismatches, 0)
        self.assertAlmostEqual(result.coverage.explanation_coverage, 1.0)

        ev = EvidenceIR(
            evidence_status="ROOT_CAUSE_PROVEN",
            admission_status="INPUT_VALIDATED",
            divergence_status="DIVERGENCE_LOCATED",
            component_localization_status="LOCALIZED_UNIQUE",
            mechanism_proof_status="MECHANISM_PROVEN",
            counterfactual_verified=True,
            forward_reproduction_verified=True,
            is_unique_minimal_explanation=True,
            uniqueness_query_status="UNSAT",
            observation_provenance="OBSERVED",
        )
        report["explanation_coverage_report"] = result.coverage.to_dict()
        graded = EvidenceGradeClassifier.classify(ev, report=report)
        self.assertEqual(graded.evidence_grade, "FAILURE_SET_EXPLAINED")
        self.assertEqual(graded.evidence_grade_level, 4)

    def test_observed_healthy_barrier_and_co_violating_multi_cell_partition(self) -> None:
        n = 16
        atoms = self._atoms_unload_chain(n, stuck="0")
        # Upstream barrier at cell 7 prevents cell 15 from subsuming cells 0..7
        subsumed_tail = MultiFaultDiagnosisSolver.shift_cascade_subsumed_ids(
            atoms,
            15,
            chain_id="chain_0",
            chain_length=n,
            stuck_symbol="0",
            upstream_barrier_cell_index=7,
            observed_healthy_cells=[0, 8],
        )
        for fid in subsumed_tail:
            sc = int(fid.rsplit("|", 1)[-1])
            mapped_idx = n - 1 - sc
            self.assertGreater(mapped_idx, 7)

        recs = [FailureLogRecord("p0", "chain_0", sc, "1", "0") for sc in range(n)]
        mappings = [
            {"pattern_id": "p0", "chain_or_channel": "chain_0", "shift_cycle": sc, "mapped_cell_index": n - 1 - sc}
            for sc in range(n)
        ]
        report = {
            "diagnosed_mode": "shift_broken",
            "on_demand_slicing_metrics": {"static_inverse_mappings": mappings},
            "shift_broken_analysis": {
                "violated_net": "cell7_q",
                "violated_pin_type": "CELL_STATE_CONFLICT",
                "forward_reproduction_verified": True,
                "counterfactual_verified": True,
                "co_violating_cells": [
                    {"chain_id": "chain_0", "cell_index": 7, "rtl_signal": "cell7_q", "simulated_symbol": "L"},
                    {"chain_id": "chain_0", "cell_index": 15, "rtl_signal": "cell15_q", "simulated_symbol": "L"},
                ],
                "observed_healthy_cells": [0, 8],
            },
            "failure_coordinates": {
                "phase": "SHIFT_LOAD_UNLOAD",
                "chain_id": "chain_0",
                "broken_cell_index": 7,
                "simulated_symbol": "L",
                "chain_length": n,
            },
        }
        result = MultiFaultDiagnosisSolver.diagnose_from_report_context(
            failure_log_records=recs, report=report
        )
        self.assertEqual(result.minimum_cardinality, 2)
        self.assertEqual(
            sorted(result.selected_explanation),
            ["shift_broken:cell15_q", "shift_broken:cell7_q"],
        )
        self.assertIsNotNone(result.coverage)
        self.assertAlmostEqual(result.coverage.explanation_coverage, 1.0)


if __name__ == "__main__":
    unittest.main()
