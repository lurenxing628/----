# APS 开发入口

- 业务范围见[业务规则](../.codestable/requirements/VISION.md)，操作步骤见[调度员手册](../static/docs/scheduler_manual.md)，端到端验收见[业务流程](用户视角业务流程地图.md)。
- 从[架构总览](../.codestable/architecture/ARCHITECTURE.md)进入排产、工作台和甘特图。外协模板为什么不能直接回查，见[批次快照决策](ADR/0010-ext-group-id-快照策略.md)；单机并发边界、导出流式化与 Schema v57 收敛见[ADR 0012](ADR/0012-单机并发边界导出流式化与Schema-v57收敛.md)。
- 改代码前查[项目约定](../AGENTS.md)和[函数调用关系](../.codestable/reference/symbol-locator.md)。打包与换库见[Win7 交付](../DELIVERY_WIN7.md)。

## 开发环境

在仓库根目录用 Python 3.8.10 建立独立环境。Windows 用 `py -3.8` 创建，后续将 `.venv/bin/python` 换成 `.venv/Scripts/python.exe`。

```bash
python3.8 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python tools/install_git_hooks.py
.venv/bin/python scripts/workbench/vendor_react.py --install-esbuild
npm install --prefix scripts/workbench --no-package-lock --ignore-scripts
```

工作台构建和契约测试需要 Node。用 `APS_GO_WIN7_BIN` 指向兼容 Win7 的 Go 1.27，默认位置为 `~/.local/go-legacy-win7/bin/go`。已有本机可执行的求解器时，可用 `APS_SOLVER_BIN` 指定。测试数据库和 `APS_LOG_DIR` 放在仓库外的临时目录。

## 源码排版

[治理方案与实施取舍](ADR/0011-防代码污染与过度工程化治理.md)记录了各项检查的适用范围。开发主机使用 Ruff 0.15.22、项目 Go 同目录的 gofmt 和 Biome 2.3.14（覆盖 `frontend/workbench/app` 下的 JS/JSX/CSS）。提交检查只读，改动前端源码或样式后按生产脚本重建并一起提交静态产物（`main.js`、`workbench.css`）。以下写入命令按语言选用，Go 只传改过的手写文件。

```bash
.venv/bin/python -m ruff format
"$(dirname "$APS_GO_WIN7_BIN")/gofmt" -w solver_go/internal/search/ops_profiles.go
node scripts/workbench/node_modules/@biomejs/biome/bin/biome format --write frontend/workbench/app
.venv/bin/python scripts/workbench/build.py
```

用 `.venv/bin/python tools/git_hook_checks.py check-format` 只读核查全仓。改后端共享词表后运行 `.venv/bin/python -m tools.generate_workbench_terms_js --write`（`--check` 已接入日常/全量门禁），改导入表协议后运行 `.venv/bin/python -m tools.generate_table_docs --write`。用 `.venv/bin/python -m tools.scan_import_cycles --include-tests` 查看无人导入及仅测试导入的模块线索。工序协议生成文件由 wiregen 管理。

## 质量治理入口

日常门禁先并发执行快速静态检查，再按改动精确选测：纯文档、`solver_go/**/*_test.go` 与 `solver_go/cmd/gatecheck/**` 均为 `0 pytest`；改动 Go 生产内核跑 Go 日常门禁并执行 4 个跨语言契约测试文件（按生产改动统一合并应用启动与离线资源 2 项聚焦冒烟）；单改 Python 测试文件仅跑该文件且不追加冒烟；其余生产/前端/配置改动除按域映射外还会补齐直接导入变更 Python 模块的测试文件并合并 2 项聚焦冒烟，多目标业务回归自动启用 `pytest-xdist`。测试集由 `tools/daily_gate_scope.py` 实时扫盘发现 `tests/` 与 `tools/host_tests/` 双根；已有本地克隆升级后请重跑 `.venv/bin/python tools/install_git_hooks.py` 更新原生 `pre-push` 钩子。全量门禁执行双根全部测试与完整静态/Go 校验。

日常开发默认只需运行第一条统一入口；若仅单独复核 Go 日常门禁或债务台账同步，再按需单独执行后两条（无需串联重复运行）：

```bash
.venv/bin/python scripts/run_daily_quality_gate.py
.venv/bin/python tools/run_solver_go_gate.py --mode daily
.venv/bin/python scripts/sync_debt_ledger.py check
```

[技术债务治理台账](技术债务治理台账.md)由同步脚本核对，扫描命令见[工具说明](../.codestable/reference/tools.md)和[检查基线](../.codestable/checkup/README.md)。

终验在最终提交的干净工作区执行（全量静态棘轮、循环依赖、`dead_code_islands`、两套 Pyright、含变异的 Go 门禁 `run_solver_go_gate.py --mode full` 和 `pytest -n auto --dist loadscope` 共用一个并发队列，主 Pyright 结束后再启动 pytest，回归要求零失败、零 `xfail`；无需在终验前后再重复串跑 `run_solver_go_gate.py --mode full`）。调试未提交的修改时，把 `--require-clean-worktree` 换成 `--allow-dirty-worktree`，结果只代表当时的工作区。

```bash
.venv/bin/python scripts/run_quality_gate.py --require-clean-worktree
```

仅单独复核 Go 内核全量门禁与变异测试时，可独立执行：

```bash
.venv/bin/python tools/run_solver_go_gate.py --mode full
```

五分厂业务回归需要本机的 `tools/wufenchang_demo/` 和对应黄金快照。缺数据时 pytest 会跳过相关项，`typings/` 下的声明只用于类型检查。

完整业务验收还要跑动态现场对账（`tools/verify_dynamic_site_e2e.py`）、Go 模糊测试（显式指定单目标时长预算，例如 `.venv/bin/python -m tools.run_solver_go_fuzz --fuzztime 5s`），以及真实浏览器工作台 CDP 冒烟（`.venv/bin/python -m tools.verify_ui_cdp_smoke`）。记录实际运行的项目和失败项，结果位置见[运行记录](../evidence/README.md)。
