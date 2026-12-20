package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// improveStage 是构造之后的一个改进阶段；取值即它在过程表里的 wire.SolveStage 码。
type improveStage uint8

const (
	improveProfiles       = improveStage(wire.SolveStageProfiles)
	improveGraphReady     = improveStage(wire.SolveStageGraphReady)
	improveRepair         = improveStage(wire.SolveStageRepair)
	improveIteratedGreedy = improveStage(wire.SolveStageIteratedGreedy)
)

// solveStage 是阶段的过程表码：随机流与账本按它记。
func (st improveStage) solveStage() wire.SolveStage { return wire.SolveStage(st) }

// ops 是一张卡上改进搜索算子的只读派生量（newOps 一次建好）与各确定性候选源的游标。执行器只经 stages、propose、anneal 调用它；
// 算子不碰并发、不碰记账。游标只在协调 goroutine 里随 propose 推进，推进量只由已提交的当前解与去重表决定，与 GOMAXPROCS 无关。
type ops struct {
	card model.CardEnv
	// base 是配置的构造决策（W5a configured）；rule 是配置的 SGS 派工规则：批次序配置下 base.Rule 已规范成 SLACK，SGS 候选（多起
	// 点与 GraphReady）仍按用户配置的规则起步。
	base decode.Decision
	rule ruleSpec
	// starts 是多起点规格（ops_profiles.go）；graph 是 GraphReady v2 档案（本卡没有工艺图就绪派工图时为空）。
	starts []decode.Decision
	graph  graphReady
	// flow 是工艺图就绪派工图限到本卡待排工序（节点是 pending 下标），本卡没有派工图时为空；图特征与按图的迭代贪心共用。
	flow dag
	// pending 是本卡待排工序（CardEnv.Pending，只读共享）；pos 只在 card.GraphMode 下建，把待排工序行映射到它的 pending 下标（按图
	// 的派工图与迭代贪心只按待排工序取用）。
	pending []uint32
	pos     []int32
	// pairs 是可改资源的待排自制工序（请求按自动派工、候选配对不止一对）的全部候选配对，按 (授权秩, 设备, 人员) 升序；其余为空。
	pairs [][]decode.Pin
	// 确定性候选源的游标：多起点规格与方向无关，全卡共用一个；GraphReady 与精英修补按方向（SolveObjective 原值作下标）
	// 各一个，分别绑定当前解的批次次序与当前解的序号。
	profileNext int
	graphs      [objectiveSlots]graphCursor
	repairs     [objectiveSlots]repairCursor
	chains      [objectiveSlots]criticalChain
	parents     [parentCacheSlots]parentView // 定长环形缓存，复用近期父解的批次事实与阻塞回放
	parentNext  int
}

// objectiveSlots 是按 SolveObjective 原值（1..4）作下标的表长。
const (
	objectiveSlots   = int(wire.SolveObjMinChangeover) + 1
	parentCacheSlots = 8
)

// newOps 为卡 card 建改进算子：base 是配置的构造决策。本卡有工艺图就绪派工图（card.GraphMode：活动分件工艺图或配置启用工艺图搜
// 索）时才有 GraphReady 阶段。
func newOps(card *model.CardEnv, base decode.Decision) ops {
	o := ops{card: *card, base: base}
	req := card.Request()
	o.rule = configuredRule(req.DispatchRule)
	o.pending = card.Pending()
	o.pairs = make([][]decode.Pin, card.OpCount())
	if req.AutoAssign {
		for _, op := range o.pending {
			o.pairs[op] = candidatePairs(op, card.Candidates(int(op)))
		}
	}
	o.starts = o.multiStarts()
	if card.GraphMode() {
		o.pos = make([]int32, card.OpCount())
		for k, op := range o.pending {
			o.pos[op] = int32(k)
		}
		o.flow = o.pendingFlow()
		o.graph = o.buildGraphReady()
	}
	return o
}

// stages 是构造之后的改进阶段顺序：多起点、GraphReady（有图搜索时）、精英修补、迭代贪心。
func (o *ops) stages() []improveStage {
	out := []improveStage{improveProfiles}
	if len(o.graph.ranks) > 0 {
		out = append(out, improveGraphReady)
	}
	return append(out, improveRepair, improveIteratedGreedy)
}

// propose 是阶段 stage、方向 dir 在当前解 cur 上的一代候选，经 g 收集（已规范化、已去重）。多起点、GraphReady 与精英修补的
// 确定性邻域沿各自的游标逐条推进到收满或见底；迭代贪心取本代随机流 r 的有限次扰动，允许欠填。
func (o *ops) propose(stage improveStage, dir wire.SolveObjective, cur *attempt, r *rng, g *gather) {
	switch stage {
	case improveProfiles:
		o.profiles(g)
	case improveGraphReady:
		o.graphReady(dir, cur, g)
	case improveRepair:
		o.repair(dir, cur, g)
	case improveIteratedGreedy:
		o.ruins(dir, cur, r, g)
	}
}

// graphCursor 是一个方向的 GraphReady 游标：档案池按当前解的批次次序 order（BatchSequence，只读共享）逐档推进，next 是池里下一档
// 的下标；当前解的批次次序变了就从池首重来。
type graphCursor struct {
	order []uint32
	next  int
}

// graphReady 是 GraphReady 的一代：方向 dir 的档案池沿游标逐档推进，候选沿用当前解 cur 的批次次序。
func (o *ops) graphReady(dir wire.SolveObjective, cur *attempt, g *gather) {
	gc := &o.graphs[dir]
	if order := decode.BatchSequence(&o.card, &cur.dec); !slices.Equal(gc.order, order) {
		*gc = graphCursor{order: order}
	}
	pool := o.activePool(dir)
	for !g.full() && gc.next < len(pool) {
		o.offer(g, o.graph.proposal(pool[gc.next], gc.order))
		gc.next++
	}
}

// batchFact 是父解里一个批次的完工事实（精英修补与迭代贪心共用）：排他交期、最晚完工（本卡固定安排与本趟排出合并；
// hasFinish 时有意义）与本趟有没有失败工序。
type batchFact struct {
	hasDue, hasFinish, failed bool
	dueUs, finishUs           int64
	last                      int // 本趟最晚完工的结果下标，-1 表示无待排结果
}

// overdue 是批次逾期：有交期、有安排，且最晚完工不早于排他交期（恰在交期上的是拖期为 0 的逾期）。
func (f *batchFact) overdue() bool { return f.hasDue && f.hasFinish && f.finishUs >= f.dueUs }

// tardinessUs 是批次的拖期：逾期时是最晚完工超出排他交期的微秒，否则为 0。
func (f *batchFact) tardinessUs() int64 {
	if !f.overdue() {
		return 0
	}
	return f.finishUs - f.dueUs
}

// batchFacts 是父解 cur 上各批次的完工事实：合并本卡固定安排与 cur 的排出结果求最晚完工，cur 的失败行标出有失败工序的批次。
func (o *ops) batchFacts(cur *attempt) []batchFact {
	req := o.card.Request()
	facts := make([]batchFact, len(req.SolveBatches))
	for b, row := range req.SolveBatches {
		facts[b].last = -1
		facts[b].dueUs, facts[b].hasDue = model.DueExclusive(row.HasDueDay, row.DueDay)
	}
	finish := func(op uint32, endUs int64) {
		f := &facts[req.SolveOps[op].BatchIdx]
		if !f.hasFinish {
			f.hasFinish, f.finishUs = true, endUs
		}
		f.finishUs = max(f.finishUs, endUs)
	}
	for _, s := range o.card.Seeds() {
		finish(s.OpIdx, s.EndUs)
	}
	for i := range cur.out.Results {
		r := &cur.out.Results[i]
		finish(r.OpIdx, r.EndUs)
		f := &facts[req.SolveOps[r.OpIdx].BatchIdx]
		if f.last < 0 || r.EndUs >= cur.out.Results[f.last].EndUs {
			f.last = i
		}
	}
	for _, f := range cur.out.Failures {
		facts[req.SolveOps[f.OpIdx].BatchIdx].failed = true
	}
	return facts
}

// unscheduledUs 是 actualBatchOrder 中尚无排出工序的批次开工键。
const unscheduledUs = 1<<63 - 1

// actualBatchOrder 是父解 cur 的有效批次次序（精英修补与迭代贪心共用）：批次序父解沿用 decode.BatchSequence；SGS 父解把可移动
// 批次按首道已排工序开工升序（未排排在最后，同开工按批次下标升序）投影。
func (o *ops) actualBatchOrder(cur *attempt) []uint32 {
	movable := o.card.MovableBatches()
	if len(movable) < 2 {
		return movable
	}
	if cur.dec.Mode == wire.SolveDispatchBatchOrder {
		return decode.BatchSequence(&o.card, &cur.dec)
	}
	req := o.card.Request()
	firstStart := make([]int64, len(req.SolveBatches))
	for i := range firstStart {
		firstStart[i] = unscheduledUs
	}
	for _, r := range cur.out.Results {
		b := req.SolveOps[r.OpIdx].BatchIdx
		firstStart[b] = min(firstStart[b], r.StartUs)
	}
	order := slices.Clone(movable)
	slices.SortFunc(order, func(a, b uint32) int {
		return cmp.Or(cmp.Compare(firstStart[a], firstStart[b]), cmp.Compare(a, b))
	})
	return order
}

// otherMode 是另一种派工模式。
func otherMode(m wire.SolveDispatchMode) wire.SolveDispatchMode {
	var out wire.SolveDispatchMode
	switch m {
	case wire.SolveDispatchBatchOrder:
		out = wire.SolveDispatchSgs
	case wire.SolveDispatchSgs:
		out = wire.SolveDispatchBatchOrder
	}
	return out
}

// pendingFlow 是工艺图就绪派工图限到本卡待排工序：待排与固定安排之间的边由放行下界 ReleaseUs 体现，不进这张图。只在
// card.GraphMode 下调用。
func (o *ops) pendingFlow() dag {
	succ := make([][]int, len(o.pending))
	for k, row := range o.pending {
		for _, s := range o.card.DispatchSuccs(int(row)) {
			if !o.card.IsSeed(int(s)) {
				succ[k] = append(succ[k], int(o.pos[s]))
			}
		}
	}
	return newDag(succ)
}

// parentView 的方向无关数据由同一提交序号的修补与 IG 共用。换型修补只取批次事实。
type parentView struct {
	seq                     uint32
	facts                   []batchFact
	risky                   bool
	order, positions, picks []int
	blockers                []decode.OpBlocker
	resultAt                []int // Results 下标加一，0 表示未排
	busy                    []int64
}

func (o *ops) parent(cur *attempt) *parentView {
	for i := range o.parents {
		if o.parents[i].facts != nil && o.parents[i].seq == cur.seq {
			return &o.parents[i]
		}
	}
	facts := o.batchFacts(cur)
	risky := slices.ContainsFunc(o.card.MovableBatches(), func(b uint32) bool { return facts[b].overdue() || facts[b].failed })
	slot := &o.parents[o.parentNext]
	o.parentNext = (o.parentNext + 1) % len(o.parents)
	*slot = parentView{seq: cur.seq, facts: facts, risky: risky}
	return slot
}

func (o *ops) critical(dir wire.SolveObjective, cur *attempt) *criticalChain {
	chain := &o.chains[dir]
	if chain.seq == cur.seq && chain.sides != nil {
		return chain
	}
	p := o.parent(cur)
	if p.blockers == nil {
		p.blockers = decode.TraceBlockers(&o.card, cur.dec, &cur.out)
		if o.useOpSpace(cur) {
			p.order = o.dispatchOrder(cur)
			p.picks = o.riskyOps(p.order, p.facts)
			p.positions = make([]int, len(p.order))
			for i, k := range p.order {
				p.positions[k] = i
			}
		}
		p.resultAt = make([]int, o.card.OpCount())
		p.busy = make([]int64, o.card.ResourceCount())
		for s := range o.card.Seeds() {
			for _, occ := range o.card.CardSeedOccupancies(s) {
				p.busy[occ.Machine] += occ.EndUs - occ.StartUs
				p.busy[occ.Operator] += occ.EndUs - occ.StartUs
			}
		}
		for i := range cur.out.Results {
			r := &cur.out.Results[i]
			p.resultAt[r.OpIdx] = i + 1
			if m, w := o.card.ResultResources(*r); m != model.NoResource {
				p.busy[m] += r.EndUs - r.StartUs
				p.busy[w] += r.EndUs - r.StartUs
			}
		}
	}
	*chain = criticalChain{parentView: *p, sides: make([]uint8, o.card.OpCount())}
	chain.trace(&o.card, dir, &cur.out)
	return chain
}
