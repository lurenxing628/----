# APS Checkup 基线说明

本目录是 `cs-checkup` 的可重跑机器基线。它和 `.codestable/audits/` 的单次体检报告分工不同：

- `checkup/` 保存扫描脚本、最近一次机器快照、门禁基线和历史对比样本。
- `audits/YYYY-MM-DD-checkup/` 保存某一次体检的判断、趋势和人工结论。
- `.limcode/skills/cs-checkup/` 保存 LimCode 执行流程，不保存项目事实。

机器可读总入口：[`baseline.json`](baseline.json)。

## 基线现行口径（2026-11-15 起）

下面按日期排列的各节是当时的机械证据与工具口径，现行门禁口径见 [`开发文档/README.md`](../../开发文档/README.md) 的“质量治理入口”。本目录自己负责的基线事实以源码为准：

- **死代码基线** `dead_code_islands_baseline.json`：条目 `path` 为 `文件::函数限定名`，`kind` 为 `suspect_dead`（没有任何引用）或 `test_only`（只有测试代码引用），`count` 恒为 1。
- **路径角色**：生产、测试、宿主工具三种角色见 `tools/path_roles.py`，`tests/` 与 `tools/host_tests/` 归测试。
- **循环依赖两档**：生产档（`import_cycles_production_baseline.json`）扫生产与宿主工具代码；含测试档（`--include-tests`，`import_cycles_with_tests_baseline.json`）再加测试角色；`--all-scopes` 在同一进程依次跑两档、各按自己的默认基线判定（日常门禁两档都要跑时用它，完整门禁仍分两步）。

## 2026-07-13 未推送提交复审修正（当前工作树事实）

未推送提交审计发现并修复两条证据/行为缺口：legacy dispatch adapter 重新执行 strict 工时校验，缺少当前路径所需 callback 时以专用合同错误 fail-loud；调用图对 imported-module 属性调用改为“精确 callsite 已命中则不再进入通用 attr 模糊分支”。

| 检查 | 当前结果 | 差异口径 |
|---|---|---|
| callgraph | 7337 callable、25688 输出记录、10172 确信边、15516 模糊边、typed 0、8 条受限简单循环、island 195、dynamic unresolved 685 | 两个独立临时目录的 10 JSON 逐文件 SHA 相同；相对 A3 快照只移除 111 条均可由同 source/方法名的 `module_import_attr` 确信边解释的 `attr` 模糊记录，并新增 1 条 `schedule_internal → validate_internal_hours_for_mode` 确信边 |
| 端点记录口径 | `graph_metrics.edge_count_total=25679`，与 25688 条 edge records 相差 9 | 旧快照 88 组 `module_import_attr` 确信边与同端点 `attr` 模糊边已清零；剩余 9 组是 import/self/attr 与 function-reference 等不同证据类型，不属于本 issue 的同 callsite 双消解 |
| import cycles | production / production-and-tests 两条正式 `--fail-on-new-cycle` 门禁均通过 | 新增的 runtime sibling import 没有重新引入 A3 SCC；双 v2 基线无需刷新 |
| 定向验证 | 完整 `tests/algorithm` + receiver-resolution 共 574 passed；Ruff check 通过 | 新测试先红后绿；扩大回归还阻止了“构造时要求全部 callback”的过度收窄，最终按能力使用点 fail-loud |
| 完整质量门禁 | 19/19 receipts 全部 returncode 0；4734 collected、collection error 0、unexpected failure 0、required 253 targets / 2467 nodeids | 使用 `--allow-dirty-worktree --no-long-gate-cache --no-resume`；manifest=`passed_but_unbound`、前后均 dirty、tracked drift=false；wrapper 退出码 2 是拒绝冒充 clean proof 的预期结果 |

`baseline.json.worktree_tooling_refresh.clean_worktree_proof=false`。本节绑定当前未提交工作区及确定性候选，不借用下节 `f422b88c` 的历史 clean proof；只有用户授权提交后在固定干净 HEAD 重跑，才能升级为 clean-worktree proof。

## 2026-07-13 algorithms A3 原始收口机械证据与历史 clean HEAD 证明

A3 从固定 HEAD `582a588c8adda314584052b870ace00628a722c7` 启动，把纯日期/排序/派工/类型合同归到 `core.algorithm_contracts`，把 greedy/dispatch 共享状态与 helper 归到 `core.algorithm_runtime`。旧路径继续显式同对象转出，`core.algorithms.GreedyScheduler` 和 `core/algorithms/__init__.py` 字节保持不变，dispatch 仍是 canonical 执行模块。

| 检查 | A3 当前结果 | 差异口径 |
|---|---|---|
| callgraph | 7337 callable、25798 输出边、10171 确信边、15627 模糊边、typed 0、8 条受限简单循环、island 193、dynamic unresolved 685 | 两个独立临时目录的 10 JSON 逐文件 SHA 相同；7329 个旧 callable 全部映射，新增仅 8 个 adapter callable；4 条 algo-stats 边仅 `local→import`，2 条 context 端点替换，14 个新 adapter 端点全部解释 |
| import cycles（生产） | 779 模块、3 hard 目录 SCC、9/0 父包感知/纯显式 hard 文件 SCC、13/4 runtime 文件 SCC、unresolved 6 | 只删除 A3 目录 SCC；其余 3 个目录 SCC 成员与圈内边逐项不变；父包初始化边 6639 |
| import cycles（含测试） | 1475 模块、4 hard 目录 SCC、unresolved 44 | 新增 1 个 A3 边界测试模块；tests 既有 SCC 和 A4/A5/A6 记录不变；父包初始化边 13296 |
| algorithms 文件加载圈 | A3 相关父包感知文件 SCC 从 21 成员 / 94 边严格缩为 8 成员 / 24 边 | 新成员/边都是旧记录严格子集；两个新 sibling leaves 不进入任何 hard 目录 SCC |
| 双 v2 基线 | production 518→384 行，with-tests 578→444 行，各减少 134 行 | 仅删除 A3 目录块并用 8/24 严格子集替换旧 algorithms 文件 SCC；unresolved 与其它记录不变；刷新后双正式命令通过 |
| dead-code quick | 只迁移 `WeightedStrategy.__init__` 与 `ScheduleSummary.__post_init__` 两个基线路径 | 仍有 32 个 A2 起点已记录的既有新增候选；其中没有 A3 路径，未全量 refresh |
| 当前验证 | 最终组合 643 passed；Ruff、Pyright gate/tools、A3 起点增量 Python 3.8、双 scope 门禁均通过；clean HEAD 完整门禁 19/19、4731 collected、unexpected failure 0、required 253 targets / 2467 nodeids | 固定实现提交 `f422b88c`；manifest=`passed`，`is_dirty_before=false`、`is_dirty_after=false`、`tracked_drift_detected=false`；正式 Python 3.8 扫描 1220 文件、findings 0 |

A3 原始收口时，`baseline.json.worktree_tooling_refresh.clean_worktree_proof=true`，准确绑定实现提交 `f422b88cab39093b56fdade06ace3be96d6c6652`。该证明仍是历史证据，但不覆盖上节尚未提交的复审修正；当前 `baseline.json` 已按真实边界改回 `clean_worktree_proof=false`。历史决定考古仍为 pending。

## 2026-07-12 foundation A2 终态机械证据与 clean HEAD 证明

A2 从干净 HEAD `a53172e77671d722594aeb81c06b72d1cc6b1b22` 启动，按 approved refactor 将错误合同归到 `core.errors`、migration common 归到 `core.infrastructure.migration_common`。用户授权后，实现与证据提交为 `d6d41e1ae5459b96f198eed4e70679df4f479f9f`；该提交在工作区前后均干净的条件下完成无缓存、无续跑的 19 步门禁：

| 检查 | A2 当前结果 | 差异口径 |
|---|---|---|
| callgraph | 7329 callable、25786 输出边、10166 确信边、15620 模糊边、typed 0、8 条受限简单循环、island 193 | 两个独立临时目录 10 JSON 逐文件 SHA 相同；13 个 callable 按两条移动路径映射后函数/边集零增删 |
| import cycles（生产） | 763 模块、4 hard 目录 SCC、9/0 父包感知/纯显式 hard 文件 SCC、13/4 runtime 文件 SCC、unresolved 6 | A2 四目录 SCC 消失；其余目录 SCC 记录逐项不变；父包初始化边 6647 |
| import cycles（含测试） | 1458 模块、5 hard 目录 SCC、unresolved 44 | 同样删除 A2；新增 1 个 A2 边界测试模块；父包初始化边 13224 |
| migration 文件加载圈 | 父包感知 SCC 数仍为 9，其中 migration 圈从 21 成员 / 45 边缩为 5 成员 / 11 边 | 新成员和边均为旧记录严格子集；纯显式 hard 文件 SCC 仍为 0 |
| 双 v2 基线 | 每份 606→518 / 666→578 行，各减少 88 行 | 删除 A2 目录块并用严格子集替换 migration 文件 SCC；其余记录与 unresolved 不变；刷新前后双正式命令均通过 |
| dead-code quick | 只迁移 3 个 AppError 基线路径 | 起点 HEAD 与 A2 工作树均报告 32 个既有候选；按 errors 路径映射后集合完全相同，A2 新增 0，未全量 refresh |
| 当前验证 | 步骤 5 专项 365 passed；Ruff、Pyright、提交前 48 文件增量 Python 3.8 与双 scope 门禁通过；clean HEAD 完整门禁 19/19、4724 collected、unexpected failure 0、required 253 targets / 2467 nodeids | 提交后正式 Python 3.8 扫描 1187 文件、发现 0；manifest=`passed`，`is_dirty_before=false`、`is_dirty_after=false`、无 tracked drift |

A2 收口时，`baseline.json.worktree_tooling_refresh.clean_worktree_proof=true`，准确绑定实现提交 `d6d41e1a` 的机械证据与完整门禁。该历史证明不代表当前复审修正已有 clean proof，也不代表历史决定考古已完成；历史水位线仍未推进。

## 2026-07-12 scheduler A1 终态机械证据与 clean HEAD 证明（A2 起点）

A1 从干净 HEAD `964d74d9d665353a043a1cf00e6736cfc0764d82` 启动。用户授权本地提交后，实现与证据落在 `c2243cd0d937d27436c5a513f210e5683b180483`；该提交在工作区前后均干净的条件下完成无缓存、无续跑的 19 步门禁：

| 检查 | A1 后结果 | 差异口径 |
|---|---|---|
| callgraph | 7329 callable、25786 输出边、10166 确信边、15620 模糊边、typed 0、8 条受限简单循环、island 193 | 两个独立临时目录 10 JSON 逐文件 SHA 相同；旧函数按移动路径映射后无增删，旧调用边 0 丢失，生产直连新叶子后新增 14 条原先被 wrapper 遮挡的确信边 |
| import cycles（生产） | 761 模块、5 hard 目录 SCC、9/0 父包感知/纯显式 hard 文件 SCC、13/4 runtime 文件 SCC、unresolved 6 | A1 四目录 SCC 消失；其余 SCC 成员和圈内边不变 |
| import cycles（含测试） | 1455 模块、6 hard 目录 SCC、unresolved 44 | 同样只删除 A1；既有 tests 四目录 SCC 不变 |
| 双 v2 基线 | 每份只删除 A1 一个 59 行块 | 更新前旧基线的两条 `--fail-on-new-cycle` 命令均通过；更新后再次通过，防止 A1 回潮 |
| dead-code quick | 只迁移 2 个 `ExecutionFactProvider` 基线路径 | archived HEAD `964d74d9` 自身也会报告 32 个无关新增候选，因此没有借 A1 全量 refresh 接受这些既有漂移 |
| 完整质量门禁 | 19/19 命令通过；收集 4716 项；unexpected failure 0；required 253 targets / 2467 nodeids | 使用 `--require-clean-worktree --no-long-gate-cache --no-resume`；manifest=`passed`，`is_dirty_before=false`、`is_dirty_after=false` |

A1 的 clean proof 只绑定 `c2243cd0`；当前总入口已经由上节 A2 自己的实现提交与 clean proof 接棒，不能把任一批机械证明外推成历史治理已完成。历史决定考古水位线仍未推进。

## 2026-07-11 前一终态工具证据重建与 clean HEAD 证明

`baseline.json.code_baseline` 仍保留已提交的历史 clean-source 投影：

- 基线 commit：`606bcda1d369914875fe63a5d3657ff4cbc351ac`
- commit 日期：`2026-07-01`
- 生成方式：`git archive HEAD` 解到 `/tmp` 后扫描
- 历史工作树状态：有未提交改动，但**没有纳入该 clean-source 投影**

2026-07-11 在起点 HEAD `cd6cdf43798e3c6321370e4fceb7150bbe4cef3c` 的脏工作区完成调用图 KISS 收敛、动态 import alias 重绑定修正和终态证据重建；两个临时候选确定性一致后才写正式证据。随后经用户明确授权提交，提交后的干净 HEAD 又无缓存、无续跑执行完整 19 步质量门禁，因此下面结果已从局部验证升级为 **clean-worktree proof**：

| 检查 | 当前结果 | 口径 |
|---|---|---|
| callgraph | 7329 callable、25772 输出边、10152 确信边、15620 模糊边、typed 边 0、8 条受限真实简单循环、解析错误 0 | callable 含 316 个嵌套 def/lambda；simple cycle 长度 2-8、最多 200，不是 SCC；island 193 |
| import cycles（生产非测试） | 750 模块、6 hard 目录 SCC、9 父包感知 hard 文件加载 SCC、0 纯显式 hard 文件 SCC、14/5 个父包感知/纯显式 runtime 文件 SCC | `hard=8809 / cond=4 / lazy=257 / typeonly=135`；父包初始化边 6654 条；unresolved 6 个 |
| import cycles（含测试） | 1443 模块、7 hard 目录 SCC、9 父包感知 hard 文件加载 SCC、0 纯显式 hard 文件 SCC、unresolved 44 个 | 独立 `production-and-tests` v2 基线；比生产多 1 个测试目录 SCC 和 38 个测试动态加载站点 |
| 确定性 | 调用图两个独立临时目录均为同一组 10 个 JSON，逐文件 SHA256 完全一致 | 双 scope 候选基线与正式基线逐字节一致；SCC、圈内边和 unresolved 均无增删 |
| 完整质量门禁 | 19/19 步通过；收集 4712 项；full-test-debt unexpected failure 0；required 253 个目标 / 2467 nodeids | 命令使用 `--require-clean-worktree --no-long-gate-cache --no-resume`，没有复用旧成功缓存 |

当时 `.codestable/checkup/latest/callgraph/` 已由核对通过的临时候选受控覆盖，两份 import-cycle v2 基线也已通过正式 CLI 刷新。该证明是 A1 的可信起点；当前工作树事实以最上方 A2 节为准。

完整命令、两次门禁暴露的测试合同缺口及根因修复见 `.codestable/issues/2026-07-11-dependency-proof-rebuild-and-closure/`。本次 clean proof 只证明当前机械证据与质量门禁；`history_baseline` 的决定考古仍是 pending，不能顺带写成已完成。

### 历史 clean-source 机器检查（606bcda1）

| 检查 | 结果 | 关键数据 |
|---|---|---|
| codemap | 通过 | 741 模块、145194 行、7370 定义、2374 条 import 边、分层违规 0、解析错误 0 |
| callgraph | clean HEAD 重跑结果与已提交快照一致 | 6921 函数、26763 条边、20 个函数级环、164 个孤岛、解析错误 0 |
| import cycles | 通过“无新增硬环”门禁（当时门禁只锁硬环；现行四类环口径见文首） | 6 个既有目录硬环、0 个文件硬环、退出码 0 |
| dead-code quick | 经核验后刷新并复跑通过 | 164 候选、82 已解释、82 个基线疑似项、0 个新增 |

`codemap/orphan_refined.json` 的 109 项只是“静态和已识别动态引用均未命中”的候选，**不能直接当死代码**。

### dead-code 基线为何允许刷新

刷新前出现 7 个“新增疑似项”。已在 clean HEAD 上用 `git grep` 核验：

- `BuildOutcome.has_events`：生产代码和测试均有属性读取。
- `registered_neighborhoods`：公开导出并有合同测试。
- `VnsState.__post_init__`：dataclass 生命周期回调。
- `graph_score_requested`、`graph_score_weights`、`score_disabled_public_fields`：通过重导出/别名在生产链与测试中使用。（这三个符号已于 2026-11 随旧单公式图评分整片删除。）

它们属于 quick AST 使用图的已知误报，不是本轮要删除的死代码。按 `.codestable/attention.md` 的项目口径，用 `--mode quick --refresh` 收敛了基线；没有用 precise 口径覆盖 quick 门禁基线。

## 两条水位线必须分开

`baseline.json` 同时记录两类水位线，不允许混成一个：

1. **代码投影基线**：当前为 `606bcda1...`。codemap、callgraph、循环依赖和 dead-code 都对它负责。
2. **决定考古水位线**：仍为 `65870e4786f3fea1e45c259e9d209ee6e1598a31`（2026-06-01）。

旧水位线到代码基线之间有 **332 个提交**。这些提交尚未逐个做分量分级和必要 diff 考古，因此本轮没有把决定水位线冒进到 HEAD。

只有完成全部待审提交的决定考古，才能更新 `history_baseline.decision_watermark_commit`。单纯重跑代码扫描不能证明历史决定已覆盖。

## 历史基线来源

2026-06-01 的首次地基体检从未进入正式提交，只保存在 Git stash 的 untracked 快照：

- stash merge commit：`cb79bf9577268869c48fcd69f4012a729ab7eb91`
- untracked 文件树：`725cca792aedc8571d8210bdc5b4b41ac83e2800`
- 当时基于的业务 commit：`b08162cd6c1edc1c9ce4f5ab43f0381740457ba8`

本次只恢复了做趋势对比所需的核心样本，放在：

```text
.codestable/checkup/legacy/2026-06-01-foundation-maturity/
```

这些文件是**历史证据，不是当前事实**。旧报告中的模块文件数、行数、schema 版本、路径和健康度必须重新核验后才能引用。

## 可重跑命令

### 当前工作树快检

下面命令扫描当前工作树。CodeStable/LimCode 的本机分析工具使用宿主 Python 3.14；APS 运行代码、测试和打包仍以项目 `.venv` 的 Python 3.8 / Win7 兼容性为准。

```bash
# 模块/import/定义/重复/分层投影（本机分析工具）
python3.14 .codestable/checkup/scripts/codemap_extract.py
python3.14 .codestable/checkup/scripts/dynamic_refs.py

# 函数级调用图（支持 CHECKUP_CALLGRAPH=/tmp/... 临时输出）
.venv/bin/python .codestable/checkup/scripts/callgraph_extract.py

# APS 正式循环门禁双 scope
.venv/bin/python -m tools.scan_import_cycles --fail-on-new-cycle --quiet-when-clean
.venv/bin/python -m tools.scan_import_cycles --include-tests --fail-on-new-cycle --quiet-when-clean

# 死代码共用棘轮（与日常门禁、完整门禁同一命令）
.venv/bin/python -m tools.scan_dead_code_islands --mode quick --fail-on-new
```

### 复现历史 clean-source 源码投影

历史代码投影对应 `606bcda1...`。下述 archive 流程仍可复现该源码树，但当前调用图/import 扫描器语义已在 2026-07-10 升级（接收者/alias/嵌套 callable、父包初始化、入口/插件 scope），因此用新扫描器重跑旧源码得到的是“新口径投影”，不会也不应复现旧的 20 条函数循环或 0 个父包感知文件 SCC。历史数字只作当时证据。

```bash
ROOT=$(pwd)
BASELINE_COMMIT=606bcda1d369914875fe63a5d3657ff4cbc351ac
HOST_PY=$(command -v python3.14)
APS_PY="$ROOT/.venv/bin/python"
TMP=$(mktemp -d /tmp/aps-checkup-XXXXXX)

# 只解出目标 commit 的源码。
git archive "$BASELINE_COMMIT" | tar -x -C "$TMP"

# 注入本轮固定版本的只读扫描器；baseline.json 用 SHA256 绑定其内容。
mkdir -p "$TMP/.codestable/checkup/scripts"
cp "$ROOT/.codestable/checkup/scripts/codemap_extract.py" \
   "$ROOT/.codestable/checkup/scripts/dynamic_refs.py" \
   "$TMP/.codestable/checkup/scripts/"

cd "$TMP"
CHECKUP_OUT="$TMP/_baseline/codemap" \
  "$HOST_PY" .codestable/checkup/scripts/codemap_extract.py
CHECKUP_OUT="$TMP/_baseline/codemap" \
  "$HOST_PY" .codestable/checkup/scripts/dynamic_refs.py
CHECKUP_CALLGRAPH="$TMP/_baseline/callgraph" \
  "$HOST_PY" .codestable/checkup/scripts/callgraph_extract.py

# 下面两条在 $TMP 里运行，用的是归档提交自带的扫描器与基线，命令行与口径是当时的；现行命令见上一小节
"$APS_PY" -m tools.scan_import_cycles --json --fail-on-new-cycle
"$APS_PY" tools/scan_dead_code_islands.py --mode quick
```

正式落盘前先比较临时输出、核对 parse errors / layering / 循环依赖四类环的新增（新增环、新增成员、圈内新增锁定边、未解析动态导入增加）/ dead-code 新项，并复算 `baseline.json` 的关键 SHA256。dead-code 基线只减不增：报出项先逐项用动态或调用证据核验，误报回扫描器规则修，真死代码删掉；`--refresh` 默认拒绝新增条目，只能收紧。扫描范围或基线格式变化需要受控重建时，逐条核对差异后才加 `--allow-growth`（按当前扫描整份重写、不读旧基线）。刷新命令是：

```bash
.venv/bin/python -m tools.scan_dead_code_islands --mode quick --refresh
```

## 全景 HTML 的限制

以下文件当前存在于本机，但被 `.gitignore` 排除：

- `docs/项目全景图.html`
- `docs/项目全景图-大白话版.html`
- `docs/项目演进时间线.html`
- `docs/边界防线全景图.html`
- `docs/_panorama_data/`

因此它们只能作为本机预览，不能作为“新克隆可重生”的证明。`cs-checkup` 在生成器和输入没有正式入库前，必须把可视化结论标为 `blocked` 或 `local-only`，不能假装四张图已具备完整可重放链路。
