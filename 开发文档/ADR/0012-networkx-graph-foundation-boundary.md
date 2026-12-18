# ADR-0012: NetworkX 工序图基础设施边界

> **状态更新（2026-12-17，P7-B2）**：本 ADR 已被取代。NetworkX 排产依赖图分析、`core/services/scheduler/graph/` 与图准备链已随旧 Python 排产内核一起物理删除；排产求解（含工艺图就绪派工与整数化 GraphReady v2）由 Go 内核 `CMD_SOLVE`（`solver_go/internal/search`，宿主经 `core/infrastructure/solve_host.py` 调用）完成。`networkx` 已移出离线交付运行时（`requirements-optimizer-lite-win7.txt` 与 `vendor/wheels/` 已删除），只作为开发依赖留在 `requirements-dev.txt` 供宿主静态调用图工具使用。以下正文为当时的决策记录，不描述现行实现。

- **状态**: 已被取代（2026-12-17；原状态：已决策）
- **日期**: 2026-05-17
- **关联文档**: [NetworkX 排产工序图分析引入路线](../../.codestable/roadmap/networkx-scheduler-graph-introduction/networkx-scheduler-graph-introduction-roadmap.md)

## 背景

排产系统最初计划先把 NetworkX 工序依赖图能力作为基础设施引入，再分阶段接入排产主链。到 2026-06-17，当前代码已经不再停留在“只保存配置、不执行图分析”的阶段：`graph_analysis_mode=on` 是默认模式，会在 NetworkX 可用时参与 ready 队列、图档候选方案和诊断摘要（旧单公式图评分权重 `graph_critical_weight` / `graph_impact_weight` 已于 2026-11 删除，图档派工键按固定权重网格生成）；`graph_analysis_mode=report` 是旁路报告模式；`graph_analysis_mode=off` 仅在普通批次线性排产中关闭图增强。分件排产（`piece_routing`，存在分件前道边时）强制按 `on` 语义启用排产图，忽略 `graph_analysis_mode=off/report` 配置开关（详见 `core/services/scheduler/run/schedule_graph_report.py:50-56`）。

因此，本 ADR 的边界从“只做 Phase 0–4.5 基础设施硬化”更新为“图能力已经进入排产主链，但仍必须守住模块隔离、依赖交付和失败可见性”。

## 决策

1. NetworkX 是可选依赖，只能懒加载。
2. 普通批次线性排产且 `graph_analysis_mode=off` 时系统不要求安装 NetworkX；分件排产（`piece_routing`）强制按 `on` 语义启用依赖图（忽略 `off`/`report` 配置开关），必须具备可用的 NetworkX，缺失时直接报错拒绝排产。
3. `nx.DiGraph` 只能留在 `core/services/scheduler/graph/` 内部，不得泄漏到 Controller、模板、数据库、Excel、summary 或算法公共接口。
4. `graph_analysis_mode=report` 在普通批次线性排产中执行旁路图分析，只写入公开摘要和诊断，不改变排产结果（分件排产不受 `report` 限制，仍按强制 `on` 执行）。
5. `graph_analysis_mode=on`（以及所有分件排产 `piece_routing`）执行图增强排产：工序图提供 ready 队列与待排工序的完整节点指标，参与图档候选方案和诊断摘要（分件排产不跑普通图的二分图资源匹配）。图只由批次（分件）线性边与分件准入的前道边从前道连向后道，构造上无环，不做环检测。
6. 默认 `on` 模式下，Win7 离线交付包必须包含兼容 Python 3.8 的 `networkx==3.1`；缺依赖不能静默当成 `off`，必须在门禁、配置或启动链路里可见。
7. 图节点 ID 必须严格生成，不允许空 ID、二义性 ID 或 bytes/bytearray 静默解码。
8. 图值对象必须是纯 Python、可 JSON 序列化；`OperationGraphNode` 通过 `op_id` 关联原工序，内部候选资源元组不可变。
9. 图配置默认值由配置规格与 `web/bootstrap/schedule_config.py` 的启动初始化管理（2026-10-15 退出旧 `ConfigService`）；`schema.sql` 不直接插入 graph 默认配置行。
10. 不提供旧库迁移：SchemaVersion 低于当前版本的库在启动与恢复时一律拒绝（`core/infrastructure/migration_state.py`），不补默认配置。

## 后果

- UI 必须向用户明确说明：普通排产中 `on` 会启用图增强排产、`report` 只生成旁路诊断、`off` 才是关闭图增强；分件排产（`piece_routing`）强制启用排产图，不受 `off`/`report` 配置开关影响。
- 代码边界仍然不变：NetworkX 对象不能跨出 `core/services/scheduler/graph/`，跨层数据只能用普通 dict、list、str、int、float、bool、None。
- Win7 x64 离线包证明必须覆盖 NetworkX 依赖：打包产物里要能离线启动，并能跑过图分析相关冒烟验证。
- 如果 NetworkX 缺失、图输入坏或图配置非法，不能静默降级成旧排产；普通排产按 `report/off` 语义明确绕开，普通 `on` 与分件排产（强制 `on`）必须给出可见失败或可见诊断。
