# 项目级代理约定

## 开工前必读

主代理和子代理在本仓开展需求分析、方案设计、开发实现、故障排查与修复、重构或审查前，必须先全文读取并应用以下两份仓内规则。路径从仓库根目录计算，无需用户提醒或另装全局技能。同一上下文已读过当前版本可复用，空上下文须独立读取。

1. [认知一致性](.agents/skills/认知一致性/SKILL.md)
2. [反过度防御黑名单](.agents/skills/认知一致性/references/blacklist.md)（4 条第一性原理与 16 个母题）

从第一性原理判断问题，再按母题复核。具体案例按需查阅同目录的 [案例库](.agents/skills/认知一致性/references/blacklist-cases.md)。技能摘要不能代替全文。

## 沟通、授权与完成

- 默认简体中文大白话，实行**正文/附件分层**：对话正文先给 3 行内结论，汇报排查或请用户拍板固定按**「现场啥样（体感/数据）→ 为啥会这样 → 怎么治根 → 需拍板的 1～3 个选项（含推荐项）」**纯人话表述，严禁在正文和选项里堆砌内部表名、类名或满屏指标（符号路径、SHA 与账单退居括号或落盘文档链接）；禁用防御性免责与自我辩护。估工期必先核 `git log -n 30 --shortstat` 对齐本仓 AI 实际推进速率。
- 研究、检查、审查、建议默认只读并报告；要求保存报告只授权相关报告，不自动授权代码修复。
- 已授权的局部实施连续完成定位、修改、相关验证和必要文档同步（定稿方案与拍板结论**当轮先落盘**防压缩丢失；有先后底座依赖的两段任务严格分波次推进），不为常规细节重复询问。新的业务取舍、公开契约变化、实质扩大范围或额外高风险动作才需确认。
- 用户明确选择完整设计、全量检查、双轨复审或修复循环时完成该范围；普通任务不自动升级。通过或失败如实交付，不为勾选通过改写需求。
- 修改前查 `git status --short` 区分存量改动，只处理本次授权范围；保留历史记录，批量整理前留可恢复快照。
- 提交、推送、发布按本轮明确授权执行；“提交”只指本地 commit，不能推定 push，只提交本轮明确文件。跨机（Mac/Win）提交、推送或改写历史前必先 `git fetch origin` 核对远端分叉；提交说明与公开文档禁带敏感现场厂名。

## 入口与按需读取

- 按需读 `.codestable/architecture/`（4 份现状架构地图）、`.codestable/requirements/` 与 `开发文档/README.md`；行为以源码和运行证据为准，缺辅助文档不阻断调查或局部实施。
- 修改规则或技能后必当场 `wc -l -c` 并单独全文 `read_file` 防截断：**`AGENTS.md`（Rule）严控 `<= 24,000` 字节**（防宿主按行静默截断）；**任何 `SKILL.md` 与 `blacklist.md` 严控 `<= 36,000` 字节、`<= 700` 行**（保单次全文读取不分页）。

## 项目硬约束与事实源

- 目标环境为 Win7 x64、Python 3.8、离线单机（目标机免装 Python，静态资源随包交付，正式交付为含本地 Chrome 109 与 `tools/solver/aps-solver.exe` 的绿色便携包）；排产求解与时序投影位于纯标准库 Go 内核 `solver_go/`（`CGO_ENABLED=0`）。
- 单机无网零篡改边界：运行在受信单机离线环境，严禁编写防篡改双拷贝、防软链替换或防覆写哈希代码；审查排除此类假设，存量与新写一律删除。
- 禁防不可达合成极端数据：只对常规生产可达数据负责。严禁为违背前置准入的天文越界值、无限循环尾数、共享 SQLite 连接局部单步伪 I/O 故障、手工破坏受控中间态或 `< 1/10,000` 极端巧合写防御或假测试；存量与新写一并剥离。
- 运行时分离：产品代码、测试与门禁一律用仓内 `.venv/bin/python`（Python 3.8），宿主维护工具用系统 `python3`，严禁把宿主依赖带入离线包。
- `.codestable/` 与 `开发文档/` 按职责同步不整份互拷，脚本运行证据放 `evidence/`（按 `.gitignore` 规则不误提交）；重大技术选型变更须在 `开发文档/ADR/` 记录。
- 查看结果不等于重跑，起服务不等于造样例。严禁在仓库内打开、修改或新建 `.db/.sqlite*` 或原地改写仓内原始导入模板（格式适配副本一律放 `/tmp`），临时库与 `APS_LOG_DIR` 一律放仓外 `/tmp`。A 类可回导模板清空暗号唯一为中文“清除”。

## 核心工程铁律（认知一致性 · 倒金字塔 · 造杠杆）

- **先质疑前提 · 先减后加 · 读者脑力负担回滚线**：动刀前先看能否上移契约或删旧机制让问题消失（涉 Schema/旧格式演进先确认有无真实线上存量包袱，禁背假兼容包袱留冗余层）；加能力前先删沿途死代码、单调用方包装壳与断头参数。同一件事只有一条路；**改完若读者需跳转层数或需记忆隐藏状态未减少，哪怕测试全绿也回滚重来**。
- **顺长注释杀别扭代码（Comment Sicko）· 查历史不瞎猜（`/why`）**：禁写复述代码或替脏补丁辩解的洗地注释；靠“千万别动/之所以这么绕…”长注释护着的逻辑一律重构消解并删注释（仅留绑定测试的硬不变量短注释与外部限制）。查老代码成因只认 `git log/blame`，禁看现代码脑补。
- **准入即定型 · 倒金字塔下沉 · 二次犯错拉绳（`/correct`）**：边界一次验清交出不可变定型结构（表 `CHECK` + 唯一读原语，写原语当场返生成值，分层不变量见 `.codestable/architecture/ARCHITECTURE.md`）；内部零反射/零静默吞错/零裸缓存与重导出壳由下表处方式门禁硬接管。**优先级：结构封禁 > 四段处方式门禁（`[规则ID] 位置｜事实｜源头修法｜禁止搬家修法`）> 实证验证 > 极简文字**；同类错犯第二次先全仓抽样核真垃圾率再下沉门禁（内部门禁只锁本仓受控子集，禁扩写成通用编译器），重构走四步收缩至旧符号与锁实现单测归零（禁函数内延迟 `import` 躲环）。
- **5 级爆炸半径 · 批量改动必写脚本（Build the Lever）**：改产品代码前用 `python3 -m tools.symbol_locator`（见 `.codestable/reference/symbol-locator.md`），涉公开契约/常量/表头同步全仓 `rg` `frontend/` 与 `tests/`；必穿透 wire/JSON/SQL 盲区并在 `/tmp` 真调生产函数实证到 **L4/L5**。多文件同构修改严禁手搓，强制“**1 个手改样板 → AST/Codemod 脚本批改 → 门禁核验**”。
- **Safety + Liveness 正交表 · 性能防自嗨与沙盒消融**：多生命周期交叉必列「状态 × 事件」正交表锁死 **Safety** 与 **Liveness**。报性能问题或优化必核真实规模与端到端 Amdahl 耗时占比，同机 **A/B 交替 `>= 5` 轮取中位数**（微秒/几 KB 级伪优化当场驳回）；排产启发式改动必先在 `/tmp` 副本做真实场景帧消融试菜，无净收益机制不进主仓。

## 验证、两档闭环与门禁配对表

- **测试宁缺毋滥 · 严杀假绿与脆弱耦合**：砍重度 Mock 双簧、锁内部 SQL 条数、伪局部故障及**赌求解器慢收敛凑迭代步数**的脆弱测试；主力采用 **① 合法域属性测试/原生 `Fuzz*`（修真 Bug 必转随机属性；新增核心业务维度必同步升级既有 Fuzz/大场景基线并硬断言命中新维度） ② 真服务+真 Go+真浏览器 CDP 与探针 CLI ③ 差分与可读 Expect 黄金表 ④ 状态机确定性模拟**。新增或升级门禁/审计脚本必过「真实正例命中 + 可执行无异常负例 0 命中」双轨实证。无分发要求不产 SHA256 清单。
- **门禁可跳过逃生口 · 最小定向复跑铁律**：本地 `--no-verify`/`SKIP`、远端无强制锁死与扫描器基线三层逃生口绝不焊死；用户明示不跑/跳过门禁时立即同步在途子代理并如实记边界。**严禁串跑被超集完全包含的门禁**（跑 `run_quality_gate.py` 前禁串跑 `run_daily_quality_gate.py`）；大盘刚绿仅局部修少量失败时只跑定向测试 + 秒级静态检查，全量刚绿后的 100% 纯文档/注释零代码尾改直接复用前次结果，严禁机械重跑 8～10 分钟整包。
- **两档真服务 / 真浏览器 CDP 硬规矩**（业务链路见 `开发文档/用户视角业务流程地图.md`）：
  1. **日常业务档**：跑真实 Flask + Go 链路与定向测试（改前端源码/样式后必跑 `scripts/workbench/build.py` 与 `tests/workbench/test_pure_js_contracts.py`）；**凡涉前端界面、状态流转或交互修改，代码修完后必过真浏览器复测**（自动化冒烟走 `/tmp` 隔离 Chrome `tools.verify_ui_cdp_smoke` + 完整启动入口，交互点击与全层级截图亲核走宿主内置 `browser`，禁盲调未配 MCP 的 `chrome-devtools` 或缺依赖的 `browser-bridge`；自写探针必带硬超时 + `SIGTERM→SIGKILL` 回收 + 短 `NotificationTimeoutSeconds`）。默认桌面主视口 **`1920×1080`** + **`1366×768`** 下限防挤压 + 深浅双主题。
  2. **阶段封板与终验档**：仓外 `/tmp` 跑穿 `tools.verify_dynamic_site_e2e` + 真浏览器 5 维深度闭环（跨版本发布后回看旧态、全枚举与同名异码脏数据、长页 422/409 视口内可见性、双视口双主题、真实量级前端端到端交互耗时与 SQLite 物理体积）+ Go 门禁/Fuzz + `开发文档/README.md` 完整门禁。仅干净工作区与最终 HEAD 证据齐全才称 `clean-worktree proof`，脏工作区用 `--allow-dirty-worktree` 如实说明边界。
- 规则与脚本改动须行为实证；收尾说明结果、范围、验证与剩余问题，满足即结束。

| 核心规矩 | 执刑门禁 / 自动化检查入口（统一以 `.venv/bin/python` 运行） |
| :--- | :--- |
| Go 准入隔离、零反射、枚举穷举、无洗地注释、变异全杀、Win7 PE ABI | `python -m tools.run_solver_go_gate`（`cmd/wiregen` + `cmd/gatecheck` `T1～T5, L1～L3, C1～C3, -mutate, PE<=6.1`） |
| Go 全核心包准入合法域随机撞击与硬不变量 | `python -m tools.run_solver_go_fuzz`（`solver_go/internal/*` 9 包 15 目标原生 `Fuzz*` 种子回归与 `--fuzztime` 撞击） |
| 禁开脱词表/屏蔽指令、测试空跑、反射/写字典等 12 类过度防御 | `python -m tools.scan_over_defense --fail-on-new`（`OD-C1/C2`、`OD-TV1`、`OD-REFLECT`、`OD-JSFETCH` 等 12 规则处方式报错） |
| 读缓存禁手填字节/裸可变容器/运行时反射扫对象图，活跃 CSS 禁悬空变量与违规 `!important` | `python -m tools.scan_read_cache_boundary`（`CACHE-01/02`）、`python -m tools.scan_css_discipline --fail-on-new`（`CSS-VAR-01`、`CSS-IMP-01`） |
| 超长、高复杂度、静默吞错治理与台账零漂移 | `python -m tools.quality_gate_scan --strict`、`python scripts/sync_debt_ledger.py check`（`[SF-DRIFT]` 处方式报错） |
| 服务层零裸 SQL / 仓储层零业务裁决 | `python -m tools.scan_sql_boundary --rule all --fail-on-new` |
| 禁跨模块导入私有符号或 `__all__` 导出私有符号 | `python -m tools.scan_private_imports --fail-on-new` |
| 禁残留已删源码/文档失效路径字面量 | `python -m tools.scan_dead_path_literals --fail-on-new` |
| 确定边 Tarjan SCC 死代码分量与纯测试续命符号/模块棘轮 | `python -m tools.scan_dead_code_islands --mode quick --fail-on-new`、`python -m tools.scan_import_cycles --include-tests` |
| 生产/含测试双档零新增导入环 + 事实层零受禁排产模块导入 | `python -m tools.scan_import_cycles --all-scopes --fail-on-new-cycle`、`python -m pytest tests/workbench/test_facts_kernel_import_allowlist.py` |
| 三语言统一排版（Ruff/gofmt/Biome JS+JSX+CSS）、Py3.8 语法与双档 Pyright | `python tools/git_hook_checks.py check-format`、`python -m tools.scan_py38plus_syntax --fail-on-hit`、`python -m pyright -p pyrightconfig.gate.json`、`python -m pyright -p pyrightconfig.tools.json`、`python -m ruff check` |
| 用户视角文案零命中、手册表协议同源与前端生产构建/纯 JS 契约 | `python -m tools.scan_ui_copy`、`python -m tools.generate_table_docs --check`、`python scripts/workbench/build.py`、`python -m pytest tests/workbench/test_pure_js_contracts.py` |
| 真浏览器 8 核心路由 CDP 冒烟 + 五分厂 858 工序动态现场全账本对账 | `python -m tools.verify_ui_cdp_smoke`、`python -m tools.verify_dynamic_site_e2e`（均在仓外 `/tmp` 运行） |
| 日常快门禁 / 全量零失败零 `xfail` 终局门禁 | `python scripts/run_daily_quality_gate.py`、`python scripts/run_quality_gate.py`（含 `tools/check_full_test_debt.py`） |

## 子代理、实证严审与长任务核账

- 独立大范围读取、调用链梳理与审查可交当前宿主子代理（用户要求单线程时遵从），写入须划分不重叠文件集；主代理负责亲核源码与终局裁决，子代理默认继承主模型与推理强度。
- 复审执行 **Interrogate 实证门槛**：报行为/契约缺陷须附常规生产可达复现命令或输入实证，无实证脑补当场驳回；连续多批次长任务追加裁决证据台账，收尾对照底层执行记录完成 **Show Me Your Work** 零跳步核账。
- 使用当前宿主真实工具（多模型流水线按 `agy-dual-model-pipeline` / `omp-dual-model-pipeline` 执行）；不维护 Claude 专属配置，其他宿主适配文件不另立授权或完成规则。
