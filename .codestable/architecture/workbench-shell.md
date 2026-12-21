# 工作台读取与写入

`frontend/workbench/app/shell/main.jsx` 挂载各页面。导航名称见 `web/routes/workbench/navigation_metadata.py`。页面通过本机 `/api/workbench/v1` 访问服务，业务时间以工厂当地时间为准。

## 读取

`web/runtime_host.py` 安装工厂时钟。请求入口取一次 `as_of`，绑定快照后续读使用原时点。页面切换计划、筛选范围或数据版本时，列表、详情与缓存按各自的来源更新，旧响应不能覆盖新选择。过期后重新读取，再决定是否提交。

## 写入

`WorkbenchCommandService` 管理外层事务。简单命令走 `execute`，耗时命令先短读资料并记下修订状态，在锁外计算，最后进入写事务核对上下文、修订和回执。首次发现变化可重新准备一次，仍有变化则返回 `409 snapshot_stale`。

`WorkbenchCommandReceipts` 与业务变更同事务保存。相同 `request_key` 和相同动作、上下文、输入可重放回执。复用同一键发送不同内容会得到 `request_key_conflict`。刷新页面不能据此自动重发写操作。

## 备份恢复

文件维护通过 `job_ref` 和 `.system-journal` 跟踪。`admit_backup` 先检查备份，合格后建立保护副本再覆盖，覆盖失败时回滚。恢复期间从维护状态读取进度，按结果提示重启。详见[交付与换库](../../DELIVERY_WIN7.md)。

[排产服务](service-scheduler.md) · [甘特图](ui-gantt.md) · [用户手册](../../static/docs/scheduler_manual.md)
