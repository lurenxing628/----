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
