---
doc_type: architecture
slug: service-scheduler
scope: 当前工作台排产计算、事务事实、Go 内核求解交接、试调全链路与正式采用职责
summary: 工作台拥有受理、求解编排与持久化，排产求解只走 Go 内核 CMD_SOLVE；事实、业务准备与已解码结果在各自作用域内共享
status: current
created: 2026-06-28
last_reviewed: 2026-12-21
updated: 2026-12-21
tags: [scheduler, core, service, 排产, architecture]
depends_on: [ARCHITECTURE]
implements: []
---

# 排产调度模块架构现状

> 基线：`CURRENT_SCHEMA_VERSION = 55`（时长与外协周期全量整数微秒 `*_us`、日历效率万分比 `efficiency_bp 1..20000`，唯一有理数准入原语 `core/models/duration.py`）。

## 1. 职责与单向分层

编译依赖严格单向：`workbench/trial → workbench/run → scheduler`，事实叶子不反向依赖上层编排（`tools/scan_import_cycles.py` 与 `tests/workbench/test_facts_kernel_import_allowlist.py` 锁定）。

| 模块位置 | 核心职责 |
|---|---|
| `core/services/workbench/facts/` + 各子域 `*FactScope` | 只读事实叶子：`ArchivedFactsCapture`、`CapturedResourceFacts`、`calendar_inputs.py`、`eval_frame.py`（`CMD_EVALUATE` 编码）、`preflight_frame.py`（`CMD_PREFLIGHT` 编码）、`gantt_graph.py`（事务外经 `KernelSession.project(BIT_GANTT_GRAPH)` 求关键链）、`zero_duration.py`、`work_freshness.py`、`plan_impacts.py`、`trial_source_{official,candidate}.py`、`trial_origin.py`、`trial_policy.py`、`trial_scenario_archive.py`；配合显式作用域（`BatchFactScope`、`ProcessFactScope`、`ResourceFactScope`、`field_workspace_scope.py`、`actual_gantt_scope.py`、`trial/piece_scope.py`）。共享值对象 `ValidatedScheduleRow` / `SchedulePointEvidence` 位于 `core/models/schedule_arrangement.py`。 |
| `core/services/workbench/run/` | 排产检查单帧内核编排（`preflight.py` 等在读事务外经 `KernelSession.preflight` 调用 `CMD_PREFLIGHT`：`Evaluate` 与 `DiagnoseSkipped`）、预检与受理共享 `PreparedBusinessInput`、统一候选/单件安排约束验证（`candidate_adoption_constraints.py`、`schedule_occupancy_constraints.py`、`schedule_row_constraints.py`、`adoption_evaluate.py` 调 Go `CMD_EVALUATE`）、worker 归档求解编排（`compute.py`、`solve_wire.py`、`solve_outcome*.py`、`card_business.py`、`solve_candidates.py`、`solve_selection.py`、`solve_process.py`、`candidate_payload_checks.py`）、候选保存（`result_preparation.py`）、影响账单与决策查询（`decision_queries.py`）与正式采用。 |
| `core/services/workbench/plan/` | 正式计划查询、版本冻结分段读取（`history_documents.py` + `ScheduleFrozenSegments`）、占用约束（`plan/occupancy_constraints.py`）与无锁准备/落库分离持久化（`official_persistence.py`：`prepare_official_plan` 锁外准备冻结执行标量、冻结分段、冻结工艺前驱与 Go 关键链并预生成引用和编码插入参数，`write_official_plan_in_tx` 写锁内分配 `version` 纯写入）。 |
| `core/services/workbench/trial/` | 试调全链路：一稿多案建稿/保存（`service.py`、`scenario_build.py`）、来源前后序与跨未排工序传递下界拓扑（`topology.py`）、派生与按现场刷新（`rebase.py`）、改行估时与自动顺延（`evaluate.py`，一帧 Go `CMD_EVALUATE`）、草稿核对（`draft_check.py` / `draft_precedence.py`，Go `ValidateOnly`）、试调影响账单（`impacts.py`）、采用门禁与落库（`adoption.py`、`adoption_gates.py`、`adoption_validation.py`）。单向依赖 `workbench/run/`。 |
| `core/services/scheduler/` | 仅保留 `execution/`（`execution_facts_for_plan_rows`、`execution_ledger_adapter.py`、`execution_ledger_guard.py`）、`config/`（`config_field_spec.py`、`config_snapshot.py`）与根支撑 `schedule_lock.py`、`template_lineage*.py`；`__init__.py` 不装配不重导出，外协上下文在 `core/models/external_context.py`，当前正式计划身份在 `core/services/execution/plan_identity.py`。 |
| `core/infrastructure/solve_host.py` + `solver_go/internal/search` | 排产求解唯一实现：`SolveHost` 每次求解在一切 SQLite 事务外拉起一次性 `BELOW_NORMAL` 的 `aps-solver` 子进程，半双工 `CMD_SOLVE` + `FRAME_SOLVE_PROGRESS` 进度流 + 看门狗硬超时；Go 内核完成 `Frame` 准入、A/B/C 策略卡或业务代表卡、确定性多核批搜索与发布复核。 |

## 2. 一次排产与采用的数据流

### 2.1 预检、受理与三段式无锁预取
- **共享业务准备**：`workbench/run/input.py` 在单次快照构造不可变 `PreparedBusinessInput`（原始 `operations`、擦除失效预设后的 `presets`、`missing_internal_resources`、`external_contexts`、执行保护、`SeedPreparation`、`piece_scope`、`dispositions`、`topology`、`fixed_bounds`、`closed_out_batch_ids` / `active_official_op_ids`）。预设设备与预设人员先独立校验在岗与工种技能再验人机授权；半开排产窗 `[W_start, end_dt_exclusive)` 允许正时长恰在右端完工，固定后道越界独立归因 `fixed_successor_deadline_exceeded`；钉死与不重排保留安排经 `input_runtime.py:retained_from_plan_rows` 唯一原语物化；工时账在出卡后由 `run/input_effort.py:prepare_result_efforts` 一次算出。
- **两阶段读与续用校验**：排产检查（`scheduling_preflight`）、续用预览（`jobs.preview`）与正式受理（`jobs.accept`）分为 Phase 1 短读事务物化基础表与结案闭包（`LivePreflightFacts.open` → `bind_scope` 绑定活跃闭包并将单次点查的最新正式头注入台账作用域 → `materialize_preflight` / `materialize_closure`，日历与停机按需同戳短读）与 Phase 2 无事务评估（`project_loaded_fact_map`、`run_execution_projections` 与 `work_freshness.py:work_scope_text`）。续用慢路校验 `same_work_scope` 与 `disposition_semantics`，仅改备注/展示名/排产偏好免重检。
- **三段式写命令**：排产受理、三条采用链、试调 5 个写命令等统一走 `WorkbenchCommandService.execute_prefetched` / `execute_prepared_prefetched`：Step-0 锁外快查回执与核票 → 最多 2 轮锁外 `prefetch`（Phase 1 短读并记 `write_stamp` → Phase 2 无事务校验、同戳短补读与定型预编码）→ Phase 3 `BEGIN IMMEDIATE` 核回执、票据存活与 `write_stamp` 后纯写入；两轮均漂移直接返 `409 snapshot_stale`（零锁内重算）。

### 2.2 归档求解、策略卡与发布入库
- **纯内存归档求解**：`WorkbenchRunWorker` 从受理行 `conditions_archive_json` 构造零连接的 `ArchivedFactsCapture`，调用 `compute.py:compute_candidate_run` 经 `solve_wire.py:encode_solve_request` 无损编成一帧 `SolveRequest`，交 `SolveHost` 调 Go `CMD_SOLVE`。`FRAME_SOLVE_PROGRESS` 仅原子替换内存进度快照（9 个阶段码见 `solve_host.SOLVE_STAGE_CODES`，业务库零写入）；停机时 `shutdown` 先 `solve_host.close()`，交付前被打断落为 `interrupted`；确定性业务拒绝定型为 `state='failed'` 并记 `INFO`。
- **A/B/C 策略卡与业务代表卡**：有在用底盘时，有效范围自动并入全部存活底盘批次，宿主随 `SolveFills` 编入硬底种子与可释放候选，由 Go 内核派生 A（`insert_only` 见缝插针）/B（`rush_minimal_shift` 急单最小顺延，默认推荐，至多 16 切点整数采样）/C（`global_reoptimize` 全厂统筹，未严格优于 B 时复用 B），无底盘输出 1—3 份业务目标代表；出卡发布复核（空方案、零时长点、固定后道阻断）在内核边界判定，宿主按卡校验（`card_business.py`）并组装工件（`solve_candidates.py`）、选择结果（`solve_selection.py`）与共同优化过程 v2（`solve_process.py`）。
- **无锁预编码发布**：`run/result_preparation.py` 在写锁外构造决策读模型、预编码批次影响账单（`WorkbenchPlanImpacts`）及所有终态载荷（`run/terminal.py:PreparedTerminal` / `EncodedRunEntry`）；终态写事务只做纯批量写入，零 SQL CTE 与 JSON 编解码，任务完成时间、回执与历史条目时间逐字一致。

### 2.3 候选正式采用
在 `_ADOPTION_LOCK + RUN_SCHEDULE_LOCK` 互斥下走三段式无锁预取：
- **Phase 1（短读物化）**：`read_adoption_candidate` 与 `prove_adoption_scope` 先证候选自身完整；`read_admission_facts` 按正式版本号与 36 键修订指纹分异版窄读（仅多外协批按需查合并组与台账）、同版快路（仅读归档执行投影所需台账）与同版慢路（按需读日历、停机与结案闭包），立即释放读锁。
- **Phase 2（零 SQL 复核与预编码）**：`check_admission_current` 兑现过期结论或执行新鲜度复核（`work_freshness.same_work_scope` + `disposition_semantics`），经 `adoption_evaluate.py` 一帧 Go `CMD_EVALUATE(ValidateOnly)` 核对资质/工时/停机/占用产出 `ValidatedSchedulePayload`，在锁外完成 `prepare_official_plan` 与 `encode_schedule_rows` / `encode_version_batches` / `encode_deferred_operations` 预编码。
- **Phase 3（写锁纯落库）**：核 `write_stamp` 未变后由 `write_official_plan_in_tx` 分配 `version` 批量落库，经 `history_entries/writer.py:record_adoption_entry` 写历史条目与回执。

### 2.4 试调全链路（一稿多案）
- **来源与建稿**：来源拆为 `OfficialTrialSource`、`CandidateTrialSource`（重读草稿走 `from_stored` + `load_saved_run_archive` 跳过运行头与候选任务）与 `TrialOrigin`，建稿支持 `plan_ref / candidate_ref / scenario_ref`。建稿写票先 `confirm_head` 核最新正式头，换版即 `409 stale_write`。
- **改稿顺延与拓扑**：`trial/topology.py` 跨未排/已退役背景行传播祖先完工下界与来源合并外协组键；`trial/evaluate.py:plan_edit` 经一帧 Go `CMD_EVALUATE(CascadeDrag)` 估时并联动顺延下游（普通下游合并外协组整体推移；被拖主行自身所在外协组按单行拆解、不替用户挪同组其他成员且 `external_group_split` 照常报）；`draft_check.py` 经 Go `ValidateOnly` 校验前后序与拆组。
- **保护、工时缓存与影响账单**：实时钉死读在用底盘，不重排时段锚定 `TrialOrigin.window_basis` 并双向产出黄灯 `hold_window_override`（不硬锁）；`TrialValidator` 持有单份 `SlotWorkCache` 供估时、工时账与投影共用；有效成员取时点执行、已退出背景行冻结于建稿准入；`TrialOperationChange` 与 `facts/plan_impacts.py` 统一产出五档（红/橙/黄/绿/灰）影响账单与换设备判定（`WorkbenchPlanImpacts`）。
- **保存、采用与派生刷新**：
  - **普通保存**（`trial.save`）：写 `WorkbenchTrialScenarioRows`（原工作按 `source_row_ref` 联查不可变底稿行）与 `WorkbenchPlanImpacts`，允许保存含 blocker 方案，不走采用门禁；按用途分流读 `resources_json`（历史窄读只 SQL 丈量 `resources_bytes`，采用提交过门后才同戳短读解码一次）。
  - **两类正式采用**（已存方案 `trial.scenario.adopt` 与一步 `trial.save_and_adopt`）：四采用入口先过 `early_adoption_gate`（定点标量查异版与参与批次撤出），再过 `verify_adoption_gates` 与 `check_trial_adoptable_work`（无 blocker、拟新排自制槽 `slot_quantity` 与现场一致、含 `FrozenNodeExecution` 5 项冻结依据实质可发布变化）。**HTTP 状态码契约**：预览接口遇业务门禁未通过返 **HTTP 200** + `validation.can_adopt = false`（仅 `expected_revision` 失配返 409 / 不存在返 404）；正式提交遇业务阻断返 **HTTP 409**（附带定位键 `conflicts`）。
  - **派生与按现场刷新**：共用 `trial/rebase.py:replay_net_edits`，逐行准入净编辑并将失败合并组整组结算跳过，待估时调整一帧交 Go `CMD_EVALUATE(RebaseReplay)`，原草稿保留。

## 3. 负载上限、正式范围与捕获作用域

- **负载上限（排产侧，唯一定义 `core/models/workbench_load_limits.py`）**：单次自动排产 `MAX_SOLVE_OPERATIONS = 10000`（`run/preflight.py` 拦截返回 422）；单窗 `MAX_WINDOW_OPERATIONS = 20000`、`MAX_WINDOW_BATCHES = 20000`、`MAX_RUN_RECORD_TASKS = 40000`。
- **正式范围与前滚结案（`facts/plan_closeout.py`）**：正式范围仅认最新正式版 V 自身的 `Schedule` 行；整批有效工序台账完工且最晚完工不晚于窗口起点 W 即结案退出，再勾选时预检以 `batch_already_closed_out` 阻断。窗口起点之后仍占本厂设备/人员的非种子完工实绩经 `run/reported_execution.py` 编入 `SolveOutside`，在内核与采用复核中统一占位（历史实占彼此重叠不报错）。
- **捕获闭包（`ProductionFactsCapture` / `LivePreflightFacts`）**：受管读事务内先 `bind_scope(CaptureScope(versions, batch_ids, official_head))`，随历史增长的 16 张表（`SCOPED_TABLE_PREDICATES`）只按闭包主键/索引读取；退出读事务即封存，后续只允许同戳 `read_at_stamp` 补读；`ArchivedPreflightFacts` 纯内存零连接，与在线态共用 `PreflightFactsView`。

## 4. Go 确定性搜索与存储定型

- **三层搜索模型（`solver_go/internal/search`）**：`model.Frame`（一次冻结闭包准入）→ `model.CardEnv`（按卡派生只读环境：硬死线 `LatestFinish` 与工序级无夹断软死线 `SoftDueFinish` 逆推，支持 `dueUs - 1` 半开转闭、穿透排产窗起点的 `BackwardLatestStartDeficit` 赤字传播、外协工期比例折算及普通轴零产能向加急轴回退，可并发解码）→ `decode.Decision`（单次解码私有状态：64 位位掩码资质匹配、`20000bp` 最早完工界剪枝、换型背景预注入与右邻接计费、`slot.PlaceWithBlockers` + `decode.TraceBlockers` 因果阻塞回放及收窄零硬松弛抢救键 `hardZero`）。四阶段改进搜索（`Profiles → GraphReady → Repair ↔ IteratedGreedy` 含对数域 SA、因果阻塞资源卸载、单/双波次并列秩动态 SGS 窗口重建与急单 B 卡 `narrowCuts` + `protectedOldIntact` 零拖期老单护栏）按 `seq` 计费（`fast / standard / deep = 101 / 420 / 1168`，`greedy = 1`），搜索内核不读挂钟，任意 `GOMAXPROCS` 下确定性结果体（`det_body`）与进度帧字节逐位一致（终帧观测尾段含实测 `ElapsedUs`，见 `solver_go/cmd/aps-solver/main.go`）。
- **核心存储表与 Schema v55**：正式版本自有归档表（`ScheduleVersionBatches`、`ScheduleDeferredOperations`、`ScheduleBatchWithdrawals`、`ScheduleFrozenSegments`、`ScheduleVersionRelations`）保证历史版本回看零反查活表，`ScheduleCriticalChain` 独立按版本存储纯展示关键链且不进运行归档；`Schedule` 以 `basis_kind` 区分计划行与执行种子行；`WorkbenchRunCandidateTasks` 存候选安排正文，`WorkbenchPlanImpacts` 统一存运行候选与试调方案五档影响账单；试调三表（`WorkbenchTrialDrafts` / `Scenarios` / `ScenarioRows`）支撑一稿多案；全新空库单次执行 `schema.sql` 初始化，非空库启动与备份恢复共用 `require_current_database` 严格核验 v55 结构契约。

### 4.1 排产内核后续演进方向与实证禁区（对标 OR-Tools CP-SAT）

1. **解码中途目标上界早停剪枝（Objective-Bound Early-Stop）**：在 `Repair` / `IteratedGreedy` 局部扰动解码中途实时累加已确定逾期批/工序下界与换型成本，一旦字典序劣于当前最优解（`incumbent`）即提前中止剩余工序排程，削减劣质邻居的后半程无效解码耗时。
2. **时间线前缀快照与增量回放（Prefix Snapshot / Trail Reuse）**：面向数千至上万工序规模（逼近 `MAX_SOLVE_OPERATIONS = 10000`），当邻域扰动仅触及派工序列中后段时，复用前缀槽位占用快照或轻量变更轨迹（trail），仅从首个受影响工序向后增量解码。
3. **精英池解交叉（Solution Crossover / RINS）**：利用搜索归档池中不同 `Profile` 或不同波次产出的高质量精英解，锁定两份精英解达成共识的“工序 → 设备+人员/相对次序”骨架，仅对分歧子集做小规模重排。
4. **时间窗 + 瓶颈机群联合大邻域拆解（Time-Window & Bottleneck-Group LNS）**：针对极端满载扎堆交期（如 `Tight14` 级超载）与 `MinChangeover` 密集换型场景，按“高拥堵时间窗 × 同资质瓶颈设备/班组簇”成片抽空局部工序联合重排，突破单链/单机移动的局部鞍点。
5. **已实证证伪禁区（避免重复试错）**：真实五分厂沙盒消融已证伪两类方向——① 在同构并行机池场景下按自然日或单机聚合的静态拥堵密度账本（`rho` 日负载表，因跨机分流失真导致 `2W/30T/22L` 负收益）；② 在 `SoftDueFinish` 消除上游松弛盲区后叠加搜索层软禁忌（soft-tabu）或机器钉死保留（pin-retention，`0W/1L`）。后续优化不得重引入静态日密度近似或退火记忆补丁。

相关说明：[架构总入口](ARCHITECTURE.md)、[工作台宿主](workbench-shell.md)、[甘特显示架构](ui-gantt.md)。
