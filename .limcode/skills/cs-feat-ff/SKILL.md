---
name: cs-feat-ff
description: 实施目标明确、风险局部的小功能并完成验证，按需检索相关项目知识，留一份简短结果记录。无需用户说“快速模式”，不强制完整设计流程。
---

# cs-feat-ff

## 启动必读

启动、授权与续作遵守根目录 `AGENTS.md`；读取或复用 `.codestable/attention.md`。路径、状态与收尾按需查 `.codestable/reference/shared-conventions.md`，缺辅助材料不阻断只读调查或已授权局部工作。

用户让你做小功能时本来 AI 就会直接动手——这个技能**不改变这件事**。它只做一件事：动手前把项目里已沉淀的 CodeStable 知识指给你，按需搜一下，写出来的代码就比裸写多一层保护；动手后回写一份**最简的 `{slug}-ff-note.md`** 让这次工作可追溯、可被 cs-arch / cs-req backfill 看到、能纳入 scoped-commit 提交。

很轻：没有 design doc / checklist / 验收清单 / 动手前的用户确认。看完指引，该读代码读、该写代码写、写完回写一段话。

---

## 动手前先扫一眼 .codestable/

Glob `.codestable/` 发现可用目录和文档，按需取用：

- **`architecture/`** — ARCHITECTURE.md 总入口 + 子系统 doc。改跨模块的东西前看一眼避免违反边界
- **`compound/`** — learning / trick / decision / explore 四类沉淀：
  ```bash
  python .codestable/tools/search-yaml.py --dir .codestable/compound --filter doc_type=learning --query "关键词"
  python .codestable/tools/search-yaml.py --dir .codestable/compound --filter doc_type=decision --query "关键词"
  python .codestable/tools/search-yaml.py --dir .codestable/compound --filter doc_type=trick --query "关键词"
  ```
- **`requirements/`** — 有相关 req 时读边界
- **`features/`** — 有同类 feature 时参考其 design
- **`reference/`** — shared-conventions.md / tools.md

---

## 怎么用

动手前问 2 个问题：

1. **这块代码以前有人栽过跟头吗？** → 搜 `compound/` 的 learning
2. **这块代码有没有已经拍板的写法约束？** → 搜 `compound/` 的 decision + 看 `architecture/` 相关子系统

命中就把结论融进实现（**按约束来写**，不是抄）。没命中按自己判断写很正常。没有相关线索即可继续，不为搜索而反复扩大范围。

---

## 写代码时守住这几条

design / implement 的硬约束在 fastforward 的精简版。没 design doc 不代表可以不讲——这些是让你"直接动手"时不偏向 AI 默认会踩的坑。

### 先想"放在哪儿"再写

30 秒回答：**这次要加的东西在项目结构里属于哪儿？**

- 现有模块本该承担？→ 在那扩展，别另起
- 横跨多个模块？→ 抽公共层 / 让某一方主导
- 已有模块叫法不同？→ grep 同义词
- 跟现有都不像？→ 多半该切回完整 design 流程

默认坑：**不思考就往眼前最顺手的文件里加**——加完就成"什么都装的筐"。

### 扫一眼要改的文件现在什么状况

开写前看一眼：文件多长？承担几件事？类有多少方法？新加的是自然扩展还是把它推向"什么都能干"？

已有职责内直接扩展。局部且必要的内部调整可一起验证；独立重构、职责重划或模块拆合先说明影响并确认，不因文件长就自动重构。

### 先质疑前提 · 先减后加 · 默认写最少的代码

先看能否合并既有规则或删掉局部特判直接满足需求；加逻辑前先清理同链路死分支与二传手包装。只写用户明确要的，不顺手加：

- "以后可能要"的配置项 / 参数开关 / 抽象层 / 接口 / 工厂
- 内部受控结构上的重复判空、`getattr`、静默回退兜底或洗地辩解长注释（其中字面量属性反射 `getattr/hasattr` 等反过度防御棘轮项，以及 `OD-C2` 开脱词表、`OD-C1` 屏蔽/待办标记、`OD-TV1` 三种限定句法测试空跑形态由 `python -m tools.scan_over_defense --fail-on-new` 自动拦截，其余动态反射、内部判空与静默回退由实现与审查严守）
- 针对受信单机外部篡改或违背前置准入合成极端输入的假想分支与假测试；真实业务边界与错误反馈仍须在准入层一次验清

改完后以**读者脑力负担回滚线**自检（跳转层数与隐藏状态不增反减）；跨多文件同构改动走“1 个样板 + AST/Codemod 脚本”。测试宁缺毋滥、严防 `vacuously true` 空跑假绿；**凡涉前端界面或展示契约必起真实服务连真实浏览器 CDP 点击核验**，禁只跑静态构建或 Node 契约冒充。

### 只动该动的

只改要改的函数。同文件里别的函数丑 / 命名怪——**除非和这次冲突，否则别碰**。新代码风格匹配当前文件已有写法。看到值得改的别处 → "顺手发现：{文件:行号} {问题}，不在本次范围"让用户决定。

### 按现有职责决定位置

已有模块的自然扩展就近修改；只有独立职责、真实复用或项目边界需要时才新建文件，不为新增几行逻辑固定拆文件。

### 不打补丁分支

必要的输入校验、错误处理和边界分支应正常实现并验证。警惕无依据的兼容猜测、吞错或改变业务规则的特例；先核实根因，涉及范围或约定变化再确认，不因出现条件分支就停止。

### 用结构信号检查风险

- 往 > 300 行文件追加 / 往 > 10 个方法的类加方法
- 函数做的事越来越多超过一屏
- 写第二段"跟上面那段基本一样改了两个变量"的代码
- 函数参数加到第 4 个
- 往 `utils.ts` / `helpers.ts` 万能 util 堆东西
- 新起概念名时先 grep 同名 / 近义命名

这些数字是观察提示，不是强制拆分阈值；是否调整按职责与本次影响判断。完整清单看 `.codestable/reference/shared-conventions.md` 第 7 节。

---

## 写完回写 `{slug}-ff-note.md`

代码写完并完成适用验证后再记录，不为等待一句重复确认而阻断收尾。需要用户现场验收的部分明确标为待确认。未采用 CodeStable 的项目可在最终答复中记录，不自动初始化。

### 自动生成 slug

不问用户。规则：

- 从用户最初的请求里抽 2-4 个英文 kebab-case 词概括动作 / 对象（如 "rename-cwd-helper"、"add-export-button"、"fix-toolbar-layout"）
- 不抽业务名词缩写、不音译中文、保持小写连字符
- 拿不准就保守一点："tweak-{对象}" / "small-{动作}" 也比强求精准好

最终路径：`.codestable/features/YYYY-MM-DD-{slug}/{slug}-ff-note.md`，日期用今天。

### 记录模板

按需读取同目录 `reference.md`。记录实际需求、改动、验证和限制，保持简短，不写成完整 design 或 acceptance。

---

## 不做什么

- **不写 design doc / checklist / acceptance**——这就是 fastforward 的意义。要写就去 `cs-feat-design`
- **不重复索要已给出的授权**——目标清楚的局部工作连续完成，新增实质取舍仍需确认
- **不为局部任务生成整套流程文件**——其他记录仅按当前明确授权维护，无需为已授权归档另开对话

---

## 什么时候跳出 fastforward

出现下面信号时重新评估影响；只有新增风险、重大取舍或实质扩大范围时才暂停确认，不按计数自动升级：

- 影响跨越多个职责边界，现有证据不足以确认正确性
- 新业务概念含义不明确或与现有术语冲突
- 要动 `.codestable/architecture/` 既定的模块边界
- 用户追加要求实质扩大范围或改变成功标准

需要完整方案时读取 `cs-feat-design`，复用已有证据并记录已实现部分，不从头重新调查。

---

## 退出条件

- [ ] 代码和适用验证完成，待用户现场验收的部分明确列出
- [ ] 已按现有项目约定记录本次工作，未采用该流程时在最终答复中给出记录
- [ ] 没有未对齐的"顺手发现"（都进 ff-note 末节，留给后续）

---

## 收尾提交

按 `.codestable/reference/shared-conventions.md` 第 4 节"scoped-commit"规则执行。本通道：

- **提交范围**：本次代码改动 + `{slug}-ff-note.md`
- 提交只在本轮明确授权时执行；没有授权不自动提交，也不固定追问。

确有必要时合并提出一次后续建议，不逐项追问；未授权的归档与提交不执行：

1. 暴露的坑 → "沉淀 learning？（`cs-learn`）"
2. 拍板的长期约束 → "归档决定？（`cs-decide`）"
3. 已授权的 scoped-commit 按共享规则执行

---

## 容易踩的坑

- 忽略已经存在且与当前任务相关的决定或风险记录；检索按相关性进行，不要求重复全库搜索
- 把历史 learning 当现行硬约束，或忽略有效 decision；先核对适用范围与取代关系
- 开始写 design doc——fastforward 就是不写 design
- 发现任务变复杂还硬在 fastforward 推——切回成本远低于带着错误方案改到底
- **动手前就建 ff-note 空壳**——破坏 fastforward 的轻体感，必须代码 + 验证完才回写
- **把 ff-note 写成迷你 design / 迷你 acceptance**——按真实改动与验证简短记录，不为满足行数漏掉限制
- **跳过 ff-note 直接 commit**——和 `cs-issue-fix` 快速通道强制 `fix-note` 同样的理由：没记录后人追溯不了
