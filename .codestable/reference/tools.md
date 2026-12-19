# 项目常用检查工具参考

本文件汇总日常检查与只读审计脚本用法；完整门禁入口与证明口径见 [开发文档/README.md](../../开发文档/README.md)。

## 1. quality_gate_scan.py 与台账同步检查

```bash
# 严格静默回退门禁：成功时无输出，退出码 0；漂移或格式错退出码 2
.venv/bin/python -m tools.quality_gate_scan --strict

# 严格门禁 JSON 快照
.venv/bin/python -m tools.quality_gate_scan --strict --json

# 技术债务台账一致性检查（需 .venv 内的 radon）
.venv/bin/python scripts/sync_debt_ledger.py check
```

关键口径：
- 两个入口共用 `tools.quality_gate_operations.reconcile_silent_entries` 按 `(path, symbol, except_ordinal)` 与 `开发文档/技术债务治理台账.md` 逐键对账，漂移统一按四段处方 `[SF-DRIFT] path:line｜事实：…｜源头修法：…｜禁止修法：…` 报出（最多 `DRIFT_REPORT_LIMIT = 10` 行）。
- `--strict` 扫 `collect_quality_rule_files(repo_root)` 全部文件；`sync_debt_ledger.py check` 扫启动链加台账登记现存文件。已删文件的台账条目按处方跑 `.venv/bin/python scripts/sync_debt_ledger.py refresh --mode refresh-auto-fields` 清理。

## 2. 工作台前端 Node 契约检查

工作台纯 JavaScript 显示与交互契约通过 `tests/workbench/test_ui_refinement_node_contracts.py` 并入常规 pytest（经 `scripts/workbench/compile.cjs` 调用宿主固定 `esbuild` 打包注入 Node `vm.Context`；Node 依次从 `WORKBENCH_NODE`、`PATH`、宿主运行时定位）。

```bash
# 仅跑前端 JS 契约
.venv/bin/python -m pytest tests/workbench/test_ui_refinement_node_contracts.py -q

# 重建静态产物
.venv/bin/python scripts/workbench/build.py
```

凡涉及界面展示、样式或交互行为改动，须在静态构建与契约测试之外连真实浏览器 CDP 核验（0 console/page 报错、0 HTTP 5xx、0 外网请求）。

## 3. scan_constant_arguments.py（只读审计）

只读扫描两类清理线索：生产与宿主工具从未传非默认值的可选形参，以及只读不改写/不传出的模块级空容器。不进门禁、无基线，结果仅作人工复核输入。

```bash
.venv/bin/python -m tools.scan_constant_arguments
.venv/bin/python -m tools.scan_constant_arguments --json
.venv/bin/python -m tools.scan_constant_arguments --repo-root <path>
```

事实取自 `tools/dead_code_usage` 的 `build_reference_index`（全仓约 20 秒），仅统计生产与宿主工具角色引用；对动态 `getattr`/`globals()`/`*args`/`**kwargs` 不可判定情形保守不报，动手前须逐调用方复核。
