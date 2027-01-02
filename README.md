# DFTSkills: Automated Root-Cause Debug for ATPG Simulation Failures

DFTSkills pinpoints the exact root cause of ATPG scan simulation failures—delivering a verified verdict, interactive waveform view, and ready-to-apply RTL/netlist fix.

> **Technical Blog**: [DFTSkills Core Principles & Architecture](blog/01-dftskills-architecture-and-principles.md) · [All Posts](blog/README.md)

## End-to-end pipeline

```mermaid
flowchart LR
    I["Read-Only Inputs<br/>Netlist · Liberty · STIL<br/>ScanDEF · VCD/FST · Fail Log"] --> A["Admission Gate<br/>Preflight & Protocol Check"]
    A -- "L0" --> R0["INPUT_INVALID"]
    A -- "Valid" --> L["Localize (L1)<br/>First Divergence &<br/>On-Demand Wave Slicing"]
    L --> P["Prove (L2–L4)<br/>SAT · MBD · MaxSAT<br/>Dual-Rail X · COI Timing"]
    P -- "Missing" --> RC["Recapture Signal List"]
    P -- "Proven" --> RP["Design Replay (L5)<br/>Fix/Restore Verify →<br/>DIAGNOSED_ROOT_CAUSE<br/>(HTML · Wave · Patch)"]
```

### Deterministic Core (Zero-LLM Formal & Simulation Engine)

All root-cause proof, localization, and verification run in deterministic code—**never** by LLM guessing:

| Stage | Deterministic Modules | What It Computes |
|---|---|---|
| **IR & DFT Transforms** | `frontend_passes/`, `dft_transform_pipeline.py` | Normalizes netlist (`pyslang`), Liberty, STIL, ScanDEF & logs into 6-model Canonical IR; reduces OCC/EDT/SSN wrappers |
| **Admission Gate** | `preflight_gate.py`, `protocol_consistency_checker.py`, `sampling_semantics.py` | Verifies input & STIL/wave protocol consistency; halts contradictions at **L0 (`INPUT_INVALID`)** |
| **Localize & Slice** | `shift_divergence_locator.py`, `on_demand_wave_slicer.py`, `io/fst_wave_adapter.py` | Pinpoints first divergence (**L1**) and streams COI-bounded VCD/FST windows under resource budgets |
| **Formal Proof (`prove/`)** | `shift_pin_cone_sat.py`, `local_circuit_mbd.py`, `binary_capture_transition_mbd.py`, `dual_rail_capture_x_tracer.py`, `edt_compactor_maxsat.py`, `coi_dynamic_timing.py`, `iterative_fault_peeling.py` | Z3 Pin-Cone SAT, Model-Based Diagnosis, Dual-Rail X-tracing, EDT MaxSAT, and Liberty/SDF dynamic timing (**L2–L4**) |
| **Verify & Replay** | `evidence_verifier.py`, `evidence_grade.py`, `design_replay_engine.py` | Counterfactual SAT & uniqueness checks, monotonic L0–L5 grading, and real simulator replay (`orig → fix → restore`, **L5**) |

## Debug example

Every run opens a standalone report (`atpg_diagnosis_<tag>.html`) that works offline—showing the exact failure point, before/after waveforms, proof grade, and a ready-to-apply fix patch.

![DFTSkills ATPG Simulation Debug Web UI — Stateful OCC L5 Replay & RTL Patch](assets/dftskills-diagnosis-waveform.png)

## Quick start

Install (Python 3.9+, plus `iverilog` or your simulator on `PATH` for L5 replay):

```bash
pip install -e ".[dev]"
```

Point DFTSkills at your existing simulation files—no manual spec writing and no file copying. Your input directories stay strictly read-only.

### Option A — With a Coding Agent (Cursor / Claude Code / Antigravity)
Load the bundled Skill (`.agents/skills/SKILL.md`, or install via `specproof-install-agent-skill`) and describe where your files live:

> Debug `/scratch/sim_run_0428` (netlist in `/proj/pnr_out`, STIL in `/proj/dft/patterns`). Keep inputs read-only, verify to L5, and open the report.

### Option B — Direct CLI (`dftskills debug`)
Pass a single folder, multiple directories/files, or a short `dftskills.yaml`:

```bash
# 1. Single folder
python dftskills_cli.py debug ./run_0428_fail --verify-replay --open-ui

# 2. Files across multiple directories (no copying needed)
python dftskills_cli.py debug /proj/pnr_out /proj/dft/patterns /scratch/sim_run_0428/fail_p0.vcd /scratch/sim_run_0428/sim.flog --verify-replay --open-ui

# 3. Project config file (ideal for regression clusters & CI)
python dftskills_cli.py debug dftskills.yaml --open-ui
```

Minimal `dftskills.yaml`:

```yaml
inputs:
  - /proj/pnr_out/design.f
  - /proj/dft/patterns/
  - /scratch/sim_run_0428/
vcd: /scratch/sim_run_0428/fail_p0.vcd   # optional: pin if multiple VCDs exist
verify_replay: true
```

*(Add `--byom` in headless runs to let your own LLM adapt custom log formats; use `dftskills atpg-diagnose` for full low-level flags.)*

## Outputs & Evidence Grades

Each run writes three artifacts under `-o <out_dir>`:

| Output | What you get |
|---|---|
| **`atpg_diagnosis_<tag>.html`** | **Interactive Report**: root-cause verdict, before/after waveform viewer, downloadable `.patch` fix, and EDA commands (works offline) |
| **`atpg_diagnosis_<tag>.md`** | Clean Markdown summary for tickets and design reviews |
| **`atpg_diagnosis_<tag>.json`** | Structured report for CI gates and automated pipelines |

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

The production ATPG debug Skill lives directly under `.agents/skills/` (`SKILL.md`, `VERSION`, `scripts/`). Cursor / Claude Code / Antigravity load that directory directly (or install into customer workspaces via `specproof-install-agent-skill`).

## Repository layout

| Path | Contents |
|---|---|
| `engine/atpg/` | Diagnosis runtime, `debug_entrypoint.py`, and `report/html_report.py` Web UI |
| `frontend_passes/` | `pyslang` gate-level frontend, Liberty, STIL, ScanDEF, and log format adapters |
| `rules/` | Versioned declarative rules: cell semantics, fault models, dialects, compression, remediation |
| `specs/` | JSON schemas for scan specs, bundles, reports, and manifests |
| `benchmarks/` | ATPG benchmark suites and cross-IP OpenTitan onboarding flows |
| `scripts/` | Regression gate and declarative flow entry points |
| `blog/` | Technical blog posts on DFTSkills architecture and principles |
| `tests/` | Unit and integration tests |

Onboarding a new IP: `docs/ATPG_ONBOARDING_CHECKLIST.md`.

## Tests

```bash
python -m pytest -s
python scripts/regression_gate.py --quick
```

Tests that need large generated artifacts (`artifacts/`, OpenTitan gate dumps) skip when those artifacts are absent.

## Feedback & Community

- **Bug reports, false diagnoses & dialect requests**: Open a structured [GitHub Issue](https://github.com/zhenjun-avatar/DFTSkills/issues/new/choose). Please **never** upload proprietary netlists, STIL files, or raw waveforms—sanitized snippets or `evidence_grade` summaries are sufficient.
- **Questions, ideas & feature voting**: Join [GitHub Discussions](https://github.com/zhenjun-avatar/DFTSkills/discussions).
- **Private / NDA-sensitive cases**: Reach out to the maintainer at `liuzhenjun2002@outlook.com`.

## License

MIT
