---
doc_type: architecture
slug: service-scheduler
scope: 当前工作台排产计算、事务事实、搜索会话、结果档案与正式采用职责
summary: 工作台拥有受理和持久化，scheduler 只编排计算；事实、固定准备和已解码结果在各自作用域内共享
status: current
created: 2026-06-28
last_reviewed: 2026-11-11
updated: 2026-11-11
tags: [scheduler, core, service, 排产, architecture]
depends_on: []
implements: []
---

# 排产调度模块架构现状

本文以全局架构收敛与源头自足化落地代码为准（`CURRENT_SCHEMA_VERSION = 52`）。前期单次准备重构背景见[单次准备方案及执行记录](../refactors/2026-10-15-single-pass-workflow/single-pass-workflow-refactor-design.md)，全局收敛裁决见[全局架构收敛路线图](../roadmap/aps-architecture-consolidation/aps-architecture-consolidation-roadmap.md)；文末专题段落保留各次交付时的历史口径。

## 1. 入口与职责

工作台的 `core/services/workbench/run/` 拥有排产预检与持久受理共享的业务输入准备（`PreparedBusinessInput`）、候选/单件统一安排约束验证（`run/candidate_adoption_constraints.py`，配 `run/schedule_occupancy_constraints.py` 与 `run/schedule_row_constraints.py`；正式计划占用约束位于 `plan/occupancy_constraints.py`）、worker 计算入口（`compute.py`）、候选保存和正式采用；`core/services/workbench/trial/` 拥有试调草稿、场景保存与正式采用，单向依赖 `workbench/run/` 共享安排约束原语（分件范围与试调约束内聚于 `trial/piece_scope.py`、`trial/constraints.py`）；各工作台子域通过 `core/services/workbench/facts/` 与显式事实作用域（`batch/scope.py:BatchFactScope`、`process/scope.py:ProcessFactScope`、`resource/scope.py:ResourceFactScope`、`execution/field_workspace_scope.py`、`execution/actual_gantt_scope.py`、`trial/piece_scope.py`）按用途加载完整关系闭包。`core/services/scheduler/run/` 消费准备好的 `SolverInput` 与 `SolverResources`（内含单一共享的无连接 `CalendarEngine`），执行共享优化搜索并生成候选结果。正式版本在采用事务中分配，计算阶段使用明确的版本上下文。

`core/services/scheduler/__init__.py` 不再装配或再导出服务，消费者从各职责子包深路径直接导入：

| 子包 / 模块 | 当前职责 |
|---|---|
| `calendar/` | 提供单一无连接纯内存日历引擎 `CalendarEngine(CalendarInputs)`（`engine.py`，区分缺表 `None` 与空表 `()`、按日惰性解析时段与解码缓存、共享跨夜尾巴分段纯函数、注册 checkpoint 证书）及管理端规范化入口 `CalendarAdmin`（`admin.py` / `defaults.py` / `operator_shift.py`）；旧 `CalendarService` 与带连接日历快照子类已退役 |
| `execution/` | 提供 `ExecutionFactProvider`、`execution_snapshot.py` 与执行台账适配（`execution_ledger_adapter.py`、`execution_ledger_guard.py`） |
| `run/`、`summary/`、`contracts/`、`graph/`、`config/`、`gantt/` | 求解输入合同（`SolverInput` / `SolverResources`）、候选共享优化（`schedule_candidate_runner.py` / `schedule_shared_optimizer.py`）、摘要组装、公开投影合同、工序图分析、配置解析与甘特构建（旧 `schedule_orchestrator.py` 与 `schedule_execution_persistence_guard.py` 已退役） |
| 根包支撑模块 | `resource_pool_builder.py`、`schedule_lock.py`、`template_lineage*.py` 各司其职 |

批次主数据与批次工序维护归入 `core/services/workbench/batch/`，现场报工归入 `core/services/workbench/execution/`。历史归档中的旧 `BatchService`、`ScheduleService`、`GanttService`、`CalendarService`、`ExternalGroupService`、`OperationExecutionFeedbackService`、输入 collector 的生产采集链、`schedule_persistence.py`、`schedule_orchestrator.py`、`schedule_execution_persistence_guard.py` 及采用持久化薄转发壳均已退役；`schedule_input_contracts.py` 承载 `SolverInput` / `SolverResources` 求解合同，输入领域校验、资源事实和实际错误类型仍由当前消费者使用。排产配置通过 `core/models/schedule_config_runtime*` 的共同字段、Snapshot 和解析规则进入计算；旧配置服务装配及页面保存入口已经退出。

## 2. 当前分层

| 位置 | 所有者职责 |
|---|---|
| `workbench/facts/` + 各子域 `*FactScope` | 只读事实叶子与按请求/命令事务隔离的显式事实作用域（`BatchFactScope`、`ProcessFactScope`、`ResourceFactScope`、`field_workspace_scope.py`、`actual_gantt_scope.py`、`trial/piece_scope.py`） |
| `workbench/run/` | 预检与受理共享 `PreparedBusinessInput`、统一候选/单件安排约束验证（`candidate_adoption_constraints.py` 配 `schedule_occupancy_constraints.py` / `schedule_row_constraints.py`，公开原语 `resource_gaps` / `readiness_issues`）、worker 计算编排（`compute.py`）、候选保存、决策查询与正式采用 |
| `workbench/plan/` | 正式计划查询、占用约束校验（`plan/occupancy_constraints.py`）、交付投影与正式持久化（`plan/official_persistence.py`） |
| `workbench/trial/` | 试调草稿、场景保存与试调采用；单向依赖 `workbench/run/`（`trial/piece_scope.py`、`trial/constraints.py`、`trial/validation.py`、`trial/adoption_validation.py`），彻底消除 `workbench/run ⇄ workbench/trial` 循环依赖与属性偷渡 |
| `scheduler/run/` | 求解输入合同（`SolverInput` / `SolverResources`）、共同优化搜索（`schedule_candidate_runner.py`）、图准备与产出校验 |
| `scheduler/run/optimizer/` | 共享预算、解码会话、结果档案与各阶段的小视图 |
| `scheduler/run/optimizer/graph/` | Profile、Repair、IG 以及父代和真实续排决策 |
| `scheduler/summary/`、`scheduler/contracts/` | 当前摘要组装及公开投影合同 |
| `scheduler/graph/` | 可选工序图分析，按实际功能延迟加载 NetworkX |
| `scheduler/calendar/`、`scheduler/execution/` | 无连接 `CalendarEngine` / 管理端 `CalendarAdmin` 与执行事实叶子 |
| `core/algorithms/`、`core/algorithm_runtime/`、`core/algorithm_contracts/` | 算法、动态运行态与中立输入合同 |

编译依赖严格保持单向：`workbench/trial → workbench/run → scheduler → algorithms/runtime/contracts`；算法和事实叶子不反向依赖上层编排。具体目录依赖约束由 `tools/scan_import_cycles.py` 与现有边界检查维护。

## 3. 一次排产与采用的数据流

1. **预检与受理共享业务准备**：`workbench/run/input.py` 在单次快照内构造不可变的 `PreparedBusinessInput`（完整持有 `algo_ops`、执行保护、`SeedPreparation` 含 `to_schedule` 与人员资格准入、`piece_scope` + `predecessors`、`dispositions`、`closed_out_batch_ids` / `active_official_op_ids`、`operation_efforts`，取代旧九元位置元组）；预检公开 DTO 投影与内部评估行从源头分离（无原地 `pop` 删字段），受理复用同一准备核心，直接消费预检交出的冻结 `PreparedPreflight`（含正式计划基线 `baseline` 与受理执行范围 `execution_projections`：结案闭包加范围外报工，由 `run/jobs_facts.py:closure_projections` / `run_execution_projections` 一次装载），不再重取正式计划、重建投影索引或重解析起日，在事务内捕获输入、执行事实与当时正式计划。受理（`run/jobs.py:WorkbenchRunService.accept`）与报工文件、值班台处置、校准采用同构复用 `WorkbenchCommandService.execute_prefetched`（配合 `command_prefetch.py` 的 `Prefetched` / `FactsChanged`）的两轮有界重取机制：先在锁外查已提交回执，命中则直接重放（不做准备）；未命中且提供 `admit_ticket` 时先执行 Step-0 纯内存核票（`admit_ticket_or_replay`，若拒则进 `BEGIN IMMEDIATE` 复查一次同键并发重放后释放锁重抛），通过后才在锁外读快照完成已用检查、预检复算、阻断检查、归档与受理读模型/历史条目编码（`encode_admission_read_model`、`history_entries/writer.py:prepare_run_admitted_entry`）并记录来源修订标记（若预取阶段因并发提交抛出业务拒绝，先再查一次回执对账）；进入 `BEGIN IMMEDIATE` 写锁后若事实未变直接落库，第一轮若发现事实变动（`FactsChanged`）则退出空写事务并在锁外做第二轮重取，仅第二轮进入写锁仍变动时才在锁内重算（`mutate` 写入运行行、受理读模型行、历史条目行与命令回执）。
2. **单一缓存日历引擎与求解资源装配**：`WorkbenchRunWorker` 在私有计算副本中创建 `ProductionFactsCapture`；事实复核与 `compute.py:compute_candidate_run` 共用这一份捕获。`CalendarFacts.calendar()` 从已读班次行原地去重提取 `shift_profiles`，实时事实与归档表分别经 `calendar_inputs_from_facts` 与 `calendar_inputs_from_archive_tables` 构建 `CalendarInputs`；`input_runtime.py` 汇总操作工集合向 `business.facts.calendar(operator_ids)` 取得单一缓存 `CalendarEngine`，并随 `SolverResources.calendar_engine` 下传给 `compute.py` 与 `schedule_candidate_runner.py` 全链路复用（不再重复实例化 `CalendarEngine`）。
3. **共享搜索与候选验证**：`compute.py` 直接调用 `run_candidate_comparison` 执行一次 `optimize_shared_schedule`；候选结果经 `evaluate_schedule_constraints` 完成安排约束验证，选中结果、校验 payload 和对象摘要沿同一计算链交接。
4. **候选发布**：worker 的结果准备构造实际保存文本和决策读模型（`facts/decision_read_model.py` 的 `build_decision_read_models`）；完成事务重新取得当时事实，再保存候选与终态。终态由 `run/terminal.py` 在调用方（`worker.py` 完成或失败事务、`worker_recovery.py` 恢复外层事务）的同一事务内协调：仓储 `workbench_run_repo.py` 只写回执与作业终态 SQL，随后写决策历史条目（`history_entries/writer.py:record_run_finished`，消费结果准备交出的 `PreparedRunResult.result_body`），任一步失败一起回滚。保存推荐、当前查看和比较基准各有自己的身份。
5. **正式采用单次验证落库**：候选正式采用（`run/candidate_adoption.py`）与试调正式采用（`trial/adoption.py`，由 `trial/adoption_validation.py:validate_trial_adoption` 在同一快照事务内顺序执行 `TrialValidator.evaluate_for_adoption()`（准入记下的正式计划已先与本事务核对一致，异版直接拒绝，复核不再重比正式计划，只核现场修订）得到冻结的 `TrialEvaluation`，再用它交出的采用输入、冻结安排与零工时见证经 `bind_validated_schedule_outcome` 单次绑定 `ScheduleValidationOutcome`，并返回带着本次读出并核验的 `SavedTrialScenario` 的 `TrialAdoptionEvidence`；写事务内在落回执后经 `after_receipt` 调用 `history_entries/writer.py:record_trial_adoption_entry` 直接用它算历史条目摘要并写入历史目录，不再重读方案存档）在写事务中核对来源、当前执行事实、安排约束与版本，直接经 `plan/official_persistence.py` 原子写入正式计划和命令回执。试调采用预检先只点读方案标量头，再由 `WorkbenchTrialRepository.draft_header_if_baseline_matches` 单条 SQL 核对草稿准入记下的基准版本（不拉 `validation_json`）：基线版本不匹配时不把大 `admission_json` 拉进 Python、直接返回 `None` 提前退出（采用预检返回 `can_adopt: false` 与 `snapshot_stale`，确认采用返回 409 `snapshot_stale`，不读方案 JSON 正文、不解码准入、不核对准入存档，也不读草稿行、活表和台账）；版本匹配时在同一次查询中返回草稿标量头及 `admission_json`，随后按主键补读方案正文与草稿行，再绑定活跃闭包，由 `trial/facts.py:live_context` 把准入范围与结案闭包的执行投影一次装载，并唯一判定正式范围 `live["official_scope"]`，交给 `prepare_business_input(admitted_official_scope=...)` 复用；阻止原因统一构造成定型的 `AdoptionConflict`。试调核对与采用复核对原安排行和仍待处理的未安排成员（整批待料、合法待料）按同一永久工序编号核对：编号已不在现场（工序删除或经同步替换）的原安排行只报 `operation_identity_changed`，不再参与工序顺序、零件数与占用核对，不占健康兄弟工序的资源；未安排成员身份变了、之后已开工报工（如在后来的正式计划里排上并报工）或已不能调整同样报出（带 `batch_id`），未安排清单按同一次核对的问题（`TrialEvaluation.unarranged_issues`）写原因；资源页当前侧只算仍在核对里的行（`trial/capacity.py:active_trial_rows`，草稿与已保存方案同一口径）。采用复核 `_original_work` 只比决定排产与工作契约的批次、工序字段（`_BATCH_WORK_FIELDS`/`_OP_WORK_FIELDS`，名称、备注与录入时间不算），连同永久编号对不上时按 `scenario_work_changed` 拒绝。从正式计划发起试调时，同批部分待料的批次有排程行，按准入闭包读；只有该版本整批待料的批次才按 `WorkbenchActiveScopeRepository.arranged_batch_operation_ids` 筛出后读来源存档（`candidate_adoption` 读 `run_ref` 运行归档、`trial_adoption` 读 `draft_ref` 草稿来源），没有整批待料就不读存档；这些批次按批次号补进活跃闭包，存为来源文档的 `deferred_batches`。`TrialOrigin` 里仍是同一永久编号的批次与工序取草稿准入时的现场原样（建稿前改的交期照样算数），建稿前已删除或被替换的成员留存档原样并报身份变更；已保存方案读取直接用保存时的未安排清单与完整性。

**负载上限两档（排产侧）**：常量只在 `core/models/workbench_load_limits.py` 定义。单次自动排产按所选批次展开后的工序数把关，上限 `MAX_SOLVE_OPERATIONS` 为 10000。`run/preflight.py` 取到工序列表后、投影之前判断一次，排产检查、授权预览和受理都走这一处；超限返回 422 `invalid_input`，`fields=batch_refs`，提示带实际工序数和上限。这条规则不在 `prepare_business_input` 里，所以试调采用不受影响，试调和看图按单窗档 `MAX_WINDOW_OPERATIONS`（20000）。所选批次数上限是 `MAX_WINDOW_BATCHES`（20000）。候选任务行、受理时存下的上一版正式计划行和受理决策基线，读取上限都是 `MAX_RUN_RECORD_TASKS`（40000）。读取侧见[工作台外壳](workbench-shell.md)。

**正式范围与前滚结案**：正式范围只认最新正式版本 V 自身的 `Schedule` 行（`ProductionFactsCapture.latest_plan_rows`、`ArchivedAdmissionPlan.by_operation`（决策基线直接复用）、`scoped_archive` 同口径）。批次的全部有效工序台账完工、且最晚确认完工不晚于窗口起点 W（候选取本次排产起日 00:00，试调采用取来源排产起日 00:00）即整批结案，唯一规则在 `core/services/workbench/facts/plan_closeout.py`：执行投影按 `closeout_scope`（所选批次 ∪ V 所涉批次的全部工序）读取，排产检查与排产准备都经 `official_scope` 先判定结案批次、定下活跃正式范围，再只对活跃正式范围跑执行种子连续性守卫（已结案批次在排产准备中保留保护处置与完成需求、不再生成正式排程种子行），`PreparedBusinessInput` 交出 `closed_out_batch_ids / active_official_op_ids`；采用只要求覆盖活跃正式范围，落库时剔除已结案批次的行，排入过正式计划、整批台账完工却不在 V 里的批次即已结案退出（转待料、撤排的批次没完工，不算），再被勾选时预检按批次以 `batch_already_closed_out` 阻断、受理随之拒绝；候选对比读模型的正式成员与采用同口径。排产起日之后仍占本厂设备人员、却不在本次执行种子里的已完工实际（例如已结案退出、又被回拨的起日盖到的批次）经 `run/reported_execution.py` 与试调共用的唯一口径装载（`reported_since` 选工序、`require_protection_window` 限量），预先占住求解器设备人员时间线（`run_state_setup`，并进 checkpoint 签名；优化器精英修复、普通局部搜索与大实例 IG 联合资源窗的设备、人员时间线同口径：种子按真实正时长段、范围外实占作为无批次只读行，零工时点事件不进时间线、只留在工序前后道里，唯一构造原语 `optimizer/neighborhood_move_support.resource_occupancy_rows`），同时并入 `ExecutionGuardState.execution_resource_segments` 供候选发布校验与采用复核；复核只拦新安排对历史实占（执行种子与范围外实占）及新安排彼此之间的重叠，历史实占彼此重叠（如一人看多台）不报，与试调核对同口径。

`ProductionFactsCapture` 的作用域是一份事务快照，`latest_plan_rows` 等派生索引也归它拥有。预检（含授权预览与受理）、worker 计算和候选采用核验在首次读表前以 `bind_scope(resolve_active_scope(...))` 绑定活跃闭包 `CaptureScope(versions, batch_ids)`：最新正式版本并上调用方补的版本，所选批次、这些版本排到的批次与调用方补的批次（候选试调补所选批次，正式试调补整批待料批次）；随历史增长的 12 张表（`workbench_preflight_facts_repo.SCOPED_TABLE_PREDICATES`）只按主键或索引读闭包内的行、保持 rowid 序；`scoped_archive` 要求捕获已绑定闭包，未绑定直接报错（测试夹具同样先 `resolve_active_scope` 绑定）。范围外报工的工序行由 `scan_outside_execution` 从台账快照按编号读；`scoped_archive` 的目标批次都在已绑定闭包里（含其中已删除的批次）时直接取捕获已读的行；遇到闭包外的忙碌工序，按主键查出它的批次，在同一读事务里按批次闭包重读归档切片。`PreflightFacts`、`PreparedBusinessInput`、`BatchFacts`、`GenerationFacts`、`DecisionSource` 分别复用本次操作已取得的行、永久引用、解码表和共同来源；新请求、新事务或真实写入后的事实由对应入口重新取得。

## 4. 一次搜索的固定准备与结果所有权

- `NativeSchedulePreparation` 归本次搜索所有，准备固定工序、批次、种子、停机、基础资源、图拓扑和断点固定编码。共享解码会话创建时经 `prepare_native_schedule_inputs` 准备一次，每次解码调用 `GreedyScheduler.schedule_prepared`；种子与待排工序已由运行输入分开（`prepare_runtime_seeds`），准备直接使用待排工序。
- 共享搜索只由 `schedule_shared_search.py:open_shared_search` 装配：评价事实（`prepare_evaluation_context`）准备一次，档案、预算、搜索与解码会话共用；生产优化器和测试解码辅助走同一入口。
- `SharedDecodeSession` 是一次优化运行的作用域：`open_shared_search` 创建它时从运行输入一次装入开始时间、排程窗口终点和齐套门控，并选定实际解码器及输入适配；请求只表达批序、派工规则、图开关和优先级、资源覆盖或偏好、允许变化的参数。已解析参数直接交解码（Round 22 删除了 `param_fallbacks` 与 `datetime.now()` 兜底）。MultiStart、LocalSearch、GRASP/IG 与图阶段只收会话，加按视图变化的目标、报告和版本；旧 `decode_common` 参数袋已删除。
- 静态资格和资源组合共同准备，动态占用、换型、需求退休和排槽仍随搜索运行态实时计算。`RepairParentPreparation` 供 repair 与 IG 共用；内部合法覆盖只复制被修改的工序。
- 自动分配资源是一个冻结值 `ResourcePool`（`core/algorithm_contracts/resource_pool.py`）：`build_resource_pool` 从本次捕获事实构建一次，未启用自动分配时为 `DISABLED_RESOURCE_POOL`。静态设备候选（`static_machine_candidates`）与人员资格（`qualified_operators`）只有这一份规则，自动分配、图节点和 v2 余量特征共用；静态候选按（固定设备, 固定人员, 工种）组合在池内只算一次，同组合共享同一个 tuple，工种设备过滤用集合；它不读 rank，`with_pair_rank` 派生的池与原池共用这份记录，相等比较和 `fingerprint` 都不含它。未排名的人机对按 9999 排在最后。会话只经 `native_preparation.resource_pool` 读池；候选和 `LocalSearchState` 只记 pair-rank 增量（普通邻域在 current 的增量上叠加，重启取 best 的增量），解码时由 `with_pair_rank` 现算。是否自动分配也由池决定：解码链只读 `ResourcePool.enabled`，`used_params` 的 `auto_assign_enabled` 由同一个池派生。断点签名取 `ResourcePool.fingerprint`：同内容的新池照常续排，任一 rank 不同就不复用旧证书。
- 图准备和图特征各在实际搜索作用域内生成一次。旧多候选 `core_cache`、缓存 factory、候选侧重复拓扑匹配和缓存专用深拷贝已经删除。
- `SharedScheduleArchive.register_decode` 在真实解码出口取得安排身份，计算一次内容 key 并接管已验证 payload；已登记安排复用 `entry_id`，同一安排的证据不在原条目上升级（内部 revision 链已删除）。
- 未验证 checkpoint trial 只查询已有安排身份；未命中时从同一编号器取得临时编号，随后释放 key，不进入档案、best 或已验证 seen。trial 的实际结果由原 IG 待验证路径短暂持有，正式采用前继续完整验证。
- 内部阶段、请求命中和目标同步使用 `archive.view`，共享档案的 results、metrics 和原摘要；目标 score、请求 warnings 和阶段决策属于各自的小视图。`materialize` 只在最终 `CandidatePlan` 发布出口赋予外部结果独立所有权。
- 报告只比较 `entry_id + objective + 完成性摘要 + metric/score`，保留同安排不同评价的真实差异。旧结果扫描和另一份结果身份投影已经退出。
- 多来源由已有 events 保存；`origins`、`_record_origin` 和报告反向驱动内容登记的旧入口已删除。档案只持选中 `evidence_origin`，事件通过 entry/request/event 编号串联，最终发布时复制选中证据。

运行钟只有一处来源：`prepare_solver_resources` 把 `time.monotonic` 装入 `SolverResources.clock`，`run_candidate_comparison` 用它建请求预算，共享搜索打开后一切预算计时都读 `SharedSearchBudget.clock`。预算钟和截止时间只归 `SharedSearchBudget`：图特征准备、Profile/Repair、IG 与交期种子都拿这一个预算对象判截止，`GraphReadySearchBudget` 与种子的时间守卫只持有它的引用，各自只保存停止原因。解码器由运行入口直接构造并传入 `optimize_shared_schedule`；各阶段在构造处按 version 及 1009、2003 等种子序列直接建 `Random`，原 `OptimizerRuntime` 及其工厂透传已删除。输入准备到摘要的 `time_cost_ms` 和图分析耗时各自用 `time.monotonic` 计起止，不与预算钟相减。共同预算记录真实解码成本、复用、跳过和目标机会。MultiStart、LocalSearch、GRASP/IG 与图 Profile/Repair/IG 继续执行真实算法；普通 SGS、分件 DAG、合法点工序、种子和完整验证各自保留原业务语义。

## 5. 保存结果与真实出口

新运行发布 1—3 份实际业务代表，各目标 winner 可以指向同一永久候选；部分结果按真实完成集合表达。`WorkbenchRunCandidateTasks` 拥有安排正文，`GenerationFacts` 提供共同解码表；决策读模型在受理与完成事务中构建，表内不存版本列，查询直接消费保存投影。

摘要对象在计算内交接，持久化文本在实际保存边界生成并直接落库。Web 的 `json_response` 对最终信封编码 UTF-8，并发送同一份字节；大小限制也针对实际产物。现场、报表和实际甘特按各自范围直接读取计划任务（现场在 SQL 里分页），不再先组装整份内部执行工作区。归档读取消费保存证据，公式与内容确认由原落档、采用和迁移边界负责。

当前 `CURRENT_SCHEMA_VERSION = 52`：v41/v42 保存读模型与原生业务目标候选、v43/v44 `WorkbenchSourceRevisions` 与单遍效率索引、v45 日历 `periods_json` 唯一时间事实继续保留，v46–v49 完成 `ScheduleHistory/Schedule`、运行批次/工序/候选任务、决策分页与按需资源读模型、历史目录 `WorkbenchHistoryEntries`、工序执行聚合 `OperationExecutionStates`、统一五分类看板表、工艺内联确认列、精简模板血缘与外协登记表的全面结构化自足，v50 把存储枚举值域统一由 `core/models/enums.py` 生成 `CHECK`、设备工种只存 `MachineOpTypes`、停机起止以 `start_us/end_us` 为唯一事实且原因必填、报工有效工时只存一列精确十进制文本、读模型表不存版本列；v51 起 `Schedule` 以 `basis_kind` 区分计划行与执行种子行，运行批次/工序台账表与受理读模型表退役，运行任务行不再存 `baseline_json`，运行修订号只随任务行可变列推进；v52 将受理处置列 `dispositions_json` 归位 `WorkbenchRunJobs`、物料核对三态列 `(reviewed_batch_quantity, quantity_review_required)` 内联至 `BatchMaterials`（退役 `BatchMaterialReviews` 表及触发器），并按单机离线边界退役 `WorkbenchVoidedRequestKeys`、独立回执 lookup 路由、浏览器 `pending-store.js` 与 `aps_receipt_revision_category` UDF（保留 `aps_casefold`、`aps_text_sort_key` 两个 UDF），瘦身版 `WorkbenchCommandReceipts` 仅承担同事务幂等与外键/采用历史。运行与试调采用紧凑关联范围归档与 `permanent_rows_v1` 紧凑方案头；生产事实归档只有 `columns / tables / revisions` 一种形状，读取时由 `validate_production_archive` 准入一次。全新无业务表空库单次执行 `schema.sql`（内置 `SchemaVersion(1, 52)` 种子）一步到位初始化；普通启动检查结构，低版本非空库拒绝启动、不执行历史增量升级迁移；备份恢复在建 `before_restore` 保护副本之前先准入备份源：先做 SQLite 低层物理与索引完整性检查（`PRAGMA integrity_check`），随后由 `require_current_database` 核对 0 表空库、业务表结构与 `SchemaVersion`，已标定的旧版/新版返回 409 `backup_version_incompatible`，无法读取、损坏、0 表空库或结构不完整返回 409 `backup_integrity_failed`；准入通过后用同一只读连接整库覆盖主库，只有覆盖失败才用保护副本自动回滚。

## 6. 相关入口与历史演进

- [工作台外壳](workbench-shell.md)、[甘特显示模型](ui-gantt.md)记录宿主、token、输出和前端职责。
- [单次准备方案](../refactors/2026-10-15-single-pass-workflow/single-pass-workflow-refactor-design.md)及同目录执行记录维护本轮范围和验收状态。
- 2026-06-28 的 43886 行、219 个文件、79 个根目录文件属于当时普查。2026-07 A1/A3 拆除循环依赖，2026-09-20 将 gantt/resource_dispatch/calendar 分包、batch 迁出、旧 analysis 与转发垫片退役；上述规模和引用计数保留为历史事实。
- 历史归档：2026-09 的多候选外层预算、原生内容认证、图缓存与已退役的旧 `ScheduleService` 运行链属于重构前结构，已由当前单会话与工作台拥有者接替。历史验收材料保留各自源码和环境范围。

## 历史专题记录（2026-10-13—2026-10-14）

以下保留这些专题交付时的业务口径和证据入口；当前接线、Schema、固定准备与结果所有权以本文前五节为准。

### 2026-10-13 同次候选决策入口

- `schedule_candidate_selection.py` 的 `BusinessObjectiveSelectionResult` 保存主目标、同时探索的目标、各目标胜出候选及理由、比较字段顺序与所选分数；`run/result_preparation.py` 在分配永久候选引用后，由 `_selection_references` 把推荐与各目标胜出候选一次映射为永久引用写入运行收据。同次查看基准由查询选择，两组身份分别负责计算解释与当前差值。
- `core/services/workbench/run/decision.py` 在一个 SQLite 只读快照中读取运行、候选全集、归档和任务；`GenerationFacts` 共同解析 JSON、Schema 与永久身份。归档内的关系（工序、所属批次与零件、资源、永久引用）只经 `GenerationFacts.operation`／`related`／`entity_ref` 读取；受理事务保留了这些关系的闭包，缺一项即存档损坏（`candidate_artifact_invalid`），不记缺口、不降级。查询消费归档事实，当前业务资料修改由正式采用预检处理。
- `decision_metrics.py` 统一总览指标目录及覆盖/差值入口。应排、搜索与全链交付分别核对，待料暂缓单列。资源指标使用第 3 阶段共同班表口径；保存算法统计保留独立来源与范围。
- `decision_selection.py` 从保存收据给出固定选择依据，旧收据用原候选键映射为永久引用。`decision_export.py` 将同一查询结果与目录写为 CSV/XLSX；总览快照直接保存范围和身份字段。工作簿的「指标计算方式」「比较范围」两张附页（含导出时所选明细页签的筛选条件）与各明细工作表名由 `decision_export_scope.py` 给出，各表共用的格子写法在 `decision_export_cells.py`。
- 实施与实际验证记录：`../features/2026-10-13-decision-comparison-loop/`。本节只更新相关链路，前文历史规模和算法治理记录保留各自时间口径。

### 2026-10-13 共同交付投影与决策影响

- `plan/delivery_projection.py` 为共同批次投影、汇总与成对差值入口。搜索覆盖、可排工序覆盖与全链交付独立；合法待料后道为 `deferred`，普通漏排为 `incomplete`，缺事实为 `unknown`。`due_state` 区分合法交期、`9999-12-31` 未指定和缺失/非法交期。完整且合法交期才有已知拖期；全未指定为 `not_applicable`，拖期为 null。已知小计与未知覆盖同时返回，保留微秒时间精度。
- `due_eligible_count`、`excluded_due_count`、`invalid_due_count` 分别计指定、未指定和无效交期，合计全部批次；`due_evaluation_count` 为指定加无效，等于已知加未知数量。工艺完成状态与交期风险分别表达。候选、正式计划、值班台、试调、候选分析及导出均提供自己的保存事实并消费共同规则；算法保存的原分数与采用事务保持原职责。
- `DecisionSource` 在一个只读 SQLite 快照中持有归档、候选及任务。正式基准由 `facts/decision_baseline.py` 直接从紧凑关联范围归档的自足 `Schedule / ScheduleHistory` 解析每道工序在受理版本自身的正式安排（每道工序一行，`idx_schedule_version_op_unique`），保留来源绑定、零工时实际工作、合法待料和原资源身份；缺项按具体来源表达。`ScheduleHistory` 的 JSON 文档与在线读取共用 `core/services/workbench/facts/history_documents.py` 的 `HistoryDocuments` 严格解码（`read_stored_json`），延后工序清单的元素按正整数准入；工时账在这里经 `saved_operation_efforts` 一次准入，读出“工序永久编号（`operation_ref`）→ 已准入条目”映射，来源没有工时账时存 NULL、读出 None，条目损坏按存储损坏报错。每侧的工序安排由 `facts/decision_read_models.py` 的 `by_operation` 收成“工序 → 那一行安排”（`DecisionSource.operation_arrangements`），工序侧读模型 `WorkbenchRunSideOperations` 把比较键（起止微秒、设备/人员/供应商身份令牌、来源与占用资源编号）存成独立列，`arrangement_json` 只存展示用的单个 `segment` 与任务边界；某侧有没有安排只由 `DecisionSource.arrangement_available` 判断，准备、换型与完成度共用。当前 Schedule、设备、人员和工艺修改不参与冻结比较。原受理归档保持原样，显式历史版本 API 继续使用其指定版本范围。
- `candidate_comparison.py` 与 `candidate_analysis.py` 的当前正式比较使用同一共同基准；缺正式基准时其完成性和差值保持未知。按受理时正式计划比较时，正式一侧的指标与覆盖直接读受理时保存的 `official.core_metrics` / `coverage`（`run/decision.py` 的 `_reference_metrics`）；交付收益另按共同完成批次计算，并单列全范围未知覆盖。
- 逐批、逐工序变化由 `data/repositories/workbench_run_repo.py` 的 `_OP_CMP_CTE`（批次再接 `_BATCH_CMP_TAIL`）在 SQL 里统一比较：差值、变化类型和调整工序计数都出自这条 SQL，调整工序只计至少一侧有安排的变化，两侧都未安排的待料状态变化只标 `status_changed`。`decision_queries.py` 在同一 SQL 上做筛选、稳定排序和 20/50 分页并物化公开行；`decision_impact.py` 只提供筛选与排序词表和下钻目标窗口（`drill_target`）。明细快照绑定共同范围、基准和筛选，翻页不改变快照。`decision_workspace.py` 提供正式基准只读甘特；`decision_export.py` 复用同一投影输出总览、批次、工序和完整比较。当前指标目录版本为 `decision-preparation-v4`。
- 第 2 阶段实施、真实边界运行、浏览器与导出证据见 `../features/2026-10-13-decision-delivery-impact/`。主对话独立验收已通过；实际准备需求分解见下面第4阶段共同需求入口。

### 2026-10-13 共同资源投影与资源影响

- `facts/archived_calendar.py` 将保存的全局日历、停机、个人日历、轮班、资源状态、Schema 版本和永久身份适配为逐自然日容量，复用领域日历规则。运行与试调保存全表，默认规则和例外均从自己的保存事实解释；当前资料不回填历史。未知日独立保留，休息、禁排或停机扣尽为真实 0；夜班包含前日尾段。`global_summary` 把一段窗口的全局日历按同样的逐自然日投影汇总成可用、部分可用或不可用，看板的全局日历状态取它。
- `resource_intervals.py` 按永久资源和工序建立索引；`resource_projection.py` 复用 `ResourceUtilizationMetrics` 计算班表内区间并集占用、独立工序合并后的累计需求、班外占用、重叠、日峰及冲突身份。点事件无资源占用。`resource_summary.py` 按固定资源集合汇总，容量加权占用率和 CV 纳入正容量空闲 0；均值为零时 CV 不适用。组汇总把各资源行的小时还原为整数微秒后合计、最后换算一次小时，占用与需求比例共用这组合计；CV 用同样还原的整数容量和占用以分数精确计算，最后一次开方。缺安排与已知空安排区分，独立容量事实保留。
- `DecisionSource` 的 `resource_view=selected_batches|full_candidate` 决定本次选批贡献或候选完整安排；共同资源集合为同次全部候选与基准所涉永久资源并集。窗口为工厂本地左闭右开，默认起日00:00至截止日次日00:00，所有候选共享。正式工序覆盖由 `official_scope_coverage.py` 与采用预检共用；候选缺少的正式安排、普通未排和合法待料分别展示。
- `decision_resources.py` 一次构建各候选和基准索引、完整整窗汇总，资源表／热力图／单资源逐日按显示范围生成。资源行支持20/50分页，热力图支持7/14/31天；40k资源日作为分块计算预算，整窗保留全部事实。快照绑定视角、窗口、固定集合和业务筛选，显示页码不改变事实身份。
- `decision_resource_export.py` 与比较屏幕复用同一资源服务，输出资源及逐日 CSV/XLSX。全比较增加资源影响表，逐日入口可追加单资源逐日表；资源行覆盖使用原生数量，XLSX“覆盖工序”逐侧／分类／工序保存完整永久身份，避免Excel单格长度造成截断。逐日冲突数量为原生整数，“资源冲突”按区间和实际成员保留工序、行及批次身份。数字保持原生类型、null为空，百分数按单位转换。既有候选、值班台和试调同义资源读者使用共同规则；`facts/current_resource_calendar.py` 只适配已读的本事务日历、Schema和身份，明确 `current_transaction_snapshot` 来源。保存候选／试调使用 `archived_resource_calendar` 来源。
- 本阶段设计、实施验收及原始验证入口见 `../features/2026-10-13-decision-resource-impact/`，主对话独立验收状态分别记录。

### 2026-10-13 共同工序需求与工种切换

- `algorithm_runtime/operation_effort.py` 的 `internal_operation_effort` 是唯一标准工时公式（换型 + 单件 × 操作量，只做 `float()` 与乘加，输入已在读边界准入）；`OperationEffort` 保存准备、加工、总需求、实际量依据、准备状态与种子角色。`prepare_solver_input` 从需求账取新排自制工序的总需求成 `SolverInput.required_hours_by_op_id`，经候选运行器、共享优化器、解码会话显式传到原生准备，排槽直接按工序索引，不再重算。`piece_input.operation_batch` 决定分件自身量或共同批量，外协周期／合并组独立于内制标准小时。
- `scheduler/run/operation_effort.py` 在真实执行保护、冻结与种子分离后构造需求账。新排使用真正排槽量，保留种子从其最后正式采用来源读取原分解；原需求目标保持原值，本次AJ目标及剩余量独立记录。执行中、完成和旧档缺项各有状态，现行安排和执行保护继续生效。
- `run/input_effort.py` 验证原需求与永久工序对应；`WorkbenchRunResultRepository` 在完成事务中一次保存带永久引用的收据需求账，所有同次候选根据自身实际安排判定归属。试调新排槽也保存共同分解，原样／执行／完成安排保留来源；正式比较按每道工序最后采用的不可变候选或试调读取。
- `facts/operation_effort_evidence.py`、`preparation_projection.py` 区分保存runtime与归档工序标准。`DecisionPreparation` 的待执行、新排、普通未排和合法暂缓汇总覆盖整次受理，保留／执行／完成另列；新排范围不同的差值保持中性，缺小时返回缺项和已知小计。查询、工序／甘特详情和导出消费相同账。
- `algorithm_contracts/changeover_events.py` 按真实工种ID生成事件及计数；首道、同工种和零时点为0，缺身份保留缺项，重叠附冲突。设备完整序列先建立前驱，再按后序开始落入左闭右开窗口筛选。新排结果、执行／冻结种子和原生插入惩罚透传同一工种ID；原算法保存计数单列来源。
- `DecisionChangeovers` 提供双方保存事件、永久工序／安排行引用及甘特钻取。目录为 `decision-preparation-v4`，新增8项准备／加工和2项实际切换指标；资源共同计量继续使用 `available_occupancy_v1`。第4阶段证据和独立验收状态见 `../features/2026-10-13-decision-preparation-events/`。

### 2026-10-13 选择解释与推荐取舍

- 原选择器和健康计分处分别保存 `candidate-selection-evidence-v1`、`candidate-health-evidence-v1`。实际目标完整score、目标／全score并列、baseline／sequence裁决、balanced四项实际检查及真正覆盖标记、健康原数和原阈值在原完成事务中映射为永久候选引用。选择规则版本保持 `candidate-selection-v1`，原求解和健康结果沿用。（现行：这两份证据、健康计分、balanced 检查与选择规则版本都已删除，选择结果只保存 `BusinessObjectiveSelectionResult` 的各项，见上文同次候选决策入口一节。）
- `facts/completion_scope.py` 统一精确完成、普通未完整、合法暂缓和未知批次集合，分别保留实际剩余工序、原runtime需求／归档标准／本次AJ目标。`facts/common_completed_delivery.py` 是共同完成批次交集的交付差值入口，复用原交付算术；整次受理未知摘要继续保留。
- `DecisionCompletion` 在请求内缓存归档交付、完成集合与剩余需求，候选按 exact 完成批次集合分组。概览返回数量、最多3个样例支撑及完整明细入口，完整身份和工序需求用于同一请求的分行导出。
- `decision_completion_queries` 按独立候选anchor读取完整受理批次并分页筛选完成／未完整／普通缺排／待料／未知；当前查看和基准继续保留原scope。每批剩余需求复用同一共同事实，准备明细及导出以 `work_scope=remaining` 筛选真实未安排工序，组内各候选保留独立剩余需求。
- `decision_selection_explanation.py` 解释保存的实际规则和缺项；`decision_tradeoffs.py` 从共同目录、差值生成稳定业务文案及3+3主要条目。推荐使用固定候选，当前比较使用用户基准，当前查看身份单列；部分交付收益标注 `common_completed_batches`，减少未安排需求保持中性。
- 推荐读模型使用 `decision-recommendation-v1`，共同52项指标目录仍为 `decision-preparation-v4`。既有v1推荐字段保持兼容，新解释和当前取舍各有独立字段；页面、旧实际比较入口和CSV/XLSX复用同源投影。推荐、完成性和当前采用预检分层，采用继续走原preview及事务内复验。
- 本阶段实施、浏览器、原始导出与独立验收状态在 `../features/2026-10-13-decision-recommendation/`；本节交接时第5阶段已通过独立复验，第6阶段已派发，第7—8阶段等待派发。

### 2026-10-13 候选优化过程

- `optimizer/process_evidence.py` 接入共同 `OptimizationSearchReportState` 的实际评估、接受、拒绝与阶段入口；评估、接受、当前解接受、严格改善、未核验试验、解码调用各有真实口径。原 `search_report` 语义延续，新严格改善按同完成子集的完整评分判断，旧含同分的最好解更新独立表达。
- 完成后按真实总耗时等宽分桶保留桶末当前最好结果，并固定保留首次有效、首次应排完整和最终结果；重合标记合并，每候选最多200点。运行期只保留有效变化的小事件，最终采样同时记录原事件数、保留数、桶宽及首尾覆盖；原代表尝试排名与12条保留规则延续。
- `Outcome`、`CandidatePlan` 将 `optimization-process-v1` 随原artifact完成事务保存，repository把复用来源映射到永久候选引用。未开始的搜索投入为已知0；失败或已开始预算中断的过程计数保持未知，`budget_skipped` 与 `not_started` 分别表达。
- `facts/candidate_process.py` 纯读保存的过程、真实公开profile、评分、阶段、完成性和代表尝试。复用自身投入与来源求解分开；旧档按实际保存离散点读取，缺完整首末、时点和接受情况保留null。过程读取沿 `decision_process.py` 的独立 `process_candidate_ref`，共享scope/snapshot、20/50分页与稳定排序，资源查看窗保持比较上下文。
- 每点与代表尝试保留实际 `objective_scope`，完成性描述对应算法评价范围；完整批次子集的已知0保留，显式未知目标的主值和目标评分分量为null，首项失败工序数保持原位置。保存最终统计保持原算法口径。
- 2026-10-14 母验收返修：已核验且完成性已知的保存点增加`evaluation_scope.incomplete_batch_ids`，独立于搜索阶段、访问次数及计数；完整集合保存`[]`；旧`all_batches`且未排齐批次数为0的事实同样确定空集合，部分覆盖缺身份时公开为`null`。共同投影和CSV/XLSX进步事件沿同一保存字段读取，前端以真实集合判定连续性。
- 代表尝试在真实接受结果确定后保存来源、profile、累计耗时、对应评价序号、接受和严格改善。`attempt_decision_evidence` 冻结当时比较对象的目标、评价范围、评分与业务指标，只有同一评价范围且资料齐全时提供差值；原12条保留排名继续承担代表选择，行间名次不承担时间先后。首次无比较对象、未核验试解、不同范围和旧缺项各自保留真实状态。GraphReady生成、修复、IG及原多起点／局部搜索共用该保存职责。
- 过程读模型 `decision-process-v1` 与共同52项目录版本独立。GET、页面和四grain导出消费同一投影，当前页只限制屏幕；完整导出保留全部过程成员，普通16表、逐日18表。设计与验收材料见 `../features/2026-10-13-decision-optimization-process/`。

### 2026-10-14 整页决策工作台共同投影

- `core/models/workbench_run_analysis.py:operation_change` 作为真实工序差异共同入口，与仓储 `WorkbenchRunRepository` 的工序比较 SQL 同一口径（设备、人员、供应商都按 `resource_identity` 身份直接比，自制工序不带供应商由写入边界保证）；批次完工相同仍可有工序变化，缺料／未安排状态沿原归档读取。首次排产没有正式计划时，单候选分析、看板候选比较与决策矩阵统一返回 `unavailable_operation_change_metrics(..., reason="no_admission_baseline")` 的未知态，范围是 `DecisionSource.active_operation_refs`（受理工序减去整批结案工序）。`decision_queries` 的 `delivery_filter` 与 `selected_batch_ref` 支持当前风险筛选和过滤外选中项（保留批次在当页时复用当页行，否则按 `(run_ref, side_key, batch_ref)` 单批下推读一行）；导出走 `decision_export_items` / `preparation_export_items` / `resource_export_document` 全量入口，不算分页总数；`difference_summary` 复用三个完整受理范围指标的既有差值及覆盖判据。
- 资源 `decision-resource-v4` 在同一保存班表与区间上按小时、真实可排班段、天、周汇总；周比例为占用合计除容量合计，单列日峰及高负荷时段。小时筛选窗口由当前实际桶范围确定并随公开 filters 传给导出，完整比较窗保持原 scope。零容量判断区分已知休息、班表缺项和未保存实际工作片段；保留跨度跨休息不生成实际加工证据。
- 正式资源投影的 `available_overlap_hours`、`has_overlap` 和 `conflict_segments` 为归档可排窗口内不同永久工序的重叠；自然跨度与原 `segments` 留作安排详情。三道工序同时重叠一小时仍是一小时冲突区间，重复计时继续使用其独立指标。
- `decision_process` 的完整 `attempts` 与分页 items、CSV／XLSX 共用同一保存尝试投影，求解记录、计数、采样和优化器行为保持原职责。Job `scope_summary` 读取不可变接收归档中的业务批次、工序数及保存目标；终态失败原因复用历史共同投影。新增写入保留真实时钟微秒，既有保存时间原样读取。

### 2026-10-14 历史事件、保存来源与同条件指标

- `core/models/workbench_decision_history.py` 统一`decision-history-v1`的查询、条目身份和快照范围。`web/routes/workbench/decision_history.py`注册历史读取与CSV/XLSX导出两个GET入口，沿已有只读预算、响应及快照绑定协议；历史页和文件各消费同一服务。
- 历史页读取不按目录总量拒绝。CSV/XLSX 导出按筛选出的条数设上限 `MAX_HISTORY_EXPORT_ROWS`（100000，`core/models/workbench_decision_history.py`），在读快照内取到筛选总数后、读条目前判断；超出时返回 `history_capacity_exceeded`（413），整次不开始下载，提示缩小日期或状态范围。
- `history/export.py`的文件格式2独立于历史查询版本：CSV/XLSX共用指标值、范围引用、指标覆盖引用三类长表行，引用按条目编号、指标键和字段关联，逐成员保留原顺序、集合数量及null/空数组差异。主分区记录数随共同生成器实际消费累计，含引用和占位行；XLSX说明附表不计入响应记录数。单元格字符与工作表行数校验保持原职责，导出不再把整组永久编号合并成任意长文本格。
- `history_entries/catalog.py:read_history_entries_page` 只组织三类事件：运行（`run`）、候选正式采用（`candidate_adoption`）、试调正式采用（`trial_adoption`）。运行以保存推荐为默认结果，缺推荐保留缺项；采用以真实回执和采用来源为准。同run多次采用分别保留事件，运行仍计一次。发生时间保留原工厂本地、UTC回执和采用记录的各自依据。展示序号按完整未筛选运行目录的发生时间及永久引用确定；查询、分页、选择和导出共同读取此标签，永久事件身份继续沿原引用。
- `history/reading.py:HistoryReader`在调用方的只读快照内恢复并核对原run／candidate／scenario，按来源缓存归档、候选和决策投影；多个采用事件共用恢复结果，事件身份和结果身份独立。`history_entries/conditions_source.py:ConditionSource`将运行接收归档、试调原草稿／保存场景、旧摘要适配为带保存位置的事实，保留真实空集合及缺表／列／来源的差异。
- `history_entries/conditions.py:analyze_prepared_history_conditions`按永久实体和实际字段比较八类事实：排产范围、批次交期与数量、工序标准需求、物料与外协、有效日历与停机、资源与人员资格、报工与正式原安排、不重排窗口与成员。结果为相同、变化或未知，双方保留是否保存、原值、具体出处；归档保存时间和编号标明出处，目录统计计数独立显示，真实成员及生产字段（含实际报工时段）承担一致性判断；已保存试调的不重排冻结成员读保存记录里的 `frozen_operation_refs`（保存时取验证器认定的冻结集合，`trial/service.py` 的 `prepare`；读取由 `core/models/workbench_trial_scenario_archive.py` 的 `scenario_snapshot` 按形状准入；保存任务在唯一绑定处 `facts/trial_scenario_archive.py:bind_scenario_rows`（查看与采用共用）按永久行的 `source_row_ref` 绑回本草稿的来源行，工序、安排与原始工作只由那一行持有（保存后被 `wb_trial_closed_rows` 锁定），绑定行另记 `draft_row_ref/draft_task_ref` 指明来自哪条草稿行；载荷只存保存时的执行状态与保护判定，绑定之后再核冻结成员是本方案真实工序的子集）。算法参数独立为实验维度，优化目标另行判断；旧缺项、已知0、False、合法null和明确空集合保持各自含义。
- `history/metrics.py:project_history_metrics`复用共同交付、资源、需求、切换及决策投影，算法保存统计和旧摘要保留自己的版本、范围与来源。资源缺省窗口由`history_entries/metric_window.py:history_window`从保存来源的排产起点起固定7天，可统一调整窗口天数或指定所有来源共用的绝对窗口；缺起点或起点读不出为窗口未知。实际起止、资源成员、占用分子和容量分母随条目返回。`history/metric_gate.py:gate_history_metric`依次核对生产条件、目标、指标充分性、单位／版本、范围、真实覆盖成员和资源窗／容量分母，成立时才提供同条件改善。
- `history/queries.py`统一排序、20／50分页、过滤外选中条目及明确基准。`projection.py`生成当前页走势、范围变化标记、连接判断与成对结论（稳定性指标 `changed_operation_count` / `machine_change_count` 恒携带非空 `comparison_baseline` 标识 `"candidate:<ref>"` 或 `"plan:<ref>"`，跨不同基准自动断线并拒绝同条件差值）；未知或口径不一致保留断点和观测原数。查询及导出共享请求内来源缓存与条件对照，分页不另建事实来源。`export.py:read_history_export/write_history_export`读取筛选全集与完整成对字段，CSV输出一个分区，XLSX追加指标口径、比较范围和数据缺项；批次总量同时保留数值、已知小计、真实覆盖成员、单位、版本和保存出处，数量缺项进入同一缺项表；原数、空值、类型和出处随文件保留。另：正式计划范围导出入口（`GET /api/workbench/v1/plans/<plan_ref>/export`，`plan/queries.py:export_workspace` + `plan/export.py`）先核验并读取执行种子分段（`read_execution_seed_segments`，超限或残缺时以 `plan_unavailable` 明确拒绝，不静默回退单资源包络），对多段自制执行种子按 `occupied_segments` 逐段导出真实设备、人员与时段，并以实际导出总行数做容量校验与响应头计数。
- 设计依据：[历史走势与同条件对照](../features/2026-10-14-decision-history-trends/decision-history-trends-design.md)。本节记录新增只读职责，求解、接收、保存归档、试调及正式采用继续沿原事务入口。
