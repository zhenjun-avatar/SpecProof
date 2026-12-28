# SpecProof: Automated Root-Cause Debug for ATPG Simulation Failures

Built on declarative Spec contracts and a deterministic formal engine, SpecProof checks simulation waveforms and fail logs against exact scan expectations—delivering verifiable, reliable root-cause debug.

> **Technical Blog**: [SpecProof Core Principles & Architecture](blog/01-specproof-architecture-and-principles.md) · [All Posts](blog/README.md)

## End-to-end pipeline

![End-to-end pipeline](assets/end-to-end-pipeline.png)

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

Talk to a coding agent. The agent follows the Skill and runs the diagnosis.

1. Install SpecProof and open the workspace in an agent that can load Agent Skills, such as Cursor or Claude Code. The agent session must run on the Linux host where SpecProof is available.
2. Make the Skill visible to that agent. This repository ships it in `.agents/skills/specproof-atpg-debug/`. In a customer workspace, install it with `specproof-install-agent-skill`.
3. Make the inputs readable to the agent. The gate netlist or filelist, waveform, failure log, STIL, and Liberty may sit in different directories. Keep Liberty out of the netlist filelist.
4. Ask in plain language, for example:

> The netlist is in `/proj/netlist/`, the waveform is `/proj/waves/fail.vcd`, the failure log is `/proj/logs/fail.flog`, the STIL is `/proj/atpg/patterns.spf`, and Liberty is `/proj/lib/foundry.lib`. Write outputs to `/path/to/work`. Do not modify these input directories. Diagnose with the specproof-atpg-debug skill.

5. The agent discovers the files, checks the failure-log dialect, extracts scan topology, runs the admission gate, and diagnoses. You review the report and answer any recapture questions.

Read `evidence_grade` in the report. Only **L5** (`VERIFIED_BY_REPLAY`) is a proven root cause. Lower grades are localization or a request to recapture, not a closed diagnosis.

## Debug example

![Capture-X diagnosis with netlist localization and waveform windows](assets/diagnosis-waveform.png)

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
