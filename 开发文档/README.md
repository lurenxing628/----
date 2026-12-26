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

日常门禁先并发执行快速静态检查，再按改动选测。只跑应用启动和离线资源两项冒烟时使用单进程，有业务回归时用 `pytest-xdist`。产品回归在 `tests/`，分组见 `tools/test_registry_data.py`。全量门禁还执行 `tools/host_tests/` 全目录宿主测试，核对选测、命令入口与静态扫描器双轨回归。

```bash
.venv/bin/python scripts/run_daily_quality_gate.py
.venv/bin/python tools/run_solver_go_gate.py --mode daily
.venv/bin/python scripts/sync_debt_ledger.py check
```

[技术债务治理台账](技术债务治理台账.md)由同步脚本核对，扫描命令见[工具说明](../.codestable/reference/tools.md)和[检查基线](../.codestable/checkup/README.md)。

终验在最终提交的干净工作区执行（全量静态棘轮、循环依赖、`dead_code_islands`、两套 Pyright、含变异的 Go 门禁和 `pytest -n auto --dist loadscope` 共用一个并发队列，主 Pyright 结束后再启动 pytest，回归要求零失败、零 `xfail`）。调试未提交的修改时，把 `--require-clean-worktree` 换成 `--allow-dirty-worktree`，结果只代表当时的工作区。

```bash
.venv/bin/python scripts/run_quality_gate.py --require-clean-worktree
.venv/bin/python tools/run_solver_go_gate.py --mode full
```

五分厂业务回归需要本机的 `tools/wufenchang_demo/` 和对应黄金快照。缺数据时 pytest 会跳过相关项，`typings/` 下的声明只用于类型检查。

完整业务验收还要跑动态现场对账（`tools/verify_dynamic_site_e2e.py`）、Go 模糊测试（`tools/run_solver_go_fuzz.py`），以及真实浏览器工作台 CDP 冒烟（`.venv/bin/python -m tools.verify_ui_cdp_smoke`）。记录实际运行的项目和失败项，结果位置见[运行记录](../evidence/README.md)。
