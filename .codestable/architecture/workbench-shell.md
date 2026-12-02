---
doc_type: architecture
slug: workbench-shell
scope: 工作台离线外壳、领域服务、受管运行及恢复边界
summary: 工作台拥有事务与持久结果，内存绑定和真实出口共享准备，显示模型分准备、布局、绘制
status: current
created: 2026-09-09
last_reviewed: 2026-11-11
updated: 2026-11-11
tags: [workbench, flask, offline, win7]
depends_on: [ARCHITECTURE]
implements: [workbench-foundation-read-loop, workbench-production-workflows]
---

# 工作台宿主与领域边界

## 当前边界

`/workbench` 和 `/workbench/trial` 支持15个视图，侧栏12项；计划甘特/交付风险及报表/复盘通过页内页签组织：`/workbench?view=gantt|delay|review` 按 `web/routes/workbench/navigation_metadata.py` 的 `VIEW_ALIASES` 落到所属页签，`read_navigation` 解析的精确导航上下文继续生效；站点根路径 `/` 重定向到 `/workbench`，旧多页路由以及 `app_new_ui.py`、`start_new_ui.bat`、`ui_mode` 双入口分支均已退役，全系统收口为唯一生产宿主入口 `app.py`（`create_app()` 无模块导入副作用）。主数据、工艺、批次、候选生成和采用、正式计划、试调、执行台账、实际甘特、复盘报表、工时校准、值班台和系统维护均通过真实领域服务接线。本文记录现行 v52 单机离线定型后的工作台落地职责（2026-11-10 `A0`～`A5` 收敛阶段曾以当时 Schema v45 为阶段基线，后续已统一推进至 `CURRENT_SCHEMA_VERSION = 52`）；前期单次准备重构见[单次准备执行记录](../refactors/2026-10-15-single-pass-workflow/single-pass-workflow-refactor-design.md)，全局收敛裁决见[全局架构收敛路线图](../roadmap/aps-architecture-consolidation/aps-architecture-consolidation-roadmap.md)（文内指向旧路线图与历史重构文档的链接仅作演进背景，现行行为以本架构文档现状章节与当前代码为准）。

## 职责

- `app.py` 与 `web/bootstrap/factory.py`：`import app` 保持零文件/数据库/线程副作用，`create_app()` 注册 `web.routes.workbench`，在开库前检查一次实际维护窗口。普通请求消费 runtime 的内存运行状态；static/health 走轻量路径。真正到期的自动维护才进入原维护 owner 与 journal 准入，失败沿原503或存储错误传播；请求关闭和恢复继续由既有生命周期协调。
- `web/routes/workbench/assets.py` 校验本地 manifest 和引用文件；资源不完整时宿主明确503。`pages.py` 提供启动信息和只读 JSON 协议，不执行 SQL。
- `core/services/system/workbench_overview.py` 使用已提供的连接及路径进行只读投影；不补配置、不读日志正文、不校验备份、不生成备份。失败、未知和0分开。
- `frontend/workbench/app/` 全部采用显式 ESM 模块（`shell/main.jsx`、`theme.js`、`shared/network/transport.js` + `read-arrival.js`、`shared/session/`（`command-session.js`、`query.js`、`result-slice.js`、`paged-read.js`、`write-basis.js`、`preview-session.js`、`subject-lifecycle.js`）、`shared/ui/Table.jsx` 及各领域页面/Model/精简 Contract/API），彻底移除业务 `window.*` 全局变量与对本机受控 DTO 的重复算术/字段表/排序重验；`Contract` 负责响应信封、请求身份/快照绑定与外部输入校验（`localStorage` 仅用于主题、密度、经办人初值与阅读视图偏好，不持久化写命令意图），领域 `Model`（如 `PlanGanttModel`）负责显示数据准备，不计算或保存正式业务事实。
- 壳层与基础样式内聚于 `frontend/workbench/app/styles/`（含 `colors.css`、`typography.css`、`spacing.css`、`index-inline.css` 等，由 `app/styles/index.css` 显式按序 `@import`），本地字体与图标位于 `frontend/workbench/app/assets/`（`MicrosoftYaHei-Regular.ttf`、`logo-mark.svg`、`lucide-LICENSE`）；旧 `frontend/workbench/prototype/`、`static/workbench/prototype/` 与 `import_prototype.py` 均已退役。原始 `前端设计/` 不被构建改写。
- `scripts/workbench/build.py`（配合 `compile.cjs` 构建期 resolve 插件）在开发机调用固定版本 `esbuild`（`0.25.12`）将 `app/` ESM 源码与固定 React `18.3.1` vendor 离线编译打包，按 `app/styles/index.css` 显式顺序合并样式，并将 `app/assets/` 同步发布到 `static/workbench/`（`app/main.js`、`app/theme.js`、`app/workbench.css`、`app/assets/`、`asset-manifest.json`）。目标机 Chrome 109 不需要 Node、`esbuild` 或外网。

## 服务包结构（2026-09-20 起，2026-11-11 收敛）

- `core/services/workbench/` 按业务簇分子包，根目录保留跨簇协调件 `commands.py`（命令事务与同事务幂等回执）、`command_prefetch.py`（命令事务外有界预取协调件）、`messages.py`（共享文案）与 `decision_file_export.py`（排产决策对比与历史 XLSX 的 spawn 编码边界：路由交入自己的写文件函数，它只依赖 `core.models`）。业务簇子包：`facts/`（只读事实与叶子助手）、`plan/`、`execution/`、`run/`、`history_entries/`（决策历史条目写入、条件摘要与目录原语）、`history/`、`trial/`、`report/`、`dashboard/`、`process/`、`resource/`、`material/`、`batch/`、`calibration/`、`outsourcing/`、`system/`、`master/`。
- 簇之间只允许单向依赖：结果侧 `facts ← plan ← execution ← run ← trial ← report ← dashboard`（`trial` 单向依赖 `run` 公开约束原语 `candidate_adoption_constraints.py`、`schedule_occupancy_constraints.py` 与 `schedule_row_constraints.py`，正式计划占用约束在 `plan/occupancy_constraints.py`，分件范围与试调约束内聚于 `trial/piece_scope.py` 与 `trial/constraints.py`，彻底解开 `run ⇄ trial` 循环；`history_entries` 只依赖 `facts`，`run`、`trial`、`history` 都可依赖它；`history` 依赖 `facts`、`run`、`trial`、`history_entries`），主数据侧 `facts ← process ← resource`，`batch`、`calibration` 在其上，其余只依赖 `facts`。完整方向表见 `.codestable/roadmap/foundation-boundary-governance/workbench-cluster-layering.md`；当前依赖核对由 `tools/scan_import_cycles.py` 与质量治理入口执行。
- 各业务域统一遵循“**进门先验轻量修订指纹（`snapshot_ref` / `WorkbenchSourceRevisions`）→ 按实际用途经显式事实作用域（`batch/scope.py:BatchFactScope`、`process/scope.py:ProcessFactScope`、`resource/scope.py:ResourceFactScope`、`execution/field_workspace_scope.py`、`execution/actual_gantt_scope.py`、`trial/piece_scope.py`）取完整关系闭包（如 `batch` 列表/导出与单实例维护免拉无关全表、报表读取经 `WorkbenchReportFacts.read_snapshot()` 复用单一 `PlanReadContext` 上下文、现场报工经 `FieldWorkspaceReadScope` 与 `WorkbenchFieldQueryRepository` 按范围加载并按需投影报工台账）→ 显式事实作用域单向传参**”，彻底清退 `self._snapshot` / `self._route_preview` 临时属性偷渡与 `dict` 子类伪仓储。
- 子包 `__init__.py` 只有 docstring，没有转发导入或懒导出；搬模块用 `tools/move_modules.py` 一次改完所有调用方。

## 请求与恢复

HTML -> 提前应用主题 -> manifest本地脚本/样式 -> React宿主 -> 同源领域API -> 校验实际消费字段 -> 展示数据。读请求有时限，卸载或切换工作区取消旧读取。错误显示重试，不静默读取样例。主题偏好与业务状态分开。

没有可回绑读取快照的响应统一由 `web/routes/workbench/read_context.py:unbound_snapshot()` 生成元数据，`snapshot_ref` 固定为 `null`、`as_of` 与绑定快照同为工厂本地秒级时间：系统概况、系统维护读取与操作结果、排产运行与受理查询、候选与试调正式采用预检、试调采用回执、外协登记预览（取本次请求时刻）、日历文件导入预览和工时校准采用预检（取证据生成时间）。其余领域读取经 `bind_read_snapshot` 按真实事实和 scope 绑定读快照。工作台请求与排产作业的时刻只有一个来源：factory 用 `web/runtime_host.py:install_wall_clock` 在 app 上装工厂本地墙钟，测试应用照样装自己的钟。响应元数据的时刻按请求性质只取一次：读请求和预览在路由入口用 `read_context.current_snapshot_time()` 取一次，显式传给 `bind_read_snapshot(..., as_of=)` / `unbound_snapshot(as_of)` 和需要时刻的读服务，读服务不自带时钟；带 `snapshot_ref` 的续读沿用快照原 `as_of`（`read_snapshot_time`）；日历预览的创建时刻、过期起点、快照时刻和登记表清理共用这一次；外协登记、排产受理、报工撤销三个预览服务接收路由传入的 `now`，不自取。写命令的回执或写后返回的快照在命令执行完、组装响应时取（系统维护操作回执），不在入口取。命令服务与排产作业持有同一个可调用墙钟，落时、确认重验和作业起止各自现取，每次调用只取一次：排产受理在受理命令的检查里取一次，用同一个时刻定受理时间和排产检查的物料日；工艺确认时刻在写入时取一次应用墙钟，经 `core/services/process/workflow_state.py:confirmation_stamp` 换成 UTC 微秒 `Z` 文本显式传下去，同一次文件导入确认的所有路线共用这一次：路线确认由 `core/services/workbench/process/route_plan.py:confirm_route_plan` 按刚写入的路线计划直接盖戳（不回读重验），`record_confirmation` 只管归属与工时两个阶段；正式采用的采用时刻在写入时取一次、正式计划头与历史条目共用，试调写入时刻同样。排产检查只有已复核批次的批级齐套按物料日判定，物料日由调用方显式给出（排产检查路由取本次请求时刻，与响应 `as_of` 同源）；未复核批次和工序级齐套不看日期，计算、历史重分类、试调与采用复核都不取日。资料总览的列表、详情、定位与导出统一读取该 scope 下的当前资料：无票首读或定位签发新票取本次 `as_of`，持票续读统一保留首次签票的 `as_of`，导出同时回传实际导出条数；过期或 scope 不符沿原 `snapshot_stale` 表达。永久实体引用、短期上下文和页面偏好各有独立职责。

## 单次准备与架构收敛后的当前实现

- **事务与计算**：工作台拥有预检/受理共享准备（`PreparedBusinessInput`）、worker、候选保存和正式采用。批次与工序编辑由工作台 `core/services/workbench/batch/` 承载，原 `ScheduleService` 与 `schedule_orchestrator.py` 已退役；候选计算经 `compute_candidate_run`（组装 `SolverInput` 与持有单一缓存 `CalendarEngine` 的 `SolverResources`）直接调用 `run_candidate_comparison`，计算阶段使用明确版本上下文，正式采用单次验证约束后经 `plan/official_persistence.py` 落库。
- **共享事实**：`ProductionFactsCapture` 拥有一次事务快照的原始表、最新正式安排索引与资源执行事实；`PreflightFacts`、`PreparedBusinessInput`、`BatchFacts`、`GenerationFacts` 和 `DecisionSource` 消费已取得内容。worker 同一次副本核对与输入准备共用 capture，写锁内的新事实仍在实际采用或完成事务取得；资料总览续读保真首次快照 `as_of`，工艺分页在页码校验通过后再签发写令牌。
- **搜索与档案**：`NativeSchedulePreparation` 和 `SharedDecodeSession` 拥有固定工序、参数适配、资源、拓扑与断点准备，请求表达真实变化。真实解码出口取得安排编号，阶段和目标同步使用档案小视图；未验证 trial 未命中时只保留临时编号。报告消费编号及评价标量，完整来源在 events，最终发布物化结果与选中证据。
- **内存 token**：`web/public_token_registry.py` 直接保留 `ReadBinding`、`WriteBinding` 和预览/文件对象；共同规范事实按组共享，小键服务签发复用。binding 不再做 JSON 编码后解析，逐行 token 不再各包一份大事实。读写绑定直接引用各自所需值，写入口寿命由自身 expiry 决定；等待写锁后的实际到期检查和锁内当前事实比较继续执行。
- **规范化、写入与命令回执协议**：日历、资源、工艺及报工的原始输入在共同领域入口规范化，写入者返回实际 ref、revision 和时间供响应使用。单机离线架构下 SQLite 业务写动作由前端单次确认意图（`shared/session/command-session.js` 的 `useIntentKey` / `useCommand` 及各自定义写会话）在内存中固定唯一 `request_key` 与完整已发命令参数及后续动作元数据，直接返回执行结果：
  - 遇超时、断连、响应体读断、非法响应或 500/503 等结果未知异常（`!confirmedUncommitted`）时，保留原键与冻结负载、冻结当前草稿，并在反馈区/写弹窗直接提供自包含 `replay()`（「重试核对上次结果」）按原编号幂等重放，不依赖最新读状态或临时子弹窗；关闭、取消、重预检、换来源或切页签前统一经 `WorkbenchGuards.confirmLeave` 确认后显式调用 `abandon()` 放弃原意图。
  - 区分写票真失效与同票可纠错 `409`：实体快照表单（批次物料、工艺工时、基础资料、停机、日历单日等）遇 `409 constraint_conflict` 属同写票可纠错冲突，修改草稿后照常 `clearRejection()` 重提，不锁死旧写票；仅 `stale` 类写票失效（`stale_write`/`snapshot_stale`/`context_stale`/`entity_not_found`）锁定旧写票直至刷新接受新基线/新写票，单次预检确认与试调/值班台状态跃迁按被拒 `write_token` 锁定非纠错拒绝直至重预检换新票。
  - 旧 5 类 SQLite 命令回执 lookup 路由（`web/routes/workbench/commands.py` 及各领域回执查询路由）、`GET /api/workbench/v1/system/results/<request_key>`、`WorkbenchVoidedRequestKeys`、`POST .../void`、`pending-store.js`、跨标签页未决锁、跨刷新恢复与 `RunDataContext` 均已退役；瘦身版 `WorkbenchCommandReceipts` 仅做同事务 `request_key` 幂等重放与执行台账/校准/看板/运行等外键及采用历史锚点。
  - 系统文件维护动作（`backups/{create,delete,restore}`）不携带 `request_key`（严格接收 `{write_token, input}`，v2 `.system-journal` 不存 `request_key`），结果未知时不提示重按重放，而是提示勿重复提交并按 `job_ref` 与维护记录核对上次结果；异步排产任务经 `GET /api/workbench/v1/scheduling/runs/<run_ref>` 查询；停机恢复期由外层 WSGI 传输层 `web/bootstrap/workbench_system_restore_status.py:RestoreStatusTransport` 只读 `.system-journal` 为 `GET /api/workbench/v1/system/restore-host` 与 `GET /api/workbench/v1/system/jobs/<job_ref>` 作答、不开库（`host.job_ref == null` 表示归属待确认而非历史记录），重启后以恢复后数据库为准。JSON 最终信封在 `web/api_responses.py:json_response` 编码 UTF-8 并直接发送该字节；独立文件在自己的真实输出边界编码。
- **显示和查询**：计划与实际甘特把固定事实准备、可见成员/布局与绘制分开；Canvas 生命周期归 `GanttPresentation.useCanvasPaint`，搜索只更新筛选与轻量汇总，宽度只改变几何，滚动只选择可见区。列筛选由 Enter 或已有按钮提交；资源热图直接消费后端已有桶。报表工序详情使用 `plan + detail` 的窄 DTO，响应信封由 `shared/network/transport.js`（`envelope` / `parseFailure`）统一校验，快照非空与计划/工序身份绑定由 `frontend/workbench/app/ReportAPI.js` 的 `requireSnapshot`、`readView` 与 `detail` 核验。普通读取统一经 `shared/session/query.js` 的 `useQuery(load, deps, { enabled, keep })`：身份变化、停用或卸载时中止在途请求，晚到的响应不写入，取消（`AbortError`）复位为不在加载、也不算出错；`result` 只代表当前读取身份，导出和写入只读它；`shown` 是展示保留值，传了 `keep` 时，同一 keep 的新一轮读取进行中继续给上一次结果，只接续一段连续的读取，以出错或停用结束、或 keep 换了就不再保留，没传 keep 时等于 `result`；`reloadAndWait()` 重读并等这一轮结算（可另给这一轮用的读取函数），被新请求顶替、停用或卸载时以 `AbortError` 拒绝。计划页依附结果的按需子读取（原安排对照、完整工序衔接图、班表时段）经 `shared/session/result-slice.js` 的 `useResultSlice`：分片只属于加载它的那个结果对象，展示值跟 `shown`，加载状态和错误只跟当前 `result`。无票的多页读取经 `shared/session/paged-read.js` 的 `readPagedPage`：目标页大于 1 时先读第 1 页，按服务端交出的 `page.pages` 夹断目标页，再钉住首读返回的 `snapshot_ref` 读目标页；已持票时直接单次请求。
- **启动和维护**：启动协调器在开库前校验维护记录并仅向宿主交接已验证布尔标志，不再交接预捕获维护记录列表；普通请求读取内存停止状态并在开库前检查维护窗口。当前 Schema 52；普通启动检查结构，低版本非空库拒绝启动、不执行历史增量升级迁移；恢复先由 `core/infrastructure/backup.py:admit_backup` 对所选备份做前置只读准入（先做 SQLite 低层物理与索引完整性检查（`PRAGMA integrity_check`），随后由与启动共用的 `require_current_database` 核对 0 表空库、业务表结构与 `SchemaVersion`），已标定的旧版/新版返回 409 `backup_version_incompatible`，无法读取、损坏、0 表空库或结构不完整返回 409 `backup_integrity_failed`，均不写维护记录、宿主保持就绪；通过后建保护副本，再用准入过的只读连接整库覆盖主库，覆盖成功即结束，只有覆盖失败才用保护副本回滚；生产事实归档只有一种形状 `columns / tables / revisions`（见下文“共同事实与存储”）。

## 共同事实与存储

- 排产事实新鲜度排除只写审计 `OperationLogs` 和仅驱动维护间隔的 `SystemJobState` 内容及其自增序列；真实 Schema 和业务输入仍参与核验。访问驱动自动备份不使排产候选保存误报输入变化。
- 候选以 `WorkbenchRunCandidateTasks` 为安排正文权威，档案（`artifact_json`）只保存引擎独有追溯与验证结论，键集由 `facts/candidate_artifact.py` 的一份键表定义（`ARTIFACT_FIELDS`、`SUMMARY_FIELDS`、`METRICS_FIELDS`、`COMPLETION_FIELDS`、`RESULT_TRACE_FIELDS`、`VALIDATED_PAYLOAD_FIELDS`），业务字段 `BUSINESS_FIELDS` 定义在 `core/services/scheduler/run/schedule_candidate_plan.py`，收据摘要与候选档案共用：写入（`run/result_preparation.py` 的 `_candidate_artifact`）与采用比较（`validated_payload_record`）共用这份键表；读取时 `CandidateStore._candidate_record`（`facts/candidate_store.py:35`）经 `admit_artifact` 一次准入完整嵌套键集与展示值（D3-5）：名称非空，`algo_mode`、`sort_strategy`（档案只存这一个策略键）、`dispatch_mode`、目标方向为合法取值；`origin` 按 `schedule_candidate_plan.origin_fields` 精确键集，评分范围按 `scoring_scope_record` 的同一键表；展示指标为存储数值，`util_defined` 为布尔，`incomplete_batch_ids` 为非空字符串列表；结果追踪与 `validated_payload` 的工序集合互相对应；结果追踪不存工种，候选任务标签、基准、试调与两条采用快照的工种一律从生成期归档工序取（`facts/candidate_facts.operation_type_identity` 一处），新排外协与种子同样带真实工种。`_candidate_record` 再核档案 `sequence` 与候选行一致、`scheduled_op_ids` 条数等于行的 `task_count`；读者直接索引。采用时重新验证候选安排：安排明细与任务账本逐行核对，其余验证记录用 `validated_payload_record` 与档案里的 `validated_payload` 比对（`run/candidate_adoption_validation.py` 的 `_check_artifact_payload`）；执行事实不在采用时重读：写锁内 `check_admission_current`（`run/candidate_adoption_storage.py`）用 `matches_recorded` 比对全部 `PREFLIGHT_SOURCE_KEYS` 修订，全匹配即直接 `restore_execution_projections(capture["execution"])` 恢复受理归档（与 worker 同一条路），报工台账与执行状态读到的每个表与列都在这组修订触发器覆盖之下，由 `tests/workbench/test_source_revision_read_coverage.py` 的授权器测试锁定；预检与受理经 `ExecutionLedgerReader.project_operations` 同一轻量读取（`include_history=False`）。`CandidateStore.tasks()` 核对序号连续、行数等于候选行的 `task_count`，产出带类型的行（起止为 datetime、`locked` 为 bool），表只存起止微秒（`start_us = end_us` 表达点事件）、不存文本时间列；行身份、来源、起止微秒的类型与范围、`start_us <= end_us` 与锁定值域由表结构定型。
- 新保存试调的 `snapshot_json` 只保存元数据与有序永久行引用，任务正文来自 `WorkbenchTrialScenarioRows`；正文只存保存时现场才有的执行状态与保护判定，其余字段由绑定的来源草稿行、草稿存档和方案头里的核对结果在读取时按草稿同一任务投影重新得出（`trial/projection.scenario_tasks`）。完整命令回执承担精确 replay；读取解析保存内容及永久引用，落档、采用和迁移承担实际内容确认，旧摘要、历史编码和记录保留原值。
- 排产配置字段、Snapshot、转换和权重公式由 `core/models/schedule_config_runtime*` 统一维护；服务层只补页面元数据与错误标签。可变配置输入仍在算法边界验证；同次候选参数覆盖和默认保留窗口共用原始配置读取。
- 原生优化器在会话创建时准备固定拓扑和实际输入适配，decode 只重建动态进度并消费请求优先级；独立原始算法入口继续适配真实原始输入。
- 普通维护状态使用运行 owner 的内存状态；启动、文件维护接受、真正到期自动维护及明确历史读取在实际边界取得 journal 记录。写动作直接返回结果，停机恢复期按 `job_ref` 查询维护任务状态。
- 页面 context 与 scroll 由共同导航 owner 保存；普通 read 生命周期和已核实 Blob 的 DOM 保存进入已有共享机制。领域响应、业务归属和写前/写后核验各自保留；读取卸载或切换作用域时会中止在途请求，不存在跨标签页队列、跨域互斥锁或跨刷新原命令恢复。
- **负载上限两档（读取侧）**：按工序数、任务数定的上限只在 `core/models/workbench_load_limits.py` 定义，读者直接引用。前端不保留这些值的副本，超限时显示后端带数字的提示。单窗 `MAX_WINDOW_OPERATIONS` 为 20000 道工序，用于计划读取与导出、报表、试调和校准。批次列表 `MAX_WINDOW_BATCHES` 与它同值（每道工序只属于一个批次），用于排产检查、试调、现场实际甘特、现场记录、批次页定位和全选。单窗响应 `MAX_WINDOW_RESPONSE_BYTES` 为 32 MiB，报工条数 `MAX_WINDOW_REPORTS` 为 50000。实际甘特整窗与 CSV 的字节上限是 `actual_gantt.MAX_ACTUAL_RESPONSE_BYTES`，试调是 `workbench_trial.MAX_TRIAL_BYTES`，两者都是 256 MiB，按满载实测定值。现场实际甘特、现场记录的读取、任务详情、模板和导出都用 POST，范围（含批次列表）放在 JSON 请求体里，不受请求行长度限制；旧的 GET 地址返回 405。单次自动排产的上限见[排产调度](service-scheduler.md)。

## 界面共享层

- 应用样式集中在 `frontend/workbench/app/styles/`（含 `colors.css`、`typography.css`、`spacing.css`、`index-inline.css` 等壳层与基础样式，以及共享控件、表格框归口的 `21-table-frame.css` 和各工作区样式），由 `app/styles/index.css` 显式按 `@import` 顺序登记合并为 `static/workbench/app/workbench.css`，本地字体与图标由 `frontend/workbench/app/assets/` 输出至 `static/workbench/app/assets/`；正式表格统一由 `frontend/workbench/app/shared/ui/Table.jsx` 原生渲染语义化 `<caption>`、`<th scope="col">` 与列宽拖拽手柄，不再运行时动态插入 `<style>` 或挂载后遍历 DOM 补属性。视口预算、表内双向滚动、吸顶表头与固定关键/操作列共同保证长表可用。`WorkbenchScrollShadows`在壳层挂载一次，按实际遮挡给表格框打`data-overflow-left/right`，固定列只在遮住其他列时显示滚动阴影；表头`word-break: keep-all`不在中文词内折行。顶栏是唯一可见页面标题，工作区重复的`h2`以`wb-page-title`视觉隐藏、副标题以`wb-page-context`作上下文行；工作区根统一`padding: 0`，灰底加白卡，KPI 条统一四格，甘特滚动框按行数自适应到上限。间距字面量按`--space-1..6`接线，行高有`--wb-line-*`三档，圆角统一`--wb-radius-control`。
- `WorkbenchFormat`区分工厂本地日期文本与带时区的实际时刻；空值和非法值分开处理，显示层不另加业务取值范围。`number/percent/hours`接受`{ digits, trim }`：trim 保留录入精度（最多 digits 位），录入类工时、报工累计与候选对比指标用它而不是 1 位摘要；-0 归零显示。报工时间经`FieldContract.date`保留秒。`WorkbenchTerms`统一界面术语，`WorkbenchReferences`把完整引用与诊断收纳到可展开区域，保留原始内容；值班台来源只折叠诊断码、`*_ref/*_key`与完整十六进制引用，`business_code`、`kind`等业务字段保持可见。
- `ResourceControls.jsx` 和 `WorkbenchControls.jsx`（配合 `shared/ui/Button.jsx`；旧 `WorkbenchListControls` 已退役合并）提供字段错误、空态、分页、弹窗与详情。`Button`的禁用原因分`inline`与`tooltip`两种呈现，表格操作列和工具栏用 tooltip（title 加视觉隐藏说明），表单与页面级主动作保持 inline；`Issues`把相同消息合并为一行并标注条数。分页档位由领域消费者明确给出，游标模式不虚构总数。详情按业务条目更换内容并管理焦点；只读自动预览可显式保持原焦点。密度由`WorkbenchDensity`共享订阅和保存，切换行距时保持字号和数据不变，保存失败明确显示。
- `WorkbenchGuards`（`useDirtyGuard({ owner, dirty, message })`）按 owner 登记未保存草稿及本会话在途/结果待确认（`unconfirmed`）的写入意图，不再维护独立的全局 `locked` 守卫登记；`WorkbenchGuardHost` 通过共享 Modal 呈现确认，避免核心守卫反向依赖 UI。导航、同文档前进后退、编辑器关闭、重预检/换来源与切页签前均查询同一 `confirmLeave` 守卫，拒绝时保留 URL、页面和输入，确认放行后显式调用 `abandon()` 放弃原意图；确认框不再次拦截自己，结果未知的当前确认意图冻结草稿并提供自包含 `replay()` 按原编号重放核对，不静默按可放弃草稿直接丢弃，且不再存在浏览器 `pending-store`、`localStorage` 持久命令恢复、跨标签页未决锁或跨刷新恢复；确认等待期间受保护条目全部保存或卸载时，守卫自动放行并关闭空确认框。
- `PlanSelectionModel`只在没有明确或恢复上下文时选取唯一可读的当前正式计划。选中计划或候选后目录可收起并重新展开；从候选目录切换对象后归还展开入口焦点，外部进入不抢焦点。`ActualGanttWindow`仅计算显示窗口和命中区域，按时间中心与可见时长恢复刷新/跨宽度视窗，保留原`axis_span/as_of`、点工序和真实持续时长。
- `FieldDraftModel/FieldEditorFields`仅为新建报工生成可清除的建议，并限制“上一条”的来源与复制字段。保存继续必须经过成功回执、重新读取和新的可写上下文；补齐、更正、保留草稿继续沿同一确认会话，遇未知结果时保留原内存 `request_key` 以支持重按触发服务端 `WorkbenchCommandReceipts` 同键幂等回放。任务详情位于列表滚动框之外，避免编辑器被表格高度预算裁切。

界面验证通过普通 pytest 中的工作台 Node `vm.Context` 契约统一入口（`tests/workbench/test_ui_refinement_node_contracts.py`，由 `scripts/workbench/compile.cjs` 调用宿主 `esbuild` 打包注入沙箱）执行，并可按任务需要做现场浏览器检查（旧 opt-in 浏览器自动化通道已退役，详见 `../reference/tools.md`）；日常检查与最终 HEAD 门禁的命令与证据边界统一见 `../../开发文档/README.md` “质量治理入口”。

## 已接后端

- v20增加`WorkbenchEntityRefs`、`WorkbenchCommandReceipts`及资源生命周期触发器。引用跨进程稳定；更新保留、删除重建产生新实例。复合内部键采用百分号/分隔符转义，覆盖NUL及UTF-8/UTF-16，不改业务字段。物料批次引用查找有独立索引。
- `WorkbenchCommandService` 拥有最外层 SQLite 事务（`execute` 与两轮有界预取 `execute_prefetched`，两者均将 `admit_ticket` 作为必填契约），先在锁外查询已提交回执（精简回执仅按 `request_key` 核对 `action`、`context_ref` 与 `input_json` 规范文本，完全一致即命中，不一致直接报 `request_key_conflict` 冲突，不再重解析旧值）；未命中时先执行 Step-0 纯内存核票（`admit_ticket_or_replay`，若拒则进 `BEGIN IMMEDIATE` 复查一次同键并发重放后释放锁重抛），通过后才执行锁外预取或进入 `BEGIN IMMEDIATE` 写锁内复查回执，随后校验短期编辑上下文、执行领域动作并原子落不可变回执。领域拒绝（`WorkbenchCommandRejected` / `BusinessError` / `ValidationError`）原样抛出；存储或事务异常经 `TransactionManager.transaction()` 回滚后统一映射为 500 `storage_failure`（回滚或提交失败则标记连接不可信并继续抛出错误）。回执不保存短期 token，仅承担同事务 `request_key` 幂等重放与外键/采用历史锚点（单机离线版不提供独立回执 lookup 路由）。此服务不用于系统文件维护或恢复。
- `web/routes/workbench/materials.py`开放真实物料列表/详情、新增/修改/删除API。领域动作由`WorkbenchMaterialService`（`core/services/workbench/material/service.py`）承担，保留省略字段及`BatchMaterials`事实；NULL库存不显示成零，未配置阈值不声称低库存。
- v21显式资源表不替代旧授权；旧班组表已退役（仅保留旧班组编号只读回传），也不回填猜测值。资源领域服务复用旧增删改保护，`resources.py`暴露有限类型的公开实体/永久引用和短期上下文；统计过滤发生在分页前。坏资料仅影响相应指标并明确问题，真实存储故障仍拒绝读取。
- `OperatorQualificationService`同时供资源统计、可选资源池与固定人员校验使用；`core/services/scheduler/calendar/operator_shift.py`由无连接 `CalendarEngine`（`core/services/scheduler/calendar/engine.py`）调用，管理端日历输入规范化由 `CalendarAdmin`（`calendar/admin.py`）承担（原 `CalendarService` 已退役），个人日期覆盖优先，全局休息与许可仍约束班次；月读用 `CalendarEngine.with_global_rows` 派生引擎，共享父引擎不可变时段事实缓存并隔离日期、跨夜、前缀与断点派生缓存，逐日生效投影与月合计由 `resource/calendar_reading.py` 的 `effective_calendar_day`、`month_stats` 给出。旧完成/冻结事实不参与新资格校验而被误改写。
- 物料`material_actions*`负责服务器预览登记、短引用与真实文件下载，确认仍使用原子SQLite命令。文件导出只读；批删及增量导入整批回滚。只把2000行限制用于导入。
- `calendars.py`月读和单日/范围维护只修改全局WorkCalendar。公开投影区分编辑字段、原存储字段和实际生效工作窗，不泄露内部revision/history；原始预览留服务器。DATE在仓储统一ISO字符串，不截断datetime或做UTC转换。
- `ResourceLive` 给资源页传宿主入口 `host`（`hostEntries`：导入/导出/批量/目录/附属资料/日历文件，附属资料种类由按钮指定），并挂载各独立向导；组件按领域从 `resource-api.js` 的 `forNamespace(ns)` 取本命名空间单例。`resource-api.js` 验证同源、协议与提交状态；`frontend/workbench/app/shared/session/command-session.js`（导出 `useCommand` 与 `useIntentKey`）是单次确认会话的纯内存同键门闩与重放原语（首个 `await` 前用同步 `ref` 防连点，同一确认意图在内存中绑定唯一 `request_key`、`writeToken` 与冻结请求负载，遇未知/瞬态异常冻结草稿并暴露自包含 `replay()` 按原编号幂等重放，经 `confirmLeave` 确认后显式 `abandon()` 放弃；实体快照表单遇同写票可纠错 `409 constraint_conflict` 允许改草稿后 `clearRejection()` 重提），不持久化生产输入或短期令牌，不存在 `localStorage` 持久命令恢复、跨标签页队列、跨资源/跨领域全局互斥锁或跨刷新原命令恢复，未确认提交时不自动换键重试。一张票还能否发起新写入由写入依据登记表 `frontend/workbench/app/shared/session/write-basis.js` 判定：登记表只记每张票被服务端明确判过期的时刻；读取结果的到达时刻由 `shared/network/read-arrival.js` 在 `transport.js` 的读取出口（GET 与预检 POST）登记一次，命令回执不登记，两者共用同一个只增不减的进程内时钟。拒绝之前到达、带这张票的读取不能再写，拒绝之后重新读到的即使票串相同也可用（写票与读快照票同表）。`useCommand` 自带一张登记表 `command.ledger`，`submit/replay` 的明确过期拒绝自动登记冻结的原票；预检、解析等不经命令会话的请求由 `rejectSent(ledger, 实际送出的票, error)` 登记（对象不存在的 404 不登记）。分工：哪次读取供给写入、它是否已被判过期、最近一次刷新是否失败，归向入口供数的那一层（宿主工作区，或每次开窗自己重读的窗口）用 `useWriteBasis(ledger, 主查询结果)` 持有，子窗重读成功 `publish`、失败 `fail`；草稿建在哪份资料上、新资料来了是自动接纳还是等人工核对，归编辑器；已发出但结果未知的命令归会话，按原键原票原载荷重放。各编辑器“刷新最新资料”走 `shared/session/preview-session.js` 的受守卫读取 `useGuardedRun`（有未决命令先确认离开，加刷新锁，核请求代次、主体与未决意图后才发布），预检走建在它上面的 `usePublishedPreview({ tokenOf })`：一份已发布的预检能否确认只由它回答，确认被明确拒绝（`useCommand` 交出拒绝事件 `rejection = { writeToken, error }`，实际送出的票就是 `tokenOf(当前预检)`）时按票撤下，重检被服务端明确否决（`confirmedUncommitted`）或属共同过期时撤下，两种都只撤值、保留错误；新预检发布成功即结束同一命令上一笔拒绝的反馈（`clearRejection({ includeStale: true })`）。`shared/session/subject-lifecycle.js` 的 `useSubjectLifecycle` 只管主体还在不在（退役、出域）。批次详情的主体退役归宿主 `BatchWorkspace`：打开批次的权威详情读到 404 即退役，停供新写、移出勾选、去掉旧快照重读列表；批量修改、删除、复制与工序更新确认窗能否确认由宿主预检会话给出（`confirmable={previewSession.value === dialog.preview}`），窗内不另存资格。
- 非物料`resource_actions/resource_file_exports`按白名单类型开放预检、三字段确认、CSV/XLSX模板和下载。服务器保留完整原预览/字节，公开令牌仅短引用；导入限2000行，完整导出与显式批删不沿用该行数限制。scope固定自制/外协类别，未展示旧字段只读回传，不开放新写入口。
- `WorkbenchResourceFileRepository`为导入冲突核对提供所需引用，将真实SQLite DATE对象规范为ISO日期，保留datetime原义；个人日历/旧授权继续参与删除约束和预检后的过时保护。导出读取当前范围内实际输出列，覆盖完整筛选结果。
- `ResourceRail`消费真实资源统计与本周日历只读投影。标准工时未配置不填样例值，显式/服务默认/无许可/坏资料分开。工种文件待核实状态独立保留category，跨资源命名空间不混用。
- 计划查询已通过`core/services/workbench/`的公开领域层与`web/routes/workbench/`接到目录、分析和甘特UI。内部计划目录/页仍只负责内部数据，不直接序列化内部行号；公开计划和任务引用跨进程稳定，快照与范围另外核对。

## 当前业务与宿主

- 资源、工艺三步确认、批次三种文件导入、复制及批量操作已接领域服务。预览与原子命令保留旧授权、隐藏字段及已有业务事实，不因新UI未展示而清空。
- 排产由`web/bootstrap/workbench_run_runtime.py`及`workbench_run_lifecycle.py`管理实际worker、持久受理、候选、运行锁与停止等待。候选选择只读，正式采用必须明确确认并核对执行快照和版本。
- 空排产配置在应用启动时由`web/bootstrap/schedule_config.py`仅在空表时原子初始化 14 项默认运行配置字段（不再建立内置预设方案或配置来源记录）；已有缺项或坏值不自动补齐。预检和候选计算继续读取严格快照，不在请求或只读计算里初始化配置。
- 试调持久草稿与正式采用分离；共享与分件工序保留原引用、单件前置关系、计划应做量和整批量。合法零时长是计划点，不占资源，也不自动成为实际完工。
- 分次报工、补齐、更正与撤销走追加台账 `WorkbenchProductionReports`，未知数量和工时不补零。实际甘特、复盘、报表及工时校准消费同一已核实事实，交付风险不把缺工序或局部完工当作完整批次完成。
- 值班处理状态与业务风险分开。系统备份下载只解析已登记公开引用，文件存在不等于可恢复；`workbench_system_restore*.py`与`workbench_request_lifecycle*.py`负责排空连接、停止worker、恢复状态及冷启动核对，恢复不走普通行命令。

## 历史专题与验收记录

以下保留各次专题交付时的历史背景、业务说明和证据范围，其中指向旧路线图（`../roadmap/...`）与阶段方案的链接仅作演进背景；当前输入、token、命令会话、输出、显示和 Schema 职责以本文前面的现状章节及对应代码为准。

### 2026-09-28 工艺与外协一致性

- `process.groups_confirm`复用阶段预检与回执协议，按永久工序/组引用增量新增、调整、拆分和解除外协段。合并段周期只解释一次，旧逐序周期保留但不参与合并段的生效投影；整段换供应商保持组身份。页面共用能力选择器，并在已确认保存、详情刷新失败时开放父页面恢复入口，保留未存工时草稿。
- v33 的 `BatchExternalContexts`保存各批次工序的外协规则；新建、实例复制、分件、明确模板更新分别捕获或复制来源，不在排产时回查当前模板。旧库只记录升级时可核实资料并标记来源。批次逐序维护不能拆开合并段改派供应商，预检和输入构建独立核对冻结组与实际成员；历史候选试调仅使用该候选自己的归档事实。

### 2026-09-15 手动整改实现

- `ResourceControls.jsx`统一本地 `trash-2`、展开/收起与搜索图标，`20-controls.css`统一按钮图文和筛选对齐，`21-table-frame.css`提供单层表格框及编辑列分隔。所有可达删除动作使用垃圾桶和可见文字。历史归档：当时可达管理样例的三项共享组件曾移至 `SystemSampleControls.jsx` 并经早期已退役的 build-order 放在资源控件之后、SystemLive 之前（后续均已随“管理样例”下线与 `esbuild` 模块化打包一并退役）。
- 工艺归属保存继续走 `stagePreview` 与 `process.source_confirm`；明确保存时提交全部有效工序的确认内容，实际解除外协组关系仍单独列出影响。`ProcessHoursEditor.jsx`拆分自制/外协表，`process_zero_hours.py`在事务内按内容绑定的确认记录决定是否要求零值确认，工时文件读写复用相同规则。既有批次不随模板修改自动变化。
- `batch_template_validation.py`提供必要资料完整性结果，详情与更新预览共用；`batch_template_preview.py`生成逐工序前后变化及设备/人员指定清除列表。更新确认重新检查模板与批次快照并原子替换。更新请求只接受空对象（Round 22 已删除旧客户端 `strict_mode` 字段与 `template_validation_required`），不允许宽松复制缺项资料；旧模板缺少确认记录与资料实际缺项分开判断。
- 历史归档：早期跨恢复数据上下文（`run_data_context.py` / `data_context_ref`）与浏览器本地 pending 重查机制已随 v52 单机离线收口退役，现行排产查询直接按 `run_ref` 读取当前数据库任务与结果。
- `OperatorMachinePermissions.jsx`在人员详情维护既有设备资格集合，后端复用 `OperatorMachineService` 与原资格检查，无新授权表；界面以预览/确认保存全量关系，保留未展示的旧字段，不从工种技能推导全部设备权限。
- v32 在同一可回滚迁移中安装两项追加扩展：`WorkbenchOutsourcingSourceConfirmations`与`WorkbenchProductionReportVoids`，共2表10触发器。只安装空结构，旧来源空值、旧出生事件、报工修订和回执不改写。`migration_state.py`严格校验两项结构，缺表/错误触发器不能以空数据继续读取；原 v25/v30 安装器及冻结历史 schema 保持原合同。
- `core/services/workbench/outsourcing/source.py`（`resolve_source_binding`，仓储 `workbench_outsourcing_source_repo.py` 只读事实）按出生记录、首次登记确认、当前完整关系解析来源；已有证据与当前实例冲突仍拒绝。`source_resolution`用于说明与快照，不改变稳定的 `source.identity`。普通外协登记事务同时追加外协单、成员、事实、来源确认和回执；首次登记后来源解析方式变化不会使更正误认成新对象。
- `production_report_void.py`负责撤销预览及事务重查，`FieldVoidEditor.jsx`当时沿普通命令回执恢复链确认（现行 v52 已统一收口为 `command-session.js` 单次确认会话的内存态门闩与同事务 `request_key` 幂等重放，无跨刷新原命令恢复）。中立的 `ExecutionLedgerReader`只把有效报工放进 `reports`，投影（`ExecutionProjection`/`ProductionReport`）只含净执行事实，不带写令牌、更正历史或已撤销报工；任务详情与撤销预览在出口经 `core/services/execution/projection.py` 的 `history_view` 组装更正历史和 `voided_reports`（完整历史用于审计），任务详情再由 `facts/execution_projection.attach_context` 附上写令牌，报表窗口带历史读取时经 `correction_view` 只附更正历史；现场、实际甘特、风险、复盘、报表和校准共用该事实集合。候选基线直接复用受理归档中已归约的净执行投影，不用当前库事实污染历史基线。
- `resource_utilization_metrics.py`以 `available_occupancy_v1`共用区间运算，`utilization_calendars.py`读取逐资源日历和停机。班表内占用取并集与可用区间交集，分母不乘效率；累计负荷、重叠与班表外占用另列。已有严格计划 DTO 的历史 `occupied_hours`仍是自然跨度并集，显示层使用 `available_occupied_hours/inside_available_hours`；报表、值班台和计划占用读取同一内核。已有资源占用率入口仍为 planned，未新增独立 actual 占用率页面。
- `TrialCatalog`以实际 candidate/plan来源初始化，`preview_create`经 `trial_policy.public_source_identity` 投影 `admission.source.identity` 为只读 `base_identity`（候选来源的 `run_ref` 取自来源唯一的 `source.run_ref`）。试调来源按 `OfficialTrialSource | CandidateTrialSource`（`facts/trial_origin.py`）分型，`TrialOrigin` 与各读方只按类型判别；草稿存档只存候选来源的 `run_ref`，它的生成归档在建草稿时随候选读入、读已存草稿时只在 `trial_policy.load_draft` 由运行记录读回一次。草稿与已保存场景的标签分别由 `DraftLabels`、`ScenarioLabels`（`trial/preparation.py`）给出：新槽位（当前安排带本槽位需求）在场景里只认保存时的冻结标签，缺了就是空，不回退到来源；试调正式采用与切换统计共用同一套判定。草稿验证仅报告真实约束，正式采用仍由独立预检授权；UI/对比CSV只过滤已识别的历史能力说明码，原始JSON与保存历史不重写。`report/exports.py`（原 `report_exports.py`）区分行级“数据缺口”和全局“统计说明与待补资料”，下载结果显示实际文件名和范围。
- 采用完整性检查复用`preflight_checks.stored_date`处理正式SQLite连接的DATE对象和规范文本，保留齐套日与其他约束。排产受理与试调建草稿各存一份按范围裁剪的生产事实归档（`production_capture.scoped_archive`）：表集固定为 `SCOPED_ARCHIVE_TABLES`，每张表的 `columns` 等于当前声明列、行按列位置存，另记来源版本 `revisions`；只在存储边界经 `validate_production_archive` 准入一次，按名取值统一走 `table_rows`/`ArchivedTables`，试调创建时的现场表与存档表经 `TrialOrigin.tables` 同一读接口。排产受理前按读取同一 64 MiB 上限检查归档字节数。Worker 计算前／保存前和采用检查只比来源版本（`matches_recorded`/`matches_admitted`）。SQLite仓储读取原存储类型，DATE转换器不改变事实表示。
- `AdmissionBaseline._execution` 按基准版本自身归档 `Schedule` 安排与所选批次、基准版本所涉批次的完整批次闭包（`closeout_scope`）核验捕获执行投影，要求闭包内工序全部覆盖且仅允许范围外存在归档身份的有效完工实绩，同时逐项核验当前任务身份（仅基准版本自身安排携带 `task_ref`）与归档报工数值。历史大范围沿既有上限核对，最新版本对照行只取基准版本自身安排、不混入旧版本工序，也不读取当前库补历史。
- 校准样本明确区分没有逐次报工与已有报工字段缺失；无报工的派生缺口合并，独立的来源/历史异常检查保留。导出说明反映已接入的预检采用入口；采用仍要求当前模板版本至少5条合格样本；v39 起采用记录可追加，人工保存、Excel/CSV 导入和校准采用共用 `ProcessTemplateHours.revise` 修订当前模板，旧批次与历史计划不反写。旧永久锁表和单模板一次采用约束已退役。
- 文件导出清单中已声明的参考列不进入导入写DTO：物料创建时间和资源原始只读资料在预检`reference_fields`中明确列示，批次兼容原八列模板和包含状态的九列清单，状态只供参考。未知列、公式、必要字段、文件指纹、并发和原子确认仍按原合同检查；导入文件不能恢复人员原设备权限或覆盖系统时间。
- `FieldWorkspace.done`保存后同时更新当前`task_ref/operation_ref`，没有任务时一起清除；原计划、搜索和日期范围保留。任务切换不复用入口工序引用，后端继续拒绝真正错配；已成功保存后的读取失败不自动重复提交。
- `ResourceWorkspace`用写入依据持有列表与详情读取，基础资料表单（`ResourceForms`）在持有者现值换成新读取时即接纳：编辑表单经`rebaseDraft`三方合并换基线，保留用户已改字段、更新未改字段，新增表单直接换用新的新增依据。从父表单自己完成班次/设备组维护后统一刷新选项并重读本记录的写入依据；目录维护确收后宿主`ResourceLive`推进宿主版本，背景资源列表与汇总随之重读，不再额外要求“已核对”；未知维护结果和后续并发变化仍不自动放行或重提。

#### 独立功能补验中的接续修复

- `core/services/workbench/trial/execution_anchors.py` 在新草稿创建与验证时按批次隔离复用 `build_execution_guardrails_from_projections`（已结案批次走 `_closed_out_anchor`、合并外协组实际周期走 `_merged_group_anchors`）：已完工工序固定为真实起止和资源；已开工未完工（`started`/`partial`）或实绩不完整的报工不再按原计划时长推算预计结束，而是直接触发执行锚阻断（`execution_anchor_unproven`，草稿可保留但标记为当前不能正式采用）。`original.execution_anchor`保留依据，`original.arrangement`仍保存原计划对比；公开DTO校验固定安排一致且不可编辑。旧保存场景不重写，旧计划时段与真实固定冲突时返回`scenario_execution_anchor_outdated`。齐套、前后序及最终采用保护不放宽。执行锚的连续性守卫只核试调包含的工序（`origin.operation_refs`，含合并外协组伙伴），试调范围外已结案的批次不进守卫。占用核对的下界取来源排产起日零点与非执行锚试调行最早开始中更早的那个（已完工实绩锚不拉早范围外保护起点），由 `TrialValidator` 经 `trial/facts.occupancy_live` 补读这段时间里的范围外历史实占，草稿准入比较基准（`live["execution"]`）仍按来源窗口；已完工且按实绩锚定的试调行以 `trial_actual` 计为历史实占，历史实占彼此重叠不报冲突，可调试调行压到它上面同时报安排重叠与 `execution_resource_overlap`。
- `TrialAdoptionBlocked`只接收定型的`AdoptionConflict`（`core/models/workbench_trial_adoption.py`：code、消息、`batch_id`、`task_ref`、`related_task_ref`、`field`），把实际阻止采用的问题统一为blocker级别；内部工序编号在结构上进不了公开问题与409 `conflicts`（后者只收带批次或任务定位的问题）。草稿warning和原保存快照不变，避免采用预检把真实业务原因误判为响应损坏。
- `system_log_snapshots.py`在进程内保存有界、不可变的读取窗口。日志翻页/CSV/ZIP沿原token和范围读取相同内容，主动刷新才读新日志；15分钟、最多32份/64MiB，过期/淘汰/重启/恢复数据代次变化均要求刷新。原完整日志、慢请求写入、公共快照设施及备份写操作不变，不用浏览器回传内容拼导出。
- `PlanDetailsUI`任务详情/计划负荷及`TrialResults`资源表统一使用班表内占用分子，完整安排与班表外占用另列，保留后端旧跨度字段兼容语义；`TrialContract`拒绝缺失班表内分子的响应。`material_actions_context`只对公开预览副本转换UTC创建时间，私有快照与库内UTC不动。
- `master_overview_process`按实际路线/归属/工时阶段给出下一步指引，零值说明只用于真实未确认0。现场直接子弹窗在`35-field.css`设置一致高度预算、固定头尾及可滚动正文，长文件预检不再将确认按钮推出矮屏；不改文件与事务协议。

以上描述源码职责与合同；本轮程序专项、真实UI结果、迁移保留证据及未覆盖动作分别记录在[执行盘点](../roadmap/workbench-manual-remediation/execution-20260915/implementation-and-coverage.md)，不作为整系统手动通过声明。

### 页面状态与故障

- `templates/workbench/index.html`先给可读启动状态，并由独立watchdog显示资源错误或启动超时，不依赖末尾主脚本自己报告缺失。
- `WorkbenchBoundary.jsx`隔离工作区渲染错误，保留侧栏和同对象重试。启动信息或核心资源损坏时提供重新加载入口，不渲染虚假业务页面。
- `WorkbenchNavigation.js`维护精确页面context、辅助历史状态及滚动位置；显式规范URL不被另一对象的旧history覆盖，无效定位不静默扩大为全部范围。
- `WorkbenchPageContext.jsx`让各领域显式登记已验证的只读选择和筛选，不保存写表单、不重放请求；待核实写入当时由旧命令恢复协议负责（历史背景；现行 v52 已收口为 `command-session.js` 单次会话内存态门闩与同键重放，不再提供跨刷新原命令恢复）。各域接入与实际回返验收仍在收口。
- `WorkbenchCaption.jsx`只消费领域DTO的真实方案身份、版本和范围。页面切换或卸载清除旧信息，无所选方案不显示样例。主题焦点返回同步不改业务状态。

### 统一交互控件

- `templates/workbench/index.html`以`body.aps-workbench`限定工作台样式和事件范围，不影响旧入口。`main.jsx`常驻挂载公共样式、下拉/日期浮层及数字微调器，后续工作区复用同一套控件。
- `WorkbenchControlStyles.jsx`沿用原主题变量和本地Lucide图标，统一按钮、输入、单选、勾选、滑块、文件选择、分页、展开状态和键盘焦点。工具区32px，编辑字段36px，控件4px圆角；导航、日历格和甘特条保留各自语义与尺寸。
- `WorkbenchControls.jsx`和`WorkbenchSelectMenu.jsx`替代原生下拉菜单、日期/月份/时间弹层；浮层限制在视口内，长选项换行并内部滚动。弹窗内使用局部portal，Esc只关当前浮层，随后恢复原控件焦点；日期支持鼠标、方向键及手输。
- `WorkbenchControlBridge.js`通过原生属性setter及input/change事件更新原React控件，不替换输入节点，不改变保存命令。`WorkbenchNumberControls.jsx`用受控portal添加微调按钮，保留min/max/step、空值和无效输入，处理卸载、重绘与禁用。
- `WorkbenchDatePickerModel.js`使用工厂本地日期字符串和浏览器原生约束校验，不以UTC转换日期，不猜测未填的时间。保留原value attribute作为step基点；时间增减按钮与其他数字微调器一致。
- 所有资源本地交付，不新增目标运行时或依赖。编译使用Chrome109支持的对象展开，避免多个独立脚本生成同名Babel全局辅助函数。系统的文件打开/保存窗口继续由操作系统负责，页面内触发按钮及状态提示使用工作台样式。

### 验证边界

2026-09-12界面质量层补充：

- `navigation_metadata.py`提供导航分组/视图别名与受控导航声明`NAVIGATION_RULES`，`pages.py`下发`nav_groups/view_aliases/navigation_rules/help_url`；声明按页登记地址可定位入口（`url`）与可恢复状态变体（`restore`），显式`?nav=`由`read_navigation`、`history.state`与页间定位由`WorkbenchNavigation.admit`各准入一次，各页只核取值。菜单显示集合与15视图可达集合分别验证；帮助复用现有只读手册路由，壳层通过`WorkbenchNavigation.helpUrl`附加`src=当前视图URL`，手册页据此渲染返回链接。计划中心页签条由`WorkbenchNavigation.historyView`按声明变体判定，在排产历史上下文中隐藏；报表/复盘页签切换（`preferSaved`）整体恢复目标页签自己保存的上下文（范围、主题、分页、选中、滚动），只有首次进入才沿用当前范围与返回来源；两个页签各自保留范围是验收锁定的既有设计。
- `app/styles/`按令牌、外壳、控件与领域样式显式排序发布（历史归档中的早期原型导入快照机制已随 `prototype/` 退役收口至 `app/styles/` 与 `app/assets/`），资产索引登记发布路径。JSX不再通过runtime style块改变层叠顺序。
- `WorkbenchGuards`管理按owner登记的未保存内容与在途/未确认写入意图（早期独立全局命令锁定标记现已退役）；`WorkbenchGuardHost`单独负责共享Modal呈现，避免classic-script依赖环。导航、历史前进后退、编辑器关闭与外部离开遵守同一退出决定，拒绝时保留URL/页面/草稿。
- 历史归档：早期 `WorkbenchListControls`（现已退役并合入 `ResourceControls.jsx` / `WorkbenchControls.jsx`）区分页码与游标分页，档位由既有领域API决定；`WorkbenchDetailPanel`统一用户主动打开后的焦点与返回，自动预览不夺走首屏。共享Field负责字段说明与首错聚焦，错误编号保留在可展开的诊断区域。
- `WorkbenchFormat`区分工厂本地文本和带时区时刻，超大整数字符串单独无损分组；`WorkbenchTerms`统一同义业务术语。格式层不新增领域取值约束，不把未知补零。
- `WorkbenchDensity`只保存本机显示偏好。计划默认选择不覆盖明确来源，实际甘特显示窗口与服务器数据范围分离；报工继续操作只在原回执确认并取得新写入上下文后启动。
- 历史归档：早期独立工作台截图／几何／交互曾按旧 opt-in Playwright 浏览器入口运行（该通道现已退役；现行日常 UI 契约统一由 `tests/workbench/test_ui_refinement_node_contracts.py` 通过固定版本 `esbuild` + Node `vm.Context` 沙箱执行，现场浏览器检查按任务需要执行）。

前期专项测试及双尺寸双主题浏览器证据继续保留，不能将旧局部通过重记为最终快照通过。2026-09-16接续时G3/G4/G5/G7与G1放弃已闭环，正向试调采用和最新主实例激活继续收口，具体状态见执行盘点。270587be…的355输入hash及导航92/92只属于22:41冻结阶段，后续已有新修复与b71675b…页面回验，不再把旧构建称为当前最终证明。历史5000同资源工序、四个完整候选的正式隔离测量为122.728285375秒，只绑定当时冻结快照，不自动覆盖最终HEAD。

完整门禁的仓库入口仍为`scripts/run_quality_gate.py`，这是工具事实，不是本轮执行授权。以下为 2026-09-15 历史交付记录：当时用户明确禁止全门禁，仅执行相关专项、构建与手动浏览器验证（旧 opt-in 浏览器自动化通道现已退役，现行日常契约见 `tests/workbench/test_ui_refinement_node_contracts.py`）；未提交工作区不声称clean-worktree proof。历史迁移路线的归档、旧UI退役状态见`../roadmap/workbench-prototype-migration/round2-progress-20260910.md`及同目录`legacy-retirement/`；当时覆盖见上述执行盘点。Win7打包、真机与最终发布仍排除。代码归档不是业务数据库备份，代码回退与新数据保全分别核对，不用旧库覆盖新增事实，未应用的决定不作为已实现能力。

### 2026-09-21 界面全量审查修复

- “管理样例”下线（历史归档）：`SystemSampleControls.jsx` 删除并从早期已退役的 build-order 移出，`SystemLive.jsx` 只读本机数据；恢复状态标签以 `SystemRestoreStatus.labels` 为唯一来源，后端 `workbench_system_restore_view.py` 与之逐字对齐并由测试锁住。
- 共享控件：`ResourceControls.jsx` 的 Modal 在打开时记住启动器按钮，关闭后按“启动器 → 父弹窗启动器 → 最近可聚焦容器（`#wb-view-panel[tabindex=-1]`）”恢复焦点（vm 合同 `tests/workbench/modal_focus_restore_contract.cjs`）；带 tooltip 原因的 Button 改用 `aria-disabled="true"` 保持可聚焦并拦截点击。
- 壳层：`main.jsx` 最前面加 `.wb-skip-link` 跳到主内容；帮助链接带 `page=<view id>`，`page_manuals_registry.py` 以视图 id 为键；`theme.js`/`WorkbenchDensity.js` 值未变不通知；滚动记忆 200 ms 尾沿节流并在 `pagehide` 一次性写入。
- 样式 token：主按钮走 `--wb-primary-button-bg/-text/-hover-bg`（深色映射 `--ui-primary-hover` 底 + `--ui-bg` 字）；深色弹窗遮罩靠 `--wb-modal-backdrop-dim`（`backdrop-filter`）；深色表头底色统一 `--ui-surface-muted`；固定操作列阴影 `--wb-scroll-shadow-right/-left`；产能链收起态由 `section.rail[data-collapsed]` 驱动。
- 文案：`tools/ui_copy_glossary.json` 新增停用词“证据”，`scan.backend` 扩到 `core/services/execution` 及会经 `domain_failure`/`WorkbenchCommandRejected` 原样上屏的领域服务文件；`WorkbenchTerms.js` 新增 `refresh_latest`、`accept_latest`、`personal_calendar`、`plan_version`、`download_started`、`data_as_of`、`run_statuses`、`candidate_statuses` 等共享叫法。

### 2026-10-13 同次候选方案比较

- `RunCandidateWorkspace` 的 `analysis` 候选入口挂载 `RunDecisionComparison.Workspace`；首屏一次读取全部候选紧凑总览，按推荐、收益代价、当前选择动作和候选行表组织页面。默认常用指标，完整指标矩阵按需展开；运行搜索覆盖显示一次，算法角色归入选择依据。比较方式可选同次候选或受理时正式计划，采用记录按需展开。
- `RunDecisionAPI` 统一 envelope 和响应身份核对；指标单位、精度、改善方向和范围从服务目录消费，差值由服务计算。失败、跳过和待料暂缓显示保存原因与三轴覆盖。
- 所选候选、查看基准与甘特窗口进入现有 `WorkbenchPageContext`；甘特回跳恢复完整比较上下文。显式 URL 支持候选、运行、查看基准及成对时间窗，沿现有导航入口校验。
- 采用继续接 `renderAdoption` 的原预检/正式事务入口；CSV/XLSX 总览绑定同一比较快照。离线 JavaScript/CSS 现统一由固定版本 `esbuild`（`scripts/workbench/build.py` 与 `compile.cjs`；历史归档中的早期 build-order 顺序拼接已退役）静态打包，浅深主题使用工作台 token。
- 第 0、1 阶段交付与界面证据见 `../features/2026-10-13-decision-comparison-loop/`，后续能力按整体路线图推进。

### 2026-10-13 交付与工序影响

- `RunDecisionDetails.Pane` 在候选行表后按“总览 / 批次交付 / 工序变化”页签组织明细。批次显示双方全链完成状态、交期状态、完工与拖期差、改善/恶化及未排工序；工序按永久身份配对，每侧每道工序只有一行安排（候选任务 `UNIQUE(candidate_ref, operation_ref)`、正式计划 `idx_schedule_version_op_unique`），保留设备人员、执行、保护与保存的锁定标记。工时需求标注保存工艺标准依据，准备需求的实际排槽分解沿第 4 阶段建设。
- 明细查询使用所选候选、比较模式、基准和共同时间窗；全范围汇总与行筛选分别表达。批次/资源目录覆盖整个比较范围，分页前筛选和稳定排序，默认 20 行、可选 50 行，未知值排末，同值按永久引用排序。
- `RunDecisionAPI` 核对范围、基准身份、筛选、分页与快照。CSV 导出当前一个分区；XLSX 可导出完整比较，当前页签使用该页签筛选，其他分区使用共同范围，页码不限制导出。普通文本原样、null 留空、XLSX 数值保持数值类型。
- 批次/工序行可定位所选方案或比较基准甘特。正式归档通过 `decision/reference-workspace` 读取原安排，保持只读；候选甘特沿原工作区加载。缺时间任务保留在表格和详情，图中仅绘制有效时间。定位窗可覆盖目标安排，返回时恢复原时间窗、所选方案、模式、基准、页签及列表条件/页码/快照。
- 新导航沿现有 `WorkbenchPageContext`，显式 URL 校验工序引用和比较页签（完整指标即 `metrics` 页签）；正式只读上下文必须带运行、所选候选和正式计划身份，同次候选基准仅用于候选模式。旧候选分析、值班台、正式计划与试调前端消费共同交期、完成性和风险枚举。
- 第 2 阶段实施与独立验收已通过，记录见 `../features/2026-10-13-decision-delivery-impact/`。第 3 阶段已派发，第 4—8 阶段等待母任务继续派发。

### 2026-10-13 设备人员资源影响

- 方案对比沿紧凑候选行表增加资源页签，设备／人员共用一张资源影响表和逐日热力图。共同时间窗与 `resource_view` 随总览和明细请求传递；本次选批贡献／完整候选安排均标明正式覆盖缺口、未排和待料范围。
- 资源影响展示双方容量、班表内占用、独立工序需求、班外、重叠、占用率和逐日峰值。整窗容量加权汇总保留固定资源集合；Top10压力和增长可展开全部。筛选排序与20/50分页、热力图日期页分别控制显示，整窗摘要保持完整。
- 单资源逐日展示实际任务和冲突区间；资源／日期／冲突均能定位实际候选或正式归档甘特。甘特按永久资源身份过滤，正式完整视角读取全部归档安排；返回恢复原窗口、视角、类别、资源、筛选排序、列表／日格页和焦点。
- `navigation_boot.py` 接受资源页签、视角、类别和永久资源引用并逐项校验；当前页签内部查询与热力图焦点使用现有 `WorkbenchPageContext` 保存。所有直接URL继续带匹配的顶层view与nav.view。
- 资源／单资源逐日CSV和XLSX由同一服务输出全部筛选记录，完整比较包含资源影响；逐日入口追加该资源完整日期。资源覆盖及逐日冲突为原生数量，XLSX另附“覆盖工序”完整逐条身份、逐日“资源冲突”区间及实际成员；常用标记和来源独立表达。旧候选分析、值班台和试调按共同字段呈现容量、需求、占用及未知原因。
- 本阶段实施与独立验收状态见 `../features/2026-10-13-decision-resource-impact/`；产品继续使用本地静态资源及Chrome109构建目标。

### 2026-10-13 准备需求与工种切换

- `RunDecisionPreparation.Pane` 沿同一比较屏幕提供准备需求、工种切换两个页签。共同需求账由后端 `facts/operation_effort_evidence.py` 读取并校验保存的需求账、另读归档工序标准，前端 `RunOperationEffort` 呈现：准备、加工、排槽标准需求、原需求目标、本次执行目标／剩余量及来源；归档工序标准独立展开。历史缺账、已保存但未构造和保存缺项分别说明。准备需求明细每侧只有一个 `machine` 和一个 `arrangement`（`run/decision_preparation_queries.py` 的 `_prep_side`）：`arrangement` 无安排时为 null；`machine` 取安排的设备，候选侧没有安排时取受理需求保存的设备，都没有时为 null。导出的“基准安排记录 / 所选安排记录”两列各是一格明细文本：安排本身一条（安排永久编号、开始、结束、设备、人员、来源），其后每个实占段按顺序一条（实占开始、实占结束、设备、人员）；设备、人员写“名称（编号：永久编号）”，没有资源写“未记录”，没有安排写“无”（`run/decision_preparation_export.py` 的 `_arrangement_text`）。
- 准备汇总覆盖整次受理，区分实际新排、普通未排、合法暂缓和保留／执行／完成；切换汇总按共同窗口及资源视角。两页支持设备、各自业务条件、稳定排序和20／50分页，完整汇总和筛选目录保持原范围。
- 准备工序行可定位所选或候选／正式基准；事件行可定位同侧前序、后序。钻取消费保存的永久工序及真实安排行身份，返回恢复共同模式、窗口、视角、候选／基准和两页各自条件、排序及页码。URL白名单接受两个页签，内部查询沿现有保存上下文。
- 总览目录为52项，新增准备／加工8项和实际工种切换2项；准备范围变化使用中性差值，算法保存切换保持独立标签。CSV及XLSX同scope输出准备需求和事件双方原始值，页码只控制屏幕；旧候选、值班台和试调需求／切换读取复用共同投影。
- 第4阶段设计、验证与交接见 `../features/2026-10-13-decision-preparation-events/`。产品静态资产现由固定版本 `esbuild` 静态打包（早期 build-order 已退役），目标Chrome109。

### 2026-10-13 推荐、当前取舍与采用预检

- `RunDecisionRecommendation` 从后端消费三类推荐结论、完成性主因、固定选择解释和当前3+3主要取舍，原生展开保存规则、全部差值、完成集合及真实剩余需求。前端仅格式化数值、单位和状态，理由由共同服务生成。
- 当前查看候选与保存推荐分别显示。切换第三候选／基准后，保存推荐及raw最优／健康基准保留原身份，当前取舍按新基准读取。部分结果显示具体未排、合法暂缓和未知；搜索失败／跳过单列。
- 完成组按各成员独立候选身份读取完整批次分页清单，复用共同完成集合及剩余需求事实；概览保留有界样例。准备明细的 `work_scope=remaining` 与现有筛选取交集，分页、导出和返回上下文共用该条件。组内共同完成集合相同的候选仍分别读取其剩余需求。
- 聚合支撑按钮按保存推荐进入批次、资源、准备或切换页签，具体工序／事件沿真实钻取直接定位甘特；推荐移除安排时定位基准侧原安排，支撑仅采样实际已知变化。原比较的候选、基准、窗口、视角、页签和各列表查询作为 `return_to` 信封 `{view, context?}` 带入甘特并完整回跳；返回目标按 `NAVIGATION_RULES` 递归准入，SPA历史状态与显式URL共用同一份声明。
- 推荐、排产完整性与当前采用预检各有独立展示。采用仍由原入口读取当前preview并在事务中复验；试调保存后先进行采用预检，通过后再确认。值班台收益／代价接同一差值投影，保留其明确候选、选批和窗口。
- 推荐CSV/XLSX增加推荐说明、完成集合和剩余需求分行表，保存与页面一致的固定推荐、当前查看／基准、范围、版本、数值与缺项。第5阶段实施和独立验收状态在 `../features/2026-10-13-decision-recommendation/`；本节交接时第5阶段已通过独立复验，第6阶段已派发，第7—8阶段等待派发。

### 2026-10-13 优化过程阅读

- `RunDecisionComparison` 在候选表后挂默认折叠过程区，候选依据可打开指定过程成员；展开时 `RunDecisionProcess.Pane` 才读取，当前查看、比较基准与保存推荐继续保持各自身份。
- 外层列全部候选的真实计算来源、profile、候选来源实际使用的生成策略／派工模式／派工规则、候选自身／来源求解耗时、状态、停止原因和保存最终值。复用来源使用永久引用，已开始预算中断、未开始和失败各有实际覆盖说明。
- `RunDecisionProcessChart` 用本地SVG显示累计求解耗时与主业务目标、单位；同来源、完成性、目标范围及真实评价集合的已核验相邻点才能连线。搜索阶段变化保留连续的同集合过程，未排齐批次成员变化则断线；旧记录已保存`all_batches`且未排齐批次数为0时，共同投影确定空排除集合并保留连续性；部分旧记录缺评价成员时按离散点显示并说明缺项。无严格改善时固定展示全过程，改善聚焦按钮显示“无改善记录”并禁用。缺耗时点保留键盘详情；全部缺耗时的旧档明确使用已保存事件顺序。图形与分页数值表消费相同保存点，完整score仅用于详情。
- 记录表、圆点详情与键盘播报共用评价范围名称，完整性标注评价内应排／完整及评价外结果；完整批次子集的已知0直接显示，未知目标保持缺项。候选元数据中的最终值标为算法保存统计。
- 过程查询叶保存独立成员、attempts/progress、排序、20/50页容量、页码及snapshot。现有 `APSResourceSession` 处理刷新、取消与重试，`return_to` 返回链恢复第三查看候选、基准、窗口和过程叶。代表尝试只读取已保存结果，最终候选可进入原甘特。
- CSV分行及XLSX候选计算／进步事件／搜索阶段／代表尝试与屏幕共用读取协议，保留原数、单位、null和覆盖。离线构建（现已由固定版本 `esbuild` 取代早期退役的 build-order）按 Chrome109 目标编译两个过程组件，样式限定过程区。材料见 `../features/2026-10-13-decision-optimization-process/`。

### 2026-10-13 计划相关页面的共同信息层级

- 比较、候选／正式甘特、交付风险、资源负荷／班表及同义试调、值班台保留同一事实的一个默认展示位置。身份、范围、安排数量与操作各自归位；编号、读取时间、生成来源、精确边界、评分和数学说明按需展开，正常0值不扩成长句。
- 比较页统一安排现有导航和操作工具组，移除隐藏标题留下的空容器。范围复用`WorkbenchFormat.compactRange`与`compactDateTime`：默认分钟显示，同年缩短日期、跨年保留年份；原查询秒、小数、区间开闭和末端零工时边界保存在原值和详情，打开关闭编辑保持原范围。
- 甘特保留实际`as_of`时刻线并标为“本次刷新时间”，悬停显示分钟；读取日期零点不再另画。甘特详情操作位于图表工具区，原安排对照开启时显示对应图例，未选工序提示归入详情空态。
- 工序已排齐、预计完工、未安排和因缺料暂未安排表达保存安排；现场完工沿执行记录。缺料与其他未安排可以出现在同一批次，汇总按实际非零项说明。推荐主因使用当时目标、真实指标和并列／健康决定项，搜索过程的接受与正式采用分别命名。
- 班表突出可排总时长与时段，普通／急件效率分别折算标准工时并按需显示。资源工序起止合计、班次内实际占用、重叠区间长度、重叠重复计时和班表外占用继续消费各自字段，UI调整不改变计算。

### 2026-10-13 读取与临时编号计算清理

- 进程内读令牌直接绑定规范范围和实际来源状态，保留原`as_of`。正式采用来源状态由共同resolver明确给出可用性与缺项；原来源后补恢复、历史新增、运行非终态进度和查询范围改变仍使旧读取状态失效。
- 缓存键复用查询值、原audit或已留存文档。SGS输入及日历证据用原结构比较，物料行由共同排序序号生成。缓存与临时展示键沿实际业务身份生成；真实归档、命令回放、外部下载与文件更换核对各自承担原职责。
- 本地构建索引只登记来源、路径及字节；便携交付使用ZIP完整性和实际离线启动检查。全仓扫描、具体删除及保留用途记录在`../../evidence/sha256-cleanup/`。

### 2026-10-14 第二版原型正式接入

- 完成及已产出候选的部分结果由 `SchedulingWorkspace` 直接进入原 `RunCandidateWorkspace`／方案比较工作台；等待、计算中、失败及中断读取同一 Job 记录。批次业务名称、工序数量与目标来自接收时归档，接收／开始／结束时间保留保存精度，旧秒级记录明确其精度。
- 全部候选卡保留当前查看、固定对照与保存推荐三个身份。交期页默认列当前超期、缺料及其他未安排批次；差异页依据永久工序的时间、资源、供应商、来源和安排状态变化筛选。`selected_batch_ref` 在候选切换及两类甘特返回时保持，单一全宽详情分别显示当前工序链或真实前后差异。三项差异摘要读取服务端值，零变化中性、未知保留缺项。
- 候选名称、身份、指标和操作各有稳定区域，公共 `C.Button` 的外层 `.wb-button-host` 参与伸展；同排指标与footer对齐。整体未知但已有已知成员时，卡片明确显示保存的已知小计和集中待确认提示；完整覆盖与原主因保留在既有保存依据。窄屏页签按自然按钮宽换行，差异摘要以110px最小列宽换行，沿用系统字体与控件。
- 资源页共用 `heatmap.buckets`／`items[].cells` 表达小时、真实可排班段、天和周；跨夜班段计入起始日一次，次日仅显示延续入口。阈值及高负荷筛选使用返回的有效窗口，小时分页把实际显示时段写入 `filters.display_start/end`，列表、格子贡献工序和导出保持同源；全窗口指标单列。日期／时间和下拉继续走 `WorkbenchControlBridge`，原工厂本地时间及微秒保留。
- 计算过程进入独立页签，图形主线读取完整 `progress`，尝试散点读取完整 `attempts`，表格页码仅裁剪记录表。阶梯使用真实累计耗时；完整事件流为实线，采样缺口明确标注并吸附真实保存点，旧缺耗时记录继续按真实事件顺序显示。准备、切换、指标、采用预检及原始明细入口延续。
- 资源共同读模型为 `decision-resource-v4`：班表内冲突与保留安排跨度分开，跨度跨非工作时间不推断实际加工。正式计划资源主表和冲突详情读取权威班表内重叠时段；旧缺项显示未记录。页面和原生导出分别标注资源版本及原共同指标版本。
- 本轮实现、实际页面、原生文件和保全证据在 `../features/2026-10-13-decision-optimization-process/` 与 `../../evidence/prototype-integration/2026-10-14/`，实施验收与主对话验收分别记录。

### 2026-10-14 历史走势与同条件对照

- `RunHistoryWorkspace.TopicTabs` 在既有“排产记录”入口组织“运行记录 / 历史走势”，默认保留运行查找。`DecisionHistoryWorkspace.Session` 持有时间线、业务／同条件模式、日期、指标、基准、资源窗、筛选排序、条目／条件分页和选中项；查询消费只读服务，前端负责显示与阅读上下文。
- `DecisionHistoryChart.Chart` 与历史数值表读取同一当前页，图按发生时间排列，支持点选、方向键与Home／End。曲线消费每项指标的已知状态、单位、版本、范围和服务给出的连接标记；缺数值或时间保留可选择的条目，原数和具体原因进入详情。列表20／50分页与显示图页保持一致。
- `DecisionHistoryDetails.Details` 一处呈现三类发生身份（运行、候选采用、试调采用）、保存结果、具体来源、优化目标、生产条件八类逐字段行和算法实验配置。逐字段保留保存状态、原值和出处；同条件结论及逐指标成立依据由共同服务提供。资源详情分别列所选和基准的实际窗口、永久资源集合、占用分子与可排容量分母；缺省各来源起点固定7天与共同绝对窗口独立于时间线日期。
- `DecisionHistoryWorkspace.open` 以 `return_to` 信封把历史走势页状态带入原运行、原候选分析、原试调或正式甘特，各页沿 `return_to` 链逐层带上；`DecisionHistoryAPI.historyOrigin` 与 `runHistoryDestination` 经 `WorkbenchNavigation.origin` 沿链往上找“历史走势”和“排产记录”，`SchedulingWorkspace.HistoryReturn`与`TrialWorkspace`提供“返回历史走势”；`navigation_boot._decision_history_state`按共同query校验URL内选中、基准与图指标。返回恢复原时间线、模式、基准、指标、日期、资源窗、排序筛选、分页、选择及快照。
- 历史导出弹窗选择条目、生产条件、算法配置或XLSX全部分区。条目文件覆盖筛选全集，条件与配置对应选中条目及明确基准；页码只控制屏幕，下载仍走既有取消、错误和原生文件通道。三个历史组件及`36-decision-history.css`纳入离线构建（早期 build-order 已退役，现由 `esbuild` 模块图与 `app/styles/index.css` 显式登记）；完整历史说明同步`page_manuals_scheduler_outputs.py`与系统手册第6.3节。共同帮助按历史主题分别打开analysis与run章节，并附返回视图；缓存模块由宿主正常加载。
- 零匹配沿共同空态提供清除日期与状态筛选入口，保留时间线、指标、基准和资源窗；越页恢复第1页继续原快照。三组页签使用系统主题选中色与键盘焦点。条目、基准选择、图和详情统一消费目录`label`，运行序号从完整未筛选目录确定，发生时间保留独立字段。
- 代码入口：`frontend/workbench/app/RunHistoryWorkspace.jsx:TopicTabs`、`DecisionHistoryWorkspace.jsx:Session/Export`、`DecisionHistoryChart.jsx:Chart`、`DecisionHistoryDetails.jsx:Details`、`SchedulingWorkspace.jsx:HistoryReturn`、`web/routes/workbench/navigation_boot.py:_decision_history_state`。设计依据：[历史走势与同条件对照](../features/2026-10-14-decision-history-trends/decision-history-trends-design.md)；本节更新实现职责，阶段验收材料保持独立。

### 2026-10-15 统一优化与保存结果读取

- 新运行使用一次共同预算/解码/档案，发布1—3份实际业务代表；保存推荐、当前查看与比较基准仍各自持有身份。各目标winner可指向同一代表，部分结果依已知完成集合表达，目标搜索机会与安排完整性分别读取。旧4/6/8候选、weight/health/selection及复用/失败/跳过继续读取原保存值。
- Schema42包含v41的三类不可变`decision-read-v1`保存读模型，以及v42原生business_objective候选与四目标role。受理与完成事务构造读模型，查询保持只读，缺行/损坏/未知版本明确失败；历史升级沿显式迁移，不在首次浏览中补写。（现行 v52：决策读模型表不存版本列，也不再有版本名；旧库拒绝、不迁移。）
- 资源首开或父scope刷新调用一次`decision/resource-workspace`，同一快照/source返回完整summary与resources；资源错误保留已成功summary并沿原资源错误/重试入口表达。无可查看完成候选时resource_result为null。普通summary/resources/resource-days接口及各自token保持，资源分页/筛选/刷新只读资源；切页签或隐藏重开复用现有成功状态。
- 服务保留201等实际资源集合、完整候选范围和全窗统计，显示页仅决定完整cell/钻取投影；请求内日历、measurement和前缀统计共用。当前可见20×7与完整100日统计分别负责显示和计算；关闭的详细汇总保持保存内容，首屏以真实可见容量、占用、资源总数和热图判定。
- 过程页与导出沿保存字段显示“跳过执行次数”和“不同计算请求”；同一排法请求可多次尝试，跳过按次数记录。总运行耗时与首次发现时刻分开，保留原64/40等实际存档值和旧缺项。操作帮助同步同一口径。
- 当前共同runtime和真实阶段会话承担执行，固定图档、旧选择/health重算与旧独立缓存退出结果生成；内部图profile、SGS评分交接及decode checkpoint证书保持。配置退役四字段保留历史值，新页面只提交有效字段，旧客户端明确刷新。离线资产现由固定版本 `esbuild` 静态打包（早期 build-order 已退役），目标Chrome109。
- 实施与主验收分别见[统一优化feature](../features/2026-10-13-unified-scheduling-optimization/unified-scheduling-optimization-design.md)和`../../evidence/unified-scheduling-optimization/2026-10-14/`。U5质量/性能绑定其原冻结状态，U6整合与最终实页结果另存；Windows延期。
