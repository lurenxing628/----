# 智能排产系统（APS）

## 项目定位

本项目是面向 Win7 x64 离线单机与共享数据场景的本地 APS 智能排产系统。它的目标是在目标机不安装 Python、不依赖外网的前提下，完成基础资料维护、Excel 导入导出、批次排产、结果查看、报表导出、备份/恢复以及现场交付。

当前开发与打包基线保持在 Python 3.8，并继续服从 Win7 兼容边界。正式交付采用绿色便携 ZIP，内含主程序和专用浏览器；解压后即可使用。

## 主要能力

- **基础资料与资料总览**：通过工作台侧栏「数据准备」（基础资料、资料总览、批次管理）维护零件工艺、物料、自制/外协工种、设备及停机计划、人员及可操作设备与个人日历、供应商、全局工作日历与批次物料。
- **Excel / CSV 导入导出**：12 张业务表的模板由工作台按表描述现生成（数据表 + 「填写说明」两张工作表），支持上传预检、确认入库、导出与操作留痕；预检存在错误时整批拒绝导入。文件大小与行数上限按表而定：工艺/资源/物料/可操作设备/工作日历/个人日历为 16 MB、2000 行，批次信息为 10 MB、5000 行，报工记录为 8 MB、5000 行。
- **排产调度**：通过侧栏「排产」（执行排产、选择排产方案、试调排产方案）完成排产检查、候选排产与方案对比、正式采用、手动试调、齐套约束与不重排时段控制；「选择排产方案」内置计划甘特与交付风险页签，排产记录位于「执行排产 → 排产记录」。
- **现场执行**：通过侧栏「现场」（现场记录、现场实际甘特）完成逐次报工、补齐、更正、撤销、报工文件导入导出与计划/实际对照。
- **统计分析**：通过侧栏「统计分析」（报表中心、工时定额校准）查看工序完成情况、报工记录、设备/人员工时、数据完整性、执行复盘页签以及超期批次、资源负荷/利用率、停机影响等报表与定额校准。
- **系统管理**：通过侧栏「系统」（系统管理）查看系统概况、备份/恢复、操作与运行日志及自动维护配置；侧栏共 6 组 12 个菜单项、对应 15 个工作台视图（含计划甘特、交付风险、执行复盘 3 个页内页签视图）。

## 快速启动

### 源码开发启动

先在仓库根目录创建项目自己的 `.venv`，再用这个 `.venv` 安装运行依赖、开发依赖并启用本地钩子。不要用系统 Python 混着装，否则本地能启动、推送前门禁却找不到依赖：

```powershell
py -3.8 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python tools/install_git_hooks.py
```

常用启动入口：

- `.venv\Scripts\python app.py`：唯一生产与开发程序入口（`create_app()` 无模块导入副作用；旧 `app_new_ui.py` 与 `start_new_ui.bat` 已退役）；只有已经激活 `.venv` 后，才可以简写成 `python app.py`。
- `start.bat`：仅适合已经确认当前命令行的 `python` 指向项目 `.venv` 时使用；否则请用上面的 `.venv\Scripts\python app.py` 命令。

实际访问地址不要写死端口，以启动后生成的 `logs/aps_host.txt` 与 `logs/aps_port.txt` 为准。

### 界面

系统采用离线工作台界面（`/workbench` 与 `/workbench/trial`），壳页模板位于 `templates/workbench/index.html`；前端 `frontend/workbench/app/` 采用显式 ESM 模块组织（样式与本地字体图标分别内聚于 `app/styles/` 与 `app/assets/`），在开发机经固定版本 `esbuild`（`scripts/workbench/build.py` 与 `compile.cjs`）预编译发布至 `static/workbench/`（含 `static/workbench/app/assets/` 与固定版本 React `18.3.1` vendor），目标机 Chrome 109 纯离线运行，无需安装 Node 或访问外网。

### 绿色便携版交付

- 联网准备机运行 `python scripts/prepare_win7_offline.py download`，把源码与 `offline/win7/` 一起带到 Win7 SP1 x64 / PowerShell 5.1 打包机；执行 `setup_win7_build.bat` 后运行 `build_win7_portable.bat`，生成并检查 `dist/APS_Portable_Win7_x64.zip`，无需 Inno Setup。
- 目标机完整解压后双击 `启动_排产系统_Chrome.bat`；无需管理员安装，也无需选择本地账户或域账户。
- 数据库、备份、日志和浏览器配置统一放在便携目录内的 `user-data/`；目录必须对当前账户可写，同一份数据一次只允许一个实例使用。
- `aps-portable.txt` 标记阻止便携版读取外部数据路径环境变量（本版已移除 Windows 注册表读取）。程序只接收与自己同一数据库结构版本（`CURRENT_SCHEMA_VERSION`）且结构一致的库与备份，不升级迁移旧库（启动阶段直连旧版或新版库会拒绝启动，主程序退出码 `14`、便携启动器 BAT/`Start.cmd` 返回 `6`，并在 `launcher.log` 与 `aps_launch_error.txt` 直接写出明确的 `SchemaVersion` 版本不兼容提示；系统管理 → 备份恢复选入旧版或新版备份时原数据库没有改动，软件不停机，界面返回 409 `backup_version_incompatible` 并直接展示写明两边版本号的提示；无法读取、文件损坏、空文件或结构不完整仍返回 409 `backup_integrity_failed`）。换新版本程序时旧目录原样保留备查，新包首次启动建立空库、不会自动迁移旧库；拿不准是否同版本时可拿旧备份在新目录试恢复，版本不同时按说明书「换到新库」列导入资料，步骤见随包 `README_PORTABLE.txt` 与 `DELIVERY_WIN7.md`。
- Chrome109 运行时只保证打开 APS 本地页面，不承诺完整桌面 Chrome 能力。
- 构建、升级、数据迁移与 PowerShell 5.1 编码约定见 `DELIVERY_WIN7.md`。
- 构建依赖锁定在 `requirements-win7-build.txt`；随包 `WIN7_ACCEPTANCE.txt` 提供实机验收及记录表。只拿 GitHub 源码不能离线出包，须先备齐上述材料。

## 开发与质量门禁

### 日常开发快门禁

日常提交和推送前，先跑这条快门禁：

```powershell
.venv\Scripts\python scripts/run_daily_quality_gate.py
```

它会先看本次改了哪些文件（重命名同时算旧路径和新路径），本地产物拦截每次都跑。pytest 按改动选组：只改 README、开发文档（治理台账与 `开发文档/阶段留痕与验收记录.md` 也按文档处理）或 CodeStable 记录时，pytest 只跑一小组重点冒烟测试；改了 Python 文件时，对还存在的改动文件跑 `ruff check`，并把受影响的测试文件（含工作台 Node `vm.Context` UI 契约 `tests/workbench/test_ui_refinement_node_contracts.py`）与重点冒烟用例合成一次 pytest；公共配置、门禁工具配置或改动范围无法判断时，使用全仓静态检查和保留的业务回归。“只跑重点冒烟”说的只是 pytest 选组：七个扫描器、台账同步检查 `debt_ledger_sync` 与 Go 内核门禁 `solver_go_gate` 不看这个分类，按下面的规则另行判断（扫描器在有 Python 改动或全量 `ruff check` 时全跑，其余情况与另两项一样按各自 `GateCheckSpec` 声明的范围触发），纯文档改动落在这些范围里照样会跑。有 Python 改动（含删除的文件）或要全量跑 `ruff check` 时，七个扫描器全跑：五个共用棘轮（`scan_sql_boundary`、`scan_private_imports`、`scan_dead_path_literals`、`scan_over_defense`、`scan_dead_code_islands`）加循环依赖扫描器 `scan_import_cycles` 的生产、含测试两档；没有 Python 改动时，改动文件落在哪个扫描器规格声明的范围（它读取的输入、它的基线、工具与依赖，以及只看是否存在的路径）里就跑哪个，例如只改前端 JS 或模板会跑 `scan_over_defense`，改动 `docs/`、`开发文档/`、`frontend/` 等顶层目录下带路径扩展名的文件（含增删）会跑 `scan_dead_path_literals`，只改某个扫描器的基线会跑该扫描器，与所有扫描器范围都无关的文档不触发；`debt_ledger_sync` 在改动落在治理台账本身、它对账时读取的 Python 源码与工具里时跑，所以只改治理台账也会跑 `scan_dead_path_literals` 与 `debt_ledger_sync`；`solver_go_gate` 在改动落在 Go 源码与 `go.mod`/`go.sum`、Go 测试语料、与 Go 同表的 Python 编解码器、Go 工具链解析入口或它自己的门禁脚本里时跑；改动范围无法判断时三类检查全跑。细节见 `开发文档/README.md` 的“质量治理入口”。日常门禁不再另跑全仓收集检查，也不重复执行已经包含在目标文件里的重点用例。

请注意：这条命令只用来尽快挡住明显问题，**不是最终 clean proof**。它不声明 full-test-debt proof，也不声明干净工作区证明。`.pre-commit-config.yaml` 的 pre-push hook 现在默认调用这条快门禁，所以日常推送不会每次都被完整 full-test-debt 执行拖住。

### 最终 clean proof

统一完整质量门禁入口：

```powershell
.venv\Scripts\python scripts/run_quality_gate.py
```

这只是普通完整门禁入口，不强制检查工作区是否干净，不能当最终 clean proof。

最终收口或托管环境使用：

```powershell
.venv\Scripts\python scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache
```

如果已经激活 `.venv`，也可以把上面的 `.venv\Scripts\python` 简写成 `python`。这个入口由 `tools/quality_gate_shared.py` 中的单一 `GateCheckSpec` 清单驱动，统一串联 `ruff`、循环依赖扫描、测试收集、Python 3.8 语法检查、速查表路由核对（`check_quickref_vs_routes.py`）、主链与工具脚本 `pyright`（锁步核对 `pyrightconfig.tools.json` 与 `QUALITY_GATE_TOOL_PATHS`）、治理台账、full-test-debt proof 与 required 回归核销；架构自测、启动链独立重复回归及历史临时扫描脚本已经退役。本地与托管环境都以这条入口为准。维护者想完全不复用 long gate cache 手动重跑时，可以去掉 `--long-gate-cache`，或显式加 `--no-long-gate-cache`。

full-test-debt proof 的意思是：当前全量 pytest 没有任何失败、收集错误或 xfail。全量零 xfail 是硬禁令，治理台账不再登记测试债务。

常用定向命令：

```powershell
.venv\Scripts\python -m pytest --collect-only tests -q
.venv\Scripts\python -m pytest tests -q
.venv\Scripts\python scripts\run_quality_gate.py --fast-precheck
.venv\Scripts\python -m pyright --version
.venv\Scripts\python -m pyright -p pyrightconfig.gate.json
.venv\Scripts\python -m pyright -p pyrightconfig.tools.json
.venv\Scripts\python -m pyright -p pyrightconfig.json
```

补充说明：

- `.venv\Scripts\python -m pytest --collect-only tests -q` 只列出测试，不执行 full pytest。
- `.venv\Scripts\python -m pytest tests -q` 执行全部保留的业务测试（含纳入常规 pytest 的工作台 Node `vm.Context` UI 契约 `tests/workbench/test_ui_refinement_node_contracts.py`）；Windows 的 `run_smoke_full_e2e.bat` 使用同一入口。
- 测试分组与必跑清单统一维护在 `tools/test_registry_data.py`，并由 `tools/test_registry.py` 直接校验全量生产源文件覆盖，不再维护单独的浏览器测试车道。
- `.venv\Scripts\python scripts\run_quality_gate.py --fast-precheck` 只对本次改动相关的 Python 文件跑局部 ruff，用来提前提醒明显问题。它不是 `ruff_check_full`，也不是 `pyright_gate_full` / `pyright_tools_full`，不能当成完整质量门禁、clean proof 或 long gate proof。
- 上面这些常用定向命令只适合定位问题，不能当成最终 clean proof。最终 clean proof 需要在干净工作区跑完整质量门禁，并且门禁结束后工作区仍然干净。
- 质量门禁里的 full pytest 收口检查由 `.venv\Scripts\python tools/check_full_test_debt.py` 完成，它要求全量 pytest 没有任何失败与 xfail，见到 xfail 信号直接拒绝。
- 单独运行 `.venv\Scripts\python tools/check_full_test_debt.py` 只会在 `evidence/QualityGate/v4/` 下生成本次 full-test-debt 的 current/summary 证明（payload 当前为 schema 3，取消了 `importable` / `importable_blockers` 字段，旧 v2 payload 首次明确失效、重跑生成），不会写 `evidence/QualityGate/long_gate/` 下的 long gate success cache。也就是说，它能帮你定位 full-test-debt 本身是否通过，但不会让下一次完整门禁自动复用 long gate 缓存。
- 长耗时门禁缓存需要显式传 `.venv\Scripts\python scripts/run_quality_gate.py --long-gate-cache` 才会尝试复用。当前 enabled long gate entry 是 `pytest_collect_all`、`full_test_debt`、`ruff_check_full`、`pyright_gate_full`、`pyright_tools_full`、`required_regressions`、`debt_ledger_sync`、`quickref_vs_routes`、`import_cycles_production`、`import_cycles_with_tests`、`sql_boundary`、`private_imports`、`over_defense`、`dead_code_islands` 和 `solver_go_gate`。
- 要预热最终完整门禁会用到的 long gate 缓存，请跑完整门禁链：`.venv\Scripts\python scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache`。这条命令成功后，才会留下 long gate success cache。
- `.github/workflows/quality.yml` 当前只通过 `workflow_dispatch` 手动触发。GitHub Actions 在完整门禁前先按 `scripts/workbench/esbuild-manifest.json` 缓存并校验安装固定版本宿主 `esbuild`，再恢复 long gate cache，成功后按 workflow 条件保存；当前实际保存入口也是手动运行。restore/save 使用同一 `quality-long-gate-v2` key，由系统、Python 3.8、`github.ref`、既有提交号 `github.sha`、`github.run_id` 和 `github.run_attempt` 定位；restore-prefix 使用同一系统、Python 和 ref。运输范围收口为 `evidence/QualityGate/long_gate/`、`evidence/QualityGate/v4/` 与 `evidence/QualityGate/collect_nodeids.v2.json`。恢复后的运行产物仍由仓库内完整内容和真实环境判断是否可复用。
- 当前 shared proof/receipt 使用 schema 7，manifest、专项 proof、receipts 和日志写入 `evidence/QualityGate/v4/`（目录名不随 schema 变）；long gate cache 记录使用 schema 3，成功/失败结果文件名仍为 `<entry>.v2.success.json` / `<entry>.v2.failure.json`。这些门禁证据 JSON 统一由 `tools/long_gate_records.py` 读入并做结构准入，`NaN`/`Infinity` 与溢出数字一律拒绝。命中前比较完整 command、源码原字节、登记内容、公开环境、工具 metadata、runner/tooling 源内容、stdout/stderr 日志、输出 proof、schema 和 repo identity；receipt 以 `run_id`、`command_index`、路径和完整 receipt JSON 绑定本次执行。`--allow-dirty-worktree` 续跑时按命令序号逐步复用：上次失败步骤之前、已校验通过的步骤直接复用（某步命令自写产物已不在磁盘上时，从该步起照常执行），`reuse_policy=none` 的探针步骤每次照常执行，失败步骤及之后照常执行，续跑期间不读写 long gate cache。原字节用可逆 Base64 保存，结构内容用规范 JSON 比较。缺证据或内容变化就重跑对应命令；实际失败继续失败。
- `--long-gate-cache-explain` 只打印“会不会复用”的判断，不执行门禁，也不能当作通过证明。summary counts 只告诉你本轮执行、复用、失败、disabled 各有多少条，也不是通过证明。CI 日志里看到 cache hit，也只能说明旧运行产物被拿回来参与校验，不能当成这次门禁已经通过。
- CI 和最终 clean gate 的要求不降低。最终 clean proof 仍要在干净工作区跑 `.venv\Scripts\python scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache`，并且门禁结束后 `git status --short` 仍然没有输出。
- 去掉 `--long-gate-cache` 或加 `--no-long-gate-cache` 只适合维护者强制全量重跑或排查缓存问题；对外收口、PR 和 CI 的最终证明仍按 `--require-clean-worktree --long-gate-cache` 或 `tools\git_hook_checks.py run-final-quality-gate` 口径写。
- `requirements.txt` 是程序运行依赖，`requirements-dev.txt` 是本地检查和托管门禁依赖（含宿主静态调用图工具用的 `networkx==3.1`，不进离线交付运行时）；新环境两份都要装。
- `ruff` 版本口径为 `>=0.15,<0.16`。
- `pyright` 版本固定为 `==1.1.406`。
- `.pre-commit-config.yaml` 安装后会管三件事：提交前跑 `ruff` 和本地临时文件拦截，提交说明阶段拦截过于含糊的标题，推送前 hook 会通过项目 `.venv` Python 运行 `scripts/run_daily_quality_gate.py`。如果要在本地手动跑最终完整门禁，可以用 `.venv\Scripts\python tools\git_hook_checks.py run-final-quality-gate`，它仍会调用 `scripts/run_quality_gate.py --require-clean-worktree --long-gate-cache`。
- 如果只想手动提前检查当前改动的 Python 文件，可以用 `.venv\Scripts\python tools\git_hook_checks.py run-fast-static-precheck`。它不会替代 pre-push daily gate，也不会写 long gate success cache。
- 推送前快门禁必须使用项目 `.venv` 里的 Python；如果项目 `.venv` 不存在，会直接失败，不会偷偷换成系统 Python，并且会强制使用 UTF-8 环境。本地 hook 不是可选检查，正常提交流程不要绕过它。手动触发的 CI/托管完整门禁使用同一质量入口；提交标题和暂存区本地产物检查由本地 hook 承担，按实际执行记录核验。
- `pyright` 不在提交前单独快跑，它由 `scripts/run_quality_gate.py` 与 CI 作为硬门禁运行。
- `pyrightconfig.gate.json` 覆盖主链：`app.py`、`core/`、`data/`、`web/`。
- `pyrightconfig.tools.json` 覆盖门禁和维护脚本；`pyright_tools_full` 使用这个文件，不能用 `pyrightconfig.json` 的全仓债务盘点口径替代。
- `pyrightconfig.json` 保留为全仓类型债务盘点入口，包含 `tests/` 等更宽范围，不直接作为本轮硬门禁。
- 本地 hook 会拦截已登记的不该提交的运行产物，例如 `.DS_Store`、`.iris/`、`.playwright-mcp/`、`.limcode_*`、`launcher.log`、任意子目录里的 `launcher.log`、`logs/aps_host.txt`、`logs/aps_port.txt`、`logs/aps_db_path.txt`、`logs/aps_runtime.json`、`logs/aps_runtime.lock`、`logs/aps_secret_key.txt`、`evidence/QualityGate/v4/`（含 `evidence/QualityGate/v4/quality_gate_manifest.json`、current/summary、各专项 proof、`receipts/` 与 `logs/`）、`evidence/QualityGate/long_gate/`、`evidence/QualityGate/collect_nodeids.v2.json`（同时继续拦截 `evidence/QualityGate/` 根下历史旧版遗留运行产物）、`evidence/FullSelfTest/pytest_tests_output.txt` 和 `aps_test.db*`。如果门禁生成了新的 `evidence/QualityGate/` 运行产物，也不要把它混进提交。

治理台账、测试目录命名契约与门禁细节统一维护在 `开发文档/README.md`。

## 关键目录

- `core/`：核心领域、算法、基础设施与服务。
- `data/`：数据访问层。
- `web/`：Flask 单一宿主启动（`web/bootstrap/`）、工作台路由与通用命令回执（`web/routes/workbench/`）及说明书注册表（`web/viewmodels/`）。
- `frontend/workbench/`：工作台前端显式 ESM 源码（`app/`，含 `app/styles/index.css` 显式级联样式集与 `app/assets/` 本地字体图标；已退役的 `prototype/` 目录已清理）及固定版本 React `18.3.1` vendor，由 `scripts/workbench/build.py`（配合 `compile.cjs`）经宿主固定版本 `esbuild` 离线构建至 `static/workbench/`（含 `static/workbench/app/assets/`）。
- `templates/`、`static/`：工作台与说明书/错误恢复模板及本地离线静态资源。
- `templates_excel/`：运行时的 Excel 模板目录，随包不再附带示例文件；业务表模板由工作台按表描述现生成。
- `tests/`：精简后的业务回归，按业务目录放置标准 `test_*.py` 用例；`tests/gate_meta/` 只保留速查表检查工具。
- `开发文档/`：开发说明、系统速查表、页面与接口清单、设计资料。
- `AGENTS.md`：AI 协作约定、CodeStable 分流规则和 APS 硬约束。
- `.codestable/`：现行项目需求、架构、路线图、任务、决定与审计报告事实源（具体见 `AGENTS.md` 与 `.codestable/attention.md`，本地缓存及临时产物的忽略规则见 `.gitignore`）。
- `.limcode/`：现行项目技能入口（`.limcode/skills/`）、架构不变量规则（`.limcode/rules/`）及历史设计/规划/审查兼容存档（目录分工见 `.limcode/README.md` 与 `AGENTS.md`，保留与忽略范围见 `.gitignore`）。
- `audit/`、`evidence/`、`reports/`：本机运行与历史证据输出目录，默认忽略模式及保留例外见 `.gitignore`。

## 文档导航

| 文档 | 用途 |
| --- | --- |
| `开发文档/README.md` | 开发文档总入口、开发基线、质量治理入口、测试命名契约 |
| `AGENTS.md` | AI 协作约定、CodeStable 默认分流规则、Win7 / Python 3.8 硬约束 |
| `开发文档/系统速查表.md` | 术语、枚举、接口、数据库字段、Excel 模板、打包交付关键点 |
| `开发文档/面板与接口清单.md` | 2026-09-18 已退役经典多页 HTML 面板、路由、按钮与文案历史对照记录（现行工作台见 `开发文档.md`、`系统速查表.md` 与 `static/docs/scheduler_manual.md`） |
| `DELIVERY_WIN7.md` | Win7 绿色便携版构建、使用、升级、数据迁移和 PowerShell 5.1 约定 |

## Win7 / Python 3.8 兼容边界

- 当前目标仍是 Win7 x64 离线场景，因此依赖升级、语法升级与打包方案都要优先服从 Python 3.8 与 Win7 兼容性。
- 目标机不要求安装 Python；源码开发与打包机仍使用 Python 3.8。
- 页面不依赖外部脚本或样式，静态资源应随应用本地交付。
