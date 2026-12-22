package search

import (
	"fmt"
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// checkProposal 核一个候选的合法性：批次次序是本卡可移动批次的排列；图优先秩只出在有派工图的卡上、长度是工序行数且只配 SGS；分件卡
// 没有批次序模式；钉选按工序严格升序、只钉自动派工的本卡待排自制工序、配对是本卡候选里的一对（设备与它的合格人员）；决策已规范化；
// 来自档案的候选带秩。
func checkProposal(t *testing.T, card *model.CardEnv, p proposal, where string) {
	t.Helper()
	req := card.Request()
	d := p.dec
	if d.BatchOrder != nil {
		if got := slices.Sorted(slices.Values(d.BatchOrder)); !slices.Equal(got, card.MovableBatches()) {
			t.Fatalf("%s：批次次序 %v 不是可移动批次 %v 的排列", where, d.BatchOrder, card.MovableBatches())
		}
	}
	if d.GraphRanks != nil && (!card.GraphMode() || len(d.GraphRanks) != card.OpCount() || d.Mode != wire.SolveDispatchSgs) {
		t.Fatalf("%s：图优先秩不合法（GraphMode %v，长度 %d，模式 %d）", where, card.GraphMode(), len(d.GraphRanks), d.Mode)
	}
	if card.PieceGraph() && d.Mode != wire.SolveDispatchSgs {
		t.Fatalf("%s：分件卡出现批次序模式", where)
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
	if p.hasProfile && d.GraphRanks == nil {
		t.Fatalf("%s：来自档案的候选没有图优先秩", where)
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

// TestProposalsAreValid：三个车间与两张混合卡（逾期最重的批次或中间批次没有待排工序，可移动批次下标不连续）、全部改进阶段与主目标的三个搜索方向、
// 线性与带秩（及批次序）当前解上，连续三代收集的每个候选都合法、能解码，且一代不超过槽数。每个阶段都至少收到过候选。
func TestProposalsAreValid(t *testing.T) {
	mixed := fxMixedCapShop()
	mixed.Objective = wire.SolveObjMinWeightedTardiness
	for _, req := range []wire.SolveRequest{fxFlowShop(), fxPieceShop(), fxCapShop(), fxMixedFlowShop(), mixed} {
		card := fxCard(t, &req)
		base := fxConfigured(&card)
		curs := []attempt{fxAttempt(&card, base, 1)}
		if !card.PieceGraph() {
			bo := base
			bo.Mode = wire.SolveDispatchBatchOrder
			curs = append(curs, fxAttempt(&card, bo, 2))
		}
		if card.GraphMode() {
			o := newOps(&card, base)
			var none uint32
			for i, p := range fxPropose(&o, fxSeen(&card, base), &none, improveGraphReady, wire.SolveObjMinOverdue, &curs[0], 0, 3) {
				a := fxAttempt(&card, p.dec, uint32(3+i))
				a.hasProfile, a.profile = p.hasProfile, p.profile
				curs = append(curs, a)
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
				for _, dir := range specOf(req.Objective).targets {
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
							d := p.dec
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
}

// TestOpsStructuralInvariants 核对算子层四项核心结构性质（见 [TestOpsStructuralInvariants]）：批次剩余工作量非零、
// 无阻塞内制工序产能压力为 0、因果阻塞锚点给出 2 条替代钉选、machineView 只收正时长段。
func TestOpsStructuralInvariants(t *testing.T) {
	req := fxCapShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	_, bucket, work, _ := o.workBuckets()
	rem, _ := o.batchWorkload(bucket, work)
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
	rc := residualCapacity{internal: true, has: true, window: 4 * featureHourUs * model.FullEffBp, rest: 4 * featureHourUs * model.FullEffBp}
	if df := o.dueFeatureOf(rc, 0, 0, featureHourUs, 4*featureHourUs, true); df.gate.Hi != 0 || df.gate.Lo != 0 {
		t.Fatalf("零阻塞零瓶颈工序门值 = %+v，应为 0", df.gate)
	}
	// 因果阻塞：批0(op0, 8h, 按期) 在 (m0,o0) 上挡住批1(op1, 3h, 逾期)，批0 有 3 个替代配对，因果钉选应对锚点 op0 给出 2 条候选。
	cShop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {1, 1}},
		auths: [][3]int32{{0, 0, 0}, {0, 1, 1}, {1, 0, 2}, {1, 1, 3}},
	}
	cReq := cShop.request()
	cReq.DispatchMode, cReq.AutoAssign = wire.SolveDispatchSgs, true
	cReq.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityCritical, fxMonday+2),
		fxBatch(wire.SolvePriorityNormal, fxMonday),
	}
	cReq.SolveOps = []wire.SolveOpRow{
		fxInternal(0, 10, 1, 1, 8*fxHour),
		fxInternal(1, 20, 1, 1, 3*fxHour),
	}
	fxFinalize(&cReq, nil)
	cCard := fxCard(t, &cReq)
	cBase := fxConfigured(&cCard)
	cBase.Pins = []decode.Pin{{Op: 0, Machine: 0, Operator: 2}, {Op: 1, Machine: 0, Operator: 2}}
	cOps := newOps(&cCard, cBase)
	cCur := fxAttempt(&cCard, cBase, 1)
	pins := cOps.tardyResourceMoves(wire.SolveObjMinOverdue, &cCur)
	if len(pins) < 2 || pins[0].dec.Pins[0].Op != 0 || pins[1].dec.Pins[0].Op != 0 {
		t.Fatalf("因果阻塞锚点 op0 应给出 2 条替代钉选，得 %+v", pins)
	}
	ptReq := fxFlowShop()
	ptReq.SolveOps[0].WorkUs = 0
	ptCard := fxCard(t, &ptReq)
	ptBase := fxConfigured(&ptCard)
	ptOps := newOps(&ptCard, ptBase)
	ptCur := fxAttempt(&ptCard, ptBase, 1)
	ptView := ptOps.machineView(&ptCur)
	for m, segs := range ptView.segs {
		for _, s := range segs {
			if s.startUs >= s.endUs {
				t.Fatalf("机台 %d 视图混入零时长段 %+v", m, s)
			}
		}
	}
}
