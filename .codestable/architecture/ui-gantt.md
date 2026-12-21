---
doc_type: architecture
slug: ui-gantt
scope: 工作台计划、候选、试调及实际甘特的输入、显示模型、绘制与只读交互
summary: 四张甘特按准备、分组筛选、布局、可见区绘制分工，统一实占段泳道、点工序与 Canvas 绘制契约
status: current
created: 2026-05-22
last_reviewed: 2026-12-21
updated: 2026-12-21
tags: [scheduler, gantt, frontend, readonly, canvas, point, execution]
depends_on: [ARCHITECTURE, workbench-shell]
implements: []
---

# 工作台甘特显示架构

## 1. 当前入口与事实来源

| 界面 | 前端拥有者 | 数据来源 |
|---|---|---|
| 计划甘特 | `PlanGantt.jsx`、`PlanGanttModel.js`、`PlanGanttCanvas.jsx`、`PlanDetailsUI.jsx` | `PlanAPI.js` / `PlanContract.js`，`/api/workbench/v1/plans/<plan_ref>/workspace`（返回任务与甘特摘要，冻结历史分段读自 `ScheduleFrozenSegments`），按需读取 `/api/workbench/v1/plans/<plan_ref>/gantt-graph` |
| 同次候选甘特 | `RunCandidateGantt.jsx`、`RunCandidateModel.js`、`RunBaselineModel.js` | 已保存候选（A/B/C 策略卡或业务目标代表卡）及所选比较基准 |
| 试调甘特 | `TrialGantt.jsx` | 试调工作区当前安排与根来源原安排；按 `issueTone` 区分红灯冲突与不重排时段黄灯警示 |
| 实际甘特 | `ActualGanttWorkspace.jsx`、`ActualGanttModel.js`、`ActualGanttCanvas.jsx` | `ActualGanttAPI.js` / `ActualGanttContract.js`，`POST /api/workbench/v1/actual-gantt`（支持关键链冻结锚点与片段级定位；外协报工不计组内工时） |

后端 `WorkbenchPlanQueryService` 通过 `PlanReadContext` 共享所选计划、任务、资源、头行文档（`history_documents(version)` 按版本惰性解码缓存一次）及版本归档表（冻结历史分段读自 `ScheduleFrozenSegments`，工艺前驱读自 `ScheduleVersionRelations`）；工作区返回任务与甘特摘要，关系连线与关键链按需经 `/gantt-graph` 读取；工序续页与首屏读同一范围，直接按整数微秒投影。现场、报表与实际甘特各自按范围直读计划任务（`SchedulePlannedBasisRepository.list_rows` 复用统一列清单与现用名称联表），实际甘特由 `ActualGanttService` 结合 `ExecutionLedgerReader` 投影。

## 2. 准备、分组、筛选与布局

四张甘特严格分层为 `prepare → groupPrepared → selectPrepared → layoutPrepared`，各自用独立 `useMemo` 隔离依赖（hover/滚动不重算准备，搜索只更新可见筛选与轻量汇总，宽度/缩放只重算布局几何）：

- **计划甘特**：
  1. `prepareTasks(data)` 解析当前安排时间、实占段、搜索文本与资源名称目录；`prepareBaseline` 在按需读到原安排对照后建原安排事实与变更集（按服务端 `after_in_scope` 区分窗内/移出，仅补原安排独有段名称）；`prepareOccupancy` 建资源占用与冲突索引；`combinePrepared` 合并。
  2. `groupPrepared` / `groupBaseline` 按分组轴建组、冲突与轨道；`selectPrepared` 按搜索/仅变更筛选并更新泳道计数（`SegmentLaneModel.taskCount`，多段工序只计一道；条内/悬浮/打印名称经 `PlanGanttModel.barLabel` 读冻结名）。
  3. `layoutPrepared` 计算像素位置、点工序轨道间距与定位索引；总览条（`PlanGanttCanvas.Overview`）按 `facts.items` 准备一次。
- **实际甘特**：`prepare` 解析工序、报工 marks、时间轴与索引；`selectPrepared` 贯通 `feedback` 报工筛选（`all / reported / unreported`）与精准工时合计（`effective_processing_hours_exact` 经 `shared/hours.js` 与后端 `HourTotals` 同口径，仅在摘要出口格式化一次）；视口缩放共用 `GanttViewport.js` 中心时间公式。
- **四区泳道与多段实占底座（`SegmentLaneModel.js`）**：
  - 非 `batch` 视角按 `本厂真实资源 → external（外协汇总） → zero（零工时） → unbound（未指定）` 四区稳定排序；屏幕态默认折叠 `external`（搜索命中、定位落入或打印态 `usePrintLayout` 下完整展开）。
  - 条身份 `barKey(row_ref, segIndex, baseline)` 统一整道与实占段（`#seg:<idx>`、原安排 `baseline:` 前缀）；`bars(fact, mode, range, focus)` 先按半开日期窗与资源焦点入窗再出条并记录 `entry` / `exit` 端点。设备/人员视图逐段一条，批次视图整道一条；`barLocations` 与 `collapsedBarGroups` 统一支撑定位（`L` 键按未筛选窗内事实 `hasWindowBar` 最小放宽遮挡筛选并展开折叠组）。
  - 执行主体称谓统一由 `ArrangementExecutor.js` 给出；条内第二行由 `GanttPresentation.laneResource` 统一渲染；试调「原显示范围」唯一谓词为 `TrialGantt.scopeFilter`（按时间窗、批次、占用段资源取交集）。
  - 跨页/冷链定位由壳层 `WorkbenchPageContext.usePageLocate()` 在滚动恢复完成后触发一次；鼠标点击或 `Enter / Space` 打开详情抽屉，方向键仅移动焦点与游标；两栏堆叠由 `useDetailStack` 按容器宽度判断（`data-detail-stacked`）。

## 3. Canvas 生命周期、连线与热图

- **`GanttPresentation.useCanvasPaint`**：挂载时登记一次主题、尺寸与打印监听，卸载完整释放并取消待执行帧；通过 `requestAnimationFrame` 合并重绘，按 `devicePixelRatio` 渲染当前可见成员。
- **统一条身几何与密集行切换**：正时长条纵向几何唯一归口 `GanttPresentation.barBody`，供画布绘制、DOM 内联几何、连线端点与二维指针命中 `paintedBarsAt` 共用；重叠多条悬停仅生成前 3 条摘要、点击才建全量列表；行内键盘步进共用 `GanttPresentation.stepIndex`，正式计划单行可见条超 `DENSE_ROW = 70` 自动切密集画布行并保持键盘焦点跨阈值接力。
- **关系连线（`GanttGraph`）**：每道工序记录 `{ in, out, split, segments, boxes }`（实际甘特另带 `criticalIn/Out/Split/Segments`）；关键链资源边按 `from_segment / to_segment` 精确定位对应段锚点，实际甘特解耦工艺关联线（实时报工/计划基线）与冻结关键链（按 `basis_kind` 与 `report_ref` 绑定），真实端点未绘出时省略连线不乱连残段。
- **资源热图（`RunDecisionResourceHeatmap`）**：直接消费后端 `heatmap.buckets/items` 与 continuation，切换当前/对照/差值不重算业务事实。

## 4. 时间、点工序与读写边界

- 时间轴使用工厂本地墙钟字段，脱离浏览器时区/夏令时；合法零工时工序经 `PointGanttModel` 渲染为点菱形，不占设备/人员容量，且需真实报工才算实际完工。
- 打印态下极短正时长条至少保留 `1px` 可见宽并在条宽不足时绘不裁切外置编号，多段实占工序在打印明细单行合并列出各段。
- 绘制层严格只读，不写正式安排；试调编辑与报工写入统一走领域命令与同事务幂等回执；API/Contract 边界仅核响应信封、快照标识与外部输入，不对本机受控 DTO 重复扫描范围或排序。

相关说明：[架构总入口](ARCHITECTURE.md)、[工作台宿主](workbench-shell.md)、[排产服务](service-scheduler.md)、[工具参考](../reference/tools.md)。
