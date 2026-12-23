# TraceProof ATPG Onboarding Checklist

Follow this checklist when onboarding a new RTL design or OpenTitan IP into ATPG sim-debug. Goal: repeatable, cross-platform, and independent of ad-hoc `artifacts/_*.sh` scripts.

---

## 0. Environment (one-time)

| Item | Requirement |
|---|---|
| Python | ≥3.10 |
| Install | `pip install -e ".[dev]"` (root `pyproject.toml`), or at least `pip install z3-solver pytest` |
| Delivery build | `python scripts/build_delivery.py` (prints version / ruleset hash); `--wheel` builds a wheel; container: `Dockerfile.atpg` |
| `PYTHONPATH` | Repository root (usually unnecessary after `pip install -e .`) |
| Diagnosis regression | `python scripts/regression_gate.py` (**no WSL required**) |
| Simulation / synthesis | iverilog / yosys / OpenROAD / SKY130: **Linux or WSL** (gates 01–05 only) |

Environment template: copy
`benchmarks/cross_ip_validation/scripts/traceproof_env.example.json` → `traceproof_env.json` and fill in local `SKY130_*` / `OT_ROOT`.
**Do not** hardcode user paths into repository scripts.

---

## 1. New IP scaffold

```text
python benchmarks/cross_ip_validation/scripts/generate_ip_onboarding_scaffolds.py
```

Check:

- [ ] `benchmarks/cross_ip_validation/ip_onboarding/<ip>/README.md`
- [ ] `scenario_manifest.json` (S4 option A: declares expected diagnosis grades)
- [ ] Optional `blind_scenario_manifest.json` (`counts_toward_s4=false`)
- [ ] `matrix.json` / `acceptance_policy.json` contain a row for the IP

---

## 2. Gate path (Linux/WSL, 01–05)

Still uses the maintained bash scripts (requires FuseSoC / Yosys / OpenROAD / SKY130):

```bash
# Inside WSL: source xip_wsl_env.sh (machine-local), or export the same keys as example.json
export IP=sram_ctrl
bash benchmarks/cross_ip_validation/scripts/run_ip_gate_through_u0.sh
```

Check:

- [ ] `artifacts/cross_ip_<ip>_out/dft/` contains the netlist, `atpg_scan_spec.json`, and scandef
- [ ] `sim/u0_clean.log` contains `SCENARIO u0_clean ... mismatches=0`
- [ ] Preflight: `run_ip_preflight.sh` → `PREFLIGHT_PASS` (or a documented allowlist)

> Case16 UART reference: `benchmarks/case16_opentitan_uart_atpg/scripts/00_check_tools.sh` … `05_…`

---

## 3. Declarative S4 (08→09→10, cross-platform Python)

**Recommended entry point (replaces `run_declared_s4_flow.sh` / `artifacts/_*.sh`):**

```text
python scripts/run_xip_declared_flow.py --ip sram_ctrl --env-json benchmarks/cross_ip_validation/scripts/traceproof_env.json
```

Options:

```text
python scripts/run_xip_declared_flow.py --ip sram_ctrl --skip-sim          # regenerate TB / diagnosis only
python scripts/run_xip_declared_flow.py --ip sram_ctrl --blind             # blind-test manifest
```

Check:

- [ ] `scenarios/scenario_manifest.json` copied into the artifact directory
- [ ] `sim/declared_u0_clean.*` / `declared_u4_stuck_at.*` exist (gate U0 is not overwritten)
- [ ] `09` writes diagnosis output; `10_refresh_contracts` refreshes contracts
- [ ] `AcceptanceContractEvaluator`: `gate_bar=True`; `full_bar=True` once S4 scenarios are enabled

Rules:

- No IP-specific pin hardcoding in injections
- Fail-closed target resolution; blind tests do not count toward S4
- For large IP dumps use `scan_q_nets` / anchors to avoid full-DUT OOM

---

## 4. Regression gate

```text
python scripts/regression_gate.py
python scripts/regression_gate.py --quick    # skip 100k / 1M stress tests
```

Check:

- [ ] Exit code 0
- [ ] No unexplained FAIL (skips due to missing Case16 / iverilog artifacts are acceptable)

Matrix smoke test (optional):

```text
python benchmarks/cross_ip_validation/scripts/run_cross_ip_validation.py
```

---

## 5. Production multi-fault pack (Case 20) and CLI

Once the `sram_ctrl` gate and declared VCDs are available, run the Skill-aligned production case:

```text
python benchmarks/case20_production_scan_debug/scripts/run_case20.py
python -m pytest tests/test_case20_production_scan_debug.py -q
```

Single CLI run:

```text
python specproof_cli.py atpg-diagnose --help
# or, after pip install -e .:
specproof atpg-diagnose ...
```

---

## 6. Things not to depend on

| Avoid | Reason |
|---|---|
| `artifacts/**/_*.sh` | Session-local glue, not a release entry point |
| Committing `/mnt/c/Users/...` paths into scripts | Machine-bound; use `traceproof_env.json` instead |
| Using only bash `run_declared_s4_flow.sh` for CI | CI uses `regression_gate.py` + optional `run_xip_declared_flow.py --skip-sim` |

Keep: `01–05` bash scripts as **EDA prerequisites**, documented as "requires Linux/WSL".

---

## 7. Definition of done (new IP)

- [ ] Gate U0 + Preflight green
- [ ] Declared U0/U4 (or equivalent) diagnosis grades match the manifest
- [ ] `gate_bar` / (if claimed) `full_bar` backed by contract evidence
- [ ] `regression_gate.py` fully green
- [ ] IP README points to this checklist and the artifact paths

Internal onboarding Skill: `.cursor/skills/traceproof-atpg-onboard/SKILL.md`.
Customer dump diagnosis Skill: `.cursor/skills/specproof-atpg-debug/SKILL.md`.
