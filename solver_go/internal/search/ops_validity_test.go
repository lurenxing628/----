package search

import (
	"fmt"
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// checkProposal 核一个候选的合法性：批次次序是本卡可移动批次的排列；图优先秩只出在有派工图的卡上、长度是工序行数且只配 SGS；
// 钉选按工序严格升序、只钉自动派工的本卡待排自制工序、配对是本卡候选里的一对（设备与它的合格人员）；决策已规范化。
func checkProposal(t *testing.T, card *model.CardEnv, d decode.Decision, where string) {
	t.Helper()
	req := card.Request()
	if d.BatchOrder != nil {
		if got := slices.Sorted(slices.Values(d.BatchOrder)); !slices.Equal(got, card.MovableBatches()) {
			t.Fatalf("%s：批次次序 %v 不是可移动批次 %v 的排列", where, d.BatchOrder, card.MovableBatches())
		}
	}
	if d.GraphRanks != nil && (!card.GraphMode() || len(d.GraphRanks) != card.OpCount() || d.Mode != wire.SolveDispatchSgs) {
		t.Fatalf("%s：图优先秩不合法（GraphMode %v，长度 %d，模式 %d）", where, card.GraphMode(), len(d.GraphRanks), d.Mode)
	}
	for i, pin := range d.Pins {
		op := &req.SolveOps[pin.Op]
		if i > 0 && d.Pins[i-1].Op >= pin.Op {
			t.Fatalf("%s：钉选没有按工序严格升序：%v", where, d.Pins)
		}
		if !req.AutoAssign || op.External || !slices.Contains(card.PendingOps(op.BatchIdx), pin.Op) {
			t.Fatalf("%s：钉选 %+v 不是自动派工的本卡待排自制工序", where, pin)
		}
		if !slices.ContainsFunc(card.Candidates(int(pin.Op)), func(c model.MachineCandidate) bool {
			return c.Machine == pin.Machine && slices.ContainsFunc(c.Operators, func(r model.RankedOperator) bool { return r.Operator == pin.Operator })
		}) {
			t.Fatalf("%s：钉选 %+v 不在本卡候选配对里", where, pin)
		}
	}
	if (d.Rule == wire.SolveRuleAtc) != (d.AtcKNum > 0 && d.AtcKDen > 0) || d.Rule != wire.SolveRuleAtc && d.AtcKNum+d.AtcKDen != 0 {
		t.Fatalf("%s：规则 %d 的 k = %d/%d 没有规范化", where, d.Rule, d.AtcKNum, d.AtcKDen)
	}
	if d.Sort != wire.SolveSortWeighted && d.PriorityWeight+d.DueWeight != 0 {
		t.Fatalf("%s：非加权策略带了权重 %d/%d", where, d.PriorityWeight, d.DueWeight)
	}
	if d.Mode == wire.SolveDispatchBatchOrder && d.Rule != wire.SolveRuleSlack {
		t.Fatalf("%s：批次序模式的规则 %d 不是 SLACK", where, d.Rule)
	}
}

func checkDecodedOrder(t *testing.T, card *model.CardEnv, out *decode.Outcome, where string) {
	t.Helper()
	if len(out.Results) == 0 {
		t.Fatalf("%s 未派出任何工序", where)
	}
	done := make([]bool, card.OpCount())
	for _, row := range out.Results {
		for _, pred := range card.DispatchPreds(int(row.OpIdx)) {
			if !card.IsSeed(int(pred)) && !done[pred] {
				t.Fatalf("%s 解码先派后道 %d，前道 %d 未排", where, row.OpIdx, pred)
			}
		}
		done[row.OpIdx] = true
	}
}

func checkWaveOrder(t *testing.T, o *ops, ranks []uint32, where string) {
	t.Helper()
	for k, ss := range o.flow.succ {
		for _, s := range ss {
			if ranks[o.pending[k]] > ranks[o.pending[s]] {
				t.Fatalf("%s：秩违反派工图 %d → %d：%v", where, o.pending[k], o.pending[s], ranks)
			}
		}
	}
}

// TestProposalsAreValid：两个车间与两张混合卡（逾期最重的批次或中间批次没有待排工序，可移动批次下标不连续）、全部改进阶段与主目标的三个搜索方向、
// 线性与带秩（及批次序）当前解上，连续三代收集的每个候选都合法、能解码，且一代不超过槽数。每个阶段都至少收到过候选。
func TestProposalsAreValid(t *testing.T) {
	mixed := fxMixedCapShop()
	mixed.Objective = wire.SolveObjMinWeightedTardiness
	for _, req := range []wire.SolveRequest{fxFlowShop(), fxCapShop(), fxMixedFlowShop(), mixed} {
		card := fxCard(t, &req)
		base := fxConfigured(&card)
		bo := base
		bo.Mode = wire.SolveDispatchBatchOrder
		curs := []attempt{fxAttempt(&card, base, 1), fxAttempt(&card, bo, 2)}
		if card.GraphMode() {
			o := newOps(&card, base)
			var none uint32
			for i, p := range fxPropose(&o, fxSeen(&card, base), &none, improveGraphReady, wire.SolveObjMinOverdue, &curs[0], 0, 3) {
				curs = append(curs, fxAttempt(&card, p, uint32(3+i)))
			}
		}
		ws := decode.NewWorkspace(&card)
		o := newOps(&card, base)
		seen := fxSeen(&card, base)
		var reused uint32
		got := map[improveStage]int{}
		for ci := range curs {
			cur := &curs[ci]
			for _, stage := range o.stages() {
				for _, dir := range wire.ObjectiveSpecOf(req.Objective).Targets {
					for gen := range uint32(3) {
						n := 5 + int(gen)*5
						ps := fxPropose(&o, seen, &reused, stage, dir, cur, gen, n)
						if len(ps) > n {
							t.Fatalf("阶段 %d 方向 %d 给出 %d 个候选，超过槽数 %d", stage, dir, len(ps), n)
						}
						got[stage] += len(ps)
						for _, p := range ps {
							where := fmt.Sprintf("阶段 %d 方向 %d 当前解 %d", stage, dir, ci)
							checkProposal(t, &card, p, where)
							d := p
							out := decode.Decode(&card, &d, &ws)
							if stage == improveIteratedGreedy && d.GraphRanks != nil {
								checkWaveOrder(t, &o, d.GraphRanks, where)
							}
							if card.GraphMode() {
								checkDecodedOrder(t, &card, &out, where)
							}
						}
					}
				}
			}
		}
		for _, stage := range o.stages() {
			if got[stage] == 0 {
				t.Fatalf("阶段 %d 一个候选都没收到，合法性检查空跑", stage)
			}
		}
	}

	// 两批最小次序与批首可移动合并外协组：批 0 首部两名合并外协成员共窗 24h，批 1 一道自制；
	// SGS 修补给出跨模式投影 [0,1]，批次序修补给出相邻交换 [1,0]，且关键链回溯批首合并组不越界。
	twoShop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	twoReq := twoShop.request()
	twoReq.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday),
		fxBatch(wire.SolvePriorityNormal, fxMonday+1),
	}
	twoReq.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 24 * fxHour}}
	twoReq.SolveOps = []wire.SolveOpRow{
		fxMember(0, 10, 1, 0),
		fxMember(0, 20, 2, 0),
		fxInternal(1, 30, 1, 1, 2*fxHour),
	}
	fxFinalize(&twoReq, fxChain(&twoReq))
	twoCard := fxCard(t, &twoReq)
	twoBase := fxConfigured(&twoCard)
	twoOps := newOps(&twoCard, twoBase)
	twoSgs := fxAttempt(&twoCard, twoBase, 1)
	if len(twoSgs.out.Results) < 2 || twoSgs.out.Results[0].StartUs != twoSgs.out.Results[1].StartUs ||
		twoSgs.out.Results[0].EndUs != twoSgs.out.Results[1].EndUs {
		t.Fatalf("批首可移动合并外协组应共窗：%+v", twoSgs.out.Results)
	}
	twoBoDec := twoBase
	twoBoDec.Mode, twoBoDec.BatchOrder = wire.SolveDispatchBatchOrder, []uint32{1, 0}
	twoBo := fxAttempt(&twoCard, twoBoDec, 2)
	if !slices.Equal(twoOps.actualBatchOrder(&twoBo), []uint32{1, 0}) {
		t.Fatalf("批次序父解应保留显式批次次序 [1 0]，得 %v", twoOps.actualBatchOrder(&twoBo))
	}
	sgsMoves := twoOps.repairMoves(wire.SolveObjMinOverdue, &twoSgs)
	boMoves := twoOps.repairMoves(wire.SolveObjMinOverdue, &twoBo)
	hasOrder := func(moves []decode.Decision, want []uint32) bool {
		return slices.ContainsFunc(moves, func(d decode.Decision) bool { return slices.Equal(d.BatchOrder, want) })
	}
	if !hasOrder(sgsMoves, []uint32{0, 1}) || !hasOrder(boMoves, []uint32{0, 1}) {
		t.Fatalf("两批修补应分别产出 SGS 投影 [0 1] 与批次序交换 [0 1]：sgs=%+v bo=%+v", sgsMoves, boMoves)
	}
	if ruined := twoOps.batchRuin(&twoBo, []uint32{0, 1}, &rng{state: 1}, 1); len(ruined.BatchOrder) != 2 {
		t.Fatalf("两批拆除重建应保留完整批次排列，得 %v", ruined.BatchOrder)
	}

	// 单配对换型车间（固定批 0 工种 1 + 可移动批 1..6 工种 2,2,1,1,2,1）：
	// 仅一对合格机人时不产出资源钉选；固定批不得作锚点（批 3 不会被拉到位置 0）；
	// 异批同工种 2（批 2 与批 5 跨批 3、4）能产出非邻接且非末批拉前的聚类移动 [1 2 5 3 4 6]。
	chgShop := fxShop{
		machines: 1, operators: 1,
		types: [][2]uint32{{0, 1}, {0, 2}},
		auths: [][3]int32{{0, 0, 0}},
	}
	chgReq := chgShop.request()
	chgReq.Objective = wire.SolveObjMinChangeover
	chgReq.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
	}
	fixedA := fxInternal(0, 10, 1, 1, 0)
	fixedA.Role = wire.SolveOpHardSeed
	chgReq.SolveOps = []wire.SolveOpRow{
		fixedA,
		fxInternal(1, 20, 1, 2, fxHour),
		fxInternal(2, 30, 1, 2, fxHour),
		fxInternal(3, 40, 1, 1, fxHour),
		fxInternal(4, 50, 1, 1, fxHour),
		fxInternal(5, 60, 1, 2, fxHour),
		fxInternal(6, 70, 1, 1, fxHour),
	}
	chgReq.SolveSeeds = []wire.SolveSeedRow{{
		OpIdx: 0, Kind: wire.SolveSeedPinned, HasMachine: true, HasOperator: true,
		StartUs: fxAt(fxMonday, 8), EndUs: fxAt(fxMonday, 9),
	}}
	fxFinalize(&chgReq, nil)
	chgCard := fxCard(t, &chgReq)
	chgDec := fxConfigured(&chgCard)
	chgDec.Mode, chgDec.BatchOrder = wire.SolveDispatchBatchOrder, []uint32{1, 2, 3, 4, 5, 6}
	chgOps := newOps(&chgCard, chgDec)
	chgCur := fxAttempt(&chgCard, chgDec, 1)
	if len(chgOps.activePool(wire.SolveObjMinOverdue)) != len(poolOf(wire.SolveObjMinOverdue)) {
		t.Fatalf("换型主目标的卡在全部方向都应保留完整档案池")
	}
	chgMoves := chgOps.repairMoves(wire.SolveObjMinChangeover, &chgCur)
	if slices.ContainsFunc(chgMoves, func(d decode.Decision) bool { return len(d.Pins) > 0 }) {
		t.Fatalf("仅有一对合格机人时不应产生换型资源钉选，得 %+v", chgMoves)
	}
	if !hasOrder(chgMoves, []uint32{1, 2, 5, 3, 4, 6}) || hasOrder(chgMoves, []uint32{3, 1, 2, 4, 5, 6}) {
		t.Fatalf("换型修补应聚合同工种异批 [1 2 5 3 4 6] 且不以固定批为锚点，得 %+v", chgMoves)
	}

	// 工序空间（GraphMode + SGS）：非换型方向产出图级拓扑前移（带 GraphRanks），换型方向不产出图级拓扑前移；tardyPick 精确抽取目标数。
	pReq := fxCapShop()
	pCard := fxCard(t, &pReq)
	pBase := fxConfigured(&pCard)
	pOps := newOps(&pCard, pBase)
	pCur := fxAttempt(&pCard, pBase, 1)
	hasRanks := func(moves []decode.Decision) bool {
		return slices.ContainsFunc(moves, func(d decode.Decision) bool { return d.GraphRanks != nil })
	}
	if !hasRanks(pOps.repairMoves(wire.SolveObjMinOverdue, &pCur)) || hasRanks(pOps.repairMoves(wire.SolveObjMinChangeover, &pCur)) {
		t.Fatalf("工序空间仅应在非换型方向产出图级拓扑前移")
	}
	// 恰 2 道待排工序边界（len(pending) == 2）：工序空间仍须产出图级拓扑前移。
	twoGraphReq := twoShop.request()
	twoGraphReq.GraphSearchEnabled = true
	twoGraphReq.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday),
		fxBatch(wire.SolvePriorityNormal, fxMonday),
	}
	twoGraphReq.SolveOps = []wire.SolveOpRow{
		fxInternal(0, 10, 1, 1, 8*fxHour),
		fxInternal(1, 20, 1, 1, 2*fxHour),
	}
	fxFinalize(&twoGraphReq, nil)
	twoGraphCard := fxCard(t, &twoGraphReq)
	twoGraphBase := fxConfigured(&twoGraphCard)
	twoGraphOps := newOps(&twoGraphCard, twoGraphBase)
	twoGraphCur := fxAttempt(&twoGraphCard, twoGraphBase, 1)
	if len(twoGraphOps.pending) != 2 || !hasRanks(twoGraphOps.repairMoves(wire.SolveObjMinOverdue, &twoGraphCur)) {
		t.Fatalf("恰 2 道待排工序的工序空间应产出图级拓扑前移（pending=%d）", len(twoGraphOps.pending))
	}
	pCrit := pOps.critical(wire.SolveObjMinOverdue, &pCur)
	if picked := pCrit.tardyPick(&rng{state: 1}, 4); len(picked) != 4 {
		t.Fatalf("tardyPick 抽取数应等于目标 4，得 %v", picked)
	}
	if one := pCrit.tardyPick(&rng{state: 1}, 1); len(one) != 1 || one[0] != pCrit.picks[0] {
		t.Fatalf("tardyPick(d=1) 应优先取最紧迫风险工序 %d，得 %v", pCrit.picks[0], one)
	}
	// ruins 每四个工序级槽位做三次同秩波次派工（含同秩工序）、一次宽窗重插（全员互异秩）。
	distinctCount := func(ranks []uint32) int {
		vals := make([]uint32, 0, len(pOps.pending))
		for _, op := range pOps.pending {
			vals = append(vals, ranks[op])
		}
		slices.Sort(vals)
		return len(slices.Compact(vals))
	}
	var ruinReused uint32
	ruinProps := fxPropose(&pOps, fxSeen(&pCard, pBase), &ruinReused, improveIteratedGreedy, wire.SolveObjMinOverdue, &pCur, 0, 4)
	distinctRuns := 0
	for _, prop := range ruinProps {
		if distinctCount(prop.GraphRanks) == len(pOps.pending) {
			distinctRuns++
		}
	}
	if len(ruinProps) != 4 || distinctRuns != 1 {
		t.Fatalf("4 槽工序级 ruins 应含 1 次全异秩重插与 3 次同秩波次，得 total=%d distinct=%d", len(ruinProps), distinctRuns)
	}
	// explorer.pick 在已用/配额平局时应取目标序在前的方向 0。
	var ex explorer
	ex.ar.ok = true
	ex.ar.best[0].a.out.Scope.IsComplete = true
	for d := range dirCount {
		ex.dirs[d].quota = 10
	}
	if d, ok := ex.pick(); !ok || d != 0 {
		t.Fatalf("平局时 explorer.pick 应取方向 0，得 (%d, %t)", d, ok)
	}
	// 仅中间切片非空的交错归并不得因 a/c 为空而越界，多批批次序修补总条数不得突破 batchRepairCap。
	if merged := interleave3(nil, []decode.Decision{pBase}, nil); len(merged) != 1 {
		t.Fatalf("仅中间切片非空的交错结果应为 1 条，得 %d", len(merged))
	}
	capReq := twoShop.request()
	capReq.AutoAssign = false
	for b := range uint32(10) {
		capReq.SolveBatches = append(capReq.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday))
		op := fxInternal(b, int64(10*(b+1)), 1, 1, 2*fxHour)
		op.HasMachine, op.HasOperator = true, true
		capReq.SolveOps = append(capReq.SolveOps, op)
	}
	fxFinalize(&capReq, nil)
	capCard := fxCard(t, &capReq)
	capDec := fxConfigured(&capCard)
	capDec.Mode = wire.SolveDispatchBatchOrder
	capOps := newOps(&capCard, capDec)
	capCur := fxAttempt(&capCard, capDec, 1)
	if got := len(capOps.repairMoves(wire.SolveObjMinOverdue, &capCur)); got != batchRepairCap {
		t.Fatalf("批次序修补总条数应受上限 %d 约束，得 %d", batchRepairCap, got)
	}
}

// TestOpsStructuralInvariants 核对算子层核心结构性质：批次剩余工作量、阻塞并集有效工时、交期松弛紧迫关系、
// 同分工序微扰与普通 EDD 语义、因果阻塞锚点与基础名额不突破、machineView 只收正时长段。
func TestOpsStructuralInvariants(t *testing.T) {
	req := fxCapShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	_, bucket, work, _ := o.workBuckets()
	rem, start := o.batchWorkload(bucket, work)
	positive := 0
	for k, w := range rem {
		if self := work[bucket[k]]; self > 0 {
			if w < self {
				t.Fatalf("待排工序 %d 批次剩余工作量 = %d < 自身工时 %d", k, w, self)
			}
			positive++
		}
	}
	if positive == 0 {
		t.Fatal("样本中没有任何正工时待排工序")
	}
	if start[2] != req.WindowStartUs+2*fxHour {
		t.Fatalf("批次 1 第二道工序的整批视图产能窗口起点应顺延前道工时，得 %d，期望 %d", start[2], req.WindowStartUs+2*fxHour)
	}
	// fxCapShop 设备 0（种子 08–09 + 停机 10–12）与人员 1（范围外 13–14）的阻塞并集恰占 4h。
	cv := o.newCapacityView()
	if got, want := o.blocked(&cv, 0, model.ResourceID(req.MachineCount+1), false, fxAt(fxMonday, 8), fxAt(fxMonday, 16)),
		uint64(4*featureHourUs*model.FullEffBp); got != want {
		t.Fatalf("阻塞并集有效产能 = %d，应为 %d（4h）", got, want)
	}
	// 后继视图松弛：工序行 2（剩余 26h、交期预算 15h、负松弛）必比工序行 1（剩余 3h、正松弛）更紧迫；
	// 整批视图与后继视图的剩余工作量应区分批内后续工序（批 1 的 op2 2h→op3 24h：整批视图同为 26h，后继视图 op3 < op2）；
	// 非换型主目标在非换型方向按精简 4 档运行。
	gf := o.graphFeatures()
	if gf.ranks[basisSuccessor][featSlack][1] >= gf.ranks[basisSuccessor][featSlack][0] {
		t.Fatalf("负松弛工序应比正松弛工序更紧迫：op2 rank=%d >= op1 rank=%d",
			gf.ranks[basisSuccessor][featSlack][1], gf.ranks[basisSuccessor][featSlack][0])
	}
	if gf.ranks[basisBatch][featRemaining][1] != gf.ranks[basisBatch][featRemaining][2] ||
		gf.ranks[basisSuccessor][featRemaining][2] >= gf.ranks[basisSuccessor][featRemaining][1] {
		t.Fatalf("整批视图与后继视图应区分批内剩余工作量：batch=%v succ=%v",
			gf.ranks[basisBatch][featRemaining], gf.ranks[basisSuccessor][featRemaining])
	}
	if gf.bott[0] <= 0 || gf.bonus([4]int64{0, 0, 0, 1}, 0) != gf.bott[0] {
		t.Fatalf("v1 图加分应正向计入瓶颈机分：bott=%d bonus=%d", gf.bott[0], gf.bonus([4]int64{0, 0, 0, 1}, 0))
	}
	if len(o.activePool(wire.SolveObjMinOverdue)) != 4 {
		t.Fatalf("非换型卡在逾期方向应使用 4 档档案池，得 %d", len(o.activePool(wire.SolveObjMinOverdue)))
	}
	rc := residualCapacity{internal: true, has: true, window: 4 * featureHourUs * model.FullEffBp, rest: 4 * featureHourUs * model.FullEffBp}
	if df := o.dueFeatureOf(rc, 0, 0, featureHourUs, 4*featureHourUs, true); df.gate.Hi != 0 || df.gate.Lo != 0 {
		t.Fatalf("零阻塞零瓶颈工序门值 = %+v，应为 0", df.gate)
	}
	// fxCapShop 工序 8（pending[7]）工时 5h36m 恰为 8h 窗口的 7/10，牺牲惩罚长任务门槛 >= 7/10 应置位（sacrifice = 1/1）。
	rc7 := residualCapacity{internal: true, has: true, window: 8 * featureHourUs * model.FullEffBp, rest: 8 * featureHourUs * model.FullEffBp}
	if df7 := o.dueFeatureOf(rc7, 7, 0, 5*featureHourUs+36*fxMinute, 8*featureHourUs, true); df7.sacrifice.n != df7.sacrifice.d {
		t.Fatalf("工时恰达窗口 7/10 时牺牲惩罚应置位 1/1，得 %+v", df7.sacrifice)
	}
	// 已过交期（budget < 0）时交期压力应严格大于 1（1 + 超期时长/天）。
	if dfPast := o.dueFeatureOf(residualCapacity{internal: true}, 6, 0, fxHour, -2*fxHour, true); dfPast.pressure.n <= dfPast.pressure.d {
		t.Fatalf("负交期预算的交期压力应大于 1，得 %+v", dfPast.pressure)
	}
	// 四批同交期同工时：micro_perturbation（档案 9）与普通 EDD（档案 10）均确定且采用不同扰动种子。
	tieShop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	tieReq := tieShop.request()
	tieReq.GraphSearchEnabled = true
	for b := range uint32(4) {
		tieReq.SolveBatches = append(tieReq.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday+2))
		tieReq.SolveOps = append(tieReq.SolveOps, fxInternal(b, int64(10*(b+1)), 1, 1, 2*fxHour))
	}
	fxFinalize(&tieReq, nil)
	tieCard := fxCard(t, &tieReq)
	tieOps := newOps(&tieCard, fxConfigured(&tieCard))
	tieF := tieOps.graphFeatures()
	microRanks := tieF.profileRanks(profileSpecs[9], tieOps.pending, tieCard.OpCount())
	eddRanks := tieF.profileRanks(profileSpecs[10], tieOps.pending, tieCard.OpCount())
	if !slices.Equal(microRanks, tieF.profileRanks(profileSpecs[9], tieOps.pending, tieCard.OpCount())) ||
		slices.Equal(microRanks, eddRanks) {
		t.Fatalf("同分工序微扰与普通 EDD 应各自确定且区分：micro=%v edd=%v", microRanks, eddRanks)
	}
	// 因果阻塞与基础名额不突破：5 批在 (m0,o0) 竞争，批 0 挡住逾期批 1 给出 2 条因果替代，补齐不突破基础上限 4 条。
	cShop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {1, 1}},
		auths: [][3]int32{{0, 0, 0}, {0, 1, 1}, {1, 0, 2}, {1, 1, 3}},
	}
	cReq := cShop.request()
	cReq.DispatchMode, cReq.AutoAssign = wire.SolveDispatchSgs, true
	cReq.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityCritical, fxMonday),
		fxBatch(wire.SolvePriorityNormal, fxMonday),
		fxBatch(wire.SolvePriorityNormal, fxMonday+3),
		fxBatch(wire.SolvePriorityNormal, fxMonday+3),
		fxBatch(wire.SolvePriorityNormal, fxMonday),
	}
	cReq.SolveOps = []wire.SolveOpRow{
		fxInternal(0, 10, 1, 1, 8*fxHour),
		fxInternal(1, 20, 1, 1, 3*fxHour),
		fxInternal(2, 30, 1, 1, fxHour),
		fxInternal(3, 40, 1, 1, fxHour),
		fxInternal(4, 50, 1, 1, 9*fxHour),
	}
	fxFinalize(&cReq, nil)
	cCard := fxCard(t, &cReq)
	cBase := fxConfigured(&cCard)
	cBase.Pins = []decode.Pin{
		{Op: 0, Machine: 0, Operator: 2},
		{Op: 1, Machine: 0, Operator: 2},
		{Op: 2, Machine: 1, Operator: 3},
		{Op: 3, Machine: 1, Operator: 3},
		{Op: 4, Machine: 1, Operator: 3},
	}
	cOps := newOps(&cCard, cBase)
	cCur := fxAttempt(&cCard, cBase, 1)
	if cOps.parent(&cCur) != cOps.parent(&cCur) {
		t.Fatal("同一父解序号应命中 parentView 缓存")
	}
	crit := cOps.critical(wire.SolveObjMinOverdue, &cCur)
	if len(crit.edges) != 1 || crit.edges[0] != (blockerEdge{from: 0, to: 1}) || crit.sides[0] != machineSide|operatorSide {
		t.Fatalf("同资源双侧阻塞应只保留一条阻塞边 0→1 并合并掩码：edges=%+v sides=%v", crit.edges, crit.sides)
	}
	pins := cOps.tardyResourceMoves(wire.SolveObjMinOverdue, &cCur)
	if len(pins) != resourceRepairDefault || pins[0].Pins[0] == cBase.Pins[0] || pins[1].Pins[0] == cBase.Pins[0] ||
		(pins[2].Pins[1] == cBase.Pins[1] && pins[2].Pins[4] == cBase.Pins[4]) ||
		(pins[3].Pins[1] == cBase.Pins[1] && pins[3].Pins[4] == cBase.Pins[4]) {
		t.Fatalf("因果阻塞锚点 op0 应先出 2 条、补齐优先逾期批 op1/op4 且总计 %d 条，得 %+v", resourceRepairDefault, pins)
	}
	ptReq := fxFlowShop()
	ptReq.SolveOps[0].WorkUs = 0
	ptReq.SolveChangeoverBg = []wire.SolveChangeoverBgRow{{
		MachineIdx: 2, StartUs: fxAt(fxMonday-1, 8), EndUs: fxAt(fxMonday-1, 9), OpID: 9999, HasWorkType: true, WorkTypeIdx: 2,
	}}
	// 范围外占用归属第 0 号已排工序时（OutsideOwner == 0）应计入目标换型 billable。
	ptReq.SolveOutside = []wire.SolveOutsideRow{{
		OpID: ptReq.SolveOps[0].OpID, MachineIdx: 2, OperatorIdx: 2, HasWorkType: true, WorkTypeIdx: 1,
		StartUs: fxAt(fxMonday-1, 9), EndUs: fxAt(fxMonday-1, 10),
	}}
	ptCard := fxCard(t, &ptReq)
	ptBase := fxConfigured(&ptCard)
	ptOps := newOps(&ptCard, ptBase)
	ptCur := fxAttempt(&ptCard, ptBase, 1)
	ptView := ptOps.machineView(&ptCur)
	// 空段集与单条纯换型背景归并也应保持有效正时长段。
	if bgOnly := mergeChangeoverBg(nil, ptReq.SolveChangeoverBg); len(bgOnly) != 1 {
		t.Fatalf("空机台段归并单条纯换型背景应得 1 段，得 %+v", bgOnly)
	}
	if !slices.ContainsFunc(ptView.segs[2], func(s machineSeg) bool { return s.opID == ptReq.SolveOps[0].OpID && s.billable }) {
		t.Fatalf("归属工序 0 的范围外占用应标记 billable，得 %+v", ptView.segs[2])
	}
	for m, segs := range ptView.segs {
		for _, s := range segs {
			if s.startUs >= s.endUs {
				t.Fatalf("机台 %d 视图混入零时长段 %+v", m, s)
			}
		}
	}

	// 换型资源修补：不带图优先秩上限为 resourceRepairChangeover(6)，带图优先秩收紧为 resourceRepairRanked(2)。
	rkShop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}},
		auths: [][3]int32{{0, 0, 0}, {0, 1, 1}, {1, 0, 2}, {1, 1, 3}},
	}
	rkReq := rkShop.request()
	rkReq.GraphSearchEnabled, rkReq.Objective = true, wire.SolveObjMinChangeover
	for b := range uint32(5) {
		rkReq.SolveBatches = append(rkReq.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday+5))
		rkReq.SolveOps = append(rkReq.SolveOps, fxInternal(b, int64(10*(b+1)), 1, uint32(b%2)+1, fxHour))
	}
	fxFinalize(&rkReq, nil)
	rkCard := fxCard(t, &rkReq)
	rkBase := fxConfigured(&rkCard)
	rkBase.Pins = []decode.Pin{
		{Op: 0, Machine: 0, Operator: 2}, {Op: 1, Machine: 0, Operator: 2},
		{Op: 2, Machine: 0, Operator: 2}, {Op: 3, Machine: 0, Operator: 2}, {Op: 4, Machine: 0, Operator: 2},
	}
	rkOps := newOps(&rkCard, rkBase)
	rkUnrankedDec := rkBase
	rkUnrankedDec.Mode, rkUnrankedDec.BatchOrder = wire.SolveDispatchBatchOrder, []uint32{0, 1, 2, 3, 4}
	rkUnranked := fxAttempt(&rkCard, rkUnrankedDec, 1)
	rkUnrankedView := rkOps.machineView(&rkUnranked)
	rkRankedDec := rkBase
	rkRankedDec.GraphRanks = []uint32{0, 1, 2, 3, 4}
	rkRanked := fxAttempt(&rkCard, rkRankedDec, 2)
	rkRankedView := rkOps.machineView(&rkRanked)
	if unrankedN, rankedN := len(rkOps.changeoverResourceMoves(&rkUnranked, &rkUnrankedView)),
		len(rkOps.changeoverResourceMoves(&rkRanked, &rkRankedView)); unrankedN <= resourceRepairRanked || rankedN != resourceRepairRanked {
		t.Fatalf("换型资源修补带秩应限 %d 条、不带秩应超 %d 条：unranked=%d ranked=%d",
			resourceRepairRanked, resourceRepairRanked, unrankedN, rankedN)
	}
}
