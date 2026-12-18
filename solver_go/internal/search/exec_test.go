package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// TestDecisionKeyNormalization：去重键编码解码读取的输入。排序策略、权重与批次覆盖只按它们在卡上给出的批次次序进键：显式覆盖与
// 按策略排出同一次序同键，不同策略或权重排出同一次序也同键，次序变了才不同；其余每个字段（派工方式、规则、k 的分子与分母、图优先秩、
// 钉选的工序与资源）都区分决策。卡启用工艺图搜索（图优先秩只出现在 GraphMode 卡上）；钉选取工序 0、2 的真实候选配对（设备 0、1，
// 人员 0、2 的 ResourceID 是 3、5）。各例先核两侧批次次序是否相同，再核键。
func TestDecisionKeyNormalization(t *testing.T) {
	req := fxFlowShop()
	req.GraphSearchEnabled = true
	card := fxCard(t, &req)
	if !card.GraphMode() {
		t.Fatal("启用工艺图搜索的卡应是 GraphMode")
	}
	edit := func(d decode.Decision, f func(*decode.Decision)) decode.Decision {
		d.BatchOrder = slices.Clone(d.BatchOrder)
		d.GraphRanks = slices.Clone(d.GraphRanks)
		d.Pins = slices.Clone(d.Pins)
		f(&d)
		return d
	}
	weighted := func(pw, dw uint16) decode.Decision {
		return decode.Decision{
			Mode: wire.SolveDispatchSgs, Sort: wire.SolveSortWeighted, Rule: wire.SolveRuleAtc, AtcKNum: 2, AtcKDen: 1,
			PriorityWeight: pw, DueWeight: dw,
		}
	}
	base := weighted(300, 160)
	ordered := edit(base, func(d *decode.Decision) { d.BatchOrder = slices.Clone(decode.BatchSequence(&card, &base)) })
	reversed := edit(ordered, func(d *decode.Decision) { slices.Reverse(d.BatchOrder) })
	ruled := func(rule wire.SolveDispatchRule, kNum, kDen uint32) decode.Decision {
		return edit(base, func(d *decode.Decision) { d.Rule, d.AtcKNum, d.AtcKDen = rule, kNum, kDen })
	}
	slack := ruled(wire.SolveRuleSlack, 0, 0)
	ranks := make([]uint32, card.OpCount())
	for i := range ranks {
		ranks[i] = uint32(i)
	}
	ranked := edit(base, func(d *decode.Decision) { d.GraphRanks = ranks })
	pinned := edit(base, func(d *decode.Decision) { d.Pins = []decode.Pin{{Op: 0, Machine: 0, Operator: 3}} })
	for _, p := range []decode.Pin{{Op: 0, Machine: 0, Operator: 3}, {Op: 2, Machine: 0, Operator: 3}, {Op: 0, Machine: 1, Operator: 3},
		{Op: 0, Machine: 0, Operator: 5}} {
		if !slices.Contains(candidatePairs(p.Op, card.Candidates(int(p.Op))), p) {
			t.Fatalf("钉选 %+v 不是夹具的候选配对", p)
		}
	}
	cases := []struct {
		name          string
		a, b          decode.Decision
		sameSeq, same bool
	}{
		{"同一决策", base, edit(base, func(*decode.Decision) {}), true, true},
		{"显式覆盖与按策略排出同一次序", base, ordered, true, true},
		{"覆盖时排序策略与权重不影响次序", ordered, edit(ordered, func(d *decode.Decision) {
			d.Sort, d.PriorityWeight, d.DueWeight = wire.SolveSortFifo, 0, 0
		}), true, true},
		{"不同策略排出同一次序", base, edit(base, func(d *decode.Decision) {
			d.Sort, d.PriorityWeight, d.DueWeight = wire.SolveSortPriority, 0, 0
		}), true, true},
		{"不同优先级权重排出同一次序", base, weighted(44, 160), true, true},
		{"排序策略改变次序", base, edit(base, func(d *decode.Decision) {
			d.Sort, d.PriorityWeight, d.DueWeight = wire.SolveSortDue, 0, 0
		}), false, false},
		{"优先级权重改变次序", base, weighted(1, 160), false, false},
		{"交期权重改变次序", weighted(1, 160), weighted(1, 0), false, false},
		{"覆盖顺序不同", ordered, reversed, false, false},
		{"派工方式不同", slack, edit(slack, func(d *decode.Decision) { d.Mode = wire.SolveDispatchBatchOrder }), true, false},
		{"派工规则不同", slack, ruled(wire.SolveRuleCr, 0, 0), true, false},
		{"k 分子不同", base, ruled(wire.SolveRuleAtc, 4, 1), true, false},
		{"k 分母不同", ruled(wire.SolveRuleAtc, 1, 1), ruled(wire.SolveRuleAtc, 1, 2), true, false},
		{"有无图优先秩", base, ranked, true, false},
		{"图优先秩不同", ranked, edit(ranked, func(d *decode.Decision) { slices.Reverse(d.GraphRanks) }), true, false},
		{"有无钉选", base, pinned, true, false},
		{"钉选工序不同", pinned, edit(pinned, func(d *decode.Decision) { d.Pins[0].Op = 2 }), true, false},
		{"钉选设备不同", pinned, edit(pinned, func(d *decode.Decision) { d.Pins[0].Machine = 1 }), true, false},
		{"钉选人员不同", pinned, edit(pinned, func(d *decode.Decision) { d.Pins[0].Operator = 5 }), true, false},
	}
	for _, c := range cases {
		if got := slices.Equal(decode.BatchSequence(&card, &c.a), decode.BatchSequence(&card, &c.b)); got != c.sameSeq {
			t.Fatalf("%s：批次次序相同=%t，夹具期望 %t", c.name, got, c.sameSeq)
		}
		if got := decisionKey(&card, &c.a) == decisionKey(&card, &c.b); got != c.same {
			t.Fatalf("%s：键相同=%t，期望 %t", c.name, got, c.same)
		}
	}
}

// TestMixedCardKeyIgnoresIdleBatches：批次序只排本卡可移动批次（有待排工序的批次）。卡上批 4 只有一道待料未排工序、不可移动；其余
// 四批同为普通优先级、交期依次 09-09 起每批晚一天。按优先级排序与按交期排序对可移动批次给出同一次序，二者只在批 4 若参与排序时
// 的位置上不同（批 4 特急、交期最晚：按优先级会排首位，按交期会排末位）。于是两个决策同键：收集时后一个计同决策复用；GraphReady
// 游标绑定的批次次序也相同，当前解在两者间切换时游标接着推进，不从池首重来；可移动批次次序真变了才重来。
func TestMixedCardKeyIgnoresIdleBatches(t *testing.T) {
	req := scenarioRequest(4, 2)
	req.GraphSearchEnabled = true
	for b := range req.SolveBatches {
		req.SolveBatches[b].Priority, req.SolveBatches[b].DueDay = wire.SolvePriorityNormal, day0+int32(b)
	}
	n := uint32(len(req.SolveOps))
	req.SolveBatches = append(req.SolveBatches, wire.SolveBatchRow{
		Priority: wire.SolvePriorityCritical, HasDueDay: true, DueDay: day0 + 9, BaseUs: dayBase + 8*hourUs,
	})
	req.SolveOps = append(req.SolveOps, wire.SolveOpRow{
		BatchIdx: 4, OpID: int64(10 * (n + 1)), Seq: 1, RefRank: n, OrderRank: n, Role: wire.SolveOpInactive, HasWorkType: true,
	})
	card := fxCard(t, &req)
	byPriority := decode.Decision{Mode: wire.SolveDispatchSgs, Sort: wire.SolveSortPriority, Rule: wire.SolveRuleSlack}
	byDue := byPriority
	byDue.Sort = wire.SolveSortDue
	movable := []uint32{0, 1, 2, 3}
	if !slices.Equal(card.MovableBatches(), movable) || !slices.Equal(decode.BatchSequence(&card, &byPriority), movable) ||
		!slices.Equal(decode.BatchSequence(&card, &byDue), movable) {
		t.Fatalf("可移动批次 %v，按优先级次序 %v、按交期次序 %v，期望都是 %v", card.MovableBatches(),
			decode.BatchSequence(&card, &byPriority), decode.BatchSequence(&card, &byDue), movable)
	}
	if decisionKey(&card, &byPriority) != decisionKey(&card, &byDue) {
		t.Fatal("只在空批位置上不同的两个排序策略应同键")
	}
	o := newOps(&card, byPriority)
	g := gather{seen: map[string]bool{}, n: 2}
	o.offer(&g, proposal{dec: byPriority})
	o.offer(&g, proposal{dec: byDue})
	if len(g.props) != 1 || g.reused != 1 {
		t.Fatalf("同键的第二个决策应计复用：收 %d 个、复用 %d 次", len(g.props), g.reused)
	}
	dir := wire.SolveObjMinOverdue
	step := func(dec decode.Decision) int {
		cur := attempt{dec: dec}
		o.graphReady(dir, &cur, &gather{seen: map[string]bool{}, n: 1})
		return o.graphs[dir].next
	}
	reversed := orderDecision(3, 2, 1, 0)
	if got := []int{step(byPriority), step(byDue), step(byPriority), step(reversed)}; !slices.Equal(got, []int{1, 2, 3, 1}) {
		t.Fatalf("GraphReady 游标依次停在 %v，期望同一批次次序接着推进、次序变了从池首重来 [1 2 3 1]", got)
	}
}

// TestGatherCountsReuse：收集按卡上的有效决策认同一决策。VNS 在构造解上换规则的候选带显式批次次序，与多起点里同规则、按策略排序的
// 规格同键，多起点解码过就全部计同决策复用、不占槽，余下的槽由扰动补；本代重复的只收第一个；收下的决策登记进去重表，下一代再来算
// 复用。
func TestGatherCountsReuse(t *testing.T) {
	req := fxFlowShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	seen := fxSeen(&card, base)
	var reused uint32
	cur := fxAttempt(&card, base, 1)
	starts := fxPropose(&o, seen, &reused, improveProfiles, wire.SolveObjMinOverdue, &cur, 0, len(o.starts))
	if reused != 1 || !slices.EqualFunc(proposalDecisions(starts), o.starts[1:], sameDecision) {
		t.Fatalf("多起点首条就是构造决策：得 %d 个新决策、复用 %d 次", len(starts), reused)
	}
	swaps := len(rulePool) - 1
	shakes := fxPropose(&o, seen, &reused, improveVns, wire.SolveObjMinOverdue, &cur, 1, swaps)
	if reused < uint32(1+swaps) || len(shakes)+int(reused) != 1+2*swaps ||
		slices.ContainsFunc(shakes, func(p proposal) bool { return p.dec.Rule != base.Rule }) {
		t.Fatalf("构造解上的换规则候选应全部命中多起点历史、余下的槽由扰动补：%d 个新决策、复用 %d 次", len(shakes), reused)
	}
	moved := withRule(base, ruleSpec{rule: wire.SolveRuleSlack})
	moved.Mode, moved.BatchOrder = wire.SolveDispatchBatchOrder, slices.Clone(decode.BatchSequence(&card, &base))
	slices.Reverse(moved.BatchOrder)
	g := gather{seen: seen, n: 2}
	for _, d := range []decode.Decision{moved, moved, base, o.starts[1]} {
		o.offer(&g, proposal{dec: d})
	}
	if len(g.props) != 1 || g.full() || g.reused != 3 {
		t.Fatalf("本代重复与历史决策都应计复用：收 %d 个、复用 %d 次", len(g.props), g.reused)
	}
	next := gather{seen: seen, n: 1}
	o.offer(&next, proposal{dec: moved})
	if len(next.props) != 0 || next.reused != 1 {
		t.Fatalf("上一代收下的决策下一代应算复用：收 %d 个、复用 %d 次", len(next.props), next.reused)
	}
}

// proposalDecisions 是候选的决策表。
func proposalDecisions(ps []proposal) []decode.Decision {
	out := make([]decode.Decision, len(ps))
	for i, p := range ps {
		out[i] = p.dec
	}
	return out
}

// TestDirectionTallyAndSettle：一代的槽数是并发槽数与剩余配额取小；严格改进清零两个无改进计数；一代提交后配额用完先于无改进
// 早停，连续 patience 次无改进停于无改进，本阶段连续 patience/2 次无改进让位。
func TestDirectionTallyAndSettle(t *testing.T) {
	ds := dirSearch{quota: 10, used: 3, idle: 5, idleStage: 1}
	ds.tally(false)
	if ds.used != 4 || ds.visit != 1 || ds.idle != 6 || ds.idleStage != 2 || ds.gained {
		t.Fatalf("无改进计数不对: %+v", ds)
	}
	ds.tally(true)
	if ds.used != 5 || ds.visit != 2 || ds.idle != 0 || ds.idleStage != 0 || !ds.gained {
		t.Fatalf("严格改进计数不对: %+v", ds)
	}
	for _, c := range []struct {
		quota, used uint32
		want        int
	}{{100, 3, genSlots}, {19, 3, genSlots}, {18, 3, 15}, {10, 9, 1}} {
		if got := (&dirSearch{quota: c.quota, used: c.used}).slots(); got != c.want {
			t.Fatalf("配额 %d 已用 %d：一代 %d 个槽，期望 %d", c.quota, c.used, got, c.want)
		}
	}
	cases := []struct {
		name                   string
		used, idle, idleStage  uint32
		yield, done, stagnated bool
	}{
		{"配额用完", 10, 8, 4, false, true, false},
		{"连续无改进到早停", 9, 8, 0, false, true, true},
		{"差一次早停、本阶段到让位", 9, 7, 4, true, false, false},
		{"本阶段差一次让位", 9, 7, 3, false, false, false},
	}
	for _, c := range cases {
		ds := dirSearch{quota: 10, used: c.used, idle: c.idle, idleStage: c.idleStage}
		if yield := ds.settle(8); yield != c.yield || ds.done != c.done || ds.stagnated != c.stagnated {
			t.Fatalf("%s：让位 %t 结束 %t 停滞 %t", c.name, yield, ds.done, ds.stagnated)
		}
	}
	paused := []struct {
		d                 int
		stagnated, gained bool
		want              bool
	}{{0, true, false, false}, {1, true, false, true}, {2, true, true, false}, {2, false, false, false}}
	for _, c := range paused {
		ds := dirSearch{stagnated: c.stagnated, gained: c.gained}
		if ds.paused(c.d) != c.want {
			t.Fatalf("方向 %d 停滞 %t 改进过 %t：暂停应为 %t", c.d, c.stagnated, c.gained, c.want)
		}
	}
}

// TestYieldCyclesStagesFromIncumbent：让位按阶段顺序循环，进入阶段时当前解取档案里本方向的选中条目、本阶段计数清零；连续一整轮
// 阶段都没发出解码时方向结束；档案为空时保留原当前解。解码是 completableShop 的两个完整解。
func TestYieldCyclesStagesFromIncumbent(t *testing.T) {
	s, r := chassisSolver(t, completableShop())
	x := explorer{stages: []improveStage{improveVns, improveIteratedGreedy, improveRepair}}
	construct := decodeOrder(&s, &r, 2, 1, 0, 4, 3).found
	x.dirs[0] = dirSearch{cur: construct, stage: 2, visit: 3, idleStage: 5}
	x.enter(0)
	if x.dirs[0].cur.a.seq != construct.a.seq || x.dirs[0].visit != 0 || x.dirs[0].idleStage != 0 {
		t.Fatalf("档案为空时进入阶段应保留当前解并清零计数: %+v", x.dirs[0])
	}
	best := decodeOrder(&s, &r, 2, 0, 3, 1, 4).found
	x.ar.add(&best)
	x.dirs[0].visit, x.dirs[0].dry = 4, 2
	x.yield(0)
	ds := &x.dirs[0]
	if ds.stage != 0 || ds.cur.a.seq != best.a.seq || ds.dry != 0 || ds.visit != 0 || ds.done {
		t.Fatalf("让位后应回到第一阶段并从在任最优出发: %+v", *ds)
	}
	for k := 1; k <= 2; k++ {
		x.yield(0)
		if ds.dry != k || ds.stage != k || ds.done {
			t.Fatalf("第 %d 次空让位: %+v", k, *ds)
		}
	}
	x.yield(0)
	if !ds.done || ds.stage != 2 {
		t.Fatalf("连续一整轮空让位应结束方向: %+v", *ds)
	}
}

// TestPickDirection：卡内档案没有完整解时只有主方向（只有不完整解也一样）；有完整解后在未结束的方向里取 已用/配额 最小者，平局取
// 目标序在前者；全结束时没有方向。解码是 completableShop 的一个不完整解与一个完整解。
func TestPickDirection(t *testing.T) {
	s, r := chassisSolver(t, completableShop())
	set := func(x *explorer, used [dirCount]uint32, done [dirCount]bool) {
		for d := range dirCount {
			x.dirs[d] = dirSearch{quota: [dirCount]uint32{60, 20, 20}[d], used: used[d], done: done[d]}
		}
	}
	var x explorer
	part := decodeOrder(&s, &r, 3, 2, 4, 1, 0).found
	x.ar.add(&part)
	set(&x, [dirCount]uint32{3, 0, 0}, [dirCount]bool{})
	if d, ok := x.pick(); !ok || d != 0 {
		t.Fatalf("没有完整解时应只走主方向，选了 %d %t", d, ok)
	}
	set(&x, [dirCount]uint32{3, 0, 0}, [dirCount]bool{true})
	if _, ok := x.pick(); ok {
		t.Fatalf("主方向结束且没有完整解时不应再有方向")
	}
	full := decodeOrder(&s, &r, 2, 1, 0, 4, 3).found
	if part.a.out.Scope.IsComplete || !full.a.out.Scope.IsComplete {
		t.Fatal("completableShop 的两个次序应一个排不完、一个排完")
	}
	x.ar.add(&full)
	cases := []struct {
		used [dirCount]uint32
		done [dirCount]bool
		want int
		ok   bool
	}{
		{[dirCount]uint32{3, 0, 0}, [dirCount]bool{}, 1, true},
		{[dirCount]uint32{10, 4, 3}, [dirCount]bool{}, 2, true},
		{[dirCount]uint32{6, 2, 2}, [dirCount]bool{}, 0, true},
		{[dirCount]uint32{9, 2, 2}, [dirCount]bool{}, 1, true},
		{[dirCount]uint32{6, 2, 1}, [dirCount]bool{false, false, true}, 0, true},
		{[dirCount]uint32{6, 2, 1}, [dirCount]bool{true, true, true}, 0, false},
	}
	for _, c := range cases {
		set(&x, c.used, c.done)
		if d, ok := x.pick(); d != c.want || ok != c.ok {
			t.Fatalf("已用 %v 结束 %v：选了 %d %t，期望 %d %t", c.used, c.done, d, ok, c.want, c.ok)
		}
	}
}

// TestStopReasonAndTemperature：配额全部用完是预算用尽，否则有方向停于无改进是停滞，其余是搜索穷尽；退火温度是剩余配额占比的 Q32。
// 状态取标准档的真实可达组合：配额 (252, 84, 84) 都不少于早停阈值 64，停于无改进的方向恰用掉阈值次（配额未用完）。
func TestStopReasonAndTemperature(t *testing.T) {
	dp := depthOf(wire.SolveDepthStandard)
	q := quotas(dp.budget)
	cases := []struct {
		used      [dirCount]uint32
		stagnated [dirCount]bool
		want      wire.SolveStopReason
	}{
		{q, [dirCount]bool{}, wire.SolveStopBudgetExhausted},
		{[dirCount]uint32{q[0], q[1], dp.patience}, [dirCount]bool{false, false, true}, wire.SolveStopStagnated},
		{[dirCount]uint32{q[0] - 1, q[1], q[2]}, [dirCount]bool{}, wire.SolveStopSearchExhausted},
		{[dirCount]uint32{q[0], dp.patience, q[2]}, [dirCount]bool{false, true, false}, wire.SolveStopStagnated},
	}
	for _, c := range cases {
		var x explorer
		for d := range dirCount {
			x.dirs[d] = dirSearch{quota: q[d], used: c.used[d], stagnated: c.stagnated[d]}
		}
		if got := x.stopReason(); got != c.want {
			t.Fatalf("已用 %v 停滞 %v：停止原因 %d，期望 %d", c.used, c.stagnated, got, c.want)
		}
	}
	for _, c := range []struct {
		quota, used uint32
		want        uint64
	}{{100, 0, 1 << 32}, {100, 50, 1 << 31}, {61, 60, (1 << 32) / 61}} {
		if got := temperature(c.quota, c.used); got != c.want {
			t.Fatalf("配额 %d 已用 %d 的温度 %d，期望 %d", c.quota, c.used, got, c.want)
		}
	}
}

// TestImproveZeroPendingShortCircuits：本卡没有待排工序（全是硬底种子）时 improve 只做一次配置构造就以搜索穷尽结束：预算照档位记账，
// 主方向已搜、用 1 次，两个辅方向不适用、用 0 次，没有同决策复用；与既无待排也无种子的空方案（不解码、预算归 0）不同。
func TestImproveZeroPendingShortCircuits(t *testing.T) {
	shop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday+1)}
	for k := range 2 {
		op := fxInternal(0, int64(10+k), int64(k+1), 1, 0)
		op.Role = wire.SolveOpHardSeed
		req.SolveOps = append(req.SolveOps, op)
		req.SolveSeeds = append(req.SolveSeeds, wire.SolveSeedRow{OpIdx: uint32(k), Kind: wire.SolveSeedPinned, HasMachine: true,
			HasOperator: true, StartUs: fxAt(fxMonday, 8+int64(k)), EndUs: fxAt(fxMonday, 9+int64(k))})
	}
	fxFinalize(&req, fxChain(&req))
	for _, tier := range []wire.SolveDepthTier{wire.SolveDepthFast, wire.SolveDepthDeep} {
		req.SearchDepthTier = tier
		resp, _ := solveRun(t, req)
		q := quotas(depthOf(tier).budget)
		if resp.ProcBudgetDecodes != depthOf(tier).budget || resp.ProcConsumedDecodes != 1 || resp.ProcReusedDecodes != 0 ||
			resp.ProcStopReason != wire.SolveStopSearchExhausted {
			t.Fatalf("档 %d：预算 %d 解码 %d 复用 %d 停止 %d", tier, resp.ProcBudgetDecodes, resp.ProcConsumedDecodes,
				resp.ProcReusedDecodes, resp.ProcStopReason)
		}
		want := []struct {
			status        wire.SolveDirStatus
			allot, consum uint32
		}{{wire.SolveDirSearched, q[0], 1}, {wire.SolveDirNotApplicable, q[1], 0}, {wire.SolveDirNotApplicable, q[2], 0}}
		if len(resp.ProcDirections) != len(want) {
			t.Fatalf("档 %d：方向行 %d 行，期望 %d", tier, len(resp.ProcDirections), len(want))
		}
		for d, row := range resp.ProcDirections {
			if row.Status != want[d].status || row.AllottedDecodes != want[d].allot || row.ConsumedDecodes != want[d].consum {
				t.Fatalf("档 %d 方向 %d：%+v", tier, d, row)
			}
		}
		if len(resp.SolveCards) != 1 || resp.SolveCards[0].PubStatus != wire.SolvePubValid || resp.SolveCards[0].OriginStage != wire.SolveStageConstruct {
			t.Fatalf("档 %d：应是一张来自构造的有效卡：%+v", tier, resp.SolveCards)
		}
	}
}

// TestImproveExhaustsSmallSpace：候选空间小到被去重表全部覆盖时（一台设备、一名人员、两个单工序批次：批次次序只有两种、没有可改的
// 资源），各方向在有限步内空转完一整轮阶段就结束，停于搜索穷尽：解码远少于预算，确定性源与随机扰动撞去重表都计复用。
func TestImproveExhaustsSmallSpace(t *testing.T) {
	shop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday+1), fxBatch(wire.SolvePriorityUrgent, fxMonday+2)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, 2*fxHour), fxInternal(1, 20, 1, 1, 3*fxHour)}
	fxFinalize(&req, nil)
	for _, tier := range []wire.SolveDepthTier{wire.SolveDepthFast, wire.SolveDepthDeep} {
		req.SearchDepthTier = tier
		resp, _ := solveRun(t, req)
		if resp.ProcStopReason != wire.SolveStopSearchExhausted || resp.ProcConsumedDecodes*4 > resp.ProcBudgetDecodes ||
			resp.ProcReusedDecodes == 0 {
			t.Fatalf("档 %d：停止 %d、解码 %d/%d、复用 %d，应在远少于预算时停于搜索穷尽", tier, resp.ProcStopReason,
				resp.ProcConsumedDecodes, resp.ProcBudgetDecodes, resp.ProcReusedDecodes)
		}
	}
}

// TestImproveIdenticalAcrossProcs：三个算子车间（含 GraphReady、按图迭代贪心与精英修补的资源替换）上 improve 的结果体与进度帧与
// GOMAXPROCS 无关（1/2/8/16 逐字节相同）。
func TestImproveIdenticalAcrossProcs(t *testing.T) {
	for k, mk := range []func() wire.SolveRequest{fxFlowShop, fxPieceShop, fxCapShop} {
		req := mk()
		req.SearchDepthTier = wire.SolveDepthStandard
		sameAcrossProcs(t, [...]string{"流水车间", "分件车间", "剩余产能车间"}[k], req)
	}
}

// TestFastProfilesReachEveryStart：多起点规格全卡只走一遍、页里撞去重表的不占槽。13 个单工序批次的快速档上，27 条规格除构造决策外都
// 解码一次（先到的两个辅方向把它们分完），其中批次序 + 交期策略（makespan 28h）优于构造解（29h），成为推荐卡。
func TestFastProfilesReachEveryStart(t *testing.T) {
	req := scenarioRequest(13, 1)
	req.AlgoMode = wire.SolveAlgoImprove
	resp, _ := solveRun(t, req)
	frame, _, _ := model.AdmitFrame(&req)
	card := frame.Card(model.CardSpec{})
	starts := len(newOps(&card, fxConfigured(&card)).starts)
	profiles := uint32(0)
	for _, st := range resp.ProcStages {
		if st.Stage == wire.SolveStageProfiles {
			profiles += st.Decodes
		}
	}
	if !resp.HasSelectedCard {
		t.Fatal("快速档多起点应有推荐卡")
	}
	best := resp.SolveCards[resp.SelectedCardIdx]
	if starts != 27 || profiles != uint32(starts-1) {
		t.Fatalf("多起点规格 %d 条，解码 %d 次，应为构造之外的每条各一次", starts, profiles)
	}
	if best.DispatchMode != wire.SolveDispatchBatchOrder || best.SortStrategy != wire.SolveSortDue ||
		best.OriginStage != wire.SolveStageProfiles || best.MakespanUs != 28*hourUs || best.OverdueCount != 0 {
		t.Fatalf("推荐卡应是批次序 + 交期策略的多起点解（makespan 28h）：%+v", best)
	}
}
