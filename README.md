# SpecProof: Automated Root-Cause Debug for ATPG Simulation Failures

Built on declarative Spec contracts and a deterministic formal engine, SpecProof checks simulation waveforms and fail logs against exact scan expectations—delivering verifiable, reliable root-cause debug with an interactive Web UI, digital waveform viewer, and ready-to-apply RTL/netlist patch diffs.

> **Technical Blog**: [SpecProof Core Principles & Architecture](blog/01-specproof-architecture-and-principles.md) · [All Posts](blog/README.md)

## End-to-end pipeline

![End-to-end pipeline](assets/end-to-end-pipeline.png)

## Debug example (Web UI + Waveform + RTL Patch)

Every run emits a zero-CDN, offline-capable HTML5 Web UI (`atpg_diagnosis_<tag>.html`) with interactive VCD waveforms (`Original Fail VCD` vs. `Replay Fix VCD`), failure markers, L0–L5 evidence dimensions, and a unified RTL/netlist `.patch` diff.

![SpecProof ATPG Simulation Debug Web UI — Stateful OCC L5 Replay & RTL Patch](assets/diagnosis-waveform.png)

## Quick start: User Entrypoints (Zero-Copy, Read-Only)

Install (Python 3.9+, plus `iverilog` or your commercial simulator on `PATH` for L5 replay):

```bash
pip install -e ".[dev]"
```

You only need your raw simulation files—no handwritten `atpg_scan_spec.json` or file copying required. SpecProof auto-discovers files by content header (`netlist .v/.f` + `waveform .vcd/.fst` + `fail log .flog/sim.log` minimum; `.spf/.scandef/.tcd/.lib/.sdf/tb_*.sv` auto-absorbed when present).

### Option A — Host-Agent Mode (Cursor / Claude Code / Antigravity)
Load the bundled Skill (`.agents/skills/specproof-atpg-debug/`, or install into a customer workspace via `specproof-install-agent-skill`) and ask in plain language:

> Debug `/scratch/sim_run_0428` (netlist in `/proj/pnr_out`, STIL in `/proj/dft/patterns`). Keep inputs read-only, verify to L5, and open the Web UI report.

### Option B — CLI / BYOM Headless Mode (`specproof debug`)
One command handles a single folder, **multiple scattered directories / explicit files (zero-copy)**, or a lightweight `specproof.yaml`:

```bash
# 1. Single dump directory -> auto-discover + L5 replay + open Web UI
python specproof_cli.py debug ./run_0428_fail --verify-replay --open-ui

# 2. Scattered directories & explicit files mixed (zero-copy, explicit file pins ambiguity)
python specproof_cli.py debug /proj/pnr_out /proj/dft/patterns /scratch/sim_run_0428/fail_p0.vcd /scratch/sim_run_0428/sim.flog --verify-replay --open-ui

# 3. Lightweight YAML manifest (ideal for clusters / CI / BYOM)
python specproof_cli.py debug specproof.yaml --byom --open-ui
```

Minimal `specproof.yaml` example:

```yaml
inputs:
  - /proj/pnr_out/design.f
  - /proj/dft/patterns/
  - /scratch/sim_run_0428/
vcd: /scratch/sim_run_0428/fail_p0.vcd   # optional: pin if multiple VCDs exist
verify_replay: true
```

*(For exact low-level reproduction and scripting, `specproof atpg-diagnose` remains available with all explicit flags.)*

## Outputs & Evidence Grades

Each run writes three synchronized artifacts under `-o <out_dir>` (never modifying input directories):

| Output | Purpose |
|---|---|
| **`atpg_diagnosis_<tag>.html`** | **Interactive Web UI**: L0–L5 verdict, zoomable HTML5 VCD waveform (`Original` vs. `Replay Fix`), Root-Cause Proof, **RTL/Netlist Unified Diff + `.patch` download**, EDA commands, and Verification Checklist |
| **`atpg_diagnosis_<tag>.md`** | Concise engineer-readable Markdown summary & Tcl/Dofile remediations |
| **`atpg_diagnosis_<tag>.json`** | Machine-readable report with full provenance hashes, evidence dimensions, and `reproduce_command` |

Every report carries an auditable evidence grade. Grades can only be lowered by missing evidence, never raised by an LLM:

| Level | Grade | Meaning |
|---:|---|---|
| L0 | `INPUT_INVALID` | Inputs inconsistent or missing; no diagnosis claimed |
| L1 | `DIVERGENCE_LOCATED` | First failing scan cell / cycle located |
| L2 | `COMPONENT_VIOLATION_PROVEN` | A component violates its healthy model |
| L3 | `LOCAL_CAUSE_PROVEN` | Local cause proven (may still be non-unique) |
| L4 | `FAILURE_SET_EXPLAINED` | All target failures explained by a unique mechanism |
| L5 | `VERIFIED_BY_REPLAY` | Confirmed by real design replay (`orig -> fix -> restore`); report status `DIAGNOSED_ROOT_CAUSE` |

## Agent Skills

Agent Skills live in `.agents/skills/`. Cursor / Claude Code / Antigravity load that directory directly (or install into customer workspaces via `specproof-install-agent-skill`).

| Skill | Use |
|---|---|
| `specproof-atpg-debug` | Read-only customer dump diagnosis (Host-Agent workflow) |
| `traceproof-atpg-onboard` | Internal IP onboarding and qualification (may generate testbenches and inject faults) |

## Repository layout

| Path | Contents |
|---|---|
| `engine/atpg/` | Diagnosis runtime, `debug_entrypoint.py`, and `report/html_report.py` Web UI |
| `frontend_passes/` | `pyslang` gate-level frontend, Liberty, STIL, ScanDEF, and log format adapters |
| `rules/` | Versioned declarative rules: cell semantics, fault models, dialects, compression, remediation |
| `specs/` | JSON schemas for scan specs, bundles, reports, and manifests |
| `bug_arena/` | Compositional fault arena, commercial corpus, Tier 6A BYOM & Tier 6B Host-Agent evaluation |
| `benchmarks/` | ATPG benchmark suites (including Case 22 mainstream DFT hardware suite) |
| `scripts/` | Regression gate, Tier 6 live eval CLI, and declarative flow entry points |
| `tests/` | Unit and integration tests |

Onboarding a new IP: `docs/ATPG_ONBOARDING_CHECKLIST.md`.

## Tests

```bash
python -m pytest -s
python scripts/regression_gate.py --quick
```

Tests that need large generated artifacts (`artifacts/`, OpenTitan gate dumps) skip when those artifacts are absent.

## License

MIT
