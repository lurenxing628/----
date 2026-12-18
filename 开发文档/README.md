# 开发文档总入口

本页只承担两件事：一是把当前仓库中真实存在的开发文档入口串起来；二是把后续子 plan 可以直接复用的开发基线、测试落点与命名契约写清楚。

## 文档导航

建议按下面顺序阅读：

1. 总体开发说明：`./开发文档.md`
2. 系统速查表：`./系统速查表.md`
3. 历史经典面板对照记录：`./面板与接口清单.md`（2026-09-18 已退役多页 HTML 面板历史归档，现行工作台见 `开发文档.md`、`系统速查表.md` 与 `../static/docs/scheduler_manual.md`）
4. AI 协作约定与默认工作流：`../AGENTS.md`
5. 决策记录目录：`./ADR/`
6. V1.2 历史方案目录：`./V1.2/`
7. 用户视角业务流程地图：`./用户视角业务流程地图.md`（按计划员与现场调度员的真实操作串起静态建库 → 首版采用 → 动态现场 → 再采用的闭环，逐步对到工作台页面、公开接口、Go 内核命令、写入的表与硬规矩；端到端验收 `tools.verify_dynamic_site_e2e` 按它的顺序跑）

### 留存备用方案与演进设计

- [试调、联动重排与条件试算整体方案](../.codestable/roadmap/trial-scenario-planning/trial-scenario-planning-roadmap.md)：2026-10-13 留存，完整联动重排与条件试算路线图预留未启动（基础手动试调工作台已上线）。包含行业做法、现有基础、交互与计算设计、性能取舍、分阶段依赖和验收场景。
- [APS 与项目管理系统的试调实践调研](../.codestable/compound/2026-10-13-explore-aps-trial-scenario-practices.md)：七款产品的具体机制、资源条件试算、共享资料边界及来源。
- [统一优化与业务多方案重构设计](../.codestable/features/2026-10-13-unified-scheduling-optimization/unified-scheduling-optimization-design.md)：已落地实现。取消固定图档，保留最多三份有真实业务取舍的方案；涵盖最好结果共享、跨目标去重、总预算、速度质量验收及排产决策工作台衔接。
- [APS 全局架构收敛设计与一次性迁移方案](../.codestable/roadmap/aps-architecture-consolidation/aps-architecture-consolidation-roadmap.md)：历史阶段定稿（2026-11-10 `A0`～`A5` 收敛阶段曾以当时 Schema v45 与 7 条命令回执协议为阶段基线；现行 Schema 版本以 `core/infrastructure/migration_state.py` 的 `CURRENT_SCHEMA_VERSION` 为准，架构现状见 `../.codestable/architecture/workbench-shell.md` 与 `service-scheduler.md`）。

### 当前排产实测

- [四方案 Mac 实跑与必要性判断](../.codestable/compound/2026-10-13-explore-four-candidate-mac-run.md)：2026-10-13，93 批/858 工序，31.463 秒；包含四方案差异、预算与改善轨迹、重复排程、完整可行性复核和原始数据库。产品实现未修改。

## 开发基线

在仓库根目录先创建项目自己的 `.venv`，再安装运行依赖、开发依赖并启用本地钩子。依赖安装、hook 安装、推送前快门禁都要使用同一个项目 `.venv` Python，避免系统 Python 和项目 Python 不一致：

```powershell
py -3.8 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python tools/install_git_hooks.py
```

说明：

- `requirements.txt` 是程序运行依赖，`requirements-dev.txt` 是本地检查和托管门禁依赖（含宿主静态调用图工具用的 `networkx==3.1`，不进离线交付运行时）；新环境两份都要装。
- 上述两份适用于开发检查环境。Win7 出包使用独立 `.venv-win7-build` 和锁定版本的 `requirements-win7-build.txt`；离线材料下载、准备和绿色便携构建见 `../DELIVERY_WIN7.md`，不把开发检查工具装入构建环境。
- `PyYAML` 是 CodeStable YAML 工具的开发期依赖；缺失时工具只支持极简 Markdown frontmatter，不能校验 checklist / manifest 这类纯 YAML 文件。
- `ruff` 版本口径固定为 `>=0.15,<0.16`。
- 若未先在项目 `.venv` 中安装 `requirements.txt` 和 `requirements-dev.txt`，`.pre-commit-config.yaml` 中的 `ruff`、提交说明检查、推送前快门禁以及本地启动都可能无法正常运行。
- 推送前快门禁必须使用项目 `.venv` 里的 Python；如果项目 `.venv` 不存在，会直接失败，不会偷偷换成系统 Python，并且会强制使用 UTF-8 环境。本地 hook 不是可选检查，正常提交流程不要绕过它。CI/托管环境会重跑完整质量门禁，不过提交标题检查和“暂存区有没有混入本地运行产物”主要靠本地 hook，绕过后不能当作已经通过本地提交检查。

### Codex hook 授权

项目的 `.codex/hooks.json` 将用户输入和命令检查接入同一套授权规则。用户明确说“把全部改动强推到 main”后，本仓库、当前会话内的 `origin/main` 强推直接执行；普通后续消息保留授权。“不要强推”“撤销授权”或“先只读检查”立即收回相应授权。强推还会核对实际推送地址，远端地址或目标分支变化后需要对应的新授权。

其他受保护操作可用明确命令授权，例如“授权执行 `git reset --hard HEAD`”；放行只覆盖这条命令。引用、示例、工具输出、助手文字以及关于强推的提问不会生成授权。授权记录位于当前 worktree 的 Git 目录下 `codex-hook-authorizations/<session_id>.json`，属于本机会话状态。首次部署到已有会话时，hook 核对会话与仓库后读取已有真实用户消息，沿用已给出的授权和撤销；记录核对失败时保留拦截并报告具体原因。

hook 字段与返回协议见 [OpenAI Hooks 文档](https://learn.chatgpt.com/docs/hooks)。`.codex/hooks.json` 和 Python hook 源码随仓库维护，本机 `.codex/config.toml` 保持本地配置。相关行为回归为 `tests/app_runtime/test_codex_hook_authorization.py`，已登记到运行时职责组。

## 质量治理入口

### 日常开发快门禁

```powershell
.venv\Scripts\python scripts/run_daily_quality_gate.py
```

这条命令是给日常开发用的快速检查。它先取本次改动路径：已提交差异、暂存与未暂存改动都用 `tools/daily_gate_scope.py` 的同一种写法 `git diff --no-renames --name-only -z` 取（暂存改动另加 `--cached`），重命名计作删除旧路径加新增新路径，旧路径所在范围照样触发；再并上未跟踪文件。运行产物拦截每次都跑。pytest 选组：只改 README、开发文档（治理台账与 `开发文档/阶段留痕与验收记录.md` 也按文档处理）或 CodeStable 记录时，pytest 只跑应用启动、离线静态资源两项冒烟；这个“纯文档”判断只管 pytest 选组，七个扫描器、`debt_ledger_sync` 与 `solver_go_gate` 按下一段的规则另行判断。改了 Python 文件时，对还存在的改动文件跑 `ruff check`，并从登记表选择相关职责组；改了公共配置、门禁工具，或判断不出范围时，跑全仓 `ruff check` 和全部保留的 required 测试。

有 Python 改动（含删除的文件）或要全量跑 `ruff check` 时，依次跑五个共用棘轮扫描器（跑 `ruff check` 时排在它后面）：`tools.scan_sql_boundary --rule all`（服务层不写 SQL、仓储层不做业务裁决，两份基线）、`tools.scan_private_imports`（`private_symbol` 禁跨模块导入私有符号，`private_name_exported` 禁模块级 `__all__` 导出单下划线名）、`tools.scan_dead_path_literals`（失效仓库路径字面量）、`tools.scan_over_defense`（反过度防御）、`tools.scan_dead_code_islands --mode quick`（疑似死代码，条目分 `suspect_dead` 与 `test_only`），都带 `--fail-on-new --quiet-when-clean`；循环依赖扫描器 `tools.scan_import_cycles` 的生产档与含测试档（`--include-tests`）都带 `--fail-on-new-cycle --quiet-when-clean`；日常门禁两档都要跑时合成一步 `import_cycles_all_scopes`（`--all-scopes`：同一进程依次扫两档，各按自己的默认基线判定，含测试档复用生产档已提取的源码导入项，退出码取两档较大者），完整门禁仍按两份规格各自执行、各写 receipt。两档的 `input_file_scopes` 由 `tools/path_roles.py` 的 `role_python_file_scopes` 按扫描角色推导，与实际扫描的文件集一致（生产档不含 `tools/host_tests/`）。`ruff` 只检查还存在的改动文件。没有 Python 改动时，七个扫描器按同一条规则各自判断：改动路径落在该扫描器规格声明的 `input_file_scopes`（读取的输入）、`config_file_scopes`（它的基线）、`tool_file_scopes`、`dependency_file_scopes` 或 `existence_file_scopes`（只看是否存在、不读正文的路径）里就跑它，否则不跑。例如 `tools.scan_over_defense` 还读前端与跨语言文本，只改 `frontend/workbench/app/*.js`、测试里的 `.cjs` 或 `templates/` 下的页面也会跑它；`tools.scan_dead_path_literals` 的判定取决于源码里写到的路径是否存在，它按扫描器自身的顶层目录 × 扩展名登记存在性范围，改动（含增删）这些文件会跑它，`开发文档/` 下的 Markdown 也在其中；只改某个扫描器的基线时跑该扫描器；与所有扫描器范围都无关的文档不触发。台账同步检查 `debt_ledger_sync`（`scripts/sync_debt_ledger.py check`）按同一条规则取 `debt_ledger_sync_spec()` 声明的范围：改动落在治理台账本身或它对账时读取的 Python 源码与工具里，或判断不出范围时，排在扫描器之后跑；`开发文档/阶段留痕与验收记录.md` 没有任何门禁读取，只按纯文档处理。Go 内核门禁 `solver_go_gate`（`tools/run_solver_go_gate.py`）也按同一条规则取 `solver_go_gate_spec()` 声明的范围：Go 源码（含汇编与 `.syso`）、`solver_go/go.mod` 与 `go.sum`、Go 测试的 `testdata`、与 Go 同出一张协议表的 `core/infrastructure/wire_codec.py`、解析 Go 工具链的 `core/infrastructure/kernel_session.py` 与门禁脚本本身，或判断不出范围时，排在台账同步检查之后、pytest 之前跑。扫描器、`debt_ledger_sync` 与 `solver_go_gate` 的判断都与上一段选择 pytest 的判断相互独立：只改治理台账或基线这类文档与 CodeStable 记录时，pytest 仍按文档改动处理，范围命中的检查照样跑（例如只改治理台账会跑 `scan_dead_path_literals` 与 `debt_ledger_sync`）。这些命令和触发范围都从 `tools/quality_gate_shared.py` 的共同规格派生：`tools/daily_gate_scope.py` 的 `scanner_specs()` 从 `build_quality_gate_check_specs()` 按 `BOUNDARY_RATCHET_CHECK_IDS` 与 `IMPORT_CYCLE_CHECK_IDS` 取这七份规格（五个棘轮登记在 `_boundary_ratchet_specs`，循环依赖两档直接登记在 `build_quality_gate_check_specs`），完整门禁跑同一份规格；`debt_ledger_sync_spec()` 与 `solver_go_gate_spec()` 同样是完整门禁登记的那份规格。日常门禁 CLI 与 pre-push hook 都由 `tools/daily_gate_scope.py` 的 `plan_daily_gate_scope()` 从同一份变更路径算出同一份范围计划。

五个共用棘轮的比较与刷新都在 `tools/boundary_baseline.py`：与 `.codestable/checkup/*_baseline.json` 比较，出现新增条目、计数增加或基线条目已清理就失败（退出码 1），基线缺失或无法读取退出码 2；`--refresh` 先读旧基线，拒绝任何新增或计数增加；`--allow-growth` 表示人工逐条核对后按当前扫描整份重写基线、不读旧基线。死代码扫描的 `--mode precise`（SCIP）只出报告、不读写基线。循环依赖扫描器用自己的 v4 基线锁四类环：硬加载期目录环与硬加载期文件环锁全部圈内边，延迟目录环与运行时文件环只锁成员与圈内函数体内导入、条件导入边，四类都按成员超集匹配，未解析动态导入按语义身份与计数锁定；刷新用 `--update-baseline`（含测试档另加 `--include-tests`），默认拒绝增长（新增环、新增成员、圈内新增锁定边、未解析动态导入增加），`--allow-growth` 与上面同一语义。基线文件须随提交跟踪，pre-push 的临时 worktree 里缺基线会直接报错。

所有选中的测试和尚未覆盖的冒烟节点合并为一次单进程 pytest。已经选中冒烟文件时直接复用该文件的执行，不重复跑节点，也不启动 xdist worker。日常入口由这一次 pytest 收集实际选中的目标；全仓收集证明仍由完整门禁负责。工作台前端的 UI Node `vm.Context` 契约（`tests/workbench/test_ui_refinement_node_contracts.py`，经宿主固定版本 `esbuild` 打包注入沙箱）已并入普通 pytest。

pre-push 从 Git 原始输入识别待推送提交，在对应的临时 worktree 执行快门禁；成功缓存绑定目标 refs、影响范围、工具内容和环境。当前 checkout 的无关 README 修改或提交不触发同一目标重测。手工运行且未指定目标 refs 时，缓存仍要求当前工作区干净。

它不是最终 clean proof：不声明 full-test-debt proof，不声明干净工作区证明，也不代表 CI 或收口门禁已经通过。`.pre-commit-config.yaml` 的 pre-push hook 现在默认跑这条快门禁，目的是先挡明显问题，不再让每次日常 push 都完整执行 full-test-debt。

### 统一完整门禁入口

```powershell
.venv\Scripts\python scripts/run_quality_gate.py --allow-dirty-worktree
```

这是本地脏工作区诊断跑的普通完整门禁入口，不声明 clean worktree proof，不能当最终 clean proof（未显式传入 `--allow-dirty-worktree` 时默认要求干净工作区）。

最终收口或托管环境使用：

```powershell
.venv\Scripts\python scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache
```

如果已经激活 `.venv`，也可以把上面的 `.venv\Scripts\python` 简写成 `python`。

用途：所有检查项在 `tools/quality_gate_shared.py` 中以单一 `GateCheckSpec`（`build_quality_gate_check_specs`）统一声明，直接驱动 runner、long-gate 缓存与回执证明（不再靠命令字符串逆向分类，单步不再双跑重复 `pyright` 子进程），本地与托管只认这一条入口：

1. 检查 `ruff`、`pyright` 版本与 `radon` 导入，执行全仓 `ruff check`、生产/含测试两档 `tools.scan_import_cycles`，以及与日常门禁同一份规格的五个共用棘轮扫描器（命令见上节），随后跑 Go 内核门禁 `tools/run_solver_go_gate.py`（`solver_go_gate`：协议生成物核对、gatecheck 与全部 Go 测试）。
2. 收集测试清单（`pytest_collect_all`），校验路线图 YAML 与 `tools/scan_py38plus_syntax.py --fail-on-hit`（Python 3.8 语法兼容），并运行 `tests/gate_meta/check_quickref_vs_routes.py`（通过 `app.py:create_app()` 核对系统速查表与真实 Flask 路由注册表一致）。
3. 跑主链 `pyright`（`pyrightconfig.gate.json`）与工具脚本 `pyright`（`pyrightconfig.tools.json`，并锁步校验其 `include` 列表与 `QUALITY_GATE_TOOL_PATHS` 顺序完全一致），运行 `scripts/sync_debt_ledger.py check` 治理台账核对。
4. 完整门禁传入 `--sharded --shard-count 3` 运行 `.venv\Scripts\python tools/check_full_test_debt.py`（单独直接运行默认单进程，可显式传 `--sharded`），确认全量 pytest 没有任何失败、收集错误或 xfail，并从其运行结果直接核销 `required_regressions`（`tools/test_registry.py` 同时直接校验完整生产文件集均被 required 作用域覆盖；旧 `startup_runtime_regressions`、`architecture_fitness`、`scan_anti_regression_gate.py` 与 `scan_aps_three_gap_py38_scope.py` 已全部退役）。

完整 pytest 直接运行 `tests` 中的全部保留用例，不再用 `-m "not perf"` 排除测试。旧重浏览器、性能基准、门禁元测试及旧浏览器工作台入口脚本均已删除；纯 Node UI 契约与 API/事务回归一起执行。

full-test-debt proof 证明当前全量 pytest 没有任何失败、收集错误或 xfail：全量零 xfail 是硬禁令，`tools/check_full_test_debt.py` 见到任何 xfail 信号（xfail 标记、xfail 结果或 strict xpass）都直接拒绝，治理台账不再登记测试债务，`tests/conftest.py` 收集阶段也不读台账。full-test-debt summary 为 schema 2（`tools/check_full_test_debt.py` 的 `CHECK_SCHEMA_VERSION`，只记 `status` 与 `collected_count`）。

long gate cache 是给长耗时完整门禁准备的本地成功缓存，需要显式传入 `--long-gate-cache` 才会尝试复用。当前 enabled long gate entry 是 `pytest_collect_all`、`full_test_debt`、`ruff_check_full`、`pyright_gate_full`、`pyright_tools_full`、`required_regressions`、`debt_ledger_sync`、`quickref_vs_routes`、`import_cycles_production`、`import_cycles_with_tests`、`sql_boundary`、`private_imports`、`over_defense`、`dead_code_islands` 和 `solver_go_gate`，即规格里 `reuse_policy` 不是 `none` 的项；版本探针、`dead_path_literals`（判定依赖全仓文件是否存在）、路线图 YAML 校验与 Python 3.8 语法扫描每次重跑。旧 `startup_runtime_regressions` 和 `architecture_fitness` 专项 entry 已退役。

完整门禁在同次缓存判定中共享源码快照与工具 metadata；实际命令执行后会重新取得需要刷新的输入证据。`aps-full-selftest` 前置绑定直接委托 `scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache --no-resume` 执行唯一共同门禁并核验生成的 `evidence/QualityGate/v4/quality_gate_manifest.json`（`schema_version` 等于 `QUALITY_GATE_PROOF_SCHEMA_VERSION`，当前为 7；`status == "passed"`、同 `head_sha` 且运行前后工作区干净），与完整门禁共用同一套 long-gate 缓存判定，不再维护第二套 manifest 重放器。

完整输入、输出和日志证据由 long-gate 结果缓存与 shared proof 保存；long-gate summary 只保存执行结果、计数、耗时、变更原因和文件引用。旧 `run-final-quality-gate-if-needed` 入口与 `run-final-quality-gate` 一样进入共同 runner，由同一套 long-gate 规则决定复用；原 `.git/aps-hook-cache` 中复制整套完整门禁证据的顶层缓存已退役，历史文件保留原位。

当前 shared proof/receipt 为 schema 7，manifest、current/summary、专项 proof、receipts 和日志写入 `evidence/QualityGate/v4/`（目录名不随 schema 变）；测试收集写入 `evidence/QualityGate/collect_nodeids.v2.json`（记录 schema 3）；full-test-debt payload 为 schema 3（`tools/full_test_debt_proof.py` 的 `BASELINE_SCHEMA_VERSION`，已删去 `importable` / `importable_blockers`，旧 v2 payload 首次明确失效）。long gate 缓存记录为 schema 3、输入指纹为 schema 4（含只看存在性的输入路径清单），成功/失败缓存分别写入 `evidence/QualityGate/long_gate/results/<entry>.v2.success.json` 与 `<entry>.v2.failure.json`，对应日志和 summary 沿用 `.v2` 文件名（文件名不随 schema 变）；各 schema 版本只在 `tools/long_gate_schema.py` 与 `tools/quality_gate_shared.py` 定义，形状变化时加 1，旧记录首次明确失效。单独运行 `.venv\Scripts\python tools/check_full_test_debt.py` 只写本次 `evidence/QualityGate/v4/` 下的 current/summary 证明；要生成完整门禁可复用的成功缓存，运行 `.venv\Scripts\python scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache`。旧文件保留原件，缺少原内容的旧摘要缓存首次明确 miss，由新运行生成当前证明。

GitHub Actions 的外层缓存负责运输上次完整门禁留下的运行产物：在门禁前 restore，成功后按 workflow 条件 save。`.github/workflows/quality.yml` 当前仅提供手动 `workflow_dispatch` 触发；保存条件保留 `push` 或 `workflow_dispatch`，当前实际入口为手动运行。restore/save 使用同一 `quality-long-gate-v2` key，由系统、Python 3.8、`github.ref`、既有 `github.sha`、`github.run_id` 和 `github.run_attempt` 定位；restore-prefix 使用同一系统、Python和ref，旧缓存由新前缀隔开。各 Action 的 `uses@SHA` 固定其版本。运输范围包括 `evidence/QualityGate/long_gate/`、`evidence/QualityGate/v4/` 与 `evidence/QualityGate/collect_nodeids.v2.json`；artifact 上传覆盖整个 `evidence/QualityGate/`。恢复后的产物是否可复用，继续由仓库内的完整原内容和真实环境判定。

long gate 缓存命中前严格比较实际 command、源码原字节、登记内容、公开环境、工具 metadata、runner/tooling 源内容、stdout/stderr 日志、输出 proof、schema 和 repo identity；shared proof 同时以 `run_id`、`command_index`、路径和完整 receipt JSON 绑定本次执行。字节使用可逆 Base64，结构内容使用完整规范 JSON，布尔、整数和浮点保持区别；缺证据或内容变化就重跑对应命令，实际失败状态继续失败。`--long-gate-cache-explain` 不执行命令，只对 `reuse_policy` 不是 `none` 的条目逐条打印 run/reuse 判断及缓存状态、原因，summary counts 汇总执行状态，Actions cache hit 表示产物已取回；最终通过仍由当前完整门禁的实际执行与复用核销给出。全量 pytest 的任何失败与 xfail 都阻断。需要强制完整重跑时，使用 clean gate 的 `--no-long-gate-cache`；同时排查断点复用时加 `--no-resume`。dirty 续跑逐步核对上次 receipt 记录的环境指纹，环境变化或带私有环境键的步骤不续跑。续跑按 manifest 记录的失败步骤位置 `failure_command_index` 定位，只复用该步之前已校验成功的步骤；旧 manifest 缺该字段会被拒绝续跑，本次整轮重跑（`scripts/run_quality_gate.py` 的 `_decide_resume_from_previous_failure`）。某步命令自己写出的产物（如 full_test_debt 的 current/summary payload、速查表核对报告）已不在磁盘上或内容摘要不符时，从产出该产物的步骤起照常重跑；runner 代写的专题证明只随干净工作区的成功缓存生成，不参与这项核对。续跑复用 full_test_debt 时，执行前的清理保留它的 payload，供 required_regressions 核销。对外收口、PR 和 CI 的最终证明按 `--require-clean-worktree --long-gate-cache` 或 `tools\git_hook_checks.py run-final-quality-gate` 口径写。

快速静态预检入口是 `.venv\Scripts\python scripts\run_quality_gate.py --fast-precheck`。它只检查本次改动相关的 Python 文件，默认纳入 staged、unstaged、untracked 三类本地改动，并只跑局部 ruff；pyright 默认跳过，因为局部 pyright 不能代表正式 `pyright_gate_full` 或 `pyright_tools_full`。这只是提前提醒，不能当作完整质量门禁、clean proof 或 long gate proof。

Python 3.8 兼容扫描把语法错误、立即求值的不兼容注解和运行时泛型表达式列为阻断项；启用 `from __future__ import annotations` 的函数/模块/类注解若仅在 `get_type_hints()` 或 `eval()` 时有风险，会单列为非阻断提示。函数局部变量注解不求值，不列为运行风险。`tools/scan_py38plus_syntax.py --fail-on-hit` 按阻断项决定退出码，JSON 的 `blocking_findings` 与 `annotation_evaluation_risks` 分别给出两类数量；解析注解的调用方仍须验证真实反射行为。路线图范围扫描排除 Git 删除项及 `.codestable/`、`.limcode/skills/`、`.limcode/hooks/` 宿主工具，不受本机残留旧文件影响。

### 专项自证入口

处方式静态门禁：`tools.scan_over_defense`（含零基线的 `OD-C2` 开脱辩解注释、`OD-C1` 屏蔽指令与待办标记、`OD-TV1` 测试断言可能一次都不执行的 `vacuously true` 空跑，处方表在 `tools/over_defense_findings.py`）与 `tools.quality_gate_scan` / `scripts/sync_debt_ledger.py check`（静默回退登记漂移报 `[SF-DRIFT]`）的命中统一按四段处方输出 `[规则ID] 位置｜事实：…｜源头修法：…｜禁止修法：…`，按“源头修法”改，不按“禁止修法”搬家。以下两条不进日常或完整门禁，阶段封板与终验时单独跑：Go 合法域原生 Fuzz 巡检 `.venv\Scripts\python -m tools.run_solver_go_fuzz` 先发现全部 `Fuzz*` 目标（须覆盖 `solver_go/internal/` 下 9 个领域包，不达标直接失败），默认只跑种子语料快检，`--fuzztime <时长>` 逐目标定长随机撞击（`--package <子串>` 只跑匹配包，崩溃输入原样留在该包 `testdata/fuzz/<目标>/`）；五分厂 93 批 858 工序三阶段动态现场探针 `.venv\Scripts\python -m tools.verify_dynamic_site_e2e` 的工作目录必须在仓外（默认在系统临时目录如 `/tmp` 新建、成功后清理，失败或给 `--work-dir` / `--keep-work-dir` 时保留），按 `./用户视角业务流程地图.md` 经真实 HTTP 与真实 Go 求解器跑穿阶段 A 建库预检 → 阶段 B 首版求解采用 v1 → 阶段 C 六类现场变化注入、试调拖动顺延采用 v2、带在用底盘重排采用 v3，再做甘特/负荷/历史/导出四方读出对账与停服后只读（`mode=ro`）SQL 全账本对账，末行 `[dynamic-site-e2e] PASSED` 即退出码 0。

### 治理台账写入口

```powershell
.venv\Scripts\python scripts/sync_debt_ledger.py check
.venv\Scripts\python scripts/sync_debt_ledger.py refresh --mode scan-startup-baseline
.venv\Scripts\python scripts/sync_debt_ledger.py refresh --mode refresh-auto-fields
```

说明：

- 治理数据唯一事实源：`./技术债务治理台账.md` 的受控 `json` 结构块（台账 schema 3，`tools/quality_gate_shared.py` 的 `LEDGER_SCHEMA_VERSION`），当前包含超长文件、高复杂度、静默回退和接受风险；历史一次性迁移入口 `refresh --mode migrate-inline-facts` 与 `import-test-debt-baseline` 已退役。测试债务登记（`test_debt` 分节、`mark-test-debt-fixed` / `retire-test-debt` 子命令与收集期 xfail 打标）已在全部 5 条历史登记退役后整体撤销，全量 pytest 改由 full-test-debt proof 执行零 xfail 硬禁令；旧 schema 2 台账按版本不符直接拒绝。
- `scripts/run_quality_gate.py` 只读不写台账。
- `scripts/sync_debt_ledger.py` 是唯一台账写入口；人工治理字段必须通过 `set-entry-fields` 更新，接受风险必须通过 `upsert-risk` / `delete-risk` 维护。
- `set-entry-fields --status` 当前只接受 `open`、`in_progress`、`blocked`、`fixed`。
- 静默回退门禁当前分两段运行：启动链（`web/bootstrap/**/*.py`）按台账分类全量冻结，其中 `broad_io_boundary`（宽泛 `except Exception` 的 try 体只调用登记的外部 I/O 与纯取值转换）只减不增，`refresh --mode scan-startup-baseline` 拒绝登记新的此类处理器；处理器顶层最后一条语句是 `raise`（清理或转换后重抛）的不是回退，不登记。非启动链仅续管历史 `silent_swallow` 遗留项，不把其余分类扩展为全仓新增门禁。分类定义见台账“分类说明”。

## 测试目录与命名契约

### 可直接复用的测试落点

- 历史兼容回归目录不再作为新增 `main()` 风格脚本的默认落点；当前没有可直接复跑的专项脚本集合，不能把它当成现成回归集合。
- 保留回归按排产、工作台、运行时与页面、数据导入、模型与事务、日历六个职责组登记在 `tools/test_registry_data.py`。旧分散登记模块和 gate meta 测试已退役；`tests/gate_meta/check_quickref_vs_routes.py` 继续作为完整门禁工具使用。

### 命名契约

- `regression_*.py`：历史 `main()` 风格专项回归文件名；仓库当前已移除 main-style 回归收集器，不再新增这类脚本。
- `test_*.py`：用于标准 `pytest` 用例。
- 禁止在 `regression_*.py` 中同时声明 `main()` 与 `test_` 用例；若需要标准 `pytest` 用例，必须改为 `test_*.py` 命名，避免收集遗漏。
- 仓库当前已移除 main-style 回归收集器；不要再新增带 `main()` 的 `regression_*.py` 脚本，新增回归优先写成标准 `test_*.py` 用例并放进对应业务目录。
- 上述契约依赖 `pyproject.toml` 的 `python_files = ["test_*.py"]` 收集配置与当前 `tests/conftest.py` 的标记适配保持不变；`SP01` 只补目录、探针与契约，不修改该实现。
- 新增回归优先复用已有业务测试中的场景，确需新文件时写成标准 `test_*.py` 并放进对应业务目录，在统一登记表说明其职责。

## 对 SP02 的承接边界

以下内容已经准备好，并已由 `SP02` 实际接入：

- 可稳定链接的根入口、开发文档入口与审计入口。
- 本地开发与托管检查共用的开发依赖声明。
- 新增专项回归放到对应业务目录，统一登记到 `tools/test_registry_data.py`；不恢复旧门禁元测试目录或第二份目标清单。
- 已明确写清的命名契约，以及它对 `pyproject.toml` 的 `python_files = ["test_*.py"]` 收集规则与当前 `tests/conftest.py` 标记适配前提的依赖。
- 统一质量门禁入口 `.venv\Scripts\python scripts/run_quality_gate.py`；只有已经激活 `.venv` 后，才可以简写成 `python scripts/run_quality_gate.py`。
- 唯一台账写入口 `.venv\Scripts\python scripts/sync_debt_ledger.py`；只有已经激活 `.venv` 后，才可以简写成 `python scripts/sync_debt_ledger.py`。
- 治理数据唯一事实源 `./技术债务治理台账.md`。

历史交接存档（`SP02` → `SP03`，相关双轨模块现已退役）：

- 启动链基线已冻结到治理台账，后续优先做真实治理，不再重复搭基础设施。
- 早期 `web/ui_mode.py`、`render_bridge`、`app_new_ui.py`、`start_new_ui.bat` 及 `ui_mode` 运行时字段现已全部退役，全仓收口为唯一生产宿主入口 `app.py`（`create_app()`）。
- 文档一致性检查（`tests/gate_meta/check_quickref_vs_routes.py`）具备阻断语义，保持实现与速查表同步。

## Pyright 门禁补充

```powershell
.venv\Scripts\python -m pyright --version
.venv\Scripts\python -m pyright -p pyrightconfig.gate.json
.venv\Scripts\python -m pyright -p pyrightconfig.tools.json
.venv\Scripts\python -m pyright -p pyrightconfig.json
```

- `pyright` 版本口径固定为 `==1.1.406`，以 `requirements-dev.txt` 为准。
- `.pre-commit-config.yaml` 安装后会管三件事：提交前跑 `ruff` 和本地临时文件拦截，提交说明阶段拦截过于含糊的标题，推送前快门禁会通过 `tools/git_hook_checks.py run-quality-gate` 使用项目 `.venv` Python 调用 `scripts/run_daily_quality_gate.py`。如果要手动跑最终完整门禁，可以用 `.venv\Scripts\python tools\git_hook_checks.py run-final-quality-gate`，它仍会调用 `scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache`。
- 手动快速静态预检可以用 `.venv\Scripts\python tools\git_hook_checks.py run-fast-static-precheck`。它不会改变 `run-quality-gate` 的 daily fast gate 语义，也不会改变 `run-final-quality-gate` 的完整 clean gate 语义。
- 推送前快门禁必须使用项目 `.venv` 里的 Python；如果项目 `.venv` 不存在，会直接失败，不会偷偷换成系统 Python，并且会强制使用 UTF-8 环境。本地 hook 不是可选检查，正常提交流程不要绕过它，绕过后不能当作已经通过本地提交检查。
- `pyright` 不在提交前单独快跑，它由 `scripts/run_quality_gate.py` 和 CI 阻断。
- `scripts/run_quality_gate.py` 包含全仓测试收集、`python tools/check_full_test_debt.py`、工具版本与依赖检查、`ruff check`、主链与工具脚本 `pyright`、import cycle 检查、Python 3.8 语法检查、必需回归结果复用、治理台账检查与速查表核对。
- `pyrightconfig.gate.json` 覆盖 `app.py`、`core/`、`data/`、`web/` 主链，类型检查目标固定为 Windows / Python 3.8，与产品目标一致。
- `pyrightconfig.tools.json` 覆盖门禁和维护脚本，是 `pyright_tools_full` 的正式工具脚本门禁口径。
- `pyrightconfig.json` 保留为全仓类型债务盘点入口，包含 `tests/` 等更宽范围，不直接作为本轮硬门禁。
- 上面这些 Pyright 命令只适合定位问题，不能当成最终 clean proof。最终 clean proof 需要在干净工作区跑 `.venv\Scripts\python scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache`，并且门禁结束后 `git status --short` 仍然没有输出。
- 本地 hook 会拦截已登记的运行产物，例如 `.DS_Store`、`.iris/`、`.playwright-mcp/`、`.limcode_*`、`launcher.log`、任意子目录里的 `launcher.log`、`logs/aps_host.txt`、`logs/aps_port.txt`、`logs/aps_db_path.txt`、`logs/aps_runtime.json`、`logs/aps_runtime.lock`、`logs/aps_secret_key.txt`、`evidence/FullSelfTest/pytest_tests_output.txt` 以及根目录 `aps_test.db` 与 `aps_test.db-*`。shared proof 的全部 proof、receipts 和日志按目录 `evidence/QualityGate/v4/` 统一匹配，long gate 的缓存、日志和 summary 按 `evidence/QualityGate/long_gate/` 匹配，测试收集匹配 `evidence/QualityGate/collect_nodeids.v2.json`；`.gitignore` 与 hook 保留旧 proof/collect 路径规则，并追加上述新路径。门禁运行产物从源码提交中排除。
