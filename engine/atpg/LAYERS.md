# ATPG runtime layers (M1)

Logical layering for diagnosis. Modules remain importable at `engine.atpg.*`;
facade packages under each layer re-export the same symbols for clarity.

| Layer | Package | Responsibility | Primary modules |
|---|---|---|---|
| io | `engine.atpg.io` | Waveform / simulator adapters, diagnosis input bundle | `simulator_adapters`, `io.diagnosis_bundle` |
| ir | `engine.atpg.ir` | Topology extract / format adapters (via frontend) | `scan_topology_extractor` |
| admission | `engine.atpg.admission` | Preflight, input/protocol consistency, L1 screen | `preflight_gate`, `input_consistency_checker`, `protocol_consistency_checker`, `l1_screen` |
| localize | `engine.atpg.localize` | Divergence, COI/window slice, coordinates | `shift_divergence_locator`, `on_demand_wave_slicer`, `localize.wave_intake`, `compare_coordinate_mapper` |
| prove | `engine.atpg.prove` | SAT / MaxSAT primitives | `shift_pin_cone_sat`, `local_circuit_mbd`, `dual_rail_capture_x_tracer`, `edt_compactor_maxsat`, `partitioned_sat` |
| grade | `engine.atpg.grade` | Layer-6 verifier + Phase 11 grades | `evidence_verifier`, `evidence_grade`, `failure_explanation_coverage` |
| replay | `engine.atpg.replay` | Design replay / healthy-value resolve | `design_replay_engine`, `replay_healthy_value_resolver` |
| report | `engine.atpg.report` | Provenance, remediation advice, multi-fault report fields | `runtime_provenance`, `report.artifact_writer`, `alternative_evidence_advisor`, `multi_fault_diagnosis` |

Orchestration: `atpg_controller.ATPGController` (pipeline over the layers; Step 1.5 → `localize.wave_intake`, finalize write → `report.artifact_writer`).

Qualification (not runtime): `qualification/` — acceptance contracts, scenario target resolve, Cross-IP / Case20.
