# M1 minimal ATPG fixture (versioned, machine-local-artifact free)

Synthetic tiny scan design for CI smoke: policy load, bundle schema, provenance,
admission validation, wave_intake / artifact_writer unit paths.
Not a substitute for Case16 / Cross-IP / Case20 production packs.

| File | Role |
|---|---|
| `bundle.json` | Example diagnosis input bundle (paths relative to this dir) |
| `rtl/tiny_scan.v` | 2-cell scan stub (structural only; not a full sim golden) |
| `sim/empty.vcd` | Minimal VCD header for path-existence / wave intake |
| `good_spec.json` | Correct protocol signals → `INPUT_VALIDATED` |
| `broken_spec.json` | Wrong protocol names → `INPUT_INCONSISTENT` (portable Phase-6 core) |

Full diagnose E2E of this stub is **not** required to pass M1 smoke tests.
