---
doc_type: architecture
slug: ARCHITECTURE
scope: 项目架构总入口，覆盖 APS 整体结构、核心模块索引、分层硬不变量与长期交付边界
summary: APS 在 Win7 x64、Python 3.8、离线交付与纯标准库 Go 计算内核约束下的系统地图入口
status: current
created: 2026-04-27
last_reviewed: 2026-12-19
tags: [aps, architecture, win7, go-kernel]
depends_on: []
implements: []
---

# 智能排产系统（APS）架构总入口

> 状态：现状架构索引（对应 `CURRENT_SCHEMA_VERSION = 56`）

## 1. 项目定位与宿主入口

本项目面向 **Win7 x64、Python 3.8、离线单机** 场景，提供基础资料维护、Excel/CSV 导入导出、批次排产、多方案对比、手动试调、现场报工、外协收发、统计报表、工时校准及备份恢复。

- **唯一生产与开发宿主入口**：`app.py`（导出无模块导入副作用的 `create_app()` 与 `main()`）。
- **离线交付形态**：绿色便携 ZIP，内置主程序、Python 3.8 运行时、本地 Chrome 109 与 Go 求解内核 `tools/solver/aps-solver.exe`（便携包根目录仅保留唯一主程序 `.exe`），目标机免装 Python 与 Node、零外网依赖。
- **工作台入口**：`/workbench` 与 `/workbench/trial`（根路径 `/` 重定向至 `/workbench`），仅保留 `web/routes/workbench/pages.py`、说明书页 `manual_page.py` 与运行时接口 `system_runtime.py`（`/system/health`、`/system/runtime/shutdown`）。

## 2. 子系统与模块索引

- **`solver_go/`（纯标准库 Go 求解与时序投影内核，`CGO_ENABLED=0`、`GOTOOLCHAIN=local`）**：
  - `cmd/wiregen`：单一协议表生成 Go `internal/wire/wire_gen.go` 与 Python 编解码 `core/infrastructure/wire_codec.py`（含解码期封闭枚举范围准入）。
  - `cmd/gatecheck`：零基线门禁，覆盖双平台 `T1～T5`（隔离 wire 资源越界与封闭枚举 `switch` 穷举）、`L1～L3`（`0 ReflectMethod`、生产函数全可达）、`C1～C3` 注释纪律、内置金丝雀、Win7 PE ABI（`OSVersion<=6.1`、仅 `kernel32.dll` RTM 白名单）与 AST 单点变异击杀。
  - `cmd/aps-solver`：常驻半双工二进制帧服务（独立 `stdin` 读帧协程排空后投递主循环；`CMD_SHUTDOWN` 退 `0`、无关闭信号 EOF/写失败退 `70`、坏帧/未知命令/超 `64 MiB` 退 `71`）。
  - 核心领域包：`internal/num`（`U128/S128` 零浮点算术与 `Log2Q32`）、`internal/calendar`（整数微秒日历与 `WorkPrefix` 步进）、`internal/model`（资源准入、分解式资质 CSR、不可变 `Frame` / `CardEnv`）、`internal/slot`（封闭约束单放置不动点与 `Probe` 缓存）、`internal/decode`（物理隔离单趟 SGS 解码、64 窗资源需求与 `U128` 指标）、`internal/search`（`CMD_SOLVE`：A/B/C 策略卡或业务代表卡、`fast/standard/deep = 101/420/1168` 逻辑预算确定性多核批搜索、出卡发布复核与 `FrameSolveProgress` 进度帧）、`internal/project`（`CMD_PROJECT` 按位 `OutputMask` 提供停机重叠、甘特关键链、日历区间、行约束、计划/试调占用、报表利用率、换型与交期判定）、`internal/eval`（`CMD_EVALUATE`：`CascadeDrag`、`RebaseReplay`、`ValidateOnly`）、`internal/preflight`（`CMD_PREFLIGHT`：`Evaluate` 与 `DiagnoseSkipped`）。
- **`core/`（领域模型、基础设施与业务服务）**：
  - 基础层依赖方向：`infrastructure → models → shared → core.errors`（允许跳层向下）。零依赖应用错误合同在 `core/errors.py`，中立中文脱敏文案在 `core/shared/app_error_messages.py`（零 Flask 依赖）。
  - `core/infrastructure/`：声明式 Schema（`*_schema.py`，永久身份触发器收敛于 `workbench_metadata_schema.py` 与 `workbench_plan_identity_schema.py`）、版本与结构校验关口 `migration_state.py` / `schema_registry.py` / `schema_structure.py`（`CURRENT_SCHEMA_VERSION = 56`，排产时长与外协周期统一整数微秒 `*_us`、日历效率统一万分比整数 `efficiency_bp 1..20000`，唯一有理数准入原语 `core/models/duration.py`）、零 `DETECT_TYPES` 连接层（日期纯文本准入在 `core/shared/stored_dates.py`）、`safe_files.py` 固定名运行文件原语、纯标准库日志 `logging.py` 与目录解析 `runtime_paths.py`。
  - 跨进程内核宿主：`core/infrastructure/kernel_session.py`（`KernelSession` 管理常驻 `aps-solver` 的 `project/evaluate/preflight` 调用、线程无活跃 SQLite 事务硬断言、世代隔离超时看门狗、按平台+工具链+源码摘要隔离的仓外编译缓存、按 PID 隔离的 `kernel-interactive-{pid}.stderr.log`）与 `core/infrastructure/solve_host.py`（`SolveHost`，`WorkbenchRunRuntime` 唯一持有，每次 `CMD_SOLVE` 在一切 SQLite 事务之外拉起一次性 `BELOW_NORMAL` 子进程，进度帧原子替换内存快照，日志为 `kernel-solve-{pid}.stderr.log`）。
  - `core/services/workbench/`：工作台各业务簇与只读事实层 `facts/`（详见 [workbench-shell.md](workbench-shell.md) 与 [service-scheduler.md](service-scheduler.md)）。
  - `core/services/scheduler/`：仅保留 `execution/`、`config/` 及 `schedule_lock.py`、`template_lineage*.py`（按深路径直导，旧 Python 排产内核已物理删除，离线包不含 `networkx`）。
- **`data/repositories/`**：参数化 SQL 数据访问层，按真实契约返回存储行映射或具名模型，不做业务拒绝裁决。
- **`web/`**：Flask 宿主启动与运行锁/恢复协调（`web/bootstrap/`）、工作台路由（`web/routes/workbench/`）、响应信封（`web/api_responses.py`）、三阶段进程内读缓存（`web/read_cache.py:WorkbenchReadCache`：`load` 读快照物化 → `project` 无事务内存投影 → `encode` 额度外 UTF-8 编码）、内存票据登记表（`web/public_token_registry.py`）与说明书注册表（`web/viewmodels/page_manuals_registry.py`）。
- **`frontend/workbench/`、`templates/`、`static/`**：工作台 100% 显式 ESM 源码（`app/`，`styles/index.css` 显式级联，`assets/` 本地字体与图标）与固定 React `18.3.1` vendor，经 `scripts/workbench/build.py`（`compile.cjs` + 宿主固定 `esbuild`）离线打包至 `static/workbench/`。
- **`tools/`、`scripts/`、`tests/`**：单一 `GateCheckSpec` 质量门禁（`tools/quality_gate_shared.py`，全量零 `xfail` 硬拦截）、五个共用棘轮扫描器（`scan_sql_boundary`、`scan_private_imports`、`scan_dead_path_literals`、`scan_over_defense`、`scan_dead_code_islands`）、双档循环依赖扫描（`scan_import_cycles`）、Go 门禁（`tools/run_solver_go_gate.py`）、Go 9 包 14 目标原生 Fuzz 巡检（`tools/run_solver_go_fuzz.py`）、五分厂 93 批 858 工序三阶段动态现场全账本探针（`tools/verify_dynamic_site_e2e.py`）、纳入常规 pytest 的工作台 Node `vm.Context` UI 契约（`tests/workbench/test_ui_refinement_node_contracts.py`）与事实层零受禁排产导入正向门禁（`tests/workbench/test_facts_kernel_import_allowlist.py`）。

## 3. 分层架构不变量与硬边界

```text
app.py (create_app，无 import 副作用) / web/bootstrap/
  ↓
web/routes/workbench/（可调用 web/viewmodels/page_manuals_registry.py）
  ↓
core/services/workbench/<domain>/（修订指纹核验、PreparedBusinessInput、事务裁决与命令回执）
  ├─→ core/services/workbench/facts/ + 各子域显式 *FactScope（按用途加载完整关系闭包）
  ├─→ core/services/scheduler/（schedule_lock.py、template_lineage*.py、execution/、config/）
  ├─→ core/infrastructure/{kernel_session,solve_host}.py → Go aps-solver 内核（事务外调用）
  └─→ data/repositories/ → SQLite DB（CURRENT_SCHEMA_VERSION = 56）
        ↑
      core/infrastructure/（连接、事务、Schema 契约、备份与安全文件边界）
```

### 3.1 分层与新增模块边界
- **Route 层**（`web/routes/workbench/*.py`）：仅负责 HTTP 准入、读写上下文绑定（`bind_read_snapshot` / `issue_write_context`）、调用 Service 与构造统一响应；统一通过 `web/routes/workbench/registration.py` 与 `app.py:create_app()` 注册；禁止直导 Repository 或写裸 SQL（`tools/scan_sql_boundary.py` 阻断）。
- **ViewModel 层**（`web/viewmodels/`）：仅保留 `page_manuals_registry.py`，禁止导入 `flask`、`core.services`、`data.repositories`、`web.routes`。
- **Service 层**（`core/services/**/*.py`）：禁止导入 `flask.request` / `flask.session` / Web 对象，禁止裸 SQL（`core/infrastructure/` 除外），簇间严格单向无环（`tools/scan_import_cycles.py` 阻断）；配置值归口 `ScheduleConfig`（`core/models/schedule_config_runtime_fields.py` 共 14 项）/ `SystemConfig`。
- **Repository 层**（`data/repositories/*.py`）：只封装参数化 SQL（`?` 占位符，禁拼 SQL 与动态表名），禁止导入 `core.services`（含函数体内导入）或抛出领域拒绝异常（`WorkbenchCommandRejected` 等）；调用方按模块显式导入（`from data.repositories.<x>_repo import <X>`），`data/repositories/__init__.py` 不重导出。
- **前端与模板层**：`frontend/workbench/app/` 样式按级联顺序显式登记到 `frontend/workbench/app/styles/index.css`；禁止新增业务 `window.*` 全局导出；禁止对本机受控 DTO 重复手写分页算术、字段表白名单或排序重验；`templates/` 仅承载壳页、说明书与错误/恢复页，严禁模板业务逻辑或对用户输入用 `| safe`。
- **跨模块私有符号与反过度防御约束**：禁止跨模块导入单下划线私有符号或经 `__all__` 导出私有符号（`tools/scan_private_imports.py` 阻断）；禁止往实例动态塞 `self._snapshot` 偷渡状态、用 `dict` 子类偷跑 SQL，或对内部受控结构写 `getattr`/`hasattr`/`.get()` 兜底（其中 `tools/scan_over_defense.py` 自动棘轮阻断对内部对象的字面量 `getattr`/`hasattr`/`setattr`/`delattr`、往非 `self/cls` 对象写私有属性、参数覆盖、零引用/仅测试引用函数、开脱/屏蔽/待办注释与测试空跑断言，其余归代码审查与分层规范约束）。

### 3.2 可变容器所有权
- 请求、事务或快照内解码出的对象归该作用域所有，作用域内直接共享引用，不做防御拷贝。
- 请求内缓存（`PlanReadContext`、`CandidateStore`、`DecisionSource`、`GenerationFacts.base_operation_labels`、`HistoryReader`）的消费者只读；需原地改写的一方在改写点拷一次，且只拷待改部分。
- 公开 DTO 与存档投影直接序列化，不为“调用方可能会改”预先拷贝；比调用方活得久的共享对象（如模块常量）仅在公开出口隔离一次。
- 禁止新增全局可变状态（模块级可变 `dict`/`list`，受控只读缓存与线程锁除外）。

### 3.3 Schema 演进与 `schema.sql` 生成协议
任何涉及数据库表、索引、触发器或 Schema 契约的改动必须同步完成：
1. 在 `core/infrastructure/` 下的声明式 Schema 模块（`core_schema.py` 及各 `*_schema.py`）维护 DDL，并在 `migration_state.py` / `schema_registry.py` / `schema_structure.py` 同步契约校验与版本演进（低版本或残缺非空库直接抛 `MigrationContractError` 阻断启动，不执行增量升级迁移）。
2. 运行 `.venv/bin/python -m tools.generate_schema_sql --write` 唯一导出更新内置 `SchemaVersion(1, 56)` 种子的 `schema.sql`，并通过 `--check` 确认一致。
3. 存储枚举的值域元组、中文叫法、业务顺序与 DDL `CHECK` 片段（`enum_check`、`nullable_enum_check`、`time_us_check`、`count_check`）唯一定义于 `core/models/enums.py`，不手写字面量；业务代码引用枚举成员，导入文件中文叫法在解析边界转为规范值。

### 3.4 重大技术选型 ADR 约束
变更以下核心技术选型前，必须在 `开发文档/ADR/` 创建 ADR：
`Python 3.8` | `Flask 2.3.3` | `SQLite（Schema 版本见 migration_state.CURRENT_SCHEMA_VERSION）` | `openpyxl 3.0.10（表格读写唯一库）` | `React 18.3.1（宿主 esbuild 离线编译，目标 Chrome 109）` | `PyInstaller 4.10` | `Go 纯标准库计算内核`。

### 3.5 安全、脱敏、无锁计算与 Fail-Closed 边界
- **公开边界脱敏**：页面正文、HTML 属性、导出、文件名与公开 JSON 严禁暴露 `op_id`、`schedule_id`、`scenario_id`、`source_table`、`candidate_id`、`state_revision` 等内部字段；跨页只用永久公开引用（`plan_ref`、`candidate_ref`、`task_ref` 等）与进程内读/写绑定票据（`snapshot_ref`、`write_token`）；生产异常经 `AppError` 转为中文提示，不返 Python traceback。
- **分析与导出口径**：报表路由（`reports.py`、`/api/workbench/v1/reports/<kind>`）严格分离读事务内原始事实装载与读事务外纯内存计算（`downtime_report` 经 `KernelSession.project` 调 Go 内核）；导出单元格与跨语言词表统一归口 `core/services/workbench/facts/export_cells.py`、`core/models/workbench_terms.py`（`test_frontend_contract.py` 逐字锁定）与 `run/decision_export_scope.py`；非正式/历史方案严禁下发现场写入入口。
- **无锁计算与三段式写命令**：`KernelSession.call` 经 `has_active_transaction_on_current_thread()` 硬断言禁止在活跃 SQLite 事务内调用 Go 内核；含领域计算的写命令统一走 `WorkbenchCommandService.execute_prefetched` / `execute_prepared_prefetched`（Phase 1 短读物化 + 记 `write_stamp` → Phase 2 无事务计算与 `read_at_stamp` 同戳短补读 → Phase 3 `BEGIN IMMEDIATE` 核回执/存活/写戳纯写入；最多两轮预取，连续两轮漂移返 `409 snapshot_stale`，绝不在写锁内重算）。
- **Go 内核 Fail-Closed**：半帧、协议失配、崩溃或超时一律强杀当前代并在下次惰性拉起新代，严禁回退 Python 重算；父进程断管即退出码 `70` 自退。

## 4. 核心业务链路现状索引

- **排产、工序图与多策略候选**：详见 [service-scheduler.md](service-scheduler.md)。工序图与整数化 GraphReady v2 均在 Go 内核计算；`graph_analysis_mode` 保留 `off / report / on`（仅 `on` 启用图搜索），分件排产按活跃工序 `piece_id` 强制走图就绪 SGS；有在用底盘输出 A（见缝插针）/B（急单最小顺延，默认推荐）/C（全厂统筹，不严格优于 B 时复用 B）三策略卡与五态 `primary_winner_relation`，无底盘输出 1—3 份业务目标代表；批次级影响账单统一写 `WorkbenchPlanImpacts`。
- **车间执行台账与重排新鲜度**：现场报工由 `WorkbenchProductionReports` / `Revisions` / `Voids`、在制进度表 `OperationExecutionPauses` / `OperationFinishEstimates`、`ExecutionLedgerReader`、`core/services/workbench/execution/` 与 `core/services/scheduler/execution/` 承载，全部报工写口共经 `execution/pause_settlement.py` 同事务结算暂停与预计完工；`WorkbenchRunWorker` 消费受理期 `ArchivedFactsCapture` 纯内存求解，排产检查续用、候选采用与试调采用在无锁预取阶段经 `work_freshness` / `adoption_gates` 完成两段式新鲜度与现场约束裁决。
- **工作台宿主、命令会话与甘特显示**：详见 [workbench-shell.md](workbench-shell.md) 与 [ui-gantt.md](ui-gantt.md)。
