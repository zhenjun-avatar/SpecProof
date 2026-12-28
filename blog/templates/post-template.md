---
id: NN-short-slug
title: 文章标题
series: architecture | frontend-and-ir | formal-engine | verification | scalability
tags: [ATPG, SpecProof]
order: 0
status: draft
date: YYYY-MM-DD
---

# 文章标题

> **摘要**：用 2–3 句话说明本文要解决的核心问题、涉及的 SpecProof 模块以及读者将获得的结论。

## 1. 背景与痛点

描述该专题面对的真实工程或形式化问题，避免泛泛而谈。

## 2. 核心设计原理

- 阐述设计原则、不变量（Invariants）与权衡。
- 如有数据流或状态流转，使用 Mermaid 图表清晰表达。

## 3. 代码与架构映射

| 概念/步骤 | 对应模块 | 关键职责 |
|---|---|---|
| 示例组件 | `engine/atpg/...` | 简要说明 |

## 4. 边界、局限与可验证性

- 说明该机制在哪些前提下成立，缺失哪些证据时会降级（例如退化到 L2/L3 或触发 recapture）。
- 给出对应的单元测试或回归验证入口。

## 5. 延伸阅读

- 上一篇 / 下一篇链接
- 相关源码与 Schema 链接
