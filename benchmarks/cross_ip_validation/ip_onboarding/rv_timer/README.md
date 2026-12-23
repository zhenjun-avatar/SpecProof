# rv_timer onboarding

Stress focus: **wide counters + compare logic (64-bit mtime / mtimecmp), single clock**

1. RTL comes from `lowrisc:ip:rv_timer` via `rv_timer_synth.core` (Earl Grey constants, `prim_generic`).
2. Gate 01–05 (Linux/WSL): `IP=rv_timer bash ../../scripts/run_ip_gate_through_u0.sh`.
3. Declared S4: `python scripts/run_xip_declared_flow.py --ip rv_timer`.
4. Gate artifacts land in `artifacts/cross_ip_rv_timer_out/dft/`.

See `docs/ATPG_ONBOARDING_CHECKLIST.md`.
