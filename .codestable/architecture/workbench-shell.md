---
doc_type: architecture
slug: workbench-shell
scope: 工作台离线外壳、领域服务包分层、命令会话、界面共享层及恢复边界
summary: 工作台拥有事务与持久结果，内存绑定与真实出口共享准备，界面共享层统一读取保留、写后结算与离开守卫
status: current
created: 2026-09-09
last_reviewed: 2026-12-19
updated: 2026-12-19
tags: [workbench, flask, offline, win7]
depends_on: [ARCHITECTURE]
implements: [workbench-foundation-read-loop, workbench-production-workflows]
---

# 工作台宿主与领域边界

## 1. 视图边界与离线构建

- `/workbench` 与 `/workbench/trial` 承载 16 个工作台视图（侧栏 13 项，含「现场 → 外协收发 `outsourcing`」）；计划甘特/交付风险及报表/复盘通过页内页签组织，`/workbench?view=gantt|delay|review` 按 `web/routes/workbench/navigation_metadata.py:VIEW_ALIASES` 落到对应页签；根路径 `/` 重定向至 `/workbench`。
- `app.py` 与 `web/bootstrap/factory.py`：`import app` 零文件/库/线程副作用；`create_app()` 注册 `web.routes.workbench`，普通请求消费内存状态，仅真正到期的自动维护进入维护 owner 与 journal 准入。`web/routes/workbench/assets.py` 校验离线资源 manifest，不完整即返 503。
- 前端位于 `frontend/workbench/app/`（100% 显式 ESM，样式经 `app/styles/index.css` 按序 `@import`，本地字体与图标位于 `app/assets/`），由 `scripts/workbench/build.py`（`compile.cjs` + 固定 `esbuild 0.25.12` + React `18.3.1` vendor）预编译输出至 `static/workbench/`，目标机 Chrome 109 纯离线加载。

## 2. 服务包结构与单向簇依赖

- `core/services/workbench/` 根目录保留跨簇协调件：`commands.py`（命令事务与同事务幂等回执）、`command_prefetch.py`（命令事务外有界预取）、`messages.py` 与 `decision_file_export.py`（排产对比/历史 XLSX 的 spawn 编码边界）。
- 业务簇子包：`facts/`、`plan/`、`execution/`、`run/`、`history_entries/`、`history/`、`trial/`、`report/`、`dashboard/`、`process/`、`resource/`、`material/`、`batch/`、`calibration/`、`outsourcing/`、`system/`、`master/`。子包 `__init__.py` 仅保留 docstring，不重导出。
- **单向无环簇依赖**（无环性由 `tools/scan_import_cycles.py` 门禁检查，具体簇间依赖方向以源码现状为准）：
  - 结果与分析侧：`facts` 为零依赖叶子，`plan` 与 `history_entries` 仅依赖 `facts`；`execution` 依赖 `facts / plan`；`run` 依赖 `facts / plan / history_entries`；`trial` 单向依赖 `facts / plan / history_entries / run`；`history` 依赖 `facts / history_entries / run / trial`；`report` 依赖 `facts / plan / execution`；`dashboard` 依赖 `facts / plan / execution / run / outsourcing`。
  - 主数据、现场外协与校准侧：`outsourcing`（`outsourcing/commands.py`）、`batch`（`batch/execution.py`）与 `calibration`（`calibration/facts.py`）均依赖 `facts` 与 `execution`；`process`、`resource`、`material`、`system`、`master` 仅依赖 `facts`。
- **统一读取模式**：进门先验轻量修订指纹（`snapshot_ref` / `WorkbenchSourceRevisions`）→ 经 `facts/` 与子域显式 `*FactScope`（`BatchFactScope`、`ProcessFactScope`、`ResourceFactScope`、`FieldWorkspaceReadScope`、`ActualGanttScope`、`trial/piece_scope.py`）按用途加载完整关系闭包 → 显式单向传参。

## 3. 时钟单源、读取快照与命令事务协议

### 3.1 单一墙钟与快照绑定
- 工厂本地墙钟由 `web/runtime_host.py:install_wall_clock` 唯一安装于 Flask app。
- 读请求与预览在路由入口经 `read_context.current_snapshot_time()` 取一次 `as_of`，显式下传给 `bind_read_snapshot` 或 `unbound_snapshot`（系统概况/维护、排产运行查询、采用预检、外协/日历/校准预览等无可回绑快照接口固定 `snapshot_ref: null`）；持票续读沿用原 `as_of`；写命令回执时刻在写入完成时取一次；工艺齐全章统一经 `core/services/process/workflow_settlement.py:settle_part_workflows` 盖章。
- `web/public_token_registry.py` 直接在内存持有 `ReadBinding`、`WriteBinding` 与预览/文件对象，不做重复 JSON 编解码；等待写锁后继续执行到期与事实核对。

### 3.2 `WorkbenchCommandService` 与单机离线回执
- 拥有最外层 SQLite 事务：单步纯点读 CRUD 走 `execute`，含领域计算的写命令统一走两轮锁外三段式 `execute_prefetched` / `execute_prepared_prefetched`（`admit_ticket` 为必填契约）：
  1. 锁外查 `WorkbenchCommandReceipts`（按 `request_key` 核对 `action`、`context_ref` 与规范 `input_json`，一致即幂等重放，不一致报 `request_key_conflict`）。
  2. Step-0 纯内存核票（拒时进写锁复查一次并发同键重放）；随后最多 2 轮锁外 `prefetch`（Phase 1 短读并记 `write_stamp` → Phase 2 无事务校验、同戳短补读与预编码）。
  3. Phase 3 `BEGIN IMMEDIATE` 核回执、`confirm_in_lock(ticket, facts_changed)` 与 `write_stamp` 后纯写入并原子落回执；第 1 轮漂移重跑第 2 轮，第 2 轮仍漂移直返 `409 snapshot_stale`（零锁内重算）。
- `WorkbenchCommandReceipts` 仅承担同事务 `request_key` 幂等重放与外键/采用历史锚点（单机版无独立回执 lookup 路由、无浏览器 `pending-store` 或跨刷新恢复）；系统文件维护（`backups/{create,delete,restore}`）不走普通行命令，按前置 `job_ref` 与跨恢复 `.system-journal`（`RestoreStatusTransport` 在停机恢复期只读作答、不开库）核对。
- 备份恢复先由 `core/infrastructure/backup.py:admit_backup` 执行 `PRAGMA integrity_check` 与 `require_current_database` 准入（异版返 `409 backup_version_incompatible`，损坏/0 表/结构残缺返 `409 backup_integrity_failed`，均不写记录），通过后建保护副本再覆盖主库，仅覆盖失败时回滚。

### 3.3 共同存储与读取侧负载上限
- 排产事实新鲜度排除 `OperationLogs` 与 `SystemJobState`；候选正文以 `WorkbenchRunCandidateTasks` 为权威，`artifact_json` 键集由 `facts/candidate_artifact.py` 与 `core/models/workbench_run_artifact.py` 单点定义并在 `CandidateStore._candidate_record` 一次准入；36 键 `PREFLIGHT_SOURCE_KEYS` 触发器覆盖面由 `tests/workbench/test_source_revision_read_coverage.py` 锁定。
- **读取侧负载上限（`core/models/workbench_load_limits.py`）**：单窗 `MAX_WINDOW_OPERATIONS = 20000`、`MAX_WINDOW_BATCHES = 20000`、`MAX_WINDOW_RESPONSE_BYTES = 32 MiB`、`MAX_WINDOW_REPORTS = 50000`；实际甘特整窗/CSV 上限 `actual_gantt.MAX_ACTUAL_RESPONSE_BYTES = 256 MiB`、试调 `workbench_trial.MAX_TRIAL_BYTES = 256 MiB`。现场实际甘特与现场记录读取/导出统一走 POST 请求体（旧 GET 返回 405）。

## 4. 前端共享层与交互契约

- **网络与查询（`shared/network/`、`shared/session/`）**：
  - `transport.js` 统一响应信封与 `read-arrival.js` 到达时钟登记。
  - `query.js:useQuery(load, deps, { enabled, keep })` 管理取消与竞态：`result` 仅代表当前身份（导出与写入只读它），`shown` 为同 `keep` 连续读取期间的防闪烁展示保留值；`result-slice.js:useResultSlice` 管理依附结果的按需子读取；`paged-read.js:readPagedPage` 承接无票多页首读夹断与同票翻页；`hasPendingReads()` 合并已挂载查询、分片与在途读取请求，作为壳层滚动恢复的唯一判定源。
  - `command-session.js`（`useCommand` / `useIntentKey`）提供纯内存同键门闩与自包含 `replay()`：遇超时/断连/5xx 未知结果（`!confirmedUncommitted`）冻结草稿并提供「重试核对上次结果」；实体快照表单遇 `409 constraint_conflict` 允许改草稿后 `clearRejection()` 重提，仅 `stale` 类写票失效锁定旧票直至刷新；离开/关闭前经 `WorkbenchGuards.confirmLeave` 确认后显式 `abandon()`。
  - `write-basis.js` 维护被拒票据时钟登记表（`useWriteBasis`）与写票到期监听/即时拦截原语（`useWriteExpiry(expiresAt)`）；`preview-session.js` 提供 `useGuardedRun` 与 `usePublishedPreview`；`subject-lifecycle.js` 管理主体退役（404 停供新写）。
  - `write-settlement.js:useWriteSettlement` + `shared/ui/SavedResult.jsx` 统一写后读结算：重读期间锁关闭入口，成功由 `onSettled` 关窗交付，失败留窗提供「刷新保存结果」，手动关窗经 `dismiss` 补交回执（与 `onSettled` 互斥只交付一次）。
- **样式、布局与控件契约**：
  - 正式表格统一单层 `.wb-table-frame > table.wb-table`，原生渲染 `<caption>` 与 `<th scope="col">`；`.wb-table-frame` 为唯一横向滚动所有者，`WorkbenchScrollShadows` 管理遮挡阴影与小屏固定列释放（`data-sticky-release`）。
  - `shared/ui/detail-stack.js:useDetailStack` 按容器真实可用内容宽写 `data-detail-stacked="true"` 切换并排/抽屉，不按视口宽度判断。
  - `WorkbenchGuards`（`useDirtyGuard`）仅对三类算 `dirty`：在途提交、结果未决与真实用户草稿（只读加载、自动预检与 0 条预检不拦截）。
  - `20-controls.css` 与 `21-table-frame.css` 统一按钮 `[aria-pressed="true"]` 与表格行悬停/选中底色（`--ui-table-row-hover-bg` / `--ui-info-bg`），各工作区不另写行底色补丁（`test_frontend_contract.py` 锁定）。
  - 4 域 12 张表导入共用 `useImportFlow + ImportDialogShell`（后端表头匹配 `facts/file_headers.py`，问题清单导出 `facts/file_issues_csv.py`）。

## 5. 各工作台业务接入要点

- **基础资料与工艺**：资源/物料/日历（月读经 Go `CMD_PROJECT(BIT_CALENDAR_DAYS)`，输入规范化在 `resource/calendar_admin.py`）、工艺三步保存（齐全章自动结算，路线补绑工种三入口共用 `RoutePlan(bind_unbound)`）、批次模板生序/同步/钉住/撤出（`ScheduleBatchWithdrawals`）及资料总览按需详情加载。
- **排产与试调**：`web/bootstrap/workbench_run_runtime.py` 与 `workbench_run_lifecycle.py` 管理 worker、运行锁与停机排空；前端 `ReadRun` 在运行带进度时每 1 秒轮询，排队或失败按 `2→4→8→16→30s` 退避且连续失败满 60 秒暂停；试调前端由 `TrialWorkspace` 单点持有 `TrialEditSession` 与 `useDraftWriteState`。
- **现场报工、外协收发与分析校准**：报工走 `WorkbenchProductionReports`（14+2 列模板导出，14/16 列兼容回导），在制预计完工与暂停让机由 `execution/progress.py` 与 `execution/pause_settlement.py` 维护；外协收发独立侧栏 `outsourcing`；值班台停机重叠经 Go `CMD_PROJECT` 模式 1 区间树计算（超 `MAX_FACT_ROWS = 50000` 返 413），外协到期未登记输出独立 `unregistered_due_items`。

界面验证：纯 Node `vm.Context` 契约由 `tests/workbench/test_ui_refinement_node_contracts.py` 并入常规 pytest，界面交互改动须配合真实浏览器 CDP 点击核验；门禁命令见 [开发文档/README.md](../../开发文档/README.md) 与 [工具参考](../reference/tools.md)。
