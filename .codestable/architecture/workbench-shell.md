# 工作台读取与写入

`frontend/workbench/app/shell/main.jsx` 挂载各页面。导航名称见 `web/routes/workbench/navigation_metadata.py`。HTML 入口（`web/routes/workbench/pages.py`）包括 `/` 重定向到 `/workbench`（默认看板）、`/workbench?view=<view>`、仅计划甘特支持的 `/workbench?view=gantt&plan_ref=<48hex>`，以及独立试调入口 `/workbench/trial`，站内跨页上下文通过 `history.state` 与 `NAVIGATION_RULES` 传递。页面通过本机 `/api/workbench/v1` 访问服务，业务时间以工厂当地时间为准。

## 读取

`web/runtime_host.py` 安装工厂时钟。请求入口取一次 `as_of`，绑定快照后续读使用原时点。页面切换计划、筛选范围或数据版本时，列表、详情与缓存按各自的来源更新，旧响应不能覆盖新选择。过期后重新读取，再决定是否提交。

## 写入

`WorkbenchCommandService` 管理外层事务。简单命令走 `execute`，耗时命令先短读资料并记下按域来源修订（`DomainRevisionStamp` / `command_prefetch.py` + `source_revisions.py`，已废除 `PRAGMA data_version`），在锁外计算，最后进入写事务核对上下文、修订和回执；同 `request_key` 并发提交由进程内条件变量在 SQLite 事务外协调等待后走纯读重放。首次发现变化可重新准备一次，仍有变化则返回 `409 snapshot_stale`。

`WorkbenchCommandReceipts` 与业务变更同事务保存，并已解绑 12 条业务表外键（报工修订/撤销与处置历史表自持预生成 `receipt_ref`）。相同 `request_key` 和相同动作、上下文、输入可重放回执；复用同一键发送不同内容会得到 `request_key_conflict`。刷新页面不能据此自动重发写操作，前端限制 `<= 24h` 未决重试窗，后端维护窗按 `>= 7d` 滚动清理历史回执（排除活跃 `WorkbenchRunJobs`）。

## 工作台反馈归属

一次操作的具体失败原因只由当前可处理它的区域展示和定位。预检会话持有预检失败，写入会话保留提交动作和结果，查询保留读取状态。共享命令的编辑器按动作认领拒绝。不同请求即使文案一致，也各自保留错误及恢复入口。

| 状态与事件 | 正文归属 | 恢复方式 |
| --- | --- | --- |
| 首次预检失败，尚未开窗 | 发起预检的页面 | 改输入或重新预检 |
| 窗内校验或重检失败 | 当前可见字段优先，未显示的字段交给窗内摘要 | 保留输入，隐藏行可定位 |
| 切换对象、编辑阶段或打开子窗 | 当前操作，其他草稿的错误不转发给它 | 返回原草稿仍可修改，放弃后清理 |
| 明确拒绝或结果未知 | 原提交动作 | 拒绝按依据重新核对，未决保留原键重试 |
| 写入已确认，读取失败 | `SavedResult` 说明保存结果和读失败，`pageReadError` 按同一失败对象让出页面正文 | 只重读，关窗后尚未恢复的查询继续自行提示 |
| 窗口关闭后读取才失败 | 仍持有当前读取的页面 | 首次显示时定位，已被换掉的请求不再发布 |

## 备份恢复

文件维护通过 `job_ref` 和 `.system-journal` 跟踪，维护窗互斥采用进程内锁（`core/infrastructure/maintenance_lock.py`，已废除 `.maintenance.lock` 磁盘锁；跨进程单实例由启动运行锁保证）。`admit_backup` 先检查备份，恢复前先排空活跃请求与后台排产认领，合格后建立保护副本再覆盖，覆盖失败时回滚。恢复期间从维护状态读取进度，按结果提示重启。详见[交付与换库](../../DELIVERY_WIN7.md)。

[排产服务](service-scheduler.md) · [甘特图](ui-gantt.md) · [用户手册](../../static/docs/scheduler_manual.md)
