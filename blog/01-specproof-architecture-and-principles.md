---
id: 01-specproof-architecture-and-principles
title: "SpecProof Core Principles: From Waveform Symptoms to Provable ATPG Root-Cause Diagnosis"
series: architecture
tags: [ATPG, Formal-Verification, SAT, MBD, Evidence-Grade]
order: 1
status: published
date: 2026-12-28
---

# SpecProof Core Principles: From Waveform Symptoms to Provable ATPG Root-Cause Diagnosis

> **Summary**: In gate-level DFT/ATPG simulation debug, the hardest challenge is rarely finding *where* a mismatch first appears—it is **proving which single causal mechanism actually explains all observed failures**. This post breaks down **SpecProof**'s core principles: **declarative Spec contracts**, a **6-Model Canonical IR**, **deterministic formal proof primitives**, and a **monotonic L0–L5 evidence grading system** that turns heuristic guesswork into verifiable root-cause proof.

---

## 1. Why Traditional ATPG Debug Confuses Localization with Root Cause

In a typical ATPG simulation failure, the inputs span gate-level netlists (Verilog/SystemVerilog), cell libraries (Liberty), pattern protocols (STIL / ScanDEF), waveforms (VCD / FST), and simulator fail logs.

Ad-hoc scripts and unconstrained LLM-based debugging struggle with three fundamental issues:

1. **Symptom propagation makes the first failing site misleading**: Scan chains are tightly coupled during shift. A `SE` (scan-enable) drop, clock-gating glitch, or async reset pulse at an upstream cell propagates across dozens of shift cycles and into EDT compactors. Finding the first failing scan cell/cycle only locates the **divergence**—it does not prove the **fault mechanism**.
2. **A local anomaly is not a unique global explanation**: Even if a scan cell deviates from its healthy model, is it the root cause or a downstream victim of a shared control signal? Without counterfactual checks, competing hypotheses remain unresolved.
3. **Tool dialects and DFT wrappers vary widely**: Fail-log formats, STIL timing semantics, on-chip clock controllers (OCC), embedded compression (EDT), and streaming scan networks (SSN) differ across flows, breaking hardcoded heuristics.

SpecProof addresses all three by separating **declarative adaptation** from **formal causal proof**, and enforcing **strict evidence grading**.

---

## 2. Core Design Philosophy & Reliability Contract

SpecProof enforces a strict reliability contract (see [atpg_controller.py](../engine/atpg/atpg_controller.py)):

1. **Localization ≠ Root Cause**: When `ShiftDivergenceLocator` locates the first mismatch, the initial status is `DIVERGENCE_LOCATED` (L1)—**never** prematurely `DIAGNOSED_ROOT_CAUSE`.
2. **Proof before conclusion**: The status advances only as formal primitives (SAT / MaxSAT / MBD / Dual-Rail X-Tracer) and Layer-6 `EvidenceVerifier` verify causal sufficiency, counterfactual behavior, and uniqueness. Only real design replay (`DesignReplayEngine`) promotes the report to `DIAGNOSED_ROOT_CAUSE` (L5).
3. **Evidence grades can only be lowered, never raised**: Missing signals, budget limits, or inconsistent inputs force a downgrade or a targeted recapture recommendation. An LLM or Agent can orchestrate the workflow, but **can never raise `evidence_grade`**.

---

## 3. Layered Runtime Architecture

SpecProof's diagnosis runtime (`engine/atpg/`) is organized into 8 logical layers (see [LAYERS.md](../engine/atpg/LAYERS.md)), orchestrated by `ATPGController`:

```mermaid
flowchart LR
    A["1. io & ir<br/>Format Adapters / Topology"] --> B["2. admission<br/>Preflight & Protocol Check"]
    B --> C["3. localize<br/>Divergence & Wave Slicing"]
    C --> D["4. prove<br/>SAT / MaxSAT / MBD / X-Tracer"]
    D --> E["5. grade<br/>EvidenceVerifier & L0-L5"]
    E --> F["6. replay & report<br/>Design Replay & Report"]
    E -. "Missing Evidence / Budget Limit" .-> G["Recapture Signal List<br/>or Grade Downgrade"]
```

| Layer | Package | Responsibility | Primary Modules |
|---|---|---|---|
| **io** | `engine.atpg.io` | VCD/FST waveform reading, simulator adapters, input bundles | `simulator_adapters.py`, `fst_wave_adapter.py`, `diagnosis_bundle.py` |
| **ir** | `engine.atpg.ir` | Scan topology extraction from netlist, STIL, ScanDEF, Liberty | `scan_topology_extractor.py`, `frontend_passes/` |
| **admission** | `engine.atpg.admission` | Preflight gate, input consistency, STIL/waveform protocol checks | `preflight_gate.py`, `input_consistency_checker.py`, `protocol_consistency_checker.py` |
| **localize** | `engine.atpg.localize` | First divergence, STIL-to-wave coordinate mapping, window slicing | `shift_divergence_locator.py`, `on_demand_wave_slicer.py`, `compare_coordinate_mapper.py` |
| **prove** | `engine.atpg.prove` | Deterministic formal solvers (SAT / MaxSAT / MBD / X-propagation / timing) | `shift_pin_cone_sat.py`, `local_circuit_mbd.py`, `dual_rail_capture_x_tracer.py`, `edt_compactor_maxsat.py`, `coi_dynamic_timing.py` |
| **grade** | `engine.atpg.grade` | Layer-6 counterfactual verifier and L0–L5 evidence grading | `evidence_verifier.py`, `evidence_grade.py`, `failure_explanation_coverage.py` |
| **replay** | `engine.atpg.replay` | Real design simulation replay with fault fix/restore verification | `design_replay_engine.py`, `replay_healthy_value_resolver.py` |
| **report** | `engine.atpg.report` | Repro commands, remediation advice, multi-fault reports | `artifact_writer.py`, `multi_fault_diagnosis.py`, `runtime_provenance.py` |

---

## 4. Four Key Technical Pillars

### 4.1 Declarative Frontend & 6-Model Canonical IR

To decouple formal diagnosis from EDA tool dialects, `frontend_passes/` and `rules/` normalize all inputs into a **6-Model Canonical IR** (defined in [canonical_atpg_ir.py](../frontend_passes/canonical_atpg_ir.py)):

1. **`DesignIR`**: Gate-level netlist connectivity and cell logic/timing semantics (compiled with Liberty).
2. **`ScanIR`**: Scan chain ordering, cell pins (`SI`/`SE`/`CLK`/`RST`), and inversion polarities.
3. **`ProtocolIR`**: Phase semantics extracted from STIL / test procedures (shift, capture, load/unload boundaries).
4. **`TimelineIR`**: Simulation timeline, sampling semantics (`sampling_semantics.py`), and STIL compare coordinates.
5. **`ObservationIR`**: On-demand sliced waveform windows and fail-log expected-vs-actual mismatches.
6. **`EvidenceIR`**: Solver assertions, counterfactual verification outcomes, and final evidence grades.

On top of this IR, [dft_transform_pipeline.py](../engine/atpg/dft_transform_pipeline.py) provides **composable DFT boundary transforms**: OCC, EDT compression, and SSN pipelines are reduced mathematically to canonical scan diagnosis before hitting the `prove` layer.

### 4.2 Admission Gate & On-Demand Waveform Slicing

Full gate-level waveforms can be gigabytes in size. SpecProof avoids brute-force loading through two mechanisms:

- **Admission Gate**: `InputConsistencyChecker` and `ProtocolConsistencyChecker` validate netlist, STIL, fail-log, and waveform consistency upfront. Contradictory inputs (e.g., chain-length mismatch or sampling-edge conflict) halt at **L0 (`INPUT_INVALID`)** rather than guessing.
- **On-Demand Slicing**: `OnDemandWaveSlicer` first locates the divergence cycle using lightweight signals, then streams/slices only the Cone-of-Influence (COI) window around the divergence (supporting both VCD and FST) under `ResourceBudgetMonitor`. If required signals are missing from the dump, it degrades cleanly and outputs a concrete recapture list.

### 4.3 Deterministic Formal Proof Primitives (`engine/atpg/prove/`)

Once the divergence window is sliced, SpecProof invokes composable formal primitives:

- **Pin-Cone SAT (`shift_pin_cone_sat.py`)**: Models the fanin cones of clock, reset, and scan-enable pins around the failing shift cell to distinguish upstream control glitches from internal cell faults.
- **Local Circuit MBD (`local_circuit_mbd.py` / `binary_capture_transition_mbd.py`)**: Model-Based Diagnosis introducing health/fault assumptions over local logic to find minimal fault sets that explain all observed mismatches.
- **Dual-Rail Capture-X Tracer (`dual_rail_capture_x_tracer.py`)**: Uses dual-rail encoding to trace unknown (`X`) states in capture mode back to their exact source (e.g., uninitialized registers, CDC, or bus contention).
- **EDT Compactor MaxSAT (`edt_compactor_maxsat.py`)**: Solves over XOR/compactor observation channels to pinpoint which internal scan chain and cell caused compressed-output mismatches.
- **COI Dynamic Timing (`coi_dynamic_timing.py`)**: Combines Liberty/SDF timing with dynamic waveforms to catch setup/hold or clock-skew induced capture failures.

### 4.4 Layer-6 Counterfactual Verification & L0–L5 Evidence Grades

SpecProof splits diagnostic confidence into six explicit grades ([evidence_grade.py](../engine/atpg/evidence_grade.py)):

| Level | Grade | Meaning | Report Status |
|---:|---|---|---|
| **L0** | `INPUT_INVALID` | Inputs inconsistent or key assumptions missing | `INPUT_INVALID` |
| **L1** | `DIVERGENCE_LOCATED` | First failing scan cell / cycle localized | `DIVERGENCE_LOCATED` |
| **L2** | `COMPONENT_VIOLATION_PROVEN` | Component proven to violate its healthy model | `COMPONENT_VIOLATION_PROVEN` |
| **L3** | `LOCAL_CAUSE_PROVEN` | Local causal relation proven (may still be non-unique) | `LOCAL_CAUSE_PROVEN` |
| **L4** | `FAILURE_SET_EXPLAINED` | All target failures explained by a unique mechanism | `FAILURE_SET_EXPLAINED` |
| **L5** | `VERIFIED_BY_REPLAY` | Confirmed via real design simulation replay | `DIAGNOSED_ROOT_CAUSE` |

Alongside the grade, reports emit independent diagnostic dimensions—`root_cause_unique`, `mechanism_confidence`, `explanation_coverage`, `model_completeness`, and `replay_effectiveness`—so no single scalar hides remaining uncertainty.

---

## 5. Clean Boundary with AI Agents

SpecProof ships an Agent Skill (`.agents/skills/specproof-atpg-debug/`) that enforces a strict separation of duties:

- **What the Agent does**: Discovers netlist/waveform/STIL/Liberty files, checks fail-log dialects, builds the diagnosis bundle, invokes SpecProof kernel tools, and explains results or recapture requests to the user.
- **What the Agent cannot do**: Bypass admission checks, modify customer design files, or **override/raise `evidence_grade`**. Every root-cause claim must come from the deterministic engine and replay verification.

---

## 6. Planned Series

This blog is structured to grow with the codebase (see [posts.json](posts.json)):

1. **02 - Declarative Frontend & 6-Model Canonical IR** (`frontend_passes/` & `dft_transform_pipeline.py`)
2. **03 - Formal Proof Primitives & Counterfactual Verification** (`engine/atpg/prove/` & `evidence_verifier.py`)
3. **04 - L0–L5 Evidence Grades & Design Replay Closure** (`evidence_grade.py` & `design_replay_engine.py`)
4. **05 - On-Demand Waveform Slicing & COI Dynamic Timing Diagnosis** (`on_demand_wave_slicer.py`, `fst_wave_adapter.py` & `coi_dynamic_timing.py`)
