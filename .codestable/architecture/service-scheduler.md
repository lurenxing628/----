# 排产、采用与历史

业务入口在 `core/services/workbench/`，算法在 `solver_go/internal/`。排产运行、候选、正式计划和现场记录各有独立身份。

## 一次排产

| 阶段 | 处理方式 |
| --- | --- |
| 预检 | `run/preflight.py` 确定批次范围，读取当前正式安排、现场进度、工艺、资源和日历。`CMD_PREFLIGHT` 检查可排性和保留项。 |
| 求解 | 受理后保存运行输入。后台 Worker 采用 0Hz 条件等待唤醒与分阶段锁忙重试，经 `SolveHost` 单独启动 `CMD_SOLVE`，按归档输入求解。候选任务存入 `WorkbenchRunCandidateTasks`，批次影响存入 `WorkbenchPlanImpacts`。 |
| 试调与复核 | `trial/` 管理草稿和方案。`CMD_EVALUATE` 计算拖动顺延、检查工序和资源约束。采用前对照最新正式版本及现场事实，过期时提示刷新。 |
| 采用 | `plan/official_persistence.py` 在锁外准备写入内容，在写事务内分配版本并保存。候选和试调采用共用正式计划存储。 |
| 负荷与日历 | `CMD_PROJECT` 按指定范围计算班表、负荷等展示数据。预检、复核与投影使用常驻 `KernelSession`（在调用锁内完成响应收发、解码及 `64 MiB` 响应上限校验：管道/协议错误、响应超限、超时或进程崩溃会废弃该代子进程，合法业务准入拒绝帧 `KernelAdmissionError` 仍复用常驻会话）；XLSX 导出统一单轨 `write_only=True` + `SpooledTemporaryFile(4 MiB)`，纯 CSV 报表保持分块流式输出。 |

人员可同时操作多台设备时按配置容量判断冲突。报工保留真实人、机和起止时间。已完工段不重排，在制续占保留预计时段，暂停后只重排释放时刻以后的剩余工作。整批在窗口起点前已全部完工的，按结案规则退出。

## 哪份数据回答哪个问题

- **当时怎么排**。`ScheduleHistory` 标识版本（`version` 使用 `INTEGER PRIMARY KEY AUTOINCREMENT` + `RETURNING`，已退役 `ScheduleVersionSeq`），`Schedule` 保存工序安排、执行标量与续占尾单编号（`continuation_report_ref`），`basis_kind` 区分计划行与执行种子行。批次、待排工序和撤出记录分别在 `ScheduleVersionBatches`、`ScheduleDeferredOperations` 和 `ScheduleBatchWithdrawals`。
- **当时怎么画**。`ScheduleFrozenSegments` 保存分段，`ScheduleVersionRelations` 保存前驱。`ScheduleCriticalChain` 只供按版本展示，运行归档不携带这份展示数据。
- **当时怎么算**。静态默认配置收归 `core/models/schedule_config_runtime_snapshot.py`（已退役 `ScheduleConfig` 物理表），运行与采用归档冻结当时设置、求解输入和正式基准，回放不拿当前模板补旧数据；`WorkbenchHistoryEntries` 保留两列条件摘要供同条件趋势快路径。外协按[批次快照](../../开发文档/ADR/0010-ext-group-id-快照策略.md)处理。
- **现场做了什么**。查报工、修订和执行状态。新实绩供后续预检、试调和重排使用，保留原正式版的冻结安排。

验证步骤见[现场流程](../../开发文档/用户视角业务流程地图.md)。
