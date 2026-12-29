# Case 21 — Open-Source Production Parity End-to-End Pack

Comprehensive end-to-end verification case covering all three phases of the open-source production-parity roadmap (`docs/OPEN_SOURCE_PRODUCTION_PARITY.md`) without requiring commercial EDA tools:

- **Phase 1 (Real Gate-Level Wrapping + L5 Replay Audit)**:
  - Wraps real OpenTitan `rv_timer` SKY130 gate-level netlist (`1,561` cells, `238` scan flops) with `DFTWeaver` (Bare + OCC + EDT masked-XOR + tail pipeline shells).
  - Verifies `PatternForge` algebraic round-trip, industrial STIL emission, and `Bug Arena` 7D Oracle (`7_L5_REPLAY_CLOSED_LOOP`).
- **Phase 2 (FST Waveforms + Industrial STIL + Dirty Data / Multi-Fault)**:
  - Native FST header validation, `DiagnosisBundle` `"fst"` loading, and FST TB generation (`$dumpfile("*.fst")`).
  - Industrial IEEE 1450.1 STIL (`SignalGroups`, multi-`WaveformTable`, `Procedures`, EDT `MacroDefs`, `\r<N>` RLE) round-trip parsed by `ATPGFormatAdapters`.
  - Dirty customer dump resilience (`$dumpoff` VCD truncation, partial signal drop, truncated noisy `.flog`) and concurrent multi-fault materialization.
- **Phase 3 (Self-Developed COI Dynamic Timing Engine + SDF/STA)**:
  - Live `ATPGController.run_atpg_diagnosis` runs proving dynamically sensitized `SETUP_HOLD` (HOLD) and `RECOVERY_REMOVAL` (RECOVERY) from IEEE 1497 `.sdf` + VCD transitions.
  - Dynamic sensitization filtering rejecting false static STA alarms when the data pin did not toggle.
  - Fail-closed `UNSUPPORTED_FEATURE` when timing logs are provided without SDF.

## Run

```powershell
python benchmarks/case21_open_source_production_parity/scripts/run_case21.py
python -m pytest tests/test_case21_open_source_production_parity.py -v
```
