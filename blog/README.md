# DFTSkills Technical Blog

This directory hosts technical deep-dives into **DFTSkills**—covering its formal principles, deterministic diagnosis primitives, engineering architecture, and verification contracts. It is organized as a **modular series with structured metadata and a standard template**, making it easy to add new articles or integrate with static site generators (such as VitePress, Docusaurus, or MkDocs).

## Series & Post Index

| # | Article | Topic | Status |
|---:|---|---|---|
| 01 | [DFTSkills Core Principles: From Waveform Symptoms to Provable ATPG Root-Cause Diagnosis](01-dftskills-architecture-and-principles.md) | Overall architecture, 6-Model IR, deterministic proof primitives, L0–L5 evidence grades, and Agent boundaries | Published |
| 02 | Declarative Frontend & 6-Model Canonical IR (Upcoming) | Netlist / Liberty / STIL / ScanDEF adapters and composable DFT boundary transforms | Planned |
| 03 | Formal Proof Primitives & Counterfactual Verification (Upcoming) | Pin-Cone SAT, Local Circuit MBD, Dual-Rail X-Tracing, and EDT MaxSAT | Planned |
| 04 | L0–L5 Evidence Grades & Design Replay Closure (Upcoming) | Why "divergence located ≠ root cause proven" and how L5 replay closes the loop | Planned |
| 05 | On-Demand Waveform Slicing & COI Dynamic Timing Diagnosis (Upcoming) | Streaming FST/VCD slicing, resource-budget degradation, and STA/SDF timing diagnosis | Planned |

## Directory Layout

```text
blog/
├── README.md                                  # Blog index and contribution guide
├── posts.json                                 # Structured post manifest for tooling/SSGs
├── templates/
│   └── post-template.md                       # Standard template for new posts
└── 01-dftskills-architecture-and-principles.md
```

## How to Add a New Post

1. Copy [post-template.md](templates/post-template.md) to `blog/<NN>-<slug>.md` using a two-digit sequence number.
2. Keep the YAML frontmatter (`id`, `title`, `series`, `tags`, `order`, `status`, `date`).
3. Reference real repository paths, symbols, and verified behavior rather than abstract claims.
4. Update [posts.json](posts.json) and the index table above, setting `status` to `published`.
