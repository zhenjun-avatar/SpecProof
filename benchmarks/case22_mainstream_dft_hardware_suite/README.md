# Case 22 — Mainstream DFT Hardware Full-Stack Suite (`DFTWeaver` + `PatternForge` + `Bug Arena` + `SpecProof`)

Comprehensive end-to-end verification case exercising **mainstream industrial DFT hardware architectures** across all four engines in the repository:

- **Engine 1 (`DFTWeaver`)**: Weaves mainstream DFT hardware shells around multi-chain scan cores:
  - Dual-Clock + Integrated Clock Gating (`ICG`) test-enable bypass + cross-domain lockup latches + `CONTROL_0` test points
  - On-Chip Clock Controller (`OCC`) fast/slow capture burst mux
  - Siemens Tessent `EDT` Masked-XOR Spatial Compactor + Head/Tail Retiming Pipelines
  - `IEEE 1500` Core Wrapper (`WIR` / `INTEST` / `BYPASS`)
  - Siemens `SSN` (Streaming Scan Network) Parallel TDM Packet Fabric + `SSH` nodes
  - `OPMISR` Temporal Signature Accumulator
- **Engine 2 (`PatternForge`)**: Generates ATPG test cubes, lifts waveforms through the composable DFT transform stack, emits IEEE 1450.1 STIL + WGL + Verilog testbenches, verifies Gate 1 (algebraic round-trip identity $T^{-1}(F(c,k)) = (c,k)$), ATPG fault coverage, and Gate 2 (`iverilog`/`vvp` U0 golden simulation with `0` mismatches).
- **Engine 3 (`Bug Arena`)**: Materializes strictly isolated black-box `dump/` and sealed `truth/` folders across mainstream DFT hardware faults (including Two-Pass Pass-1 → Pass-2 boundary recapture), and audits every diagnosis with the 7D `OracleComparator`.
- **Engine 4 (`SpecProof`)**: Executes live `ATPGController.run_atpg_diagnosis` strictly from `dump/bundle.json` (plus U0 golden verification) and validates evidence grades, fault classes, transform-stack coordinate projection, and Pass-2 recapture promotion.

## Scenarios

| # | Scenario ID | Mainstream DFT Hardware | Flow |
|---:|---|---|---|
| 1 | `c22_dft_pf_u0_soc_ssn_occ_edt_pipe` | SoC Stack: SSN + OCC + EDT Masked-XOR + Head/Tail Pipe | `DFTWeaver` → `PatternForge` (U0) → `SpecProof` |
| 2 | `c22_dft_pf_u0_opmisr_temporal_comp` | OPMISR Temporal Signature Compactor + Tail Pipe | `DFTWeaver` → `PatternForge` (U0) → `SpecProof` |
| 3 | `c22_arena_dual_clk_icg_missing_te` | Dual-Clock + ICG + Lockup (`ICG_MISSING_TE`) | `DFTWeaver` → `PatternForge` → `Bug Arena` → `SpecProof` |
| 4 | `c22_arena_edt_pipe_xor_tap_stuck` | Tessent EDT + Tail Pipe (`EDT_XOR_TAP_STUCK`) | `DFTWeaver` → `PatternForge` → `Bug Arena` → `SpecProof` |
| 5 | `c22_arena_occ_edt_pulse_truncation_recapture` | OCC + EDT + Pipe (`OCC_PULSE_TRUNCATION`, Pass-1→Pass-2) | `DFTWeaver` → `PatternForge` → `Bug Arena` → `SpecProof` |
| 6 | `c22_arena_ieee1500_wrapper_bypass_stuck` | IEEE 1500 Core Wrapper (`WRAPPER_1500_BYPASS_STUCK`) | `DFTWeaver` → `PatternForge` → `Bug Arena` → `SpecProof` |
| 7 | `c22_arena_ssn_edt_occ_packet_drop` | Siemens SSN + OCC + EDT + Pipe (`SSN_PACKET_VALID_DROP`) | `DFTWeaver` → `PatternForge` → `Bug Arena` → `SpecProof` |
| 8 | `c22_arena_opmisr_temporal_signature_fault` | OPMISR Temporal Compactor + Pipe (`SCAN_CELL_STUCK_AT`) | `DFTWeaver` → `PatternForge` → `Bug Arena` → `SpecProof` |

## Run

```powershell
python benchmarks/case22_mainstream_dft_hardware_suite/scripts/run_case22.py
python -m pytest tests/test_case22_mainstream_dft_hardware_suite.py -v
```
