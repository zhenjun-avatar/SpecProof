"""M1: runtime_policy.json drives budgets; provenance stamps reports."""
from __future__ import annotations

import unittest

from engine.atpg.resource_budget import ResourceBudget
from engine.atpg.runtime_provenance import (
    engine_semver,
    load_runtime_policy,
    ruleset_hash,
    stamp_report_provenance,
    validate_report_required_fields,
)


class TestM1RuntimePolicy(unittest.TestCase):
    def test_policy_loads(self) -> None:
        pol = load_runtime_policy()
        self.assertEqual(pol.get("policy_id"), "specproof_runtime_v1")
        self.assertTrue(pol.get("scale_tiers"))

    def test_for_scan_cells_tiers(self) -> None:
        self.assertEqual(ResourceBudget.for_scan_cells(100).scale_tier, "small")
        self.assertEqual(ResourceBudget.for_scan_cells(2_000).scale_tier, "2k")
        self.assertEqual(ResourceBudget.for_scan_cells(10_000).scale_tier, "10k")
        self.assertEqual(ResourceBudget.for_scan_cells(100_000).scale_tier, "100k")
        self.assertEqual(ResourceBudget.for_scan_cells(1_000_000).scale_tier, "1m")
        self.assertFalse(ResourceBudget.expand_fanin_for_cells(100))
        self.assertTrue(ResourceBudget.expand_fanin_for_cells(10_000))

    def test_coi_policy_from_json(self) -> None:
        coi = ResourceBudget.coi_policy()
        self.assertEqual(coi["max_mapped_targets_for_neighborhood"], 64)
        self.assertEqual(coi["force_center_min_scan_cells"], 8000)

    def test_provenance_stamp(self) -> None:
        rep = {
            "schema_version": "1.0.0",
            "status": "NO_FAILURE_DETECTED",
            "evidence_status": "NO_FAILURE_DETECTED",
            "diagnosed_mode": "shift_broken",
            "module": "tiny",
            "failure_coordinates": {},
            "root_cause_summary": "ok",
            "evidence_verification": {},
            "remediation_actions": [],
        }
        stamp_report_provenance(rep)
        prov = rep["specproof_provenance"]
        self.assertEqual(prov["engine_semver"], engine_semver())
        self.assertEqual(prov["ruleset_hash"], ruleset_hash())
        self.assertEqual(prov["runtime_policy_id"], "specproof_runtime_v1")
        check = validate_report_required_fields(rep)
        self.assertTrue(check["ok"])

    def test_qualification_shim(self) -> None:
        from engine.atpg.acceptance_contract import AcceptanceContractEvaluator
        from qualification.acceptance_contract import (
            AcceptanceContractEvaluator as Q,
        )

        self.assertIs(AcceptanceContractEvaluator, Q)


if __name__ == "__main__":
    unittest.main()
