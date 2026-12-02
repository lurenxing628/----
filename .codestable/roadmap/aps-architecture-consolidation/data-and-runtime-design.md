---
doc_type: architecture-proposal
slug: aps-data-and-runtime-consolidation
status: approved
created: 2026-11-09
updated: 2026-11-27
scope: 业务域所有权、SQLite事务、显式事实作用域、Schema v52单机契约与同键重放、运行宿主单入口化与Win7交付
summary: 固定 Schema v52 单机契约（禁自动迁移、无浏览器持久 pending、退役 7 条旧回执查询路由、统一内存同键重放与外部维护日志）；消除实例私有属性偷渡与全库冗余构造，落地单入口运行宿主（A1与A2工作包已完成）。
related_roadmap: aps-architecture-consolidation
---

# 数据、业务事务与运行宿主设计

本文是[总设计](aps-architecture-consolidation-roadmap.md)的数据与运行时定稿详设。以下目标结构已由主代理与审查通道对齐定稿，其中宿主单入口化（`A1`）与显式事实作用域、按用途完整关系闭包及 Schema v52 单机同键重放契约收口（`A2`）均已落地完成。

## 1. 设计结论与 Schema v52 单机存储边界

保留离线单体应用、SQLite、领域服务和显式事务，以及实际使用的受控计算和导出子进程。单体表示统一部署与业务边界，不表示强制只有一个操作系统进程；连接、`capture` 和运行态不跨进程传递。领域之间通过有业务含义的函数与只读事实协作；每次写入由一个用例拥有最外层事务，每类持久事实有明确的唯一写入者。

全部目标代码、内部合同、前端和构建产物作为一次切换集合交付。工作可以内部拆分实现和检查，但上线时只留下目标入口与目标实现，不发布新旧业务接口并存版本，不保留旧解析器、兼容重导出或双写链。

**Schema v52 单机存储与重放边界**：
- 当前固定唯一数据库结构版本为 `CURRENT_SCHEMA_VERSION = 52`（[`core/infrastructure/migration_state.py`](../../../core/infrastructure/migration_state.py)）。启动与系统维护备份恢复均只接收 `v52` 数据库与同版本完整备份，直接拒绝 `< 52` 旧库及 `> 52` 新库，**不执行自动升级迁移，也不建设离线格式转换工具或离线 `reconcile_frozen_intent` 接口**。
- 同为 `v52` 版本内的补丁更新与在线重启保持业务表、归档 JSON、持久读模型、外部维护日志与 `WorkbenchCommandReceipts` 表（[`data/repositories/workbench_command_repo.py`](../../../data/repositories/workbench_command_repo.py)，落盘正文为 `result/data/warnings`）格式一致。
- 前端**不再将未决写命令写入浏览器持久化存储（`localStorage` 等）**，未确认的 `request_key` 仅保留在当前页面会话内存中；全仓 7 条旧独立回执/受理查询（`lookup`）路由已全部退役。当前会话内未确认写命令按同一内存 `request_key` 重放原写入接口由 `WorkbenchCommandReceipts` 幂等返回原回执；进程重启后的在途排产与文件级备份/恢复分别通过启动恢复（[`web/bootstrap/workbench_run_runtime.py`](../../../web/bootstrap/workbench_run_runtime.py)、[`web/bootstrap/workbench_system_restore_recovery.py`](../../../web/bootstrap/workbench_system_restore_recovery.py)）和外部维护日志 `SystemMaintenanceJournal` 收敛。

## 2. 业务域所有权

“拥有”表示决定合法变更、组织事务并解释该域事实；其他域可以读取公开投影，不能自行重写该域表或复制规则。下表为目标职责，现有目录可承载这些边界，不要求为每一行新增包或接口类。

| 业务域 | 唯一拥有的业务事实/动作 | 向其他域提供 | 禁止承担的职责 |
|---|---|---|---|
| 基础资料与工艺 | 零件、工序模板、工种、工艺确认与模板谱系 | 已确认路线、工时标准、永久引用 | 改写已保存候选的历史工艺 |
| 批次 | 批次数量、交期、批次工序生成/同步、合法拆批 | 排产范围与工序需求 | 在列表读取时隐式生成或同步工艺 |
| 资源与日历 | 设备、人员、供应商静态档案、资格、班次、停机和工作时段 | 同一有效日历/资格口径与供应商身份 | 根据某个页面自行解释另一套班次 |
| 物料 | 用料、到料、分阶段齐套与核对事实 | 批次/工序级可释放条件 | 决定搜索策略或补写排产结果 |
| 外协 | 外协业务能力约束、交接与到货事实 | 外协周期、能力和实际状态 | 将未确认交接伪装成已完成加工；另写供应商静态身份 |
| 现场执行 | 实际区间、数量、报工、撤销和剩余量确认 | 执行账本、实际甘特、排产保护事实 | 回写候选，使历史计算看似使用最新报工 |
| 排产运行 | 受理范围、持久任务、计算来源、候选发布 | 候选、搜索过程与结果状态 | 分配正式采用版本或修改现场实际 |
| 正式计划/采用 | 采用事务、正式版本、安排身份与采用来源 | 当前正式计划及历史版本 | 重新计算候选或绕过执行约束 |
| 试调 | 草稿、编辑版本、保存方案与试调验证 | 可供正式采用的确定方案 | 保存草稿时隐式更新正式计划 |
| 工时校准 | 样本选择、建议、模板定额采用证据 | 将来模板使用的定额 | 改写既有批次、历史工时和实际记录 |
| 报表/值班台/决策查询 | 查询范围、筛选、排序、展示投影、导出 | 业务读模型 | 形成第二套交付、工时或资源判断规则 |
| 系统维护 | 备份文件、恢复日志、运行宿主维护过程 | 可查询维护结果与重启要求 | 借普通DB回执证明数据库替换成功 |

当前已存在的合理复用必须延续：候选采用与试调采用共用 `AdoptionCommandHost`，但各自提供领域验证和持久化；校准采用明确为 `future_template_use_only`。[候选采用 `candidate_adoption.py:37`](../../../core/services/workbench/run/candidate_adoption.py#L37)、[试调采用 `adoption.py:43`](../../../core/services/workbench/trial/adoption.py#L43)、[校准采用 `adoption.py:65`](../../../core/services/workbench/calibration/adoption.py#L65)。

跨域动作由明确的用例协调。例如正式采用调用执行约束和资源事实读取，再一次写入计划与回执；报表只消费这些事实。无需新增事件总线、通用聚合框架或跨域仓储总门面。

## 3. 数据表示、领域规则收口与无用往返清理

### 3.1 四种数据表示与准入边界

目标区分四种数据，名称和类型表达用途，而不是都称作 model 或 context。

| 表示 | 创建位置 | 生命周期 | 校验与消费规则 |
|---|---|---|---|
| 输入合同 | HTTP/文件进入领域用例的准入处 | 一次用户意图 | 解析类型、范围、允许字段一次；内部传递规范结果 |
| 存储行 | Repository | 当前连接/事务 | SQL返回真实数据；领域准入解释其业务含义，不静默补缺 |
| 已准备事实 | 事实作用域（Fact Scope）/归档受理入口 | 一个事务快照或一个不可变归档对象 | 同源共享，不在每个下游重新校验/解码整份内容 |
| 对外DTO | 查询/命令发布出口 | 一次响应或持久读模型 | 只做对外合同要求的格式与字段映射 |

Repository 可直接持有连接并返回行或具名数据，不强制继承 `BaseRepository`；包根 `data/repositories/__init__.py` 不重导出，调用方按模块导入。`WorkbenchRunRepository` 现已这样工作。[`workbench_run_repo.py:31`](../../../data/repositories/workbench_run_repo.py#L31)。

输入校验属于纯合同，业务决策属于用例；不能为了满足“Model只含from_row/to_dict”把纯准入塞进事务协调。需要更新的现行指导见 [架构不变量:29](../../../.limcode/rules/architecture-invariants.mdc#L29)，而不是给当前代码补空壳继承。

### 3.2 领域规则收口与无用往返清理（消除母题 J / M）

- **实体 `capabilities / blocked_reasons` 统一收口到领域层**：将路由层（[`web/routes/workbench/materials.py`](../../../web/routes/workbench/materials.py)、[`web/routes/workbench/resources.py`](../../../web/routes/workbench/resources.py)、[`web/routes/workbench/batches.py`](../../../web/routes/workbench/batches.py)）手写的实体可执行能力与阻断原因计算统一收口到对应领域服务层，以同一口径同时服务单行详情、批量（bulk）操作和文件导入。
- **删除无用类型往返与序列化往返**：
  - 删除 [`core/services/workbench/material/queries.py:45-49`](../../../core/services/workbench/material/queries.py#L45-L49) 构造 `WorkbenchEntityIdentity` 后立即 `asdict()`、到了 [`core/services/workbench/material/service.py:48`](../../../core/services/workbench/material/service.py#L48) 又转回 dataclass 的往返；保留 [`web/routes/workbench/materials.py:53`](../../../web/routes/workbench/materials.py#L53) 写指纹边界上的可序列化字典表示（因 `content_text / packed` 不直接序列化 dataclass）。
  - 删除 [`data/repositories/workbench_command_repo.py:45-50`](../../../data/repositories/workbench_command_repo.py#L45-L50) 刚执行 `canonical_json` 立刻 `json.loads` 的无用往返。

## 4. 事务、连接与显式事实作用域

### 4.1 三种操作路径

| 路径 | 事务拥有者 | 内部动作 | 发布时点 |
|---|---|---|---|
| 普通查询 | 查询用例 / 事实作用域 | 一份只读快照内先验轻量修订指纹，再按需捕获/投影；需要文件时在作用域内取完数据，退出读事务后再生成文件 | 数据已完整构造后返回 |
| 普通数据库命令 | `WorkbenchCommandService.execute` | 重放检查、取得写锁、当前事实guard、业务写入、同连接重读（如需）、回执写入 | 最外层提交成功后 |
| 长排产 | 运行用例/worker | 短事务受理；隔离副本计算；短事务复核事实、保存候选与终态 | 各持久阶段实际提交后 |

嵌套领域调用使用同一连接，不独立 commit。网络调用、文件保存、长计算不塞入数据库命令的写事务。Repository 不自行打开第二连接或另开事务来规避用例的原子性。

现有共同命令服务在写锁内第二次检查重放，防止两连接同时受理同一意图；这不是可删的重复校验。[`commands.py:45`](../../../core/services/workbench/commands.py#L45)。worker 在计算副本读取、保存事务内再次核对来源，属于跨时点复核。[`worker.py:93`](../../../core/services/workbench/run/worker.py#L93)、[`worker.py:111`](../../../core/services/workbench/run/worker.py#L111)。

### 4.2 目标内部调用合同

继续复用现有命令原语；它承担真实的事务所有权，无需另建命令执行框架。Python 3.8 接口草图：

```python
def execute(*, request_key: str, action: str, context_ref: str,
            normalized_input: object, guard, mutate) -> dict:
    # guard() 在已取得的写事务内产生本次已核对事实。
    # mutate(checked) 只操作同一DB连接，返回 WorkbenchCommandOutcome。
    # 业务变更与回执一次提交；提交前不得返回“已保存”。
    ...
```

这里保留 `guard/mutate` 回调有明确用途：多个领域共享同一种事务/重放协议。它与“只有一个生产调用者却层层传回调”的计算编排不同。领域负责 `guard` 内的业务决定，命令服务不按 action 字符串分派所有业务。

### 4.3 消除实例临时私有属性偷渡与字典子类魔法（母题 I）

当前工作台多个领域服务通过改写 `self` 私有属性或字典子类魔法隐式传递快照状态：
- **资源域**：[`core/services/workbench/resource/queries.py:61-84`](../../../core/services/workbench/resource/queries.py#L61-L84) 的 `read_snapshot` 在 `self` 上备份并还原 11 个私有属性，且 `ResourceTableFacts`（[`core/services/workbench/resource/table_facts.py:139`](../../../core/services/workbench/resource/table_facts.py#L139)）反向调用 `self.metrics._load`。
- **工艺域**：[`core/services/workbench/process/queries.py:47-72`](../../../core/services/workbench/process/queries.py#L47-L72)、[`303-339`](../../../core/services/workbench/process/queries.py#L303-L339) 的 `_RawProcessFacts(dict)` 覆写 `__getitem__` 在键访问时偷偷跑 SQL 改写自身，另有 [`core/services/workbench/process/route_facts.py:38`](../../../core/services/workbench/process/route_facts.py#L38) 的第二层目录懒加载。
- **物料与批次域**：[`core/services/workbench/material/queries.py:60-78`](../../../core/services/workbench/material/queries.py#L60-L78) 与 [`core/services/workbench/batch/facts.py:26-34`](../../../core/services/workbench/batch/facts.py#L26-L34) 在服务实例上临时挂载快照与查找表，退出时 `finally` 还原。
- **执行账本与报表跨层穿透**：[`core/services/execution/ledger_reader.py:172`](../../../core/services/execution/ledger_reader.py#L172) 维护实例级缓存，以及 [`core/services/workbench/report/facts.py:39`](../../../core/services/workbench/report/facts.py#L39) 穿透访问 [`core/services/workbench/plan/queries.py:64`](../../../core/services/workbench/plan/queries.py#L64) 的私有上下文。

**目标模式**：
1. 让显式的**事实作用域（Fact Scope）**成为唯一读取所有者；指标、表格投影、写入准备单向接收并消费该作用域对象，不在上层服务实例上暂存或恢复私有属性，也不覆写 `dict.__getitem__` 触发隐式查询。
2. 直接公开 `PlanReadContext` 与执行账本读作用域供报表与计划查询显式消费，消除跨模块私有方法穿透。
3. 同步将 [`tests/workbench/test_material_snapshot_facts.py:75`](../../../tests/workbench/test_material_snapshot_facts.py#L75)（断言内部 `_snapshot` 属性）与 [`tests/workbench/test_batch_actions.py:146`](../../../tests/workbench/test_batch_actions.py#L146)（断言内部 `_facts / _stamp / _lookups` 属性）迁移为公开行为与返回值契约断言。
4. **严格保留三种真实事务/快照生命周期**：
   - **工艺域**：加入调用方已持有的事务，不额外开启嵌套 `SAVEPOINT`（由 [`tests/workbench/test_process_file_api_transactions.py:273`](../../../tests/workbench/test_process_file_api_transactions.py#L273) 锁定）；
   - **批次域 detached snapshot**：[`core/services/workbench/batch/facts.py:75`](../../../core/services/workbench/batch/facts.py#L75) 在捕获完所需关系数据后立即释放自己拥有的读事务，再在事务外完成内存投影；
   - **写命令作用域**：在同一数据库连接完成写入后基于该连接重新读取最新状态；同一物料事实作用域内判断日（`today`）固定（跨午夜不漂移），资源导出在作用域内取完数据、退出读事务后再生成文件。

## 5. 事实快照、按需闭包读取与读模型

### 5.1 四种身份各司其职

| 身份 | 用途 | 不可替代 |
|---|---|---|
| 永久业务引用 | 标识具体批次、工序、方案等对象；保留删除与重建的区别 | 数据版本、写权限 |
| 来源修订集合 | 判断某项业务依赖的事实是否变化 | 历史事实正文、排产结果 |
| `snapshot_ref` | 将查询范围、事实值及首次观察时间绑定，约束连续分页/导出 | 写凭证、跨恢复有效的数据库身份 |
| `write_token` / `request_key` / `data_context_ref` | 分别表达确认过的写入条件、一次用户意图、数据库来源上下文 | 三者彼此不可替代 |

当前读绑定复用最初的 `as_of`，复查查询范围和事实值后继续使用同一token；失配报 `snapshot_stale`。[`read_context.py:76`](../../../web/routes/workbench/read_context.py#L76)。目标继续如此，不把每次翻页变成“自动刷新成另一份数据”。

### 5.2 先验轻量修订指纹，再按用途取完整关系闭包（消除母题 E / G）

`ProductionFactsCapture` 只属于一份事务快照；`GenerationFacts` 只解释一份已保存归档（[`candidate_facts.py:121`](../../../core/services/workbench/facts/candidate_facts.py#L121)）。修订集合按消费者真实依赖定义（[`source_revisions.py:18`](../../../core/services/workbench/facts/source_revisions.py#L18)）。在此基础上，工作台各域查询与预检统一遵循“先验轻量修订指纹、再按用途取完整关系闭包”：

1. **读/预检入口前置核验轻量修订指纹**：进入读事务或预检入口的第一步先核验轻量修订指纹与快照令牌，失配立即拒绝 `snapshot_stale`，杜绝先做重型计算再验过期的“先算后扔”（如修复 [`web/routes/workbench/preflight.py:54`](../../../web/routes/workbench/preflight.py#L54) 先完整重算预检结果再验 `snapshot_ref` 过期的倒置顺序）。
2. **已完成的按需读取保持稳定**：[`core/services/workbench/material/queries.py:222`](../../../core/services/workbench/material/queries.py#L222)、[`core/services/workbench/resource/queries.py:218`](../../../core/services/workbench/resource/queries.py#L218) 及 [`core/services/workbench/batch/service.py:51`](../../../core/services/workbench/batch/service.py#L51)（备注/交期修改）已完成按需与分页读取，直接保持，不再重复派发改造。
3. **批次（`batch`）读取精准瘦身与闭包边界**：
   - **按需构造 `workflow_snapshot`**：[`core/services/workbench/batch/facts.py:59`](../../../core/services/workbench/batch/facts.py#L59) 当前无条件构造全库 `workflow_snapshot`，但只有模板状态校验（[`core/services/workbench/batch/template_validation.py:49`](../../../core/services/workbench/batch/template_validation.py#L49)）消费它。调整后，批次列表（`page`）、`summaries`、选择（`selection`）、筛选项（`choices`）与普通导出直接跳过 `workflow_snapshot` 构造；单批次详情（[`core/services/workbench/batch/queries.py:70`](../../../core/services/workbench/batch/queries.py#L70)）与工艺同步则只按目标批次所属零件及关联外协组按需加载 `workflow_snapshot`、模板事实与跨零件外协组成员闭包，完整保留详情页的跨零件引用诊断（[`tests/workbench/test_batch_actions.py:407`](../../../tests/workbench/test_batch_actions.py#L407)），不再构造全库所有零件的 `workflow_snapshot`。
   - **单批次操作加载目标批次完整关系闭包**：单批次详情、删除、改量与重建工序继续保留 `BATCH_SOURCE_KEYS` 修订指纹（[`core/services/workbench/batch/facts.py:83`](../../../core/services/workbench/batch/facts.py#L83)、[`web/routes/workbench/read_context.py:76`](../../../web/routes/workbench/read_context.py#L76)），但不再全表加载所有批次，而是只按目标批次加载其**完整关系闭包**——包括目标批次全部工序、所有版本计划引用、有效及作废报工投影、外协收发、物料需求、拆分来源与子批关系（[`core/services/workbench/batch/facts.py:177`](../../../core/services/workbench/batch/facts.py#L177)），以及详情/工艺同步所需的目标零件模板与相关外协组跨零件成员（[`core/services/workbench/batch/template_validation.py:14`](../../../core/services/workbench/batch/template_validation.py#L14)）。
   - **列表轻筛选下推与同集合契约**：批次列表先下推编号、零件、标签等轻筛选条件，同时严格保留派生 `status / ready_status` 过滤以及 `selection / facets / filtered export` 看到同一匹配集合的契约（[`core/services/workbench/batch/queries.py:30`](../../../core/services/workbench/batch/queries.py#L30)、[`tests/workbench/test_batch_list_summary.py:82`](../../../tests/workbench/test_batch_list_summary.py#L82)）。

### 5.3 持久读模型与 Schema v52 存储契约

持久读模型是某次受理/完成时点的查询产物，由该事务一次生成并保存；普通 GET 不修复 Schema、不回写缺字段、不重排。相同来源的页面、导出、甘特通过同一领域投影取得口径一致的数据。

现行运行态严格执行 **Schema v52 单一存储契约**：全新空库由 `schema.sql` 一步建立 v52 结构，非空库与备份在启动和恢复准入时由 `require_current_database` / `admit_backup` 校验版本号为 `52` 且表/列/索引/触发器与声明一致；历史 `< 52` 旧库与旧结构备份直接拒绝（不自动迁移、不隐式补字段），v52 同版本内的归档 JSON、持久读模型、执行账本与回执记录由唯一领域入口按既定契约读取与验证。

## 6. 幂等写命令同键重放与历史回执查询路由退役

### 6.1 普通数据库命令

相同 `request_key + action + context_ref + normalized_input` 重放同一已提交回执；同键不同意图报 `request_key_conflict`。已提交结果的重放早于过期编辑 token 检查，避免“上次已成功、这次却被当新操作拒绝”。当前行为有直接实现与测试。[`commands.py:88`](../../../core/services/workbench/commands.py#L88)、[`test_commands.py:40`](../../../tests/workbench/test_commands.py#L40)。

对外仍区分三类事实：确定未提交的拒绝、确定提交的回执、暂时无法确认的结果。普通命令成功结果保持 `committed / unchanged / partial` 的业务区别；`partial` 必须是该用例明确支持的结果，不允许将意外异常后剩余数据称作部分成功。[`workbench_command.py:24`](../../../core/models/workbench_command.py#L24)、[`workbench_command.py:44`](../../../core/models/workbench_command.py#L44)。`WorkbenchCommandReceipts` 表与业务变更同事务落盘（[`data/repositories/workbench_command_repo.py`](../../../data/repositories/workbench_command_repo.py)，保存 `result / data / warnings`），专门服务同键重放。

### 6.2 v52 单机同键重放契约与 7 条旧 `lookup` 路由退役

在 v52 单机无浏览器持久 `pending` 契约下，历史 7 条按 `request_key` 反查回执/受理状态的独立 `lookup` 路由已全部退役，统一收口为“**页面内存会话内同键重放原写入接口 + 异步任务/维护作业专用状态查询**”：

1. **已退役的 7 条旧 `lookup` 路由（不再挂载）**：
   - `GET /api/workbench/v1/commands/<request_key>`（通用普通命令查询）
   - `GET /api/workbench/v1/scheduling/candidates/<candidate_ref>/adoption-commands/<request_key>`（候选采用回执查询）
   - `GET /api/workbench/v1/trial/scenarios/<scenario_ref>/adoption-commands/<request_key>`（试调采用回执查询）
   - `GET /api/workbench/v1/calibration/<suggestion_ref>/adopt/receipts/<request_key>`（校准采用回执查询）
   - `GET /api/workbench/v1/trial/commands/<request_key>`（试调编辑回执查询）
   - `GET /api/workbench/v1/scheduling/requests/<request_key>`（旧排产受理查询）
   - `GET /api/workbench/v1/system/results/<request_key>`（旧系统维护结果查询）
2. **现行普通写命令、采用、试调、校准与系统配置保存**：
   - 未确认的 `request_key` 仅保留在当前页面会话内存中（不写浏览器持久存储）。用户在原表单/弹窗中再次提交或重试时，前端以同一内存 `request_key` 重放原写接口；若此前已提交，后端从 `WorkbenchCommandReceipts` 幂等返回 `replayed: true` 与原 `receipt`；若同键不同意图，报 `request_key_conflict`。
3. **现行排产任务受理与状态观察**：
   - 受理与未决重放统一走 `POST /api/workbench/v1/scheduling/runs`（以同一内存 `request_key` 幂等取回 `run_ref`），后台计算阶段与候选结果统一经 `GET /api/workbench/v1/scheduling/runs/<run_ref>` 观察；进程重启时由 `workbench_run_runtime.py` 执行启动恢复。
4. **现行文件级系统维护与恢复查询**：
   - 备份、删除、清理与恢复等文件级维护操作继续以数据库外部维护日志 `SystemMaintenanceJournal` 为唯一事实源，统一经 `GET /api/workbench/v1/system/jobs/<job_ref>`（[`web/routes/workbench/system_routes.py:20`](../../../web/routes/workbench/system_routes.py#L20)）、`restore-host` 与冷启动恢复页（[`web/bootstrap/workbench_system_restore_status.py`](../../../web/bootstrap/workbench_system_restore_status.py)）查询结果，恢复期不打开业务数据库。

**结果语义与前端协同**：
- 服务端已提交回执与外部维护日志是唯一结果权威；前端不再维护跨刷新/跨进程持久化的浏览器 `pending` 存储，避免本机存储与服务端事实失步。
- 当前页面会话内若一次写请求因网络或超时未确认，界面锁定本次意图键并只允许以同一 `request_key` 重放确认或显式放弃后重新预检；绝不在未确认时静默换新键重复写库。

### 6.3 三种持久对象不能合并

| 对象 | 权威存储 | 恢复方式 |
|---|---|---|
| 普通/领域数据库命令 | 与业务变更同事务的 `WorkbenchCommandReceipts` 表 | 当前页面会话按原内存 `request_key` 重放原写接口，命中回执即幂等返回 |
| 长排产任务 | 运行记录、执行者身份、已保存阶段与结果 | 启动恢复（[`workbench_run_runtime.py`](../../../web/bootstrap/workbench_run_runtime.py)）、同键重放 `POST /scheduling/runs` 及 `GET /scheduling/runs/<run_ref>` |
| 备份/恢复文件动作 | 数据库外部维护日志 `SystemMaintenanceJournal` | 启动恢复（[`workbench_system_restore_recovery.py`](../../../web/bootstrap/workbench_system_restore_recovery.py)）与 `GET /system/jobs/<job_ref>` / 恢复页只读外部日志，必要时停止服务并要求进程重启 |

恢复会替换业务数据库，因此其完成证据不能只存在于被替换库中；文件操作也不能假装受 SQLite 事务回滚。这三条路径共享错误表达和身份核对，但各自保留真实的持久化机制。

## 7. 运行宿主单入口化、启动连接复用与恢复

### 7.1 退役 `app_new_ui.py` / `ui_mode` 与消除 `app.py` 顶层导入副作用

1. **完整退役 `app_new_ui.py`、`start_new_ui.bat` 与 `ui_mode` / `APP_UI_MODE`（母题 A / B / C）**：
   - 删除 [`app_new_ui.py`](../../../app_new_ui.py)、[`start_new_ui.bat`](../../../start_new_ui.bat) 及相关内部参数与配置。
   - 删除 [`web/routes/workbench/system_runtime.py:25`](../../../web/routes/workbench/system_runtime.py#L25)（`/system/health` 中的 `ui_mode` 字段）、[`web/bootstrap/launcher_contracts.py:86`](../../../web/bootstrap/launcher_contracts.py#L86) 及 [`validate_dist_exe.py:262`](../../../validate_dist_exe.py#L262) 中的 `ui_mode == "default"` 检查，不留 `"default"` 僵尸常量。
   - 修复 [`tools/wufenchang_demo/builder.py:33`](../../../tools/wufenchang_demo/builder.py#L33) 向 `create_app_core` 传递 3 个已删 `enable_*` 参数导致的现存 `TypeError`。
   - 将 [`tests/app_runtime/test_app_new_ui_create_app_smoke.py:69`](../../../tests/app_runtime/test_app_new_ui_create_app_smoke.py#L69) 中冷启动不急切加载计算/Excel、排产锁共用、合法缓存配置 `0` 等有效断言完整迁入 [`app.py`](../../../app.py) 对应测试后，删除 `test_app_new_ui_create_app_smoke.py`。
2. **删除 [`app.py:52-57`](../../../app.py#L52-L57) 模块 import 顶层急切执行 `app = create_app()` 的副作用**：
   - 仅导入 `app` 模块不再隐式触发应用装配与数据库初始化；测试统一改为显式调用 `create_app()` 工厂函数。
   - 完整保留健康探针不连库、本机关停鉴权与启动失败退出码 `14` 的运行边界。

### 7.2 启动顺序、连接复用边界与停机

启动入口拥有资源获取顺序：确认维护日志可进入 → 获取实例/数据库范围锁 → 验证数据库合同 → 装配请求与 worker 生命周期 → 实际绑定监听 → 发布实际地址和运行身份 → 接收业务请求。各步骤的逆向释放只由同一宿主负责（[`runtime_server.py:61`](../../../web/bootstrap/runtime_server.py#L61)、[`launcher_runtime_lock.py:286`](../../../web/bootstrap/launcher_runtime_lock.py#L286)、[`workbench_request_lifecycle.py`](../../../web/bootstrap/workbench_request_lifecycle.py)）。

**启动与恢复的连接复用边界**：
- [`core/infrastructure/schema_structure.py:111`](../../../core/infrastructure/schema_structure.py#L111) 已完成声明表结构缓存，直接保持，无需再重复派发。
- 恢复启动检查（[`web/bootstrap/workbench_system_restore_recovery.py:23`](../../../web/bootstrap/workbench_system_restore_recovery.py#L23)）必须在打开任何业务数据库连接之前执行。
- 提取接收已打开数据库连接的核心 Schema/启动校验原语，供常规启动（[`web/bootstrap/factory.py:247-262`](../../../web/bootstrap/factory.py#L247-L262)）与系统恢复校验（[`core/services/system/backup_restore.py:66`](../../../core/services/system/backup_restore.py#L66)）各自管理连接生命周期并在同一连接内复用。
- 插件动态导入不进入 Schema 写锁，且严格保留 [`tests/app_runtime/test_plugins.py:58`](../../../tests/app_runtime/test_plugins.py#L58) 的 `telemetry_persisted` 提交语义。

监听端口以实际服务器返回地址为事实源，不先探测再假定绑定成功；普通停机先停止接收新工作，再等待 HTTP 与 worker 退出，最后关闭资源并释放自己拥有的锁。

### 7.3 恢复流程

恢复拥有者协调 `ready → draining → restoring → restart-required` 的业务阶段。进入恢复后阻止新业务，结束在途请求/运行，关闭连接，再执行文件替换与外部日志提交。

接受过恢复后必须重启进程，重新加载连接、永久引用、页面 token 和 worker 身份。恢复后的结果查询只读外部日志，不允许借查询重新受理业务。当前宿主已明确这套责任。[`workbench_system_restore.py:1`](../../../web/bootstrap/workbench_system_restore.py#L1)。

运行身份不明、维护日志 pending/不可读、停止屏障未完成时，留在明确的不可写状态并给可操作原因。这里的保护对应“错误进程/旧连接继续写库”的实际风险，应保留；不再由下层服务逐处猜测宿主是否已经停好。

## 8. 当前到目标的迁移清单

| 当前落点 | 目标动作 | 完成后退出的旧路径 | 主要消费者 |
|---|---|---|---|
| `resource / process / material / batch` 实例私有属性快照与 `_RawProcessFacts` | 显式事实作用域（Fact Scope）成为唯一读取所有者；公开 `PlanReadContext` 与账本读作用域 | `self` 11 属性备份还原、`__getitem__` 隐式跑 SQL、穿透私有 `_context`、测试断言私有 `_snapshot / _facts` | 资源、工艺、物料、批次、计划、报表及对应测试 |
| `preflight.py` 与 `batch/facts.py` 读取路径 | 读/预检事务最前先验轻量修订指纹；批次列表/详情/普通导出跳过全库 `workflow_snapshot`，单批操作只取目标批次完整关系闭包 | 先重算再验 `snapshot_stale`、非模板校验路径无条件构造全库 `workflow_snapshot` | 预检、批次列表/详情/导出/删除/改量/工艺同步 |
| `materials / resources / batches` 路由层手写 `capabilities / blocked_reasons` 及无用往返 | 领域层统一计算实体能力与阻断原因；删除 `WorkbenchEntityIdentity` `asdict()` 往返与 `workbench_command_repo` `canonical_json + json.loads` 往返 | 路由层分散手写规则、内部无用类型与 JSON 往返 | 物料、资源、批次单行/bulk/导入与命令仓储 |
| 7 条旧命令/任务/维护回执查询路由与浏览器持久 `pending` 存储 | 退役全部 7 条独立 `lookup` 路由与浏览器持久化 `pending` 存储；普通/采用/校准/试调/配置命令统一走页面会话内存同键重放，排产与文件维护分别走 `GET /scheduling/runs/<run_ref>` 与 `GET /system/jobs/<job_ref>` | `GET /commands/<request_key>`、`adoption-commands/<request_key>`、`adopt/receipts/<request_key>`、`trial/commands/<request_key>`、`scheduling/requests/<request_key>`、`system/results/<request_key>` 及浏览器本地 `pending` 存储 | 前端全部命令会话、采用流程、校准、试调、排产与系统维护 |
| `app_new_ui.py`、`start_new_ui.bat`、`ui_mode` 与 `app.py` 顶层 `create_app()` | 退役双入口与 `ui_mode` 字段/检查；删除 `app.py` 顶层急切实例化；修复 `wufenchang_demo/builder.py` 失效参数；提取接收连接的启动校验原语 | `app_new_ui.py`、`start_new_ui.bat`、`ui_mode == "default"` 僵尸常量、顶层 import 副作用、`test_app_new_ui_create_app_smoke.py` | 启动器、健康检查、打包校验、五分厂构建脚本、运行时测试 |
| `core/models/workbench_*` 与 `architecture-invariants.mdc` | 明确输入合同与存储记录归属，实施完成时按目标职责同步更新规则文档 | 旧重导出别名、强制空继承/包根导出等过时要求 | routes、领域用例、测试与后续开发 |

## 9. 版本切换与在线重启步骤

以下严格区分**跨 Schema 换版升级（旧版 `< 52` 切到 v52）**与**同为 v52 版本内的进程在线重启**：

- **跨 Schema 换版升级（旧版 `< 52` → v52）**：`core/infrastructure/migration_state.py` 固定只接收当前 `SchemaVersion = 52` 的数据库，启动与系统维护备份恢复均拒绝 `< 52` 的旧库及旧结构备份，不执行自动升级迁移。切换前必须先停止旧版写入并结清所有未决操作（含外部维护日志与在途写命令），原样留存旧目录及备份基线，在新目录首次启动初始化全新的 v52 空库，再通过工作台业务模板导入导出迁入基础资料、零件工艺与批次数据。
- **同为 v52 版本内的在线重启与补丁切换**：数据库 Schema、业务表、归档 JSON、持久读模型、外部维护日志与 `WorkbenchCommandReceipts` 表保持同版一致，按以下停写重启流程执行：

1. **确定源集合与备份基线**：登记当前 v52 数据库路径、外部维护日志目录及配套文件，确认未误指测试副本；在停写窗口获取一致的数据库与维护日志备份副本作为恢复基点。
2. **停止旧进程与完成在途收敛**：停止接收新请求，等待在途 HTTP 请求退出，关闭旧进程并确认运行锁与数据库连接释放。未确认的写命令提交键仅保存在当前前端页面内存会话中（不再写入浏览器持久存储），切勿删除外部维护日志。
3. **部署同版程序并启动单入口宿主**：安装同为 v52 的目标代码与离线前端静态资产，从唯一入口启动目标进程。启动序列在打开数据库连接前先完成外部维护日志恢复检查（[`workbench_system_restore_recovery.py:61`](../../../web/bootstrap/workbench_system_restore_recovery.py#L61)），随后校验当前 v52 Schema 合同并执行排产运行状态启动恢复（[`workbench_run_runtime.py:104`](../../../web/bootstrap/workbench_run_runtime.py#L104)）。
4. **单次页面会话内未决命令内存同键重放与外部日志恢复**：
   - 普通工作台写命令与配置保存若在当前页面会话内未取得确认，留在原弹窗/面板按同一内存 `request_key` 同键重放原写入接口，命中 `WorkbenchCommandReceipts` 表记录时由后端幂等返回 `replayed: true` 与原 `receipt`；
   - 排产任务以同一内存 `request_key` 同键重放 `POST /api/workbench/v1/scheduling/runs` 取回 `run_ref` 后经 `GET /api/workbench/v1/scheduling/runs/<run_ref>` 查询终态；系统文件维护操作经外部 `SystemMaintenanceJournal`（`GET /api/workbench/v1/system/jobs/<job_ref>` 与 `restore-host`）恢复终态（旧 `/commands/<request_key>`、`/scheduling/requests/<request_key>` 与 `/system/results/<request_key>` 均已退役）。
5. **回退分界**：开放新业务写入前，若验收异常可直接切回原程序与备份基线；开放新写入后，原备份已缺少新业务事实，禁止直接拿旧库覆盖当前库，优先前向修复代码。

## 10. 验收矩阵与交付退出条件

| 应证明的行为 | 优先复用的现有测试/证据 | 本次迁移关注点 |
|---|---|---|
| 同意图内存同键重放、同键异意图拒绝、回执失败整事务回滚与旧 `lookup` 路由退役 | `tests/workbench/test_commands.py`、`test_command_envelope_http.py`、各采用/试调/校准/排产/系统维护测试 | 7 条旧 `lookup` 路由彻底退出；同键重放返回 `replayed: true` 与原回执；文件维护走 `GET /system/jobs/<job_ref>` 与外部日志 |
| 显式事实作用域与三种事务生命周期 | `test_process_file_api_transactions.py`、`test_material_snapshot_facts.py`、`test_batch_actions.py`、`test_batch_list_summary.py` | 无实例私有属性偷渡与 `__getitem__` 隐式 SQL；前置验轻量修订指纹；批次按需跳过 `workflow_snapshot` 并加载目标批次完整关系闭包 |
| 候选/试调正式采用原子性 | `test_run_candidate_adoption_atomic.py`、`test_trial_adoption_atomic.py` | 正式版本/任务/回执同事务；执行事实变化拒绝采用 |
| 排产受理和终态一致 | `test_run_jobs_atomic.py` | 单意图不重复运行，保存前源事实复核，异常不会发布半份候选 |
| Schema v52 准入与归档/快照校验 | `test_stored_snapshot_validation.py`、`test_system_maintenance_restore.py` | 启动与恢复只认完整 v52 库并拒绝 `< 52` / `> 52`；归档与读模型损坏不补空值 |
| 恢复日志、启动连接复用与单入口宿主 | `test_system_maintenance_restore.py`、`test_plugins.py`、`app.py` 运行时测试 | `app_new_ui.py` 与 `ui_mode` 清零；`app.py` 无顶层实例化副作用；恢复检查早于连库；插件动态导入不进 Schema 写锁 |
| 前端页面会话内存同键重放与未决锁定 | `tests/workbench/test_workbench_editor_lifecycle_contract.py`、`transport_probe.cjs`、`runtime_reuse_contract.cjs` | 无浏览器持久 `pending` 存储；未确认时锁定原 `request_key` 同键重放，不静默换键重做 |
| Win7 启动、换端口、锁与停止 | `test_launcher_startup.py`、`test_runtime_server_binding.py`、`test_runtime_db_scope_lock.py` | 原生执行与目标包现场验收；新包不依赖开发机工具 |

目前登记的 **15个Windows启动器节点、5个Windows独占监听节点** 仍是目标环境待验，开发重载另有用例；实施不能把平台skip当通过。[台账:1920—1923](../../../开发文档/技术债务治理台账.md#L1920)。

本专题完成的信号是：Schema v52 单机契约前后一致（启动与恢复拒绝非 v52 且无自动迁移，浏览器不持久化 `pending`，7 条旧 `lookup` 路由已退役）；各域通过显式事实作用域与按需关系闭包读取数据，彻底消除实例属性偷渡和全库无条件重型构造；`app_new_ui.py`、`ui_mode` 与 `app.py` 顶层实例化副作用全部退出。当前 `A1` 与 `A2` 实施内容已全部完成并通过门禁验证。
