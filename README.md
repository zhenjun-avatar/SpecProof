# SpecProof

Neuro-symbolic ATPG scan simulation debug. SpecProof diagnoses scan shift failures, capture-X, and EDT compression failures from gate-level netlists, waveforms, and ATPG/simulator logs.

The core rule: **an LLM may propose, only the deterministic engine may prove.** An LLM (optional) maps unfamiliar dump files, failure-log dialects, and protocol pin names. Topology extraction, admission checks, SAT-based localization, replay, and evidence grading are deterministic and fail-closed.

## Evidence grades

Every report carries an evidence grade. Grades can only be lowered by missing evidence, never raised by the LLM.

| Level | Grade | Meaning |
|---:|---|---|
| L0 | `INPUT_INVALID` | Inputs inconsistent; no diagnosis claimed |
| L1 | `DIVERGENCE_LOCATED` | First failing scan cell / cycle located |
| L2 | `COMPONENT_VIOLATION_PROVEN` | A component violates its healthy model |
| L3 | `LOCAL_CAUSE_PROVEN` | Local cause proven (may still be non-unique) |
| L4 | `FAILURE_SET_EXPLAINED` | All target failures explained by a unique mechanism |
| L5 | `VERIFIED_BY_REPLAY` | Confirmed by real design replay; report status `DIAGNOSED_ROOT_CAUSE` |

## Install

Python 3.9+.

```bash
pip install -e ".[dev]"
```

Simulation-based replay (L5) additionally needs `iverilog` (or your own simulator) on `PATH`.

## Quick start

Run the bundled minimal example:

```bash
specproof atpg-diagnose --bundle tests/fixtures/atpg_m1_minimal/bundle.json -o out --tag minimal
```

A bundle is a small JSON file pointing at the netlist, waveform, and optional STIL / ScanDEF / TCD / failure log / Liberty inputs (schema: `specs/diagnosis_input_bundle.schema.json`). The same inputs can be passed as flags:

```bash
specproof atpg-diagnose --rtl netlist.v --vcd fail.vcd --scan-spec atpg_scan_spec.json \
  --stil patterns.spf --flog fail.flog -o out
```

Each run writes `atpg_diagnosis_<tag>.json` and `.md` with the evidence grade, failure coordinates, root-cause summary, recapture suggestions, and provenance (engine version, ruleset hash, input hashes, reproduce command).

## Headless runner with your own LLM

`agent-run` classifies a raw customer dump, verifies the failure-log dialect and admission gate, writes a bundle, and runs the diagnosis. LLM calls are limited to bounded JSON slots (file roles, dialect profile, protocol pin names); netlist, Liberty, and waveform bodies stay on disk. Every call is logged to `audit/llm_audit.jsonl`.

```bash
export SPECPROOF_LLM_BASE_URL=http://llm-gateway.internal:8000   # any OpenAI-compatible endpoint
export SPECPROOF_LLM_MODEL=<model-name>
specproof agent-run --dump-dir /path/to/dump -o work --tag run1
```

Use `--no-llm` to run the deterministic path only, or `--intake-only` to stop after writing the bundle.

## Agent Skills

Agent Skills live in `.agents/skills/`. Cursor loads that directory directly. Customer workspaces install the Skill with `specproof-install-agent-skill`, which writes the directories required by the Agent in use.

| Skill | Use |
|---|---|
| `specproof-atpg-debug` | Read-only customer dump diagnosis |
| `traceproof-atpg-onboard` | Internal IP onboarding and qualification (may generate testbenches and inject faults) |

## Repository layout

| Path | Contents |
|---|---|
| `engine/atpg/` | Diagnosis runtime (see `engine/atpg/LAYERS.md`) |
| `frontend_passes/` | Netlist, Liberty, STIL, ScanDEF, and log format adapters |
| `rules/` | Versioned declarative rules: cell semantics, fault models, dialects, compression, remediation |
| `specs/` | JSON schemas for scan specs, bundles, reports, and manifests |
| `qualification/` | Acceptance contracts and scenario resolution (not used at runtime) |
| `benchmarks/` | ATPG benchmark suites and cross-IP OpenTitan onboarding flows |
| `scripts/` | Regression gate and declarative flow entry points |
| `tests/` | Unit and integration tests |

Onboarding a new IP: `docs/ATPG_ONBOARDING_CHECKLIST.md`.

## Tests

```bash
python -m pytest
python scripts/regression_gate.py --quick
```

Tests that need large generated artifacts (`artifacts/`, OpenTitan gate dumps) skip when those artifacts are absent.

## License

MIT
