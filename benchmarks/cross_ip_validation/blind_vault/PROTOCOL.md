# Blind Historical Failure Vault Protocol

Plan reference: `docs/ATPG_PRODUCTION_NEXT_UPGRADE_PLAN.md:539-545`.

## Rules

1. Only DFT/DV-engineer-confirmed historical failures belong here.
2. Known fault-injection regressions (Case 16 U1–U5, Phase 5 toys) **do not** count as M7 PASS.
3. Each case has:
   - `public/` — netlist, patterns, VCD/flog, scan spec, manifest (no root-cause hints)
   - `answer.json` — sealed truth (fault location, type, fix). Not read by diagnose runners.
4. Workflow:
   1. Operator runs TraceProof diagnose on `public/` only.
   2. Freeze `diagnosis_report.json` hash.
   3. Unblind `answer.json` and score localization / grade / false-proven.
5. Scoring rejects any `DIAGNOSED_ROOT_CAUSE` / L5 without sealed replay evidence.

## Layout

```
blind_vault/
  PROTOCOL.md          # this file
  sealed/
    case_XXXX/
      public/          # inputs visible to the engine
      answer.json      # sealed truth
      freeze/          # frozen diagnoses (written after run)
```

Deposit cases by copying real project exports into `sealed/case_*/public/` and writing `answer.json` offline.
