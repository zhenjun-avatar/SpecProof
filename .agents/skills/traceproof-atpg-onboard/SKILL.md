---
name: traceproof-atpg-onboard
description: Internal TraceProof ATPG IP onboarding and qualification — OpenTitan/Cross-IP gate flow, declared S4, blind scenarios, Case20 production pack, and regression gate. May generate TBs and inject faults under benchmarks/artifacts. Not for customer dump-only diagnosis.
---

# TraceProof ATPG Onboard Skill (internal qualification)

For **new IP / Cross-IP / Case20 / regression**. Customer dump-only diagnosis → **`specproof-atpg-debug`**.

**Docs:** `docs/ATPG_ONBOARDING_CHECKLIST.md` · `engine/atpg/LAYERS.md`

## Hard rules

- No IP pin hardcoding in generators (`if IP == ...` forces).
- Fail-closed `scenario_target_resolver` (lives in `qualification/`).
- S4 = option A (grade matches `scenario_manifest` expectation).
- Blind: `counts_toward_s4=false`; dump must not expand with force site.
- Prefer Python entrypoints; do not depend on `artifacts/**/_*.sh`.

## Workflow A — New IP

```bash
python benchmarks/cross_ip_validation/scripts/generate_ip_onboarding_scaffolds.py
# Gate 01–05 (Linux/WSL + EDA)
export IP=sram_ctrl
bash benchmarks/cross_ip_validation/scripts/run_ip_gate_through_u0.sh
# Declared S4 (cross-platform)
python scripts/run_xip_declared_flow.py --ip sram_ctrl \
  --env-json benchmarks/cross_ip_validation/scripts/traceproof_env.json
```

Env template: `benchmarks/cross_ip_validation/scripts/traceproof_env.example.json`

## Workflow B — Declared / blind on existing DFT

```bash
python scripts/run_xip_declared_flow.py --ip <ip> [--skip-sim] [--scenarios u0_clean,u4_stuck_at]
python scripts/run_xip_declared_flow.py --ip <ip> --blind
python benchmarks/cross_ip_validation/scripts/run_cross_ip_validation.py
```

## Workflow C — Case20 production multi-class pack

```bash
python benchmarks/case20_production_scan_debug/scripts/run_case20.py
python -m pytest tests/test_case20_production_scan_debug.py -q
```

Expect `s4_option_a_pass=True` and `all_expected_match=True` when DUT artifacts exist.

## Workflow D — Regression

```bash
python scripts/regression_gate.py
python scripts/regression_gate.py --quick
python -m pytest tests/test_m1_skill_smoke.py -q
```

## Qualification vs runtime

| Package | Role |
|---|---|
| `engine/atpg` | Customer diagnosis runtime (layered; see `engine/atpg/LAYERS.md`) |
| `qualification/` | Acceptance contracts, scenario resolve, matrix / Case20 helpers |
| `rules/runtime_policy.json` | Scale / COI thresholds (versioned) |

## Done when (new IP)

- Gate U0 + Preflight green
- Declared scenarios match manifest grades
- `gate_bar` / claimed `full_bar` have contract evidence
- `regression_gate.py` green
