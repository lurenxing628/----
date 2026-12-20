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

// TestGatherCountsReuse：收集按卡上的有效决策认同一决策。多起点首条与构造同键计复用；修补候选命中历史或本代重复只收首条；
// 收下的决策登记进去重表，下一代再来算复用。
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
	rep1 := fxPropose(&o, seen, &reused, improveRepair, wire.SolveObjMinOverdue, &cur, 1, 4)
	if len(rep1) == 0 {
		t.Fatalf("修补应产出新鲜候选")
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

// TestDirectionTallyReserveAndAdvance：验证计数 tally、首访预留 firstVisitReserve、阶段推进 advanceStage 与暂停判定 paused。
func TestDirectionTallyReserveAndAdvance(t *testing.T) {
	ds := dirSearch{quota: 10, used: 3, idle: 5, idleStage: 1}
	ds.tally(false, false)
	if ds.used != 4 || ds.idle != 6 || ds.idleStage != 2 || ds.gained {
		t.Fatalf("无改进计数不对: %+v", ds)
	}
	ds.tally(true, false)
	if ds.used != 5 || ds.idle != 0 || ds.idleStage != 0 || ds.gained {
		t.Fatalf("覆盖升层应清零两个停滞计数，保留严格改进标记: %+v", ds)
	}
	ds.tally(false, false)
	ds.tally(true, true)
	if ds.used != 7 || ds.idle != 0 || ds.idleStage != 0 || !ds.gained {
		t.Fatalf("严格改进计数不对: %+v", ds)
	}
	resvCases := []struct {
		stage     improveStage
		hasGraph  bool
		igVisited bool
		want      uint32
	}{
		{improveProfiles, true, false, 16},
		{improveProfiles, false, false, 12},
		{improveGraphReady, true, false, 12},
		{improveRepair, true, false, 8},
		{improveRepair, false, false, 8},
		{improveIteratedGreedy, true, false, 0},
		{improveRepair, true, true, 0},
		{improveRepair, false, true, 0},
		{improveIteratedGreedy, true, true, 0},
		{improveIteratedGreedy, false, true, 0},
	}
	for _, c := range resvCases {
		if got := firstVisitReserve(c.stage, c.hasGraph, c.igVisited); got != c.want {
			t.Fatalf("firstVisitReserve(%d, hasGraph=%t, igVisited=%t) = %d，应为 %d", c.stage, c.hasGraph, c.igVisited, got, c.want)
		}
	}
	// 四阶段推进：Profiles -> GraphReady -> Repair <-> IteratedGreedy，每次推进清零 idleStage。
	ds = dirSearch{stage: 0, idleStage: 5}
	ds.advanceStage(improveProfiles, 2, 3)
	if ds.stage != 1 || ds.idleStage != 0 {
		t.Fatalf("Profiles 推进后 %+v，应为 stage=1 idleStage=0", ds)
	}
	ds.idleStage = 4
	ds.advanceStage(improveGraphReady, 2, 3)
	if ds.stage != 2 || ds.idleStage != 0 {
		t.Fatalf("GraphReady 推进后 %+v，应为 stage=2 idleStage=0", ds)
	}
	ds.advanceStage(improveRepair, 2, 3)
	if ds.stage != 3 {
		t.Fatalf("Repair 推进后 stage=%d，应为 3", ds.stage)
	}
	ds.advanceStage(improveIteratedGreedy, 2, 3)
	if ds.stage != 2 {
		t.Fatalf("IG 推进后 stage=%d，应为 2", ds.stage)
	}
	paused := []struct {
		d                 int
		stagnated, gained bool
		want              bool
	}{{0, true, false, false}, {1, true, false, true}, {2, true, true, false}, {2, false, false, false}}
	for _, c := range paused {
		d2 := dirSearch{stagnated: c.stagnated, gained: c.gained}
		if d2.paused(c.d) != c.want {
			t.Fatalf("方向 %d 停滞 %t 改进过 %t：暂停应为 %t", c.d, c.stagnated, c.gained, c.want)
		}
	}
}

func TestIGCoverageRefreshesPatienceWithoutGain(t *testing.T) {
	// 两批都只能上机台 1，一天只够排其中一批。IG 交换批次后已排工序从 1 道增至 2 道。
	req := twoMachineShop(1, []chassisBatch{
		{wire.SolvePriorityNormal, 0, false, []chassisOp{{1, 8}}},
		{wire.SolvePriorityNormal, 0, false, []chassisOp{{1, 4}, {1, 4}}},
	})
	req.AlgoMode, req.DispatchMode = wire.SolveAlgoImprove, wire.SolveDispatchBatchOrder
	s, r := chassisSolver(t, req)
	card := &r.cards[0]
	base := orderDecision(0, 1)
	dp := depthOf(req.SearchDepthTier)
	x := explorer{seen: fxSeen(card, base), pool: workspaces(card), o: newOps(card, base), patience: dp.patience}
	x.stages = x.o.stages()
	x.base = x.construct(&s, card, &x.pool[0], base)
	ds := &x.dirs[0]
	*ds = dirSearch{
		quota:       quotas(dp.budget)[0],
		used:        1,
		stage:       slices.Index(x.stages, improveIteratedGreedy),
		idle:        3,
		idleStage:   3,
		igGen:       1,
		igCur:       x.base,
		igAnchorSeq: x.base.a.seq,
		igIdleSince: 3,
	}
	s.generation(card, &x, 0)
	best := x.ar.best[0].a
	if !slices.Equal(x.base.a.out.Scope.ScheduledOps, []uint32{0}) || !slices.Equal(best.out.Scope.ScheduledOps, []uint32{1, 2}) {
		t.Fatalf("期望覆盖升层，实际 %v → %v", x.base.a.out.Scope.ScheduledOps, best.out.Scope.ScheduledOps)
	}
	if ds.igCur.a.seq != best.seq || ds.igAnchorSeq != best.seq || ds.igIdleSince != 0 || ds.idle != 0 || ds.idleStage != 0 || ds.gained {
		t.Fatalf("升层未正确重锚或刷新耐心：anchor=%d cur=%d best=%d igIdle=%d idle=%d stageIdle=%d gained=%t",
			ds.igAnchorSeq, ds.igCur.a.seq, best.seq, ds.igIdleSince, ds.idle, ds.idleStage, ds.gained)
	}
	rows := s.led.dirs[0].stages
	if len(rows) != 2 || rows[1].Stage != wire.SolveStageIteratedGreedy || rows[1].Decodes != 1 || rows[1].Improvements != 0 {
		t.Fatalf("IG 覆盖升层只计 1 次解码、0 次严格改进，实际 %+v", rows)
	}
}

// TestNeverEmitsVnsStage：新求解的 4 处阶段输出（OriginStage、ProcStages、ProcPoints、SolveProgress.Stage）永不出现历史阶段码
// SolveStageVns = 8。
func TestNeverEmitsVnsStage(t *testing.T) {
	shops := []struct {
		name string
		mk   func() wire.SolveRequest
	}{
		{"流水车间", fxFlowShop},
		{"分件车间", fxPieceShop},
		{"剩余产能车间", fxCapShop},
		{"混合流水车间", fxMixedFlowShop},
		{"混合剩余产能车间", fxMixedCapShop},
		{"可完整车间", completableShop},
	}
	totalCards, totalStages, totalPoints, totalProgress := 0, 0, 0, 0
	for _, sh := range shops {
		for _, tier := range []wire.SolveDepthTier{wire.SolveDepthFast, wire.SolveDepthStandard} {
			req := sh.mk()
			req.AlgoMode = wire.SolveAlgoImprove
			req.SearchDepthTier = tier
			resp, frames := solveRun(t, req)
			totalCards += len(resp.SolveCards)
			totalStages += len(resp.ProcStages)
			totalPoints += len(resp.ProcPoints)
			totalProgress += len(frames)
			for i, c := range resp.SolveCards {
				if c.OriginStage == wire.SolveStageVns {
					t.Fatalf("%s 档 %d 卡 %d OriginStage 出现已退役的 SolveStageVns", sh.name, tier, i)
				}
			}
			for i, st := range resp.ProcStages {
				if st.Stage == wire.SolveStageVns {
					t.Fatalf("%s 档 %d ProcStages[%d] 出现已退役的 SolveStageVns", sh.name, tier, i)
				}
			}
			for i, pt := range resp.ProcPoints {
				if pt.Stage == wire.SolveStageVns {
					t.Fatalf("%s 档 %d ProcPoints[%d] 出现已退役的 SolveStageVns", sh.name, tier, i)
				}
			}
			for i, fr := range frames {
				if fr.Stage == wire.SolveStageVns {
					t.Fatalf("%s 档 %d SolveProgress[%d] 出现已退役的 SolveStageVns", sh.name, tier, i)
				}
			}
		}
	}
	if totalCards == 0 || totalStages == 0 || totalPoints == 0 || totalProgress == 0 {
		t.Fatalf("四处输出均应非空以防空跑假绿：cards=%d stages=%d points=%d progress=%d", totalCards, totalStages, totalPoints, totalProgress)
	}
}

// TestFirstVisitReserveReachesRepairAndIGOnFastAux：fast 档辅方向仅 20 槽时，首访预留保证有图/无图车间的辅方向均能首访
// Repair 与 IteratedGreedy，且 rem == resv 时直接推进不污染 dry。
func TestFirstVisitReserveReachesRepairAndIGOnFastAux(t *testing.T) {
	graphFlow := fxFlowShop()
	graphFlow.GraphSearchEnabled = true
	for _, c := range []struct {
		name string
		req  wire.SolveRequest
	}{{"无图流水车间", fxFlowShop()}, {"有图流水车间", graphFlow}} {
		c.req.AlgoMode = wire.SolveAlgoImprove
		c.req.SearchDepthTier = wire.SolveDepthFast
		resp, _ := solveRun(t, c.req)
		stages := resp.ProcStages
		for d, row := range resp.ProcDirections {
			dirStages := stages[:row.StageCount]
			stages = stages[row.StageCount:]
			if d == 0 {
				continue
			}
			hasRepair, hasIG := false, false
			for _, st := range dirStages {
				if st.Stage == wire.SolveStageRepair && st.Decodes > 0 {
					hasRepair = true
				}
				if st.Stage == wire.SolveStageIteratedGreedy && st.Decodes > 0 {
					hasIG = true
				}
			}
			if !hasRepair || !hasIG {
				t.Fatalf("%s fast 档辅方向 %d（配额 %d、消耗 %d）未同时首访 Repair 与 IG：%+v", c.name, d, row.AllottedDecodes, row.ConsumedDecodes, dirStages)
			}
		}
	}

	// 直接验证生产可达的 rem == resv 边界（无图 Profiles 配额 20 已用 8，rem=12 == resv=12）：直接推进到 Repair，不污染 dry。
	req := fxFlowShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	frame, _, _ := model.AdmitFrame(&req)
	s := newSolver(frame, func(wire.SolveProgress) {})
	x := explorer{seen: map[string]bool{decisionKey(&card, &base): true}, pool: workspaces(&card), o: newOps(&card, base), patience: 32}
	x.stages = x.o.stages()
	x.base = x.construct(&s, &card, &x.pool[0], base)
	repIdx := slices.Index(x.stages, improveRepair)
	x.dirs[1] = dirSearch{quota: 20, used: 8, stage: 0}
	s.generation(&card, &x, 1)
	if x.dirs[1].stage != repIdx || x.dirs[1].dry != 0 || x.dirs[1].used != 8 {
		t.Fatalf("Profiles 命中 rem==resv(12) 应直接推进到 Repair 且不污染 dry：%+v", x.dirs[1])
	}
}

// TestFirstIGEmptyBatchStagnates：3 批 3 工序午夜截止窗口场景（fast + BatchOrder + GraphSearchEnabled，日班 8h + 午夜边界 day0+1 00:00）：
// 单日 8h 班表使 3×3h 工序无法完整排完（仅主方向搜索），主方向在进入首次 IG 前累计无改进已达 patience=32，且全部 3!=6 种批次序已在
// Profiles 解码进 seen 导致首次 IG 为空批；统一终止判定必须按停滞结束（SolveStopStagnated），不得被 dry>=2 吞成 SolveStopSearchExhausted。
func TestFirstIGEmptyBatchStagnates(t *testing.T) {
	req := scenarioRequest(3, 3)
	req.AlgoMode = wire.SolveAlgoImprove
	req.SearchDepthTier = wire.SolveDepthFast
	req.DispatchMode = wire.SolveDispatchBatchOrder
	req.GraphSearchEnabled = true
	req.Objective = wire.SolveObjMinChangeover
	req.CalPeriods = []wire.CalPeriodRow{{LowMin: 480, HighMin: 960}}
	req.WindowEndExclUs = dayBase + dayUs
	prios := [3]wire.SolvePriority{wire.SolvePriority(1), wire.SolvePriority(2), wire.SolvePriority(0)}
	dues := [3]int32{1, 0, 2}
	for b := range 3 {
		req.SolveBatches[b].Priority = prios[b]
		req.SolveBatches[b].DueDay = day0 + dues[b]
	}
	for i := range req.SolveOps {
		req.SolveOps[i].WorkUs = 3 * hourUs
	}
	resp, _ := solveRun(t, req)
	if resp.ProcStopReason != wire.SolveStopStagnated {
		t.Fatalf("首次 IG 空批且累计无改进已达阈值时应停于 SolveStopStagnated(%d)，实际 %d\n dirs=%+v\n stages=%+v",
			wire.SolveStopStagnated, resp.ProcStopReason, resp.ProcDirections, resp.ProcStages)
	}
	for _, st := range resp.ProcStages {
		if st.Stage == wire.SolveStageIteratedGreedy {
			t.Fatalf("夹具期望首次 IG 为空批（0 解码），实际 %+v", st)
		}
	}
	if resp.ProcDirections[0].ConsumedDecodes < depthOf(wire.SolveDepthFast).patience {
		t.Fatalf("主方向应已消耗至少 patience 次解码：%+v", resp.ProcDirections[0])
	}
}

// TestCrossDirectionGainDoesNotPollutePausedNoGain：经真实多代 s.generation() 驱动验证：
// 1) 同锚点下 IG 跨代沿持久退火轨迹 parent=ds.igCur 推进（若改回 parent=e 则下代实际解码的批次序对不上）；
// 2) standard 档（patience=64）自然推进至 igIdleSince >= 32（patience/2）后，下次进 IG 必重锚回档案最优解（清零 igIdleSince 并从 e 派生）；
// 3) 生产 igRngs 的 igAcceptSalt 真实改变退火接受判定结果（取消 igAcceptSalt 必导致零差异失败）；
// 4) 他方向改善辅方向档案时只刷新 x.ar、不改辅方向 idle/gained，辅方向下次进 IG 按 ar.seq != igAnchorSeq 自然重锚，且无自身改善至停滞触发 PausedNoGain。
func TestCrossDirectionGainDoesNotPollutePausedNoGain(t *testing.T) {
	// 1. 生产 igRngs 的 igAcceptSalt 在真实退火接受判定上产生可观测差异（取消盐值则 prop==acc 零差异必红）。
	flowReq := fxFlowShop()
	flowCard := fxCard(t, &flowReq)
	flowOps := newOps(&flowCard, fxConfigured(&flowCard))
	curSc := annealScore(0, 1, 0)
	worseSc := annealScore(0, 2, 0)
	midTemp := temperature(84, 20)
	verdictDiffs := 0
	for gen := range uint32(64) {
		prop, acc := igRngs(wire.SolveObjMinOverdue, gen)
		if flowOps.anneal(wire.SolveObjMinOverdue, worseSc, curSc, &prop, midTemp) !=
			flowOps.anneal(wire.SolveObjMinOverdue, worseSc, curSc, &acc, midTemp) {
			verdictDiffs++
		}
	}
	if verdictDiffs == 0 {
		t.Fatal("生产 igRngs 的提案流与接受流在真实退火判定上必须存在差异（igAcceptSalt 生效）")
	}

	// 2. 8 批单工种无超期车间（standard 档 patience=64、辅方向配额 84），真实 s.generation() 驱动。
	normal := wire.SolvePriorityNormal
	req := chassisRequest([]chassisBatch{
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
	})
	withResources(&req, [][]uint32{{0}}, 1, [][2]uint32{{0, 0}})
	req.WindowEndExclUs = dayBase + 5*dayUs
	req.DispatchMode = wire.SolveDispatchBatchOrder
	req.AlgoMode, req.SearchDepthTier = wire.SolveAlgoImprove, wire.SolveDepthStandard
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	frame, _, _ := model.AdmitFrame(&req)
	s := newSolver(frame, func(wire.SolveProgress) {})
	dp := depthOf(wire.SolveDepthStandard)
	q := quotas(dp.budget)
	x := explorer{seen: map[string]bool{decisionKey(&card, &base): true}, pool: workspaces(&card), o: newOps(&card, base), patience: dp.patience}
	x.stages = x.o.stages()
	igIdx := slices.Index(x.stages, improveIteratedGreedy)
	x.base = x.construct(&s, &card, &x.pool[0], base)
	x.dirs[1] = dirSearch{quota: q[1], stage: igIdx}
	dir1 := s.targets[1]
	// 先把 Repair 游标置在当前档案解已耗尽，使 IG 连续运行两代，真实观察 parent = ds.igCur 与半阈值重锚。
	x.o.repairs[dir1] = repairCursor{seq: x.base.a.seq}

	// 第 1 代 IG：首次锚定到 x.base，igGen 变 1，退火平移推进 igCur 到与档案最优不同批次序的新解。
	s.generation(&card, &x, 1)
	if x.dirs[1].igGen != 1 || x.dirs[1].igAnchorSeq != x.base.a.seq || x.dirs[1].igCur.a.seq == x.base.a.seq {
		t.Fatalf("第 1 代 IG 应完成首次锚定并推进 igCur：anchor=%d igCur=%d igGen=%d",
			x.dirs[1].igAnchorSeq, x.dirs[1].igCur.a.seq, x.dirs[1].igGen)
	}
	baseOrder := x.o.actualBatchOrder(&x.base.a)
	if slices.Equal(x.dirs[1].igCur.a.dec.BatchOrder, baseOrder) {
		t.Fatalf("第 1 代 IG 后 igCur 应离开档案初始次序 %v", baseOrder)
	}

	// 第 2 代 IG（此时 igIdleSince < patience/2=32 且锚未变）：预演从 igCur 与从档案最优 e 各自派生的下一代候选，
	// 断言执行器实际解码的 igCur 精确来自上代 igCur 而非档案最优 e（把 parent=ds.igCur 改回 parent=e 必红）。
	previewLastOrder := func(parent *attempt, gen uint32) []uint32 {
		rP, _ := igRngs(dir1, gen)
		seenCopy := make(map[string]bool, len(x.seen))
		for k, v := range x.seen {
			seenCopy[k] = v
		}
		g := gather{seen: seenCopy, n: int(min(genSlots, x.dirs[1].quota-x.dirs[1].used))}
		x.o.ruins(dir1, parent, &rP, &g)
		if len(g.props) == 0 {
			return nil
		}
		return g.props[len(g.props)-1].dec.BatchOrder
	}
	wantFromIGCur := previewLastOrder(&x.dirs[1].igCur.a, x.dirs[1].igGen)
	wantFromArchive := previewLastOrder(&x.base.a, x.dirs[1].igGen)
	if slices.Equal(wantFromIGCur, wantFromArchive) {
		t.Fatal("夹具期望从 igCur 与从档案解派生的第 2 代候选不同")
	}
	s.generation(&card, &x, 1)
	if !slices.Equal(x.dirs[1].igCur.a.dec.BatchOrder, wantFromIGCur) {
		t.Fatalf("第 2 代 IG 未沿上代 igCur 推进：got=%v wantFromIGCur=%v (fromArchive=%v)",
			x.dirs[1].igCur.a.dec.BatchOrder, wantFromIGCur, wantFromArchive)
	}

	// 3. 自然推进到 igIdleSince >= patience/2 (32) 且再次进入 IG（不手工篡改 igIdleSince）：
	// 断言该代 IG 在锚序号不变时因 igIdleSince >= 32 重锚回档案最优解（igIdleSince 回落且候选精确来自 x.base 而非旧 igCur）。
	for x.dirs[1].igIdleSince < x.patience/2 || x.stages[x.dirs[1].stage] != improveIteratedGreedy {
		if x.dirs[1].done {
			t.Fatalf("尚未触发半阈值重锚方向就结束了：%+v", x.dirs[1])
		}
		s.generation(&card, &x, 1)
	}
	beforeIdle := x.dirs[1].igIdleSince
	if x.dirs[1].igAnchorSeq != x.base.a.seq || beforeIdle < x.patience/2 {
		t.Fatalf("重锚前期望同锚且 igIdleSince>=%d：anchor=%d idle=%d", x.patience/2, x.dirs[1].igAnchorSeq, beforeIdle)
	}
	wantReanchor := previewLastOrder(&x.base.a, x.dirs[1].igGen)
	wantNoReanchor := previewLastOrder(&x.dirs[1].igCur.a, x.dirs[1].igGen)
	if slices.Equal(wantReanchor, wantNoReanchor) {
		t.Fatal("夹具期望重锚回档案解与不重锚继续从 igCur 派生的候选不同")
	}
	s.generation(&card, &x, 1)
	if x.dirs[1].igIdleSince >= beforeIdle || !slices.Equal(x.dirs[1].igCur.a.dec.BatchOrder, wantReanchor) {
		t.Fatalf("达到 patience/2(%d) 后进 IG 应重锚回档案最优：beforeIdle=%d afterIdle=%d got=%v wantReanchor=%v",
			x.patience/2, beforeIdle, x.dirs[1].igIdleSince, x.dirs[1].igCur.a.dec.BatchOrder, wantReanchor)
	}

	// 4. 继续用真实 s.generation() 跑到自然停滞，断言 done/stagnated 与 PausedNoGain 均由执行器自然触发。
	for !x.dirs[1].done {
		s.generation(&card, &x, 1)
	}
	if !x.dirs[1].stagnated || x.dirs[1].gained || !x.dirs[1].paused(1) {
		t.Fatalf("辅方向经真实多代运行无自身改善至停滞，应自然触发 PausedNoGain：%+v", x.dirs[1])
	}
	// 精确核对 ds.idle == x.patience 边界（1 次真实无改进解码使 idle 恰等于 patience 时立即停滞，区分 >= 与 >）。
	xEq := explorer{seen: map[string]bool{decisionKey(&card, &base): true}, pool: workspaces(&card), o: newOps(&card, base), patience: dp.patience}
	xEq.stages = xEq.o.stages()
	xEq.base = x.base
	xEq.ar.add(&xEq.base)
	// 用 Repair 阶段（每代最多推进 1 次）但先预置 63 次累计无改进与 igGen=1，且仅留 1 条新鲜邻域（把其余标记已见），
	// 使本代恰解码 1 次、idle 从 63 推进到精确等于 patience=64。
	repIdxEq := slices.Index(xEq.stages, improveRepair)
	repMoves := xEq.o.repairMoves(dir1, &xEq.base.a)
	for _, m := range repMoves[1:] {
		xEq.seen[decisionKey(&card, &m.dec)] = true
	}
	xEq.dirs[1] = dirSearch{quota: q[1], used: dp.patience - 1, idle: dp.patience - 1, stage: repIdxEq, igGen: 1}
	s.generation(&card, &xEq, 1)
	if xEq.dirs[1].idle != dp.patience || !xEq.dirs[1].done || !xEq.dirs[1].stagnated {
		t.Fatalf("idle 精确等于 patience(%d) 时应立即停滞：%+v", dp.patience, xEq.dirs[1])
	}

	// 5. 跨方向改善不污染辅方向 idle/gained，且辅方向下次进 IG 按 ar.seq != igAnchorSeq 自然重锚。
	// 在 completableShop 上以 [2 0 4 1 3]（0 超期、33h）起步，将全部使批 3 先于批 4（从而达成 32h）的次序先标已见，
	// 使辅方向 1 首代 IG 在余下真实空间中运行且无自身改善（gained=false），再由主方向（d=0）提交 32h 解 [2 0 3 1 4] 刷新档案：
	// 辅方向 1 的 idle 与 gained=false 均不受污染，且下代 IG 自动重锚到新序号。
	sc, rc := chassisSolver(t, completableShop())
	cardC := &rc.cards[0]
	seenC := map[string]bool{}
	for _, perm := range permutations([]int{0, 1, 2, 3, 4}) {
		if slices.Index(perm, 3) < slices.Index(perm, 4) {
			ord := make([]uint32, len(perm))
			for i, v := range perm {
				ord[i] = uint32(v)
			}
			d := orderDecision(ord...)
			seenC[decisionKey(cardC, &d)] = true
		}
	}
	xc := explorer{
		seen:     seenC,
		pool:     workspaces(cardC),
		o:        newOps(cardC, sc.configured(wire.SolveSortPriority)),
		patience: 32,
	}
	xc.stages = xc.o.stages()
	igIdxC := slices.Index(xc.stages, improveIteratedGreedy)
	anchor := decodeOrder(&sc, &rc, 2, 0, 4, 1, 3).found
	xc.base = anchor
	xc.ar.add(&anchor)
	xc.dirs[1] = dirSearch{quota: 84, stage: igIdxC}
	sc.generation(cardC, &xc, 1)
	if xc.dirs[1].igGen != 1 || xc.dirs[1].gained || xc.dirs[1].idle == 0 || xc.dirs[1].igAnchorSeq != anchor.a.seq {
		t.Fatalf("辅方向 1 首代 IG 应无自身改善且锚定在 %d：%+v", anchor.a.seq, xc.dirs[1])
	}
	better := decodeOrder(&sc, &rc, 2, 0, 3, 1, 4).found
	if !better.scores[1].less(anchor.scores[1]) {
		t.Fatal("夹具期望 better(32h) 在方向 1 上严格优于 anchor(33h)")
	}
	idleBeforeCross := xc.dirs[1].idle
	xc.record(&sc, better.a, 0)
	if xc.dirs[1].idle != idleBeforeCross || xc.dirs[1].gained {
		t.Fatalf("跨方向改善不应污染辅方向 idle/gained：before=%d after=%+v", idleBeforeCross, xc.dirs[1])
	}
	wantAnchor := xc.ar.best[1].a.seq
	if wantAnchor == xc.dirs[1].igAnchorSeq {
		t.Fatal("档案应已切换到新序号")
	}
	xc.dirs[1].stage = igIdxC
	sc.generation(cardC, &xc, 1)
	if xc.dirs[1].igAnchorSeq != wantAnchor {
		t.Fatalf("跨方向刷新档案后，辅方向 IG 应自然重锚到 %d，实际 %d", wantAnchor, xc.dirs[1].igAnchorSeq)
	}
}

// TestNonEmptyBatchResetsDryAndLoopExhaustsOnTwoDry：非空候选批立即清零 ds.dry；循环阶段（Repair/IG）连续 2 次空批即结束方向。
func TestNonEmptyBatchResetsDryAndLoopExhaustsOnTwoDry(t *testing.T) {
	// 2 个单工序批次、无可选资源：空间只有 2 种决策，易控制空批与非空批。
	shop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday+1), fxBatch(wire.SolvePriorityUrgent, fxMonday+2)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, 2*fxHour), fxInternal(1, 20, 1, 1, 3*fxHour)}
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	frame, _, _ := model.AdmitFrame(&req)
	s := newSolver(frame, func(wire.SolveProgress) {})
	x := explorer{seen: map[string]bool{decisionKey(&card, &base): true}, pool: workspaces(&card), o: newOps(&card, base), patience: 32}
	x.stages = x.o.stages()
	// igGen=1 表示已首访 IG，模拟第二轮进入 Repair 且上轮 IG 曾空批（dry=1）。
	x.dirs[0] = dirSearch{quota: 61, used: 1, stage: slices.Index(x.stages, improveRepair), dry: 1, igGen: 1}
	x.base = x.construct(&s, &card, &x.pool[0], base)

	// 1. Repair 仍有新鲜候选 -> 非空解码立即将 dry 从 1 清零到 0。
	s.generation(&card, &x, 0)
	if x.dirs[0].dry != 0 || x.dirs[0].done {
		t.Fatalf("非空解码应立即清零 dry 且不结束方向：dry=%d done=%t", x.dirs[0].dry, x.dirs[0].done)
	}
	// 2. 此时把剩余可能决策补进 seen，确保 IG 与 Repair 均为空批：IG 空批 dry=1，再转 Repair 空批 dry=2 立即 done=true。
	for _, p := range x.o.starts {
		x.seen[decisionKey(&card, &p)] = true
	}
	for _, m := range []wire.SolveDispatchMode{wire.SolveDispatchBatchOrder, wire.SolveDispatchSgs} {
		for _, ord := range [][]uint32{{0, 1}, {1, 0}} {
			d := withRule(base, ruleSpec{rule: wire.SolveRuleSlack})
			d.Mode, d.BatchOrder = m, ord
			x.seen[decisionKey(&card, &d)] = true
		}
	}
	s.generation(&card, &x, 0) // IG 空批 -> dry = 1, 切回 Repair
	if x.dirs[0].dry != 1 || x.dirs[0].done || x.stages[x.dirs[0].stage] != improveRepair {
		t.Fatalf("首次循环空批应 dry=1 并转 Repair：%+v", x.dirs[0])
	}
	s.generation(&card, &x, 0) // Repair 空批 -> dry = 2, done = true
	if x.dirs[0].dry != 2 || !x.dirs[0].done {
		t.Fatalf("第二次循环空批应 dry=2 且立即 done=true：%+v", x.dirs[0])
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

// TestStopReasonAndTemperature：配额全部用完是预算用尽，否则有方向停于连续未换解是停滞，其余是搜索穷尽；退火温度是剩余配额占比的 Q32。
// 状态取标准档的真实可达组合：配额 (252, 84, 84) 都不少于档案停滞阈值 64，停于连续未换解的方向恰用掉阈值次（配额未用完）。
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

// TestFastProfilesReachEveryStart：多起点规格全卡只走一遍、页里撞去重表的不占槽。13 个单工序批次的快速档上，27 条规格除构造决策外
// 在各方向首访预留配合下全部解码一次，其中批次序 + 交期策略（makespan 28h）优于构造解（29h），成为推荐卡。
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
