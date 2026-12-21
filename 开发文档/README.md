# 开发文档总入口

本页集中维护当前活跃文档导航、开发基线、质量门禁入口与测试命名契约。历史阶段性文档、旧路线图、旧审计与旧技能目录已打包封存于本机 `.codestable/archives/history-archive-2026-12-19.tar.gz`（不入 Git）。

## 文档导航

| 文档 | 用途 |
|---|---|
| [用户视角业务流程地图](./用户视角业务流程地图.md) | 计划员与现场调度员端到端闭环（静态建库 → 首版采用 → 动态现场 → 再采用），对应 `tools.verify_dynamic_site_e2e` |
| [技术债务治理台账](./技术债务治理台账.md) | 治理数据唯一事实源（Schema 3：超长、高复杂度、静默回退与接受风险） |
| [决策记录（ADR）](./ADR/) | 重大技术选型与架构决定记录 |
| [架构现状总入口](../.codestable/architecture/ARCHITECTURE.md) | 整体结构、分层不变量、Schema 协议、排产（`service-scheduler.md`）、工作台（`workbench-shell.md`）与甘特（`ui-gantt.md`） |
| [项目注意事项](../.codestable/attention.md) | 高频工具、测试与复审注意事项 |
| [能力愿景目录](../.codestable/requirements/) | 10 份工作台能力愿景与边界 |
| [工具参考与符号定位](../.codestable/reference/tools.md) | 静默回退扫描、前端契约与只读审计工具；代码定位见 [symbol-locator.md](../.codestable/reference/symbol-locator.md) |
| [AI 协作约定](../AGENTS.md) | 工程铁律、授权边界、两档验证与门禁配对表 |
| [Win7 便携交付](../DELIVERY_WIN7.md) | Win7 SP1 x64 / PowerShell 5.1 离线打包、安装与升级步骤 |

## 开发基线

在仓库根目录创建项目 `.venv`（Python 3.8），统一用它安装运行与开发依赖并启用本地 Git 钩子（禁止混用系统 Python）：

```powershell
py -3.8 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python tools/install_git_hooks.py
```

- `requirements.txt` 为运行依赖，`requirements-dev.txt` 为开发/门禁依赖（含 `ruff>=0.15,<0.16`、`pyright==1.1.406`、`radon` 与仅供静态调用图使用的 `networkx==3.1`，绝不进入离线包）。
- Win7 打包使用独立 `.venv-win7-build` 与 `requirements-win7-build.txt`（详见 `../DELIVERY_WIN7.md`），不混装开发依赖。
- `.pre-commit-config.yaml` 管三件事：提交前 `ruff` + 本地临时产物拦截、提交标题检查、推送前通过项目 `.venv` 运行 `scripts/run_daily_quality_gate.py`。
- **Codex hook 授权**：`.codex/hooks.json` 与 `.codex/hooks/*.py` 对受保护命令执行会话级授权核验，记录于当前 worktree Git 目录下的 `codex-hook-authorizations/<session_id>.json`；回归测试为 `tests/app_runtime/test_codex_hook_authorization.py`。

## 质量治理入口

所有正式门禁项由 `tools/quality_gate_shared.py` 的单一 `GateCheckSpec`（`build_quality_gate_check_specs`）统一声明，驱动日常门禁、完整门禁、long-gate 缓存与证明回执。

### 1. 日常开发快门禁

```bash
.venv/bin/python scripts/run_daily_quality_gate.py
```

- 按 `tools/daily_gate_scope.py` 计算本次改动路径（重命名按旧+新两路径处理），每次必跑本地运行产物拦截。
- **pytest 选组**：纯文档（README、`开发文档/`、`.codestable/` 非脚本内容）仅跑启动与离线静态资源冒烟；有 Python 改动时跑对应职责组（含并入常规 pytest 的 `tests/workbench/test_ui_refinement_node_contracts.py`）；改公共配置/门禁工具或无法判定范围时跑全量 required 组。
- **扫描器、台账与 Go 门禁**独立于 pytest 选组：有 Python 改动或全量 `ruff` 时全跑 5 个共用棘轮（`scan_sql_boundary --rule all`、`scan_private_imports`、`scan_dead_path_literals`、`scan_over_defense`、`scan_dead_code_islands --mode quick`）、`scan_read_cache_boundary`（`CACHE-01/02` 独立处方式边界扫描）及 `scan_import_cycles --all-scopes`；无 Python 改动时按各自 `GateCheckSpec` 范围按需触发；`debt_ledger_sync` 与 `solver_go_gate` 同样按各自声明范围触发。
- 五个共用棘轮统一由 `tools/boundary_baseline.py` 与 `.codestable/checkup/*_baseline.json` 对账，只减不增（`--refresh` 拒绝新增/计数增长，`--allow-growth` 须人工逐条复核）；循环依赖使用 v4 基线（`--update-baseline`，含测试档加 `--include-tests`）。
- 日常快门禁**不是最终 clean proof**，不声明 full-test-debt 或干净工作区证明。

### 2. 统一完整门禁（最终 clean proof）

```bash
# 本地脏工作区诊断跑（不构成 clean proof）
.venv/bin/python scripts/run_quality_gate.py --allow-dirty-worktree

# 最终收口 / 托管环境 clean proof（要求前后工作区干净）
.venv/bin/python scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache

# 仅提前检查当前改动 Python 文件（局部 ruff，跳过 pyright）
.venv/bin/python scripts/run_quality_gate.py --fast-precheck
```

完整门禁串联以下检查：
1. 工具探针（`ruff`、`pyright` 版本、`radon` 导入）、全仓 `ruff check`、生产/含测试两档 `scan_import_cycles`、五个共用棘轮扫描器、`scan_read_cache_boundary`（`CACHE-01/02` 独立处方式边界扫描）与 Go 内核门禁 `tools/run_solver_go_gate.py`（`cmd/wiregen` + `cmd/gatecheck` + 全部 Go 单测）。
2. 全仓测试收集（`pytest_collect_all`）与 Python 3.8 语法扫描（`tools/scan_py38plus_syntax.py --fail-on-hit`）。
3. 主链 `pyright`（`pyrightconfig.gate.json`：Win7/Py3.8 覆盖 `app.py`/`core/`/`data/`/`web/`）、工具脚本 `pyright`（`pyrightconfig.tools.json`，锁步核对 `QUALITY_GATE_TOOL_PATHS` 顺序一致）与治理台账同步检查（`scripts/sync_debt_ledger.py check`）。
4. 分片全量零失败零 `xfail` 核验（`tools/check_full_test_debt.py --sharded --shard-count 3`，全量零 `xfail` 是硬禁令）并直接核销 `required_regressions`（`tools/test_registry.py` 校验全部生产源码覆盖）。

缓存与证明口径：
- 证明/回执（schema 7）写入 `evidence/QualityGate/v4/`，测试收集写入 `evidence/QualityGate/collect_nodeids.v2.json`，long-gate 缓存（schema 3）写入 `evidence/QualityGate/long_gate/`（均被 `.gitignore` 与本地 hook 拦截，绝不提交）。
- 启用 long-gate 缓存的条目为规格中 `reuse_policy != "none"` 的项；版本探针、`dead_path_literals` 与 `py38_syntax_check` 每次重跑。强制全量重跑可加 `--no-long-gate-cache`（禁用断点续跑加 `--no-resume`）；`--long-gate-cache-explain` 仅解释不执行。
- `.github/workflows/quality.yml` 通过 `workflow_dispatch` 手动触发，使用 `quality-long-gate-v2` 运输 `evidence/QualityGate/` 产物，复用仍以仓内原内容与环境指纹为准。

### 3. 专项自证与只读检查

- **处方式门禁**：`tools.scan_over_defense --fail-on-new`（含零基线 `OD-C2`/`OD-C1`/`OD-TV1`）与 `tools.quality_gate_scan --strict`（`[SF-DRIFT]`）均按四段处方输出 `[规则ID] 位置｜事实：…｜源头修法：…｜禁止修法：…`。
- **Go 原生 Fuzz 巡检**（阶段封板/终验）：`.venv/bin/python -m tools.run_solver_go_fuzz`（覆盖 `solver_go/internal/` 9 包 14 目标，支持 `--fuzztime <时长>` 与 `--package <子串>`）。
- **动态现场全账本探针**（阶段封板/终验，仓外 `/tmp`）：`.venv/bin/python -m tools.verify_dynamic_site_e2e`（五分厂 93 批 858 工序 A→B→C 三阶段 + 四方读出 + 停服 `mode=ro` SQL 对账，末行 `[dynamic-site-e2e] PASSED`）。
- **定向 Pyright 与只读审计**：
  - `.venv/bin/python -m pyright -p pyrightconfig.gate.json` / `pyrightconfig.tools.json` / `pyrightconfig.json`（全仓盘点入口，不作硬门禁）。
  - `.venv/bin/python -m tools.scan_constant_arguments`（只读可选形参/空容器线索，详见 `.codestable/reference/tools.md`）。

### 4. 治理台账写入口

```bash
.venv/bin/python scripts/sync_debt_ledger.py check
.venv/bin/python scripts/sync_debt_ledger.py refresh --mode scan-startup-baseline
.venv/bin/python scripts/sync_debt_ledger.py refresh --mode refresh-auto-fields
```

- `scripts/sync_debt_ledger.py` 是 `./技术债务治理台账.md`（Schema 3）唯一写入口，`scripts/run_quality_gate.py` 只读不写；人工字段走 `set-entry-fields`（`open`/`in_progress`/`blocked`/`fixed`），接受风险走 `upsert-risk` / `delete-risk`。
- 静默回退门禁分两段：启动链（`web/bootstrap/**/*.py`）全量冻结（`broad_io_boundary` 只减不增）；非启动链仅续管历史 `silent_swallow` 遗留项；顶层末句 `raise` 的处理器不算回退。

## 测试目录与命名契约

- 标准 pytest 用例统一命名为 `test_*.py`（`pyproject.toml` 固定 `python_files = ["test_*.py"]`），按业务放进 `tests/` 对应子目录并在 `tools/test_registry_data.py` 的六大职责组（`scheduler` / `workbench` / `runtime` / `data_io` / `domain` / `calendar`）登记；宿主维护脚本测试放在 `tools/host_tests/`。
- 禁止新增 `main()` 风格 `regression_*.py` 脚本；新增回归优先复用既有业务场景，并遵循真行为/不变量优先、严禁 `vacuously true` 空跑断言。
- 仓外隔离演示启动与重跑脚本位于 `scripts/run_start_and_rerun_route.py`（`rerun` 模式必传仓外 `--db-path` 并配仓外 `APS_LOG_DIR`）。
