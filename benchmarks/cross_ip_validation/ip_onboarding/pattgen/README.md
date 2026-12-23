# pattgen onboarding

Stress focus: **dual-channel pattern generator — clock dividers, pattern shift registers, repeat counters driving output pins (single clock)**

1. RTL listed in `pattgen_synth.core` (Earl Grey constants, `prim_generic`).
2. Gate 01–05 (Linux/WSL): `IP=pattgen bash ../../scripts/run_ip_gate_through_u0.sh`.
3. Declared S4: `python scripts/run_xip_declared_flow.py --ip pattgen`.
4. Gate artifacts land in `artifacts/cross_ip_pattgen_out/dft/`.

See `docs/ATPG_ONBOARDING_CHECKLIST.md`.
