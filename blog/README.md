# SpecProof 技术博客

本目录用于沉淀 **SpecProof** 的核心原理、形式化诊断原语、工程实践与演进设计。目录采用**模块化系列结构 + 元数据索引 + 标准模板**，便于持续扩充新专题并直接对接静态站点生成器（如 VitePress / MkDocs / Docusaurus）。

## 系列规划与文章索引

| 序号 | 文章 | 主题 | 状态 |
|---:|---|---|---|
| 01 | [SpecProof 核心原理：从波形现象到可证明的 ATPG 根因诊断](01-specproof-architecture-and-principles.md) | 整体架构、6-Model IR、确定性证明原语、L0–L5 证据等级与 Agent 边界 | Published |
| 02 | 声明式前端与 6-Model Canonical IR（待发布） | Netlist / Liberty / STIL / ScanDEF 适配与可组合 DFT 边界变换 | Planned |
| 03 | 形式化证明原语与反事实验证（待发布） | Pin-Cone SAT、Local Circuit MBD、Dual-Rail X-Tracing 与 EDT MaxSAT | Planned |
| 04 | L0–L5 证据等级体系与真实设计回放闭环（待发布） | 为什么“定位到分歧 ≠ 证明根因”，以及 L5 Replay 闭环 | Planned |
| 05 | 大规模波形按需切片与 COI 动态时序诊断（待发布） | FST/VCD 流式切片、资源预算降级与 STA/SDF 时序诊断 | Planned |

## 目录结构

```text
blog/
├── README.md                                  # 博客总索引与扩展规范
├── posts.json                                 # 结构化文章清单（供站点/脚本索引）
├── templates/
│   └── post-template.md                       # 新增文章标准模板
└── 01-specproof-architecture-and-principles.md
```

## 如何扩展新文章

1. 复制 [post-template.md](templates/post-template.md) 到 `blog/<NN>-<slug>.md`（两位序号递增）。
2. 在文章顶部保留 YAML Frontmatter（`id`、`title`、`series`、`tags`、`order`、`status`、`date`）。
3. 在正文中引用仓库真实模块路径与已验证行为，避免脱离代码的抽象描述。
4. 同步更新 [posts.json](posts.json) 与本索引表，将状态置为 `published`。
