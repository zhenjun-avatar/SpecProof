---
name: dftskills-atpg-debug
description: Customer ATPG scan sim-debug. Diagnose shift-broken, capture-X, and EDT compression failures from a read-only input bundle using the DFTSkills engine and evidence grades. Does not generate testbenches or modify customer design files.
---

# DFTSkills ATPG Debug Skill

**Read-only diagnosis.** Do **not** generate testbenches, force signals, or write into the customer's design tree except under the requested `-o` output directory.

## Quick Start (Zero-Copy Input)

Users can pass a single `<dump_dir>`, **multiple scattered directories / concrete files** (zero-copy read-only), or a lightweight `dftskills.yaml` manifest (minimum: netlist `.v`/`.f` + waveform `.vcd`/`.fst` + failure log `.flog`/`sim.log`; optional `.spf`/`.scandef`/`.tcd`/`.sdf`/`tb_*.sv` are auto-discovered by content header):

- **Interactive Host-Agent (this Skill)**: Run `F1` content discovery across all provided paths, auto-extract & validate spec (`F2`, with CEGAR self-correction if wild dialects or non-standard nets appear), run `ATPGController` / `dftskills debug <path...>`, and deliver the **Web UI HTML report (`atpg_diagnosis_<tag>.html`) + 3-line verdict + RTL `.patch` diff**. Only ask the user if required inputs are missing or genuinely ambiguous.
- **Headless / BYOM CLI**: `dftskills debug <dir_or_file...> [--byom] [--verify-replay] [--open-ui]` or `dftskills debug dftskills.yaml [--open-ui]`.

**Docs:** `$SPECPROOF_HOME/docs/INSTALL.md`

**Runtime:** The Agent session must run on the Linux host where DFTSkills is loaded. Use `source $SPECPROOF_HOME/setup.sh` or `module load dftskills/<ver>`, then call only the installed commands below.

Headless hosts without an interactive Agent may run `dftskills agent-run --dump-dir <dump> -o <work_dir>`. That command is a deterministic FSM with optional BYOM JSON slots; it is not a substitute for evidence-grade interpretation in this Skill.

**Engine pin:** This Skill requires the DFTSkills version in `SKILL_INSTALL.json` / `VERSION`. That version must match `$SPECPROOF_HOME/VERSION`. After an engine upgrade, reinstall the Skill.

Required commands (`dftskills` / legacy `specproof-*` aliases):

- `dftskills` (`debug`, `atpg-diagnose`, `agent-run`)
- `specproof-sample-dialect`
- `specproof-inspect-netlist`
- `specproof-validate-specs`
- `specproof-install-agent-skill`

Workspace pin check, before Step 0A:

```bash
specproof-install-agent-skill --check --workspace <customer_workspace>
```

If the check fails, stop diagnosis and reinstall:

```bash
specproof-install-agent-skill --workspace <customer_workspace>
```

Install check:

```bash
cd "$SPECPROOF_HOME/examples/minimal_smoke"
specproof atpg-diagnose --bundle bundle.json -o /tmp/tp_smoke_out --tag minimal_smoke
```

## Principle

The Agent proposes dialect mappings and hypotheses. The deterministic engine verifies them. Never fabricate hardware facts. Only evidence grade **L5** (`VERIFIED_BY_REPLAY`) maps report `status` to `DIAGNOSED_ROOT_CAUSE`.

| L | evidence_grade | typical status |
|---:|---|---|
| 0 | INPUT_INVALID | INPUT_INVALID |
| 1 | DIVERGENCE_LOCATED | DIVERGENCE_LOCATED |
| 2 | COMPONENT_VIOLATION_PROVEN | COMPONENT_VIOLATION_PROVEN |
| 3 | LOCAL_CAUSE_PROVEN | LOCAL_CAUSE_PROVEN |
| 4 | FAILURE_SET_EXPLAINED | FAILURE_SET_EXPLAINED |
| 5 | VERIFIED_BY_REPLAY | DIAGNOSED_ROOT_CAUSE |

## Workflow

```markdown
Task Progress:
- [ ] Step 0A: Blind dump discovery — classify customer files by content, not filename
- [ ] Step 0B: Failure-log / TCD dialect sample and synthesis loop (must reach DIALECT_VERIFIED)
- [ ] Step 1: Multi-source topology and protocol alignment (Netlist + STIL/SPF/TCD/ScanDEF → Spec)
- [ ] Step 2: Admission gate (IC1–IC5 + protocol consistency)
- [ ] Step 3: Write bundle.json and diagnose with --bundle
- [ ] Step 4: Interpret evidence_grade and provenance; advise recapture or fix
```

### Step 0A: Blind dump discovery (TetraMAX / Tessent / Modus / VCS / Xcelium)

Customer dumps rarely arrive pre-named as `atpg_scan_spec.json` or `fail.flog`. Inspect headers in the input directory and map each file to its canonical role:

| Canonical Role | Typical Vendor Artifacts / Header Signatures |
|---|---|
| `rtl` / `filelist` | Gate-level `.v` / `.vg` / `.sv` or `-f` filelist |
| `liberty` | Foundry `.lib` (`library (...)`, `cell (...)`, `ff (...)`, `test_scan_in`) |
| `stil` | Synopsys TetraMAX `.spf` / `.stil` or Tessent `.stil` (`STIL 1.0`, `Signals`, `ScanStructures`, `Procedures`, `Pattern`) |
| `scandef` | DEF 5.8 `SCANCHAINS` (`.scandef` / `.def`) |
| `tcd` | Siemens Tessent `.tcd` / scan cell table or TetraMAX `report_scan_cells` |
| `flog` | VCS / Xcelium / Questa simulation log or ATPG failure log (`.flog`, `.diag`, `.log` containing mismatch/miscompare lines) |
| `vcd` / `fsdb` | Simulation waveform (`.vcd` or `.fsdb`) |
| `tb_hierarchy_prefix` | DUT instance scope from VCD `$scope` header (e.g. `top_tb.u_soc.u_core` instead of assuming `/tb/dut`) |

### Step 0B: Dialect sample and synthesis loop

```bash
specproof-sample-dialect \
  --flog <sim_or_fail.log> \
  --scan-spec <optional_spec.json>
```

If `status == "DIALECT_NEEDS_REFINEMENT"`:
1. Inspect `suspicious_sample_lines` and `sampled_lines` from the JSON output.
2. Write a declarative dialect profile under `<work_dir>/custom_dialect.json` (never edit customer files):
   ```json
   {
     "profiles": [
       {
         "profile_id": "customer_vcs_tmax_flog",
         "vendor_family": "Synopsys_TMAX_DFTMAX",
         "record_type": "scan_mismatch",
         "coordinate_type": "PATTERN_SHIFT",
         "cycle_index_base": 0,
         "line_regex": "...named groups: (?P<pattern_id>...) (?P<channel>...) (?P<shift_cycle>-?\\d+) (?P<expected>[01LHXZ]) (?P<simulated>[01LHXZ])..."
       }
     ]
   }
   ```
3. If the vendor log is multi-line or timestamp-indexed and cannot be matched by a single-line regex, write a normalized failure log `<work_dir>/intake/normalized.flog` plus `<work_dir>/intake/intake_provenance.json` (recording source SHA256 and line mapping).
4. Re-run `specproof-sample-dialect --flog ... --dialect-profile <work_dir>/custom_dialect.json --scan-spec <spec.json>` until `status == "DIALECT_VERIFIED"` (`matched_records > 0`, `unmatched_suspicious_lines == 0`, `out_of_range_records == 0`).

### Step 1: Multi-source topology and protocol alignment

1. Extract initial topology from netlist + optional STIL / ScanDEF / TCD / Liberty:
   ```bash
   specproof-inspect-netlist \
     --rtl <netlist.v> \
     --stil <optional.spf> \
     --scandef <optional.scandef> \
     --tcd <optional.tcd> \
     --liberty <optional.lib> \
     -o <work_dir>/atpg_scan_spec.json
   ```
2. Cross-check against vendor STIL (`Signals`, `SignalGroups`, `Procedures`, `MacroDefs`) or Tessent `.tcd`:
   - Verify `shift_clock`, `capture_clock`, `scan_enable_signal` (`scan_enable_active_val`), `test_mode_constraints`, `edt_configuration_cycles`, and `compression_network` channel mappings in `<work_dir>/atpg_scan_spec.json`.
   - For production designs with **OCC**, **EDT/DFTMAX retiming pipelines**, **IEEE 1500/1687**, or **SSN (Streaming Scan Network)**, populate declarative `clock_controllers`, `compression_network.head_pipeline_stages` / `tail_pipeline_stages`, `fabric_network`, or `dft_transform_stack` in `<work_dir>/atpg_scan_spec.json`. When Pass-1 waveform lacks internal sub-chain or OCC output nets, use `dft_boundary_transform_report.recommended_boundary_recapture_signals` to request a targeted Pass-2 COI slice.
   - Never fabricate scan cell order; chain topology must come from netlist `SI -> Q` tracing, `ScanDEF`, `STIL ScanStructures`, or `TCD`.

### Step 2: Deterministic admission gate (IC1–IC5)

```bash
specproof-validate-specs \
  --rtl <netlist.v> \
  --spec <work_dir>/atpg_scan_spec.json \
  --stil <optional.spf> \
  --scandef <optional.scandef> \
  --tcd <optional.tcd> \
  --flog <fail.flog> \
  --dialect-profile <optional_custom_dialect.json> \
  --vcd <fail.vcd> \
  --liberty <optional.lib>
```

- If `IC1`–`IC5` reports `INPUT_INCONSISTENT` (e.g. wrong clock/SE port name, unmapped flog channel, or 1-based vs 0-based shift cycle off-by-one), fix the declarative mapping in `<work_dir>/atpg_scan_spec.json` or `<work_dir>/custom_dialect.json` and re-run Step 2 until `status == "PASS"` (`INPUT_VALIDATED`).
- If only `.fsdb` is present and `fsdb2vcd` is unavailable, emit a targeted `fsdb2vcd` command using the discovered `tb_hierarchy_prefix` and requested signals (`REQUEST_RECAPTURE`).

### Step 3: Preferred diagnosis input bundle

Schema: `$SPECPROOF_HOME/specs/diagnosis_input_bundle.schema.json`

```bash
specproof atpg-diagnose \
  --bundle <work_dir/bundle.json> \
  -o <work_dir/out> \
  --tag customer_run
```

Bundle fields: `rtl`|`filelist`, `vcd`|`fsdb`, optional `scan_spec`, `stil`, `scandef`, `tcd`, `flog`, `liberty`, `dialect_profile`, `cell_semantics_profile`, `cell_semantics_catalog_path`, `tb_hierarchy_prefix`, `golden_vcd`, `tb` (design harness for `--verify-replay`; else `tb_<vcd_stem>.sv` beside the fail VCD), `source_hashes`.

### Equivalent explicit flags

```bash
specproof atpg-diagnose \
  --rtl <netlist.v> \
  --vcd <fail.vcd> \
  --scan-spec <atpg_scan_spec.json> \
  --stil <optional.spf> \
  --scandef <optional.scandef> \
  --tcd <optional.tcd> \
  --flog <fail.flog> \
  --dialect-profile <optional_dialect.json> \
  --liberty <optional.lib> \
  --mode auto \
  -o <work_dir/out>
```

## Interpret results

1. `specproof_provenance` (`engine_semver`, `ruleset_hash`, `runtime_policy_id`).
2. `evidence_grade` / `evidence_grade_level` / `production_summary`.
3. `schema_validation.ok` — required report fields present.
4. `diagnosis_state` / `diagnosis_convergence` / `diagnosis_exit_reason`.
5. If `budget_exceeded` / `INCONCLUSIVE` / `EXPLICIT_REFUSAL`, follow `suggested_recapture_signals`; do not invent a root cause.
6. Remediation only for claims supported by the grade.

## Step failure branches

| Step | Failure | Effect |
|---:|---|---|
| 0 | dialect unverified | FAIL_CLOSED — forbid grade promotion |
| 1 | unknown cell / missing semantics | FAIL_CLOSED DesignIR — localization only |
| 2 | protocol / reference / admission mismatch | keep localization; block L4/L5 |
| 3 | replay counterexample / no progress / budget | revoke L4/L5; converge LIMITED / REFUSAL / STALLED |
| 4 | claim beyond grade | report only grade-supported conclusions |

Normal convergence (any one is success): **verified root (L5)** · **limited diagnosis** · **explicit refusal + recapture**.

## Allowed and forbidden actions

Allowed: `SAMPLE_DIALECT`, `INSPECT_TOPOLOGY`, `VALIDATE_ADMISSION`, `RUN_DIAGNOSE`, `PROPOSE_HYPOTHESIS`, `EXCLUDE_HYPOTHESIS`, `REQUEST_RECAPTURE`, `REQUEST_REPLAY`, `EXPAND_WINDOW`, `EMIT_REPORT`, `STOP`.

Forbidden: `SET_EVIDENCE_GRADE`, `FORCE_ROOT_CAUSE`, `EDIT_EXPECTED_VECTORS`, `WIDEN_MASK`, `DELETE_INJECTION`, `PATCH_CORE_FOR_IP`, `REWRITE_PROTOCOL_TO_PASS`.

## Forbidden

- Generating a testbench, forcing signals, or modifying customer design files.
- Using internal lab scripts as the customer path.
- Running `python` / `python3` against files in this Skill directory, including any `scripts/*.py`.
- Claiming `DIAGNOSED_ROOT_CAUSE` below L5.
- Hardcoding customer pin names into the engine.
- Repeating the same inputs and hypotheses with no progress.
- Continuing after `specproof-install-agent-skill --check` fails or after `$SPECPROOF_HOME/VERSION` differs from the Skill pin.
