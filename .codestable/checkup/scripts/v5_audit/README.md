# V5 深度静态 AST × 统一动态联合审计套件（离线按需）

本目录保存 APS 全仓 **V5 静态 AST + SQLite EQP + 前端 TS 符号图 + 统一动态探针/覆盖率** 离线审计脚本。

## 定位与边界

- **只读离线深扫工具**：仅面向仓库做只读静态/动态扫描，运行输出全部强制写入仓库外的 `APS_V5_AUDIT_OUT_DIR`（默认 `/tmp/aps_full_ast_audit`，指向仓库内路径时 `common.py` 与 `parse_v8_cov_v5.cjs`（含 `--meta`/`--out` 参数）均直接报错拒绝），并通过 `PYTHONDONTWRITEBYTECODE=1` / `-B`（`common.py` 亦设 `sys.dont_write_bytecode = True`）避免在仓库内生成 `__pycache__`；不进入 Win7 离线运行包。
- **工作区无写入核验口径**：通过 **M5 执行前后的 `git status --short` 清单对比（配合 `-B` 与仓外输出目录）** 核验 M5 运行前后工作区变更一致（仅当显式提供历史 `git_status_v4_start.txt` 时才额外输出相对历史基线的对照）。
- **不进入 `tools/` 日常硬门禁**：按 2026-11-26 离线审计边界决定，本套件仅作按需只读深扫工具，不作为日常硬门禁；已在 `pyproject.toml` 的 `[tool.ruff] exclude` 中豁免，不干扰仓库 `ruff`/`pyright`/`quality_gate_scan`。

## 脚本清单

| 模块 | 脚本 | 职责 |
|---|---|---|
| 公共底座 | `common.py` | 自动推导仓库根、强制仓外输出目录、免字节码、`Node`/`TypeScript` 路径与 A/B 分栏 |
| M1 Schema / SQL | `v5_schema_and_sql_oracle.py` | SQLite 内存建库、FK 索引、触发器与查询 EQP、SQL 返回形状神谕 |
| M2 Python 精确静态 | `v5_static_precision_rules.py` | Must-Dataflow、有序副作用、循环 N+1、过宽异常、热路径等规则 |
| M3 前端与端点契约 | `v5_frontend_v5.cjs`、`v5_endpoint_contracts.py` | 前端 TS 符号图、死导出/死键、Flask 路由与前端调用参数/字段对账 |
| M4 统一动态检查 | `run_v5_dynamic.py`、`v5_unified_plugin.py`、`run_v5_v8_cov.py`、`parse_v8_cov_v5.cjs` | 单进程 pytest + branch coverage + SQL 账本 + AST `__code__` 探针 + 前端 V8 覆盖率（复用正式 `node_runtime` 与 UI 契约名单） |
| M5 汇总与验证 | `v5_integrator_recall_and_packets.py`、`test_v5_fixes.py` | 动静严格键对账、14 项反例回归、历史正负成对重放、证据包与报告生成、套件自测 |

## 探针绑定与正负控口径

- **按符号定位，不按行号绑定**：探针、证据包与历史重放对现行代码一律按「文件 + 类/函数名 + 语句特征」在运行时 AST 定位（如 `_locate_method_span`、`ep20_replay_line`、`SELECT_STAR_NEGATIVE_CONTROLS` 按仓储方法 + 表名定位 `SELECT *` 位点）；只有标明历史提交（`810d25252`、`d012113d8^`）的样本才写固定行号。定位不到目标、绑定的符号已不存在、`git show` 取不到历史原文时直接报错退出，不静默跳过、不回落到第 1 行。
- **正控不依赖现行工作树残留缺陷**：`CE-1` / `CE-2` / `CE-5` 共用的「Select N+1 检测器仍能检出」正控，在独立最小样例 `SELECT_N1_CONTROL_SOURCES` 上实跑与 M2 全仓同一套上下文构建（`build_program_context`）、程序事实（`build_effect_facts`）与规则函数（`run_loop_n_plus_1_analysis`），要求恰好命中 0 跳 / 1 跳两处、批量读取负控 0 命中；对现行工作树只断言目标位点 0 SCAN / 0 基表自动索引 / 0 N+1 误报。`CE-3/4/8/10/12/13` 的历史正控在固定提交 `810d25252` 原文上实跑。
- **单例表判定只认约束形态**：`common.is_singleton_table_ddl` 只认单列主键 `CHECK(pk = 1)`（现行 Schema 的 3 张单例表 `SchemaVersion`、`WorkbenchCalendarDefaults`、`WorkbenchExecutionLedgerClock` 都是这种形态），不按列名猜。
- **外键子列按实际访问路径判定要不要补索引**：`v5_fk_missing_child_index` 只说明“缺可用前缀索引”。M1 对每条命中的实际访问路径（生产 SQL 删除父表/改父键时的外键检查，以及按外键列过滤子表的生产 SQL 各变体）在真实 Schema 上各计划两次——按现行声明、再加一棵恰好覆盖外键前缀的探针索引——只有探针把子表 `SCAN` 变成 `SEARCH` 才判为需补索引；其余记为“现有索引已覆盖”或“无读者”，即已核实无需新索引。EP02 另用历史基线 `810d25252` 的 `schema.sql` 按同一规则对照，列出此后已补索引的外键子列。
- **部分索引对照先隔离已声明索引**：`WorkbenchCalibrationAdoptions.template_operation_ref` 的“`IS NOT NULL` 部分索引 vs 普通索引”对照在真实 DDL 副本上进行，先删去以该列打头的已声明普通索引，避免它抢走计划；删之前用 M1 从仓储源码解析出的 `latest_adoption` 真实读法确认它命中已声明索引。

## 完整跑通步骤（全新仓外空目录独立运行）

在仓库根目录执行，通过全新仓外输出目录即可完成独立审计（`v4_master.json` 仅为可选历史对比输入；新目录无 `v4_master.json` 时仍完整生成 `v5_master.json`、`V5_FULL_AUDIT_REPORT.md` 与 `v5_evidence_packets/`，并在报告中标注无 V4 历史基线对比）：

```bash
export V5=.codestable/checkup/scripts/v5_audit
export APS_V5_AUDIT_OUT_DIR=/tmp/my_v5_run
export PYTHONDONTWRITEBYTECODE=1

# 0. 套件快速自测（配合 -B 与仓外输出目录；除 test_06 外全自包含。test_06 读取第 4 步发布的 .coverage_v5，
#    全新输出目录下首轮会 skip，同一检查在第 5 步作为发布前硬门槛执行）
.venv/bin/python -B "$V5/test_v5_fixes.py"

# 1. M1: Schema / SQL / EQP -> 生成 v5_sql_schema.json
.venv/bin/python -B "$V5/v5_schema_and_sql_oracle.py"

# 2. M2: Python 精确静态规则 -> 生成 v5_static_precision.json
.venv/bin/python -B "$V5/v5_static_precision_rules.py"

# 3. M3: 前端 AST + 后端端点契约 -> 生成 v5_frontend_v5.json & v5_endpoint_contracts.json
node "$V5/v5_frontend_v5.cjs"
.venv/bin/python -B "$V5/v5_endpoint_contracts.py"

# 4. M4: 统一动态检查 + 前端 V8 覆盖率
#   - run_v5_dynamic.py 强校验精确 35 文件全量套件（零 :: 节点、零 -k/-m/--lf 过滤、逐文件 AST 定义数闭合），
#     且 AST_PROBE_TARGETS 每个目标都必须装上探针（有未装上的即拒绝发布），
#     通过 .v5_publish.lock 原子双替换发布；裸跑 pytest -p v5_unified_plugin 默认写入隔离文件 v5_unified_dynamic.direct.<pid>.json
#   - run_v5_v8_cov.py 内聚独占批次目录采集（v8_dump_dir 存相对目录名 v8_cov_v5_<id> 支持整包重定位）、
#     调用 parse_v8_cov_v5.cjs 与 .v5_v8_publish.lock 原子发布
.venv/bin/python -B "$V5/run_v5_dynamic.py"
.venv/bin/python -B "$V5/run_v5_v8_cov.py"
# 如需单独重解析已发布的 v8_run_meta_v5.json，也可显式运行（写正式 v5_v8_cov.json 时自动走 .v5_v8_publish.lock CAS 校验）：
# node "$V5/parse_v8_cov_v5.cjs"

# 5. M5: 汇总、14 项反例回归、历史重放与报告生成（持 LOCK_SH 共享读锁读取 M4a/M4b 一致性快照并做 Git 工作区状态清单对比；
#    发布前另核 .coverage_v5 上下文匹配：最多 1 个未匹配上下文且只能是 Flask.test_client，arc 表能回溯真实覆盖锚点）
.venv/bin/python -B "$V5/v5_integrator_recall_and_packets.py" --fail-on-regression
```

> 可选历史对比：如需与既有 V4 基线对照，可将历史 `v4_master.json`（及 `git_status_v4_start.txt`）放入 `APS_V5_AUDIT_OUT_DIR` 后再执行步骤 5；缺失时自动按独立审计模式输出。

## 可选环境变量

- `APS_V5_AUDIT_OUT_DIR`：中间产物、覆盖率库、重放样本与报告输出目录（默认 `/tmp/aps_full_ast_audit`；**必须位于仓库根目录之外**）。
- `APS_V5_REPO_ROOT`：显式覆盖目标仓库根目录（默认沿 `__file__` 向上查找 `pyproject.toml` 自动定位）。
- `APS_V5_NODE_BIN` / `APS_V5_TS_PATH` / `APS_V5_PYTHON_BIN`：覆盖 Node、TypeScript 包或 Python 解释器路径。
