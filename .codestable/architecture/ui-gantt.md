---
doc_type: architecture
slug: ui-gantt
scope: 工作台计划、候选、试调及实际甘特的输入、显示模型、绘制与只读交互
summary: 计划和实际甘特按准备、分组筛选、布局、可见区绘制分工，保留点工序、现场事实及历史页面退役边界
status: current
created: 2026-05-22
last_reviewed: 2026-12-11
updated: 2026-12-11
tags: [scheduler, gantt, frontend, readonly, canvas, point, execution]
---

# 工作台甘特显示架构

本文记录 2026-11-10 全局架构收敛（`A0`～`A5`）落地实现。前期单次准备重构见[单次准备方案及执行记录](../refactors/2026-10-15-single-pass-workflow/single-pass-workflow-refactor-design.md)，全局收敛裁决见[全局架构收敛路线图](../roadmap/aps-architecture-consolidation/aps-architecture-consolidation-roadmap.md)，历史页面演进集中在文末。

## 1. 当前入口与事实来源

| 界面 | 前端拥有者 | 数据来源 |
|---|---|---|
| 计划甘特 | `PlanGantt.jsx`、`PlanGanttModel.js`、`PlanGanttCanvas.jsx`、`PlanDetailsUI.jsx` | `PlanAPI.js` / `PlanContract.js`，`/api/workbench/v1/plans/<plan_ref>/workspace`（含范围导出 `/plans/<plan_ref>/export`，只读该版冻结分段 `history_documents(version).frozen_segments`，暂停余段与续占行显示剩余排槽件数与预计完工） |
| 同次候选甘特 | `RunCandidateGantt.jsx`、`RunCandidateModel.js`、`RunBaselineModel.js` | 当前运行的已保存候选（A/B/C 三策略卡或业务目标代表卡）及明确选择的比较基准 |
| 试调甘特 | `TrialGantt.jsx` | 试调工作区的当前安排与其根来源原安排；按 `issueTone` 区分约束冲突色与不重排时段黄灯警示色（图例“调动了不重排时段”） |
| 实际甘特 | `ActualGanttWorkspace.jsx`、`ActualGanttModel.js`、`ActualGanttCanvas.jsx` | `ActualGanttAPI.js` / `ActualGanttContract.js`，`POST /api/workbench/v1/actual-gantt`（范围含批次列表放请求体；支持关键链冻结锚点与片段级跳转定位；外协按条目任务冻结的 `task.source` 判定，外协报工不计入组内工时并悬浮标明“外协工序不填有效工时”） |

所有前端文件位于 `frontend/workbench/app/`，采用显式 ESM 模块（`import/export`），由 `scripts/workbench/build.py`（配合 `compile.cjs`）经宿主固定版本 `esbuild` 离线打包进入 `static/workbench/`（旧 `build-order.json` 手工脚本顺序拼接与 `window.*` 业务全局导出已退役）。实际图形来自当前领域响应，计划、已保存候选、试调和正式采用来源各自持永久引用。

后端 `WorkbenchPlanQueryService` 通过本次读取上下文（`PlanReadContext`）共享所选计划、任务、资源和基准来源（报表读取经 `WorkbenchReportFacts.read_snapshot()` 传入并复用同一 `PlanReadContext` 上下文）。读取上下文还共享 `ScheduleHistory` 文档：`PlanReadContext.history_documents(version)` 按版本缓存一份 `core/services/workbench/facts/history_documents.HistoryDocuments`，每份文档首次读取时解码一次，用不到的文档不解码；任何版本（含当前正式计划）的实占分段统一只读该版冻结分段 `frozen_segments`（执行种子行与含冻结历史段的在制续占/暂停余段行同口径，窄窗按“行区间或任一冻结段与窗口相交”命中并按 `operation_ref` 去重计数，不再回查活表报工）；工序续页（`tasks_page`）与工作区首屏读同一范围的计划行，只投影本页，直接用整数微秒，不预先构造日期区间。现场、报表和实际甘特各按自己的范围直接读取计划任务：现场经 `WorkbenchFieldQueryRepository` 在 SQL 里按范围计数和分页，报表经 `WorkbenchReportFactsRepository` 读取所选正式计划 V 的对照工序（仍在 V 里的工序加整批结案退出 V 的批次的工序：读整个范围时先由 `closed_out_batch_ids` 在本次读取里算一次结案批次，明细 `plan_rows`、计划资源与报工资源共用它；单道工序详情走 `operation_plan_rows` 只点查这一道及其所属批次），计划列取各工序在 V 及以前最新一条 `basis_kind = 'planned'` 的行、跳转身份取最后一次出现的行（`data/repositories/schedule_lineage_sql.py`）；实际甘特经 `SchedulePlannedBasisRepository.list_rows` 在 SQL 里按计划基准读取范围内任务：执行种子与组实际推导行的计划起止、计划资源、时间窗与计划完工日筛选和排序都取该工序在 V 及以前最新一条计划行，任务身份仍是 V 的行，列清单与现用名称联表和计划读取共用（`schedule_row_columns` / `live_name_joins`，SQL 直接输出 `machine_name` / `operator_name`），直接由 `project_tasks` 投影；完整响应在真实 HTTP 出口编码和计量。实际甘特由 `ActualGanttService` 组合计划与共同执行台账投影（已持有本版任务号时经 `ExecutionLedgerReader` 已知对照任务入参免回查 `archived_task_rows`），现场状态、已报工和更正沿真实事件读取，缺失与未知值分别保留。

## 2. 准备、选择和布局

计划甘特的职责顺序为：

1. 准备分四步，各自只在自己的输入变化时重算：`PlanGanttModel.prepareTasks(data)` 一次性解析当前安排的固定时间、实占段、搜索文本、资源名称目录（`data.resources`）与任务索引；`prepareBaseline(data, taskFacts, baselineItems)` 在读到原安排对照（首屏完整或按需分页读到）后建原安排事实、对照与变更集：对照项的当前一侧按服务端判别字段 `after_in_scope` 取（读取范围内的是工作区里的这道安排，明细只带 `task_ref`；移出范围的是明细自带的完整安排），只把原安排与移出范围的当前安排实占段自带的设备/人员名称补进名称目录（已结案批次只在历史原安排次段出现的资源因此显示真名、可按真名搜索；不改目录已有条目）；`prepareOccupancy(data, occupancy)` 建资源占用与冲突事实，以及 `taskResources`（安排 → 负荷行，只取负荷投影的 `task_refs`），它只随占用投影重算，不随按需到达的原安排对照重建；`combinePrepared` 把三步合成一份。
2. `groupPrepared` 按分组轴建立当前安排的组、冲突与轨道事实，`groupBaseline` 建原安排叠层的组；读到原安排对照不重算当前安排的分组（当前泳道的名称都在工作区目录里）。
3. `selectPrepared` 根据搜索和仅看变化筛选成员，并更新可见成员的小汇总（泳道工序数按 `SegmentLaneModel.taskCount`），复用已准备时间与轨道；条、悬浮、打印与正式工序详情的设备人员名称读这道安排或这一段自己冻结的名称（分段条读段名称，整道条读安排行冻结名，统一经 `PlanGanttModel.barLabel`），泳道标签与搜索仍查名称目录。
4. `layoutPrepared(prepared, width)` 只处理位置、点工序轨道的像素间距和定位索引。宽度或缩放变化进入这一层。
5. `PlanGanttModel.visibleRows`、`GanttPresentation.visiblePaintedItems` 和 `PointGanttModel.visible` 选择当前视窗内的行与成员，绘制、命中和交互共用这批可见内容。

`PlanGantt` 用分开的 `useMemo` 表达以上依赖，hover 和滚动不会触发固定数据准备。总览条（`PlanGanttCanvas.Overview`）的固定区间与点列表按甘特事实 `facts.items` 准备一次：有实占段的工序逐段计入（历史实绩段与计划尾段，段间空档不计），没有展开段的计整道起止，零工时点画菱形；直方图几何在时间轴或实际宽度变化时重建。

实际甘特的 `prepare(data, asOf)` 一次准备工序、报工 marks、搜索文本、时间轴和任务索引；`groupPrepared` 建立当前视角的分组；`selectPrepared` 与 `layoutPrepared` 根据搜索、偏差条件、同源 `feedback` 报工状态筛选（`all / reported / unreported`，以 `execution_state != 'unreported'` 贯通顶部概况卡、下拉筛选、导航可选恢复与 CSV 导出）、选中集合和折叠状态生成可见汇总、行位置及任务/报工定位；首访无保存书签时优先按 `ActualGanttWindow.recentFocus` 聚焦最近可绘报工窗。宽度经 `ActualGanttWindow` 与共享视口几何 `GanttViewport.js`（扣除左冻结列净轨道宽度的绝对中心时间缩放与定位公式 `centerTimeAt / scrollLeftForCenterTime / scrollLeftForInterval`）转为显示几何，不重新解析报工事实。固定原始 marks 和本次可见 marks 分别承担事实与显示职责。分组工时只对本地可见集合精确合计：后端给每条报工增加规范十进制串 `effective_processing_hours_exact`，`ActualGanttContract` 一次准入为 `shared/hours.js` 的精确量；`groupPrepared` 按成员求和，`selectPrepared` 合并可见成员，口径与后端 `core/models/hours.py` 的 `HourTotals` 一致。展示数字只在行摘要处转换一次。

四张甘特（正式计划、候选及比较基线、试调、现场实际）统一接入 `SegmentLaneModel.js` 的泳道分组排序与屏幕折叠/打印双投影底座：
- 非 `batch` 视角（`machine / operator`）严格按 `本厂真实资源（保持原相对顺序） → external（外协汇总） → zero（零工时） → unbound（未指定）` 四区稳定排序（消除无资源工序按行号裂变多行）；屏幕投影在同时存在本厂真实资源时默认折叠 `external` 汇总组（展开、搜索命中或定位目标落入时展开；仅剩窗内原安排的外协组首行同样由 `groupFirst + collapsibleGroup` 承载单行折叠开关），而打印投影（`WorkbenchControls.usePrintLayout`，`640px` 逻辑打印基准宽）始终完整展开全部外协条、序号明细与跨组依赖边。
- 布局层通过 `SegmentLaneModel.representedKeys` 共享整道与实占段三键规则：展开行经 `place` 写入 `barLocations`，折叠组经 `recordCollapsedBar` 写入 `collapsedBarGroups`（`Map<barKey, groupId>`）；当前侧工具栏「定位」与 `L` 键按未筛选窗内事实 `hasWindowBar` 准入，仅最小放宽真正遮挡目标的筛选并展开所在折叠组。
- 跨页与冷链跳转定位由壳层 `WorkbenchPageContext.usePageLocate()`（`scrollRestored` + 一次性 `locateBoard`）协调：仅当目标页真实变体含具体定位目标（如 `gantt/plan` 的 `selected_task_ref` 或固定版本冷链 `selected_batch_ref`、候选的 `selected_row_ref / operation_ref`）时在滚动恢复完成后揭示画板一次，窄屏详情抽屉按目标解析结果让位不抢滚；首次主读取消或报错后点刷新重试保留未消费的入口定位与 `locateBoard`；鼠标点击或 `Enter / Space` 激活甘特条自动打开右侧详情抽屉，方向键仅移动焦点与游标。
- 四张甘特的条副标题、悬浮提示、详情、搜索词和外协泳道标题都经 `ArrangementExecutor.js` 给出执行主体：外协显示冻结的 `supplier_label`（缺省「未指定外协供应商」），本厂设备、人员两格显示「不适用」；试调原侧读 `task.original.supplier_label`，现侧读 `task.supplier_label`。甘特与详情两栏是否堆叠由 `useDetailStack` 按布局容器宽度判断（`data-detail-stacked`），不按视口宽度；候选甘特同范围刷新重读保留画板滚动位置。

候选及比较基线同样使用 `prepare → groupPrepared → selectPrepared → layoutPrepared`。工作区持有固定准备，query 只筛已准备成员并更新可见汇总；轨道号和重叠标记来自完整分组，搜索后保留这份分组事实。基线开关复用 retainedResult。候选 Lane 已接共同 `useCanvasPaint`，可见集由父层计算一次。实际甘特的默认视口、缩放与定位直接消费准备好的 range/task/report 索引。

候选与原安排的多段实绩按实占段成条：
- 多段展开与条身份只在 `SegmentLaneModel.js`（只依赖零导入的 `PointGanttModel.js`，`instant` 也在后者）：`barKey(row_ref, segIndex, baseline)` 是前端自有的条身份，整道条为安排行编号，实占段条加 `#seg:<段序号>`，原安排叠层再加 `baseline:` 前缀；`pieces/parse/laneFact/inWindow/entryShown/bars/barPicked/place/segmentPicked` 供计划、候选、原安排与值班台时间线共用。`laneFact` 在准备事实时一次补上整道起止、解析好的实占段与完整占用包络 `span`（整道起止并上全部实占段，冻结实绩段可早于安排起点）。`bars(fact, mode, range, focus)` 先判定入窗再构造条：显式日期窗 `range = [start, end)`（完整计划视图为 null；零工时点含左端不含右端，与后端窗口读取一致）内、且落在资源焦点 `focus` 上的段才出条（`entryShown`），跨界的条起止裁到窗内；批次视图与没有展开段的工序整道一条，跨度取 `span`，包络与窗不相交时不上轴，有实占段的整道条带它代表的段序号 `segIndexes`（窗内且在焦点上的那些），连线端点 `entry` / `exit` 只在首段 / 末段本身显示时为真。`barPicked` 是条级选中判断，高亮、定位与 `PlanGanttModel.hasWindowBar` 都按它。段序号是原始 `occupied_segments` 下标（0 起），在任何单资源筛选之前确定，对应后端资源明细的 `row_ref` 加 `segment_index` 两个字段（整道为 null），后端不拼接字符串行号。
- 正式计划甘特与值班台时间线同样按 `occupied_segments` 分泳道：`PlanGanttModel` 当前安排与原安排叠层都按段展开，泳道标签查资源目录（后端目录含只在段上出现的资源），`barLocations` 按条身份存定位；负荷或班表行跳转统一从已准备的资源占用里选中该资源在窗口内的第一道安排（负荷投影与班表投影的资源集合一致，共用唯一任务成员事实源），带 `selected_task_ref + resource_kind + resource_ref`（资源类别与资源成对，由导航声明的 `requires` 约束）、按资源类别的分组轴 `gantt_mode`，以及 `SegmentLaneModel.resourceSegment` 在这道安排已解析的实占段上选出的段序号 `selected_segment_index`（该工序落在这台资源上、与半开读取范围相交的那一段优先，再取该资源上最早的一段）；`PlanWorkspace` 有段序号时恢复这一段（序号超出这道工序的实占段则整道），只有资源时才按需解析并用同一函数选段。首屏对照不带明细：原安排一侧的焦点、或不在读取范围内的当前安排焦点（可能是对照里 `after_in_scope` 为 false、移出读取范围的当前安排）要等按需读到完整原安排对照再恢复，等待期间页面快照原样保留焦点；窗外的当前安排只在详情里展示，不在甘特上定位。甘特分组轴由 `WorkspacePage` 持有（和分析页签一样跨计划保留），受控传给 `PlanGantt`；页面快照始终写 `gantt_mode`，选中实占段时写 `selected_segment_index`，返回或切页签后精确落回同一段与分组轴。值班台时间线读整版当前正式计划：`DashboardTimelineModel` 的事实 `range` 为 null、跨度取 `time_scope`（即计划跨度），继续走 `PlanGanttModel.groupPrepared`，计划末端的零工时点（`end_inclusive`）由 `PointGanttModel.bounds` 两端留白保留在轴上；`time_scope` 只用来挑与之相交的停机窗。完整计划视图下打开原安排对照时，`PlanGanttModel.groupBaseline` 把原安排各道的占用包络并入对照时间轴，早于安排起点的冻结段完整画在轴上，打印泳道不会把轴外条压成贴边的 1px。泳道与画布计数用 `SegmentLaneModel.taskCount`，一道工序的多段条只算一道（候选、比较基线与值班台分析时间轴均在生成泳道 `row` 时预计算一次 `row.taskCount`）。负荷投影不可用或只部分可用时（`state` 不是 `available`，如班表读取超限）时，甘特写出负荷投影给的具体原因（`occupancy.issues`）。打印态下现行安排与原安排按整道条身份（`SegmentLaneModel.barKey(task_ref, null, baseline)`）各自编号，正时长极短条在 DOM 与密集画布行至少保留 `1px` 可见宽度，编号在条宽足够时内嵌绘制、条宽不足时独立于条宽以不裁切的紧凑外置标号紧贴条侧绘制（画布受右界保护不经省略号截断为空串），零工时点事件同样绘制外置编号；打印明细一道工序一行、一个图中编号，跨资源多段实占的工序在合并段单元格内按段成对列出段号、起止与设备人员（超长名称折行后各段仍同行对齐），单段或没有实占段的写整道工序。`TrialGantt` 仍按整道工序拖动编辑。
- 设备/人员视图逐段一条，批次视图整道一条；计划、候选与原安排的 `barLocations` 都经 `SegmentLaneModel.place` 登记：条已按日期窗入轴裁剪，整道身份落在开始最早的一条上，每段身份落在它自己的条上，批次视图的整道条只登记它代表的 `segIndexes`，窗外或不在焦点资源上的段不登记到这一条。候选与对照按资源聚焦时，`RunCandidateModel.occupies` 判定这道工序在当前日期窗内是否有占用聚焦资源的段（没有展开段的整道条按包络入窗且资源匹配；未安排工序没有时间，只看资源），任务表、泳道与对照列表共用这一判断；焦点作为 `groupPrepared(prepared, mode, focus)` 的参数传进 `bars`。
- 选中是一对 `(selected_row_ref, selected_segment_index)`，`null` 段序号表示整道工序，由 `RunCandidateWorkspace` 保存、写进返回链接并从资源明细钻取恢复（导航契约 `requires` 要求段序号附着在安排行上）。`RunCandidateGantt` 只解析一次成 `pick = { baseline, owner, segIndex }`（`RunCandidateModel.picks`），条高亮、方向键/Home/End 切段、读屏说明、定位按钮与 `L` 键、缩放后的横向滚动以及 `RunBaselineControls` 逐段详情（每段一行、选中段 `aria-current`）都读它；甘特条不另存光标。切换视图保留段序号，批次视图选中整道条、批次级钻取或返回方案对比时清除。
- 条内第二行写泳道之外的维度（`GanttPresentation.laneResource`）：设备视图写人员，人员视图写设备，批次视图写“设备 / 人员”；计划、候选、试调甘特共用。
- 试调的「原显示范围」只表达来源页实际生效的结构筛选：`SchedulingWorkspace.trialAction` 只带来源读取时间窗（成对 `range_start/end`）、指定批次（`batch_refs`）和候选页按资源收窄的 `resourceFocus`（`resource_type + resource_ref`），搜索词非空时才带去初始化试调搜索框；创建草稿弹窗只对带入的来源沿用这份范围，切换来源或手动新建一律为空范围。`TrialGantt.scopeFilter` 是唯一结构谓词，同时决定筛选、复选框显隐和隐藏选中工序的揭示：时间窗按任务自身区间或点、或任一有效占用段 `task.occupancy` 与半开窗口相交命中（只覆盖历史段也算），批次按永久编号筛（显式空列表零匹配），设备/人员只按占用段 `task.occupancy` 上的对应资源命中（与候选页按正时长实占筛资源同一口径：不占设备人员的零工时点不命中，报工更正后按更正后的段），多个条件分别判断取交集；只有搜索词或只有分组类别时不显示开关。命中后仍整道工序成条、拖动和定位。

## 3. Canvas 生命周期与可见区

`GanttPresentation.useCanvasPaint` 负责计划、实际和候选 Canvas 的真实绘制出口：

- 节点挂载时登记一次主题、尺寸和打印监听；卸载时断开 observer、移除监听并取消待执行帧。
- 最新 paint 回调由 ref 持有，数据和几何变化只安排重绘。`requestAnimationFrame` 合并同一帧的触发。
- 真实绘制时读取当前 CSS 调色板，按 `devicePixelRatio` 调整缓冲区，清理并绘制当前可见成员。
- hover、详情和关系高亮使用自己的状态及叠层；成员选择、命中和键盘导航共用当前布局及可见索引。
- 正时长条身的纵向几何只在 `GanttPresentation.barBody`（现行安排条 `7/40`，正式计划原安排叠层条 `9/8`，候选原安排叠层条 `11/7`）：画布绘条、DOM 条的内联 `top` / `height`、连线端点（`GanttGraph.locations`）与指针二维命中 `paintedBarsAt` 共用。行内纵坐标不在 `[y, y + height)` 内时不命中，正式计划 DOM 与密集行、候选 Lane、值班台都传行内纵坐标，值班台停机阴影露出的条上下方不会被工序条抢走提示或点击。
- 一处重叠多条时，悬停只为前三条生成消歧选项（`pickOption(key, item, label, side)` 读条自身的 `seg` / `segIndex`），`overlapText(总条数, 前三条选项)` 写出摘要和“另有 N 条”；点击时才为全部重叠条生成选择列表。
- 行内键盘逐条切换共用 `GanttPresentation.stepIndex`（ArrowLeft / ArrowRight / Home / End，停在两端）。正式计划一行可见条超过 70（`PlanGantt` 的 `DENSE_ROW`）时改由密集画布行绘制：步进记下待聚焦目标 `{ bar, row }`，定位滚动重渲染后，目标所在行是 DOM 行就聚焦 `[data-plan-bar]` 按钮，是密集行就聚焦该行 `canvas[data-plan-dense-row]`，跨阈值双向接力；聚焦 effect 写在定位 effect 之前。候选零工时点行（`RunCandidateGantt` 的 `PointLane`）同样逐点切换，点滚入视口后焦点跟过去。

`GanttGraph` 拥有关系索引、选中链与连线路径；其事实索引在图数据变化时准备，屏幕宽度和视窗只改变路径几何。选中任务或报工条仍可定位、查看稳定详情及沿链导航。

连线端点是每道工序一份 `{ in, out, split, segments, boxes }`（实际甘特另带冻结关键链字段 `criticalIn, criticalOut, criticalSplit, criticalSegments`）：`boxes` 是本画布已绘的全部条（`GanttGraph.anchorPoint` 给出时间区间、条中线与上下沿、所在行上下界），`in` 是真实最早开工的一条（同时开工取在前的），`out` 是真实最晚完工的一条（同时完工取在后的，即整道确认完工的那一条），`segments` 在计划与候选甘特为 `Map<段序号, box>`（设备/人员视图逐段登记，批次视图整道条只登记它代表的窗内段 `segIndexes`）。计划与候选的整道首尾端点由 `SegmentLaneModel.bars` 按完整 `occupied_segments` 标出（`entry`/`exit`：批次视图整道条只在首段 / 末段本身显示在甘特上时才是入边落点 / 出边起点），没有实占段时两端在整道条上；关键链的 `machine` / `operator` 资源边在多段实占时携带 0 基 `from_segment` / `to_segment` 段序号，`GanttGraph.paths` 直接取对应段锚点（`process` 边与单段资源边取 `out` / `in`）。`08-12` 包裹 `09-10` 时整道两端都在 `08-12`。真实端点条没有绘在当前画布或视口（单资源筛选、折叠分组、滚出视口）时省略这条边，不改连到剩下的其他段。可见工序按任一条与视口相交、按工序去重计数。实际甘特 `ActualGanttModel.graphLocations(model, graph)` 彻底解耦两类连线：`related` 工艺路线走实时报工整道双锚点 `in` / `out`（`split: false, segments: null`，端点在 `prepare` 时按报工定好，没有报工时落在原计划细基线）；`critical` 关键链建立 `(task_ref, report_ref)` O(1) 标记索引，按正式版 `gantt_graph` 节点冻结的 `basis_kind`、`segments`（含每段 `report_ref`）、`entry_report_ref` / `exit_report_ref` 与起止时刻定位 `criticalIn` / `criticalOut` / `criticalSplit` / `criticalSegments`（自制正时长 `execution_seed` 按 `seg.report_ref` 精确落到对应实占报工条，外协正时长与零时长点事件 `execution_seed` 按 `entry_report_ref` / `exit_report_ref` 精确落到首尾报工条或点菱形；非 `execution_seed` 绑定与节点起止一致的原计划基线条；若对应报工已作废/未绘制/所在泳道折叠，或未完工 `group_actual_derived` 派生排程段与原计划条不一致，对应 `criticalIn` / `criticalOut` 为 `null` 并省略关键链连线、保留节点高亮与工艺关联线）；点击关键链条（`ActualGanttControls.Chain`）透传 `(taskRef, segIndex)` 给 `locate()`，展开目标片段所在资源泳道、选中冻结 `report_ref` 并精确滚动到该片段；`ActualGanttWorkspace` 传给 `paths` 的纵向视口从 52px 吸顶时间轴下方算起（高度扣 52）。

`RunDecisionResourceHeatmap` 直接消费后端 `heatmap.buckets/items`、现成 cell 与 continuation，准备资源、行、列和组的查询索引。切换当前/对照/差值只生成对应显示值，键盘和钻取沿真实 bucket 身份操作。

## 4. 时间、点工序与实际状态

- 时间轴使用工厂本地墙钟字段，与浏览器时区和夏令时分离；业务时间文本保留秒和原有小数精度，轴标签只负责显示。
- 合法零工时工序显示为点标记，不放大成占用区间，不消耗设备或人员容量。`PointGanttModel.prepareTracks/layoutTracks` 统一轨道与最小命中区域，Canvas 和 DOM 标记沿同一规则。
- 当前安排与原安排各有来源。试调比较自己的原安排；计划采用来源和候选的比较基准由后端明确投影。候选的原安排对照每道工序只有一个 `baseline_segment`（`core/models/workbench_run_baseline.py`），没有原安排时为 null。可对照的工序两侧资源身份恒已知（安排记下的资源都带永久编号），设备、人员、供应商变化只有有／无两种，候选甘特没有“无法对照工序”的检视入口。
- 实际甘特以现行逐次报工、补齐、更正与撤销后的共同执行台账（`WorkbenchProductionReports`）表达开工、完工、未知数量和未知工时。计划结束与现场实际结束保持各自字段和含义，零工时计划也需真实执行事实才能显示实际完工。
- 缩放、打印和跨宽度恢复保持时间中心与可见时长；实际甘特保留服务端的 `axis_span/as_of`，显示窗口由 `ActualGanttWindow` 管理。

## 5. 交互、输出与写入边界

图形负责选择、定位、筛选、关系高亮、详情和只读比较。试调决策编辑、保存和正式采用由试调领域命令处理；绘制函数不写正式安排。报工和更正经执行台账命令与同事务 `WorkbenchCommandReceipts` 幂等回执确认，图形刷新消费已确认事实。

公开任务、计划和资源使用各自永久引用，程序定位与用户名称分开。详情保留工序、批次/分件、资源、时间、数量、风险和来源，错误与空结果分别展示。请求信封、响应快照标识与报工精确工时准入（如 `ActualGanttContract` 核验响应 `meta.snapshot_ref` 供导出绑定，并一次解析 `effective_processing_hours_exact`；浏览器实际甘特读查询不发送 `snapshot_ref`，也不再重复复验 `d.plan` 或 `d.items_complete`）由 API/Contract 边界确认，不再在主线程对本机受控 DTO 逐行重扫范围或排序；内部显示模型直接消费已准入数据。

计划/实际 JSON 在 Web 最终信封上编码 UTF-8 并直接发送相同字节；导出在自己的文件出口生成。保留实际端点的大小和行数约束，内部甘特投影不预演整份 HTTP JSON。报表详情按实际 `plan + detail` DTO 读取：响应信封由 `shared/network/transport.js`（`envelope` / `parseFailure`）统一校验，`frontend/workbench/app/ReportAPI.js` 的 `detail`（配合 `requireSnapshot`）直接核验 `operation_ref`、`snapshot_ref` 与 `plan_ref` 绑定，不重新请求整页报表数据。

浏览器验证通过当前宿主实际浏览器或项目[工具入口](../reference/tools.md)取得真实渲染与交互证据，工作台 Node `vm.Context` 显示与交互合同统一由 `tests/workbench/test_ui_refinement_node_contracts.py` 并入常规 pytest。局部用例、实际页面与最终整合检查分别记录覆盖范围。

## 6. 历史页面与数据兼容

- 2026-05—06 的经典甘特由 Frappe Gantt、本地 `static/js/gantt_*` 与旧 `/scheduler/gantt/data`、模板共同实现只读任务条、详情、负荷条带与沿链导航；这是旧路由层的历史结构。
- 2026-09-18 旧页面路由和模板退役，现行查看入口统一进入工作台。旧 Frappe 的 URL 缩放档位、脚本加载序和 vendor 补丁规则保留在对应历史记录与 [vendor 说明](../vendor/frappe-gantt-local-patches.md)，不作为当前 Canvas 接线要求。
- 2026-09-20 旧 Draft/Validation/Scenario/Publish 服务及草稿保存链退役，旧 `ScheduleAdjustmentScenario` 表已随 v52 首发定型清理；当前试调保存与正式采用统一走 `core/services/workbench/trial/` 与 `WorkbenchTrialDrafts` / `WorkbenchTrialScenarios`。
- 2026-10-15 计划、实际、候选及比较基线均退出原一次性布局入口，固定准备、可见汇总、布局与绘制分别归口。历史测试和截图继续绑定各自当时源码及界面。

相关说明：[工作台宿主](workbench-shell.md)、[排产服务](service-scheduler.md)。
