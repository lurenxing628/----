# 项目级代理约定

## 沟通、授权与完成

- 默认使用简体中文和大白话，先说结论；关键判断附文件位置或实际验证证据。直接给出有依据的判断与取舍，禁用防御性免责和自我辩护话术。
- 研究、检查、审查、建议默认只读并报告；要求保存报告只授权相关报告，不自动授权代码修复。
- 已授权的局部实施连续完成定位、修改、相关验证和必要文档同步，不为切换技能、阶段或常规实现细节重复询问。新的业务取舍、公开契约变化、实质扩大范围或额外高风险动作才需确认。
- 用户明确选择完整设计、全量检查、双轨复审或修复循环时完成该范围；普通任务不自动升级。通过或失败如实交付，不为勾选通过改写需求。
- 修改前查 `git status --short` 区分存量改动，只处理本次授权范围；保留历史记录，批量整理前留可恢复快照。
- 提交、推送、发布按本轮明确授权执行；“提交”只指本地 commit，不能推定 push，只提交本轮明确文件。

## 入口与按需读取

- 新任务使用 CodeStable，明确需求直接进对应技能；仅介绍体系或选流程时读 `cs` 与 `.codestable/reference/system-overview.md`。
- 本项目现行技能在 `.limcode/skills/<技能名>/SKILL.md`（保留旧兼容入口，不用全局副本覆盖）。修改 `AGENTS.md` 或任何 `SKILL.md` 后必当场 `wc -l -c` 核实 `<= 36,000` 字节、`<= 700` 行并单独全文读取防截断。
- 项目注意事项读 `.codestable/attention.md`（本轮未变则复用），按需读当前问题参考、设计与决定，缺辅助文档不阻断调查或局部实施，不自动 onboard。
- 小功能走 `cs-feat` 局部路径，故障走 `cs-issue`，只读审查走 `cs-audit`，研究走 `cs-explore`，行为不变重构走 `cs-refactor`；历史 `.limcode/{design,plans,review}/` 保留原位。

## 项目硬约束与事实源

- 目标环境为 Win7 x64、Python 3.8、离线单机（目标机免装 Python，静态资源随包交付，正式交付为含本地 Chrome 109 与 `tools/solver/aps-solver.exe` 的绿色便携包）；排产求解与时序投影位于纯标准库 Go 内核 `solver_go/`（`CGO_ENABLED=0`）。
- 单机无网零篡改边界：运行在受信单机离线环境，严禁编写防篡改双拷贝、防软链替换或防覆写哈希代码；审查排除此类假设，存量与新写一律删除。
- 禁防不可达合成极端数据：只对常规生产可达数据负责。严禁为违背前置准入的天文越界值、无限循环尾数、共享 SQLite 连接局部单步伪 I/O 故障、手工破坏受控中间态或 `< 1/10,000` 极端巧合写防御或假测试；存量与新写一并剥离。
- 运行时分离：产品代码、测试与门禁一律用仓内 `.venv/bin/python`（Python 3.8），宿主维护工具用系统 `python3`（见 attention），严禁把宿主依赖带入离线包。
- `.codestable/` 与 `开发文档/` 按职责同步不整份互拷，行为以源码和运行证据为准；审计按请求写 `.codestable/audits/`，脚本证据留 `evidence/`，约定见 `.codestable/reference/shared-conventions.md`。
- 查看结果不等于重跑，起服务不等于造样例。严禁在仓库内打开、修改或新建 `.db/.sqlite*`，临时库与 `APS_LOG_DIR` 一律放仓外 `/tmp`。

## 核心工程铁律（认知一致性 · 倒金字塔 · 造杠杆）

- **先质疑前提 · 先减后加 · 读者脑力负担回滚线**：动刀前先看能否上移契约或删旧机制让问题消失；加能力前先删沿途死代码、单调用方二传手包装壳与断头参数。遵循《认知一致性》在源头统一规则（同一件事只有一条路）；**改完若读者需跳转的层数或需记忆的隐藏状态未减少，哪怕测试全绿也回滚重来**。
- **顺长注释杀别扭代码（Comment Sicko）· 查历史不瞎猜（`/why`）**：禁写复述代码或替脏补丁辩解的洗地注释；靠“千万别动/之所以这么绕…”长注释护着的逻辑一律重构消解并删注释（仅留绑定测试的硬不变量短注释与外部限制）。查老代码成因只认 `git log/blame`，禁看现代码脑补。
- **准入即定型 · 倒金字塔下沉 · 二次犯错拉绳（`/correct`）**：边界一次验清交出不可变定型结构（表 `CHECK` + 唯一读原语，写原语当场返主键/版本/时间戳，长缓存仅出口隔离一次），内部受控结构零判空、零 `getattr`/`hasattr`、零静默吞错与重导出空壳（不变量见 `.limcode/rules/architecture-invariants.mdc`）。**优先级：结构封禁 > 四段处方式门禁（`[规则ID] 位置｜事实｜源头修法｜禁止搬家修法`）> 实证验证 > 极简文字**；同类低级错犯第二次，先全仓抽样核真垃圾率（防门禁异化），高信噪比规则当场下沉进 `tools/` 或 `cmd/gatecheck`。重构必走四步收缩：立共同机制 → 迁全链调用方 → 旧符号与锁旧实现单测归零（禁函数内延迟 `import` 躲环）→ 单向收紧棘轮。
- **5 级爆炸半径 · 批量改动必写脚本（Build the Lever）**：改产品代码前用 `python3 -m tools.symbol_locator`（见 `.codestable/reference/symbol-locator.md`），涉公开契约同步 `rg` `frontend/` 与 `tests/**/*.cjs`；禁交纯 grep 列表，必穿透二进制 wire、JSON 键、SQL 列盲区并在 `/tmp` 真调生产函数实证到 **L4/L5**。跨多文件同构修改严禁手搓，强制“**1 个手改样板 → 确定性 AST/Codemod 脚本批改 → 门禁核验**”。
- **Safety + Liveness 正交表 · 性能防自嗨 7 问**：多生命周期交叉必列「状态 × 事件」正交表锁死 **Safety（不串台、不脏写、对称复位）** 与 **Liveness（异常/取消后不永久忙碌/503/死锁）**。报性能问题或优化必核真实规模与端到端 Amdahl 耗时占比，同机 **A/B 交替 `>= 5` 轮取中位数**（单步爬山，微秒/几 KB 级伪优化一律驳回或回滚）。

## 验证、两档闭环与门禁配对表

- **测试宁缺毋滥 · 严杀 `vacuously true` · 真 Bug 转随机属性**：砍除重度 Mock 双簧、锁内部 SQL 条数与伪局部故障单测；循环/过滤断言必先证有效命中非空（零读边界挂真实连接配同探针正对照）；主力采用 **① 合法域属性测试/原生 `Fuzz*`（修真业务 Bug 必提炼为随机属性不变量） ② 真服务+真 Go+真浏览器 CDP 与标准化探针 CLI ③ 差分与可读 Expect 黄金表 ④ 状态机确定性模拟**；存疑测试做单点变异核验。无分发要求不产 SHA256 清单。
- **两档真服务 / 真浏览器 CDP 硬规矩**（业务链路见 `开发文档/用户视角业务流程地图.md`）：
  1. **日常业务档**：跑对应真实 Flask + Go `aps-solver` 链路与定向测试（含 `tests/workbench/test_ui_refinement_node_contracts.py`，见 `.codestable/reference/tools.md`）；**凡涉前端界面、交互或展示契约，必连真实浏览器 CDP 像真用户一样点击核验画面、零 console/page 报错、零 HTTP 5xx 与零外网请求**，禁拿静态构建或 Node `vm.Context` 冒充。
  2. **阶段封板与终验档**：仓外 `/tmp` 跑穿 `tools.verify_dynamic_site_e2e`（93 批 858 工序 A→B→C 全账本对账）+ 真浏览器核心工作台闭环 + Go 门禁/Fuzz + `开发文档/README.md` 完整门禁。仅干净工作区与最终 HEAD 证据齐全才称 `clean-worktree proof`，脏工作区用 `--allow-dirty-worktree` 如实说明边界。
- 技能与规则整理检查 frontmatter、引用、模板一致性与任务分流；脚本改动须行为实证。收尾说明结果、范围、验证与剩余问题，满足即结束。

| 核心规矩 | 执刑门禁 / 自动化检查入口（统一以 `.venv/bin/python` 运行） |
| :--- | :--- |
| Go 准入隔离、零反射、枚举穷举、无洗地注释、变异全杀、Win7 PE ABI | `python -m tools.run_solver_go_gate`（`cmd/wiregen` + `cmd/gatecheck` `T1～T5, L1～L3, C1～C3, -mutate, PE<=6.1`） |
| Go 全核心包准入合法域随机撞击与硬不变量 | `python -m tools.run_solver_go_fuzz`（`solver_go/internal/*` 9 包 14 目标原生 `Fuzz*` 种子回归与 `--fuzztime` 撞击） |
| 禁开脱注释词表、禁无依据屏蔽/待办指令、禁测试高危空跑与过度防御 | `python -m tools.scan_over_defense --fail-on-new`（`OD-C2`、`OD-C1`、`OD-TV1` 零基线四段处方式报错 + 棘轮） |
| 超长、高复杂度、静默吞错治理与台账零漂移 | `python -m tools.quality_gate_scan --strict`、`python scripts/sync_debt_ledger.py check`（`[SF-DRIFT]` 处方式报错） |
| 服务层零裸 SQL / 仓储层零业务裁决 | `python -m tools.scan_sql_boundary --rule all --fail-on-new` |
| 禁跨模块导入私有符号或 `__all__` 导出私有符号 | `python -m tools.scan_private_imports --fail-on-new` |
| 禁残留已删源码/文档失效路径字面量 | `python -m tools.scan_dead_path_literals --fail-on-new` |
| 零引用死代码孤岛与纯测试续命符号单向棘轮 | `python -m tools.scan_dead_code_islands --mode quick --fail-on-new` |
| 生产/含测试双档零新增导入环 + 事实层零受禁排产模块导入 | `python -m tools.scan_import_cycles --all-scopes --fail-on-new-cycle`、`python -m pytest tests/workbench/test_facts_kernel_import_allowlist.py` |
| Python 3.8 语法兼容、Windows Py3.8 类型契约与代码规范 | `python -m tools.scan_py38plus_syntax --fail-on-hit`、`python -m pyright -p pyrightconfig.gate.json`、`python -m pyright -p pyrightconfig.tools.json`、`python -m ruff check` |
| 中文文案词表与前后端/导出跨语言契约一致 | `python -m tools.scan_ui_copy`、`python -m pytest tests/workbench/test_frontend_contract.py tests/workbench/test_ui_refinement_node_contracts.py` |
| 五分厂 858 工序 A→B→C 三阶段动态现场与全账本对账 | `python -m tools.verify_dynamic_site_e2e`（仓外 `/tmp` 运行，对照 `开发文档/用户视角业务流程地图.md`） |
| 日常快门禁 / 全量零失败零 `xfail` 终局门禁 | `python scripts/run_daily_quality_gate.py`、`python scripts/run_quality_gate.py`（含 `tools/check_full_test_debt.py`） |

## 子代理、实证严审与长任务核账

- 独立大范围读取、调用链梳理与审查可交当前宿主子代理（用户要求单线程时遵从），写入须划分不重叠文件集；主代理负责亲核源码与终局裁决，子代理默认继承主模型与推理强度。
- 复审执行 **Interrogate 实证门槛**：报行为/契约缺陷须附常规生产可达复现命令或输入实证，无实证脑补当场驳回；连续多批次长任务追加裁决证据台账，收尾对照底层执行记录完成 **Show Me Your Work** 零跳步核账。
- 使用当前宿主真实工具（多模型流水线按 `agy-dual-model-pipeline` / `omp-dual-model-pipeline` 执行，旧角色适配按需读 `.limcode/skills/_shared/subagent-compat.md`）；不维护 Claude 专属配置，其他宿主适配文件不另立授权或完成规则。
