# ADR 0012：单机并发边界、导出流式化与 Schema v57 收敛

2026 年 12 月 27 日　｜　状态：已定稿实施（覆盖 W5A / W5B / W6A / W6B）

## 背景与约束

APS 运行在 Win7 x64、8 GB 内存、离线单机环境，无历史旧库迁移包袱。此前系统存在四类结构复杂度：磁盘 `.maintenance.lock` 易与内存状态锁互锁且引入不可达 I/O 异常分支；`PRAGMA data_version` 粒度过粗导致无关写入误废快照；导出借助 `spawn` 子进程池在 Windows 冷启慢、内存峰值高；命令回执被 12 条业务表外键焊死无法滚动清理，且库内残留多张只增维护成本的影子/冗余表。

## 决策一：进程内维护锁、按域修订与同键提交协调（W5A）

- **进程内维护锁替代磁盘锁**：废除 `.maintenance.lock` 与 `lock_state_unavailable`，维护窗互斥收敛到 `core/infrastructure/maintenance_lock.py`。跨进程单实例继续由启动前数据库级运行锁（`web/bootstrap/launcher_runtime_lock.py`）保证；进程内状态锁仅保护内存登记、查询与释放，维护期间不阻塞 `has_active_maintenance_lock()` 纯读，恢复前先排空活跃请求与后台认领再写盘。
- **Worker 0Hz 唤醒与内核会话收口**：后台排产 Worker（`web/bootstrap/workbench_run_runtime.py`、`web/bootstrap/workbench_run_wake.py`）改为条件等待唤醒与分阶段锁忙重试（消除定时轮询空转）；`KernelSession` 在调用锁 `_call_lock` 内完成响应收发与解码并校验 `64 MiB` 响应上限——管道/协议错误、响应超限、超时及进程崩溃会废弃该代子进程（避免同代复用竞态），合法业务准入拒绝帧（`KernelAdmissionError`）仍复用常驻会话。
- **按域修订替代 `PRAGMA data_version`**：读写快照与预取验票统一改用 `DomainRevisionStamp`（`core/services/workbench/command_prefetch.py` 与 `core/services/workbench/facts/source_revisions.py`），只在相关表真实变化时失效；`commands.py` 围绕最终写事务以进程内条件变量 `_in_flight_request_key` 在 SQLite 事务外协调同 `request_key` 并发提交，等待落定后走纯读重放，消除并发竞态。

## 决策二：导出单轨 `write_only` 流式化并保留既有范围（W5B）

- **撤除 `spawn` 进程池**：整删 `decision_file_export.py`，导出直接由当前进程写入，省去了另起 Python 子进程与跨进程传递整份导出数据的开销。
- **单轨临时盘控内存**：XLSX 统一使用 `openpyxl.Workbook(write_only=True)` 与 `SpooledTemporaryFile(4 MiB)`（`core/services/workbench/facts/bounded_export_stream.py`，超 4 MiB 自动落临时盘，流式出口直接交出 `seek(0)` 句柄避免整份回读）；`report/exports.py` 纯 CSV 维持既有 `_csv_chunks` 分块流式输出；原库物理备份在 `backup_file_io_lock` 内原子读完再返回，避免长连接占句柄阻塞 Win7 删除。
- **保持原导出范围**：既有带明确上限的入口（正式计划/候选 `32 MiB`、校准 `16 MiB`、实际甘特 `256 MiB`、报工文件既有上限）维持原约定；此前无独立字节上限的报表、决策历史、日志与诊断 ZIP 维持原可下载范围，不新增 `32 MiB` 拒绝线，不引入额外内存管理层。

## 决策三：Schema v57 收敛与实测保真红线（W6B）

- **回执解绑 12 条 FK 与 `24h / 7d` 窗口**：`commands.py` 在 `mutate` 前预生成 `receipt_ref`，报工修订/撤销与处置历史表改为自持 `receipt_ref` 并解绑 12 条回执外键；前端 `useIntentKey` 收口全站未决重放入口并限制 `<= 24h` 可重发（超期禁 POST、保刷新核对与放弃）；后端维护窗按 `(committed_at_utc, request_key)` 索引以 `>= 7d` + 保留最近条数 + 分批 `LIMIT` 滚动清理历史回执（排除活跃 `WorkbenchRunJobs`）。
- **退役 5 张冗余/影子表与消除顺序反推**：单趟升版 `CURRENT_SCHEMA_VERSION = 57`（不写旧库迁移），退役：
  1. `ScheduleConfig`（默认配置收归 `core/models/schedule_config_runtime_snapshot.py`，运行与采用归档冻结当时设置）；
  2. `ScheduleVersionSeq`（`ScheduleHistory.version` 改 `INTEGER PRIMARY KEY AUTOINCREMENT` + `RETURNING`）；
  3. `WorkbenchDashboardItems`（改由 `WorkbenchDashboardStates` 按需存储 + 确定性 `^(delivery|material|actual|downtime|external)-[0-9a-f]{48}$` 身份）；
  4. `WorkbenchDashboardDowntimeRefs`（并入 `MachineDowntimes`）；
  5. `WorkbenchSupplierProfiles`（并入 `Suppliers`）。
  同步在 `Schedule` 新增可空 `continuation_report_ref` 记录续占尾单编号，替代按回执顺序反推。
- **实测保留两列历史条件摘要**：仓外 66 批 × 13 工序 × 20 条同条件历史 5 轮 A/B 交替实测显示，屏蔽 `WorkbenchHistoryEntries.{static_condition_digest, default_7d_calendar_digest}` 快路径会使同条件趋势中位耗时从 `340 ms` 劣化至 `1,172 ms`（`3.45×`）。因此 `v57` 明确保留这两列有效摘要与 `history/projection.py` 快路径，仅在 `history_entries/conditions.py` 中当 `static is None`（或受外部窗口依赖）时短路无效 `7d` 窗口投影。

## 后果与同步边界

- `tools.generate_schema_sql --write` 从登记的 DDL、版本号及种子数据生成 `schema.sql`，程序启动时用该文件初始化空库，已有库与恢复备份继续按版本号与结构双校验硬拒绝。
- 前后端共享词表由 `tools.generate_workbench_terms_js` 单向生成，页面入口包括 `/` 重定向到 `/workbench`（默认看板）、`/workbench?view=<view>`、仅计划甘特支持的 `/workbench?view=gantt&plan_ref=<48hex>`，以及独立试调入口 `/workbench/trial`。
