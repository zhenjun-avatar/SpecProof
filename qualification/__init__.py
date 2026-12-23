"""
Qualification layer (M1): acceptance contracts, scenario resolve, Cross-IP / Case20.

Not part of the customer-facing diagnosis runtime path. Runtime code under
`engine/atpg` must not depend on IP allowlists living here.
"""

from qualification.acceptance_contract import AcceptanceContractEvaluator
from qualification.scenario_target_resolver import resolve_target_rule

__all__ = [
    "AcceptanceContractEvaluator",
    "resolve_target_rule",
]
