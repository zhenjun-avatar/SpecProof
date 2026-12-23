# Case 20 — Production Scan Debug Pack (OpenTitan `sram_ctrl`)

Skill-driven production-like ATPG sim-debug case:

- **DUT**: real Cross-IP gate DFT of OpenTitan `sram_ctrl` (`artifacts/cross_ip_sram_ctrl_out`)
- **Workflow**: Skill sections B/C/D — validate Spec → diagnose multi-class dumps → Phase 11 grade check
- **No** IP pin hardcoding; scenarios reuse declared/blind VCDs via `sim_vcd` / `sim_flog`
- **S4 option A**: `p0_clean` + `p4_tail_stuck` count toward contract bar; other faults are production stress (`counts_toward_s4=false`)

## Run

```text
python benchmarks/case20_production_scan_debug/scripts/run_case20.py
python -m pytest tests/test_case20_production_scan_debug.py -q
```

Requires prior Cross-IP sram gate + declared sims (see `docs/ATPG_ONBOARDING_CHECKLIST.md`). Optional liberty: Case16 SKY130 `.lib` or `TRACEPROOF_SKY130_LIB`.
