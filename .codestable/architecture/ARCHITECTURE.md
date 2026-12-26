# APS 架构

APS 在 Win7 x64 单机离线运行。Python 3.8 和 Flask 提供本地服务，SQLite 保存业务数据，openpyxl 处理 Excel，Go 内核求解和计算时序。React 工作台随包交付给本地 Chrome 109。

## 请求路径

1. `app.py` 经 `web/bootstrap/entrypoint.py` 与 `web/bootstrap/factory.py`（`create_app_core`）注册服务。`web/routes/workbench/` 解析请求，绑定读快照或写上下文，调用服务并返回结果。路由不直接访问仓储。
2. `core/services/` 处理业务规则、事务和跨模块协作。服务不依赖 Flask 请求对象，也不写裸 SQL。`core/models/` 定义领域数据，枚举与取值约束集中在 `enums.py`。
3. `data/repositories/` 封装参数化 SQL，业务裁决留给调用方。`core/infrastructure/` 管理连接、建库、备份和内核进程。耗时求解在数据库事务外执行。
4. `frontend/workbench/app/` 是工作台源码。前后端共享词表由 `tools/generate_workbench_terms_js.py` 从后端模型单向生成至 `frontend/workbench/app/shared/generated/workbench-terms.generated.js` 并受门禁比对；静态产物由构建脚本生成，模板只承载页面外壳、说明书和错误页。

输入在边界转换为内部结构。请求内共享只读结果，需要修改时只复制会变的部分。跨请求缓存只在交给外部调用方时隔离一次。数据缺失或写入冲突要明确返回原因。

## Schema 演进

在 `core/infrastructure/` 的 `*_schema.py` 维护 DDL，核对 `schema_registry.py` 和 `schema_structure.py`。持久化结构不兼容时同步提高 `migration_state.py` 的 `CURRENT_SCHEMA_VERSION`，检查正式计划、历史、报工和运行归档的读取。

```bash
.venv/bin/python -m tools.generate_schema_sql --write
.venv/bin/python -m tools.generate_schema_sql --check
```

新库从生成的 `schema.sql` 初始化。已有库启动、备份恢复和带库交付都要求版本与结构同时匹配。版本号相同也不能绕过结构检查。旧库留在原目录，程序不自动迁移。

## 继续查阅

[工作台与写入](workbench-shell.md) · [排产与归档](service-scheduler.md) · [甘特图](ui-gantt.md) · [Win7 交付](../../DELIVERY_WIN7.md) · [开发与验证](../../开发文档/README.md)
