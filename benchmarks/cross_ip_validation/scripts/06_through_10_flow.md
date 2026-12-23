# Cross-IP flow steps 06–10 (declared; no pin hardcoding)

Companion to `docs/ATPG_M3_M4_FLOW_GAP_ROOT_CAUSE.md` (S4 option A).

| Step | Script | Status |
| :--- | :--- | :--- |
| 01–05 | `run_ip_gate_through_u0.sh` | **live** |
| 06 pattern | TBD — Quaigh + U0 same pattern source | scaffold |
| 07 capture TB | `gen_declared_scenario_tb.py` + `scenario_target_resolver` | **live** (gen) |
| 08 scenarios | `08_sim_declared_scenarios.py` (`--run-sim` needs WSL/iverilog) | **live** (gen); sim optional |
| 09 diagnose | `09_diagnose_declared_scenarios.py` | **live** |
| 10 contracts | `10_refresh_contracts.py` | **live** |

## Target resolution (fail-closed)

`engine/atpg/scenario_target_resolver.py`:

| `target_rule.kind` | Source |
| :--- | :--- |
| `KNOWN_X_SOURCE` | Spec / Inventory `known_x_sources` (must be primary input) |
| `CHAIN_CELL` | Spec/chain cells via `select`: HEAD / MID / TAIL / INDEX |
| `NONE` | Healthy scenario |

No pin-name preference tables. UART U3 resolves `cio_rx_i` from Spec; U4 resolves `_4890_` via **TAIL**.

## UART gold path

```bash
# Generate declared TBs (Windows OK) — writes tb_declared_*.sv (does not clobber Case16 goldens)
python benchmarks/cross_ip_validation/scripts/08_sim_declared_scenarios.py \
  --artifact-root artifacts/case16_opentitan_uart_atpg_out \
  --manifest benchmarks/case16_opentitan_uart_atpg/scenario_manifest.json \
  --top uart

# Optional WSL re-sim of declared scenarios:
#   ... --sky130-prim $SKY130_PRIM --sky130-v $SKY130_V --run-sim

# Diagnose existing Case16 sim/ VCDs (or declared_* after re-sim):
python benchmarks/cross_ip_validation/scripts/09_diagnose_declared_scenarios.py \
  --artifact-root artifacts/case16_opentitan_uart_atpg_out \
  --manifest benchmarks/case16_opentitan_uart_atpg/scenario_manifest.json \
  --liberty artifacts/case16_opentitan_uart_atpg_out/sky130_fd_sc_hd__tt_025C_1v80.lib \
  --stil artifacts/case16_opentitan_uart_atpg_out/dft/uart_scan.spf \
  --scandef artifacts/case16_opentitan_uart_atpg_out/dft/uart_scan.scandef

python benchmarks/cross_ip_validation/scripts/10_refresh_contracts.py --targets uart
```

## Cross-IP next

1. Inventory + Preflight regenerated for spi_host / i2c → **gate_bar PASS** (2026-12-17).
2. Onboarding `scenario_manifest.json` skeletons exist with `counts_toward_s4: false`.
3. Enable S4 only after: populate `known_x` (for U3) or run U4 TAIL via 08→09, then flip `counts_toward_s4: true`.
