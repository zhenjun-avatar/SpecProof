---
id: 01-specproof-architecture-and-principles
title: SpecProof 核心原理：从波形现象到可证明的 ATPG 根因诊断
series: architecture
tags: [ATPG, Formal-Verification, SAT, MBD, Evidence-Grade]
order: 1
status: published
date: 2026-12-28
---

# SpecProof 核心原理：从波形现象到可证明的 ATPG 根因诊断

> **摘要**：在芯片 DFT/ATPG 门级仿真调试中，工程师最痛苦的往往不是“找不到哪里出错”，而是**“现象很多、根因只有一个，却很难证明谁才是真正的因果源头”**。本文系统拆解 **SpecProof** 的核心设计原理：如何通过**声明式 Spec 契约**、**6-Model Canonical IR**、**确定性形式化证明原语**以及**只降不升的 L0–L5 证据等级体系**，将 ATPG 仿真失败调试从“经验猜测”升级为“可验证的形式化根因证明”。

---

## 1. 为什么传统 ATPG Debug 容易陷入“定位 ≠ 根因”的陷阱？

在典型的 ATPG（Automatic Test Pattern Generation）仿真失败场景中，输入通常包含门级网表（Verilog/SystemVerilog）、单元库（Liberty）、测试向量协议（STIL / ScanDEF）、仿真波形（VCD / FST）以及失败日志（Fail Log）。

传统人工或纯启发式脚本/LLM 调试面临三个本质难题：

1. **症状传播导致“先见者未必是因”**：扫描链（Scan Chain）在移位（Shift）阶段高度串行耦合。某一级扫描单元的 `SE` 跌落、时钟门控异常或异步复位毛刺，会在后续几十个周期传播到整条链甚至压缩器（EDT Compactor）输出端。仅靠“第一个报错的 Scan Cell / Cycle”只能说明**分歧位置（Divergence）**，不能说明**故障机理**。
2. **局部异常不等于全局唯一解释**：某个单元行为偏离健康模型，但它是根本原因，还是上游控制信号异常导致的连带反应？如果有多个候选故障点，是否存在反事实（Counterfactual）证据排除其他假设？
3. **工具方言与 DFT 边界复杂性**：不同 EDA 工具的 Fail Log 格式、STIL 时序语义、片上时钟控制（OCC）、扫描压缩（EDT）和流式扫描网络（SSN）差异巨大，硬编码规则极易失效。

SpecProof 的核心设计目标正是围绕这三点建立的：**把“协议/格式适配”声明式化，把“因果推断”形式化，把“结论可信度”等级化。**

---

## 2. 核心设计哲学与可靠性契约

SpecProof 遵循一条不可妥协的可靠性契约（见 [atpg_controller.py](../engine/atpg/atpg_controller.py)）：

1. **定位 ≠ 根因**：当定位器（`ShiftDivergenceLocator`）找到首个分歧点时，报告状态只能设为 `DIVERGENCE_LOCATED`（L1），**绝不提前宣称找到根因**。
2. **证明先于结论**：只有经过形式化求解原语（SAT / MaxSAT / MBD / Dual-Rail X-Tracer）与 Layer-6 `EvidenceVerifier` 完成反事实校验与唯一性检查，证据等级才能逐级晋升；只有通过真实设计回放（`DesignReplayEngine`）验证，状态才升级为 `DIAGNOSED_ROOT_CAUSE`（L5）。
3. **证据等级“只降不升”**：缺失关键信号或输入存在矛盾时，等级只能向下退化或建议补充抓取（Recapture）；LLM / Agent 只负责文件发现与流程编排，**永远无权抬高 `evidence_grade`**。

---

## 3. 分层架构：从输入准入到真实回放闭环

SpecProof 的诊断运行时（`engine/atpg/`）划分为 8 个清晰的逻辑分层（参见 [LAYERS.md](../engine/atpg/LAYERS.md)），并由 `ATPGController` 统一编排：

```mermaid
flowchart LR
    A["1. io & ir<br/>格式适配 / 拓扑提取"] --> B["2. admission<br/>Preflight & 协议一致性"]
    B --> C["3. localize<br/>分歧定位 & 按需波形切片"]
    C --> D["4. prove<br/>SAT / MaxSAT / MBD / X-Tracer"]
    D --> E["5. grade<br/>EvidenceVerifier & L0-L5"]
    E --> F["6. replay & report<br/>真实仿真回放 & 归因报告"]
    E -. "证据不足 / 预算超限" .-> G["Recapture 信号建议<br/>或降级输出"]
```

各层职责与核心模块映射如下：

| 运行时分层 | 包路径 | 核心职责 | 代表模块 |
|---|---|---|---|
| **io** | `engine.atpg.io` | 波形（VCD/FST）读取、仿真器适配与诊断输入包封装 | `simulator_adapters.py`、`fst_wave_adapter.py`、`diagnosis_bundle.py` |
| **ir** | `engine.atpg.ir` | 从网表、STIL、ScanDEF、Liberty 提取扫描拓扑 | `scan_topology_extractor.py`、`frontend_passes/` |
| **admission** | `engine.atpg.admission` | 预检门禁、输入自洽性与 STIL/波形协议一致性校验 | `preflight_gate.py`、`input_consistency_checker.py`、`protocol_consistency_checker.py` |
| **localize** | `engine.atpg.localize` | 首个分歧点定位、STIL/波形时间坐标映射与按需窗口切片 | `shift_divergence_locator.py`、`on_demand_wave_slicer.py`、`compare_coordinate_mapper.py` |
| **prove** | `engine.atpg.prove` | 确定性形式化证明原语（SAT / MaxSAT / MBD / X-传播 / 动态时序） | `shift_pin_cone_sat.py`、`local_circuit_mbd.py`、`dual_rail_capture_x_tracer.py`、`edt_compactor_maxsat.py`、`coi_dynamic_timing.py` |
| **grade** | `engine.atpg.grade` | Layer-6 反事实验证、独立维度评估与 L0–L5 证据分级 | `evidence_verifier.py`、`evidence_grade.py`、`failure_explanation_coverage.py` |
| **replay** | `engine.atpg.replay` | 注入修复或还原激励，在真实设计仿真中验证根因闭环 | `design_replay_engine.py`、`replay_healthy_value_resolver.py` |
| **report** | `engine.atpg.report` | 生成可复现命令、修复建议、多故障归因与结构化报告 | `artifact_writer.py`、`multi_fault_diagnosis.py`、`runtime_provenance.py` |

---

## 4. 四大核心技术原理

### 4.1 声明式前端与 6-Model Canonical IR

为了避免诊断内核与特定 EDA 工具或网表方言耦合，SpecProof 在 `frontend_passes/` 与 `rules/` 中将外部输入统一规约到 **6-Model Canonical IR**（定义于 [canonical_atpg_ir.py](../frontend_passes/canonical_atpg_ir.py)）：

1. **`DesignIR`**：门级网表连接关系、标准单元逻辑与时序语义（结合 Liberty 编译）。
2. **`ScanIR`**：扫描链结构、扫描单元顺序、多路控制引脚（SI/SE/CLK/RST）及反相极性。
3. **`ProtocolIR`**：来自 STIL / 测试程序的测试阶段语义（Shift、Capture、Load/Unload 边界）。
4. **`TimelineIR`**：仿真时间轴、采样语义（`sampling_semantics.py`）与 STIL Compare 坐标映射。
5. **`ObservationIR`**：按需切出的波形观测窗口与 Fail Log 中的实际/期望比对偏差。
6. **`EvidenceIR`**：各证明原语输出的因果断言、反事实检验结果与最终证据等级。

在此之上，[dft_transform_pipeline.py](../engine/atpg/dft_transform_pipeline.py) 提供了**可组合的 DFT 边界变换**：无论是 OCC（片上时钟控制）、EDT（嵌入式压缩/解压）还是 SSN（流式扫描网络），都会先被数学规约到标准的扫描链诊断问题，再交给统一的 `prove` 原语求解。

### 4.2 准入门禁与按需波形切片（Admission & On-Demand Slicing）

大设计的完整门级波形动辄数 GB，全量加载既慢又容易爆内存。SpecProof 采用两阶段策略：

- **先验准入（Admission）**：`InputConsistencyChecker` 与 `ProtocolConsistencyChecker` 在求解前验证网表、STIL、Fail Log 与波形的时间/命名一致性。若输入本身自相矛盾（例如 STIL 链长与网表不匹配、采样边沿冲突），直接阻断在 **L0 (`INPUT_INVALID`)**，防止“垃圾进、幻觉出”。
- **按需切片（On-Demand Slicing）**：`OnDemandWaveSlicer` 先基于轻量信号定位分歧时间窗口，再结合 `ResourceBudgetMonitor` 按需加载或流式读取（支持 VCD 与 FST）分歧点附近 Cone-of-Influence（COI）内的信号。若信号未在原始波形中转储或资源超预算，系统会明确降级并输出可执行的 Recapture 信号清单。

### 4.3 确定性形式化证明原语（`engine/atpg/prove/`）

定位到分歧窗口后，SpecProof 调用多种可组合的确定性原语对故障机理进行数学建模与求解：

- **Pin-Cone SAT（`shift_pin_cone_sat.py`）**：针对 Shift 阶段失效，围绕扫描单元的时钟、复位、Scan-Enable 扇入锥构建布尔/Z3 约束，判定是引脚驱动异常还是内部单元失效。
- **Local Circuit MBD（`local_circuit_mbd.py` / `binary_capture_transition_mbd.py`）**：基于模型的诊断（Model-Based Diagnosis），为局部电路引入健康/异常假设变量，寻找能够解释全部观测偏差的最小故障集合。
- **Dual-Rail Capture-X Tracer（`dual_rail_capture_x_tracer.py`）**：针对 Capture 阶段出现的未知态 `X`，使用双轨（Dual-Rail）编码精确追踪 `X` 的传播源头（如未初始化寄存器、跨时钟域或总线冲突）。
- **EDT Compactor MaxSAT（`edt_compactor_maxsat.py`）**：当扫描链经过异或树/压缩器观测时，使用 MaxSAT 从压缩通道的错配位反推内部最可能出错的扫描链与单元。
- **COI Dynamic Timing（`coi_dynamic_timing.py`）**：结合 Liberty/SDF 时序提取与动态波形，识别由时序违例（建立/保持时间或时钟偏斜）引发的门级捕获异常。

### 4.4 Layer-6 反事实验证与 L0–L5 证据等级

SpecProof 将传统单一的“诊断成功”拆分为 6 个严格递增的证据等级（[evidence_grade.py](../engine/atpg/evidence_grade.py)）：

| 等级 | 名称 | 含义 | 报告状态 |
|---:|---|---|---|
| **L0** | `INPUT_INVALID` | 输入自相矛盾或关键前提缺失，拒绝下结论 | `INPUT_INVALID` |
| **L1** | `DIVERGENCE_LOCATED` | 定位到首个出错的扫描单元或周期 | `DIVERGENCE_LOCATED` |
| **L2** | `COMPONENT_VIOLATION_PROVEN` | 证明某个组件违背其健康逻辑/时序模型 | `COMPONENT_VIOLATION_PROVEN` |
| **L3** | `LOCAL_CAUSE_PROVEN` | 局部因果链成立（但可能仍存在多解或未覆盖全部失效点） | `LOCAL_CAUSE_PROVEN` |
| **L4** | `FAILURE_SET_EXPLAINED` | 单一或最小多故障机制一致解释全部目标失效点，且通过反事实唯一性校验 | `FAILURE_SET_EXPLAINED` |
| **L5** | `VERIFIED_BY_REPLAY` | 通过真实门级仿真回放（修复/替换该故障后全部比对通过） | `DIAGNOSED_ROOT_CAUSE` |

除主等级外，报告还会**独立输出**多项非折叠维度：`root_cause_unique`（是否唯一）、`mechanism_confidence`（机理置信度）、`explanation_coverage`（解释覆盖率）、`model_completeness`（模型完备度）与 `replay_effectiveness`（回放有效性），避免单一分数掩盖潜在不确定性。

---

## 5. 与 AI Agent 的协作边界

SpecProof 内置了标准化的 Agent Skill（`.agents/skills/specproof-atpg-debug/`），实现了“**LLM 负责交互与编排，确定性引擎负责证明**”的清晰边界：

- **Agent 做什么**：发现客户工作区中的网表/波形/STIL/Liberty 文件、检查 Fail Log 方言、构建诊断输入包、调用 SpecProof 内核工具并向工程师解释报告或引导 Recapture。
- **Agent 不能做什么**：不能绕过准入检查、不能修改客户设计文件、**不能主观修改或抬高 `evidence_grade`**。所有最终根因断言必须来自确定性内核与回放验证的实证输出。

---

## 6. 后续专题索引

本博客采用模块化系列设计，后续将按以下专题持续扩展（结构定义见 [posts.json](posts.json)）：

1. **02 - 声明式前端与 6-Model Canonical IR**（`frontend_passes/` 与 `dft_transform_pipeline.py`）
2. **03 - 形式化证明原语与反事实验证**（`engine/atpg/prove/` 与 `evidence_verifier.py`）
3. **04 - L0–L5 证据等级体系与真实设计回放闭环**（`evidence_grade.py` 与 `design_replay_engine.py`）
4. **05 - 大规模波形按需切片与 COI 动态时序诊断**（`on_demand_wave_slicer.py`、`fst_wave_adapter.py` 与 `coi_dynamic_timing.py`）
