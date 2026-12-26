package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

func TestCardHardDerivation(t *testing.T) {
	f := mustAdmitFrame(t, solveFrame())
	c := f.Card(CardSpec{})
	if got := c.PendingOps(0); !slices.Equal(got, []uint32{0, 1, 2}) {
		t.Fatalf("批次 0 待排 %v", got)
	}
	if got := c.PendingOps(1); !slices.Equal(got, []uint32{4, 5}) {
		t.Fatalf("批次 1 待排 %v", got)
	}
	if got := c.Expected(1); !slices.Equal(got, []uint32{4, 5}) {
		t.Fatalf("批次 1 目标 %v", got)
	}
	if len(c.PreExclusions()) != 0 {
		t.Fatalf("宽松窗口不应预隔离：%+v", c.PreExclusions())
	}
	if !c.IsSeed(3) || c.IsSeed(4) {
		t.Fatal("只有工序 3 是固定安排")
	}
	if got := c.Seeds(); !slices.Equal(got, []CardSeed{{OpIdx: 3, StartUs: at(monday, 8), EndUs: at(monday+1, 8)}}) {
		t.Fatalf("种子 %+v", got)
	}
	if len(c.Spec().Fills) != 0 || len(c.CardSeedOccupancies(0)) != 0 {
		t.Fatal("硬底卡没有保留底盘，外协种子不占资源")
	}
	// 待排自制工序 0、2、5 的工时 2h、1h、1h：平均 ceil(4h/3)。
	if want := int64(4*hourUs+2) / 3; c.AvgProcUs() != want {
		t.Fatalf("平均工时 %d，应为 %d", c.AvgProcUs(), want)
	}
}

func TestCardWithFills(t *testing.T) {
	req := solveFrame()
	chassisFills(&req)
	f := mustAdmitFrame(t, req)
	c := f.Card(CardSpec{Fills: []uint32{0, 1}})
	if got := c.PendingOps(0); !slices.Equal(got, []uint32{2}) || !slices.Equal(c.Expected(0), []uint32{2}) {
		t.Fatalf("保留底盘后批次 0 待排 %v、目标 %v", got, c.Expected(0))
	}
	wantSeeds := []CardSeed{
		{OpIdx: 3, StartUs: at(monday, 8), EndUs: at(monday+1, 8)},
		{OpIdx: 0, StartUs: at(monday, 8), EndUs: at(monday, 10)},
		{OpIdx: 1, StartUs: at(monday, 10), EndUs: at(monday+1, 10)},
	}
	if got := c.Seeds(); !slices.Equal(got, wantSeeds) {
		t.Fatalf("种子 %+v", got)
	}
	if got := c.CardSeedOccupancies(1); !slices.Equal(got, []Occupancy{
		{Machine: 0, Operator: operatorRes(0), StartUs: at(monday, 8), EndUs: at(monday, 10)},
	}) {
		t.Fatalf("自制保留底盘占用 %+v", got)
	}
	if got := c.CardSeedOccupancies(2); len(got) != 0 {
		t.Fatalf("外协保留底盘不占：%+v", got)
	}
	if !c.IsSeed(0) || !c.IsSeed(1) || c.IsSeed(2) {
		t.Fatal("保留底盘是本卡固定安排")
	}
	if !slices.Equal(f.hardSeeds, wantSeeds[:1]) {
		t.Fatal("派生卡接保留底盘不改 Frame 的硬底种子")
	}
	// 只保留外协那条；自制点安排不占资源。
	c = f.Card(CardSpec{Fills: []uint32{1}})
	if got := c.PendingOps(0); !slices.Equal(got, []uint32{0, 2}) || len(c.CardSeedOccupancies(1)) != 0 {
		t.Fatalf("只保留外协：待排 %v", got)
	}
	req.SolveFills[0].EndUs = req.SolveFills[0].StartUs
	f = mustAdmitFrame(t, req)
	if c = f.Card(CardSpec{Fills: []uint32{0}}); len(c.CardSeedOccupancies(1)) != 0 {
		t.Fatalf("点安排不占：%+v", c.CardSeedOccupancies(1))
	}
}

func TestCardDemandChains(t *testing.T) {
	f := mustAdmitFrame(t, solveFrame())
	c := f.Card(CardSpec{})
	chains := func(c *CardEnv, b uint32) [][]uint32 {
		var out [][]uint32
		for _, ch := range c.DemandChains(b) {
			out = append(out, ch.Members)
		}
		return out
	}
	if got := chains(&c, 0); !slices.EqualFunc(got, [][]uint32{{0, 2}}, slices.Equal) {
		t.Fatalf("批次 0 需求链 %v", got)
	}
	if got := chains(&c, 1); !slices.EqualFunc(got, [][]uint32{{5}}, slices.Equal) {
		t.Fatalf("批次 1 需求链 %v", got)
	}

	// 分件分链：工序 0 分件 1、工序 2 分件 0、新增工序按无分件；链按首成员 (Seq, OpIdx) 排。零工时与外协不进链。
	req := solveFrame()
	req.SolveOps[0].HasPiece, req.SolveOps[0].PieceIdx = true, 1
	req.SolveOps[2].HasPiece = true
	req.SolveOps[5].WorkUs = 0
	f = mustAdmitFrame(t, req)
	c = f.Card(CardSpec{})
	if got := chains(&c, 0); !slices.EqualFunc(got, [][]uint32{{0}, {2}}, slices.Equal) {
		t.Fatalf("分件需求链 %v", got)
	}
	if got := chains(&c, 1); len(got) != 0 {
		t.Fatalf("零工时不进链：%v", got)
	}
	// 同 Seq 下按首成员 OpIdx；同分件的成员按 (Seq, OpIdx) 留在一链；无分件与分件 0 分开。工序 0 改到 Seq 3（去掉它作工序 1 前道的
	// 边），名次随之是工序 1、0、2。
	req = solveFrame()
	req.SolveOps[0].Seq = 3
	req.SolveOps[1].PredCount, req.SolvePreds = 0, req.SolvePreds[1:]
	req.SolveOps[0].OrderRank, req.SolveOps[1].OrderRank = 1, 0
	req.SolveOps[0].HasPiece = true
	f = mustAdmitFrame(t, req)
	c = f.Card(CardSpec{})
	if got := chains(&c, 0); !slices.EqualFunc(got, [][]uint32{{0}, {2}}, slices.Equal) {
		t.Fatalf("同 Seq 需求链 %v", got)
	}
	req.SolveOps[2].HasPiece = true
	f = mustAdmitFrame(t, req)
	c = f.Card(CardSpec{})
	if got := chains(&c, 0); !slices.EqualFunc(got, [][]uint32{{0, 2}}, slices.Equal) {
		t.Fatalf("同分件需求链 %v", got)
	}
}

func TestCardRelax(t *testing.T) {
	f := mustAdmitFrame(t, solveFrame())
	c := f.Card(CardSpec{})
	r := c.Relax([]uint32{0})
	if m, o := r.OpResources(0); m != NoResource || o != NoResource {
		t.Fatalf("松弛工序预设 (%d, %d)", m, o)
	}
	if m, o := r.OpResources(5); m != NoResource || o != operatorRes(1) {
		t.Fatalf("未松弛工序沿用帧级预设 (%d, %d)", m, o)
	}
	if m, o := c.OpResources(0); m != 0 || o != operatorRes(0) {
		t.Fatalf("原卡不变 (%d, %d)", m, o)
	}
	if !slices.EqualFunc(r.Candidates(0), f.candidates[2], equalCandidate) {
		t.Fatalf("松弛后按空预设取候选：%+v", r.Candidates(0))
	}
	if !slices.EqualFunc(f.candidates[0], c.Candidates(0), equalCandidate) || len(f.candidates[0]) != 1 {
		t.Fatal("松弛不改 Frame 与原卡的候选")
	}
	relaxed, original := demandMaskTable(&r, 0), demandMaskTable(&c, 0)
	if relaxed[1][operatorRes(0)] != 1 {
		t.Fatal("松弛后 (机1,人0) 挡住 (机0,人0)、(机1,人0)、(机1,人1)")
	}
	if relaxed[0][operatorRes(1)] != 0 || original[0][operatorRes(1)] != 1 {
		t.Fatal("松弛后 (机0,人1) 挡不住 (机1,人0)；原卡 (机0,·) 挡住唯一配对")
	}
	// 松弛卡重建需求链与可移动批次，不接在原卡后面：工序 0 仍与工序 2 同链，两批仍各出现一次。
	for _, card := range []*CardEnv{&c, &r} {
		if got := card.DemandChains(0); len(got) != 1 || !slices.Equal(got[0].Members, []uint32{0, 2}) {
			t.Fatalf("需求链 %+v", got)
		}
		if got := card.MovableBatches(); !slices.Equal(got, []uint32{0, 1}) {
			t.Fatalf("可移动批次 %v", got)
		}
	}
}

// TestCardSettleCandidates 核证明结论的派生：人员 0 从周二起休到日历末日，工序 2（周二 10:00 后才能开工）的候选人员里只有人员 1
// 排得了，人员 0 从候选里扣掉、只剩他的机台 0 去掉、覆盖描述按新候选；Frame 与其他工序的候选不变。人员 1 也从周二起休息时，工序 2
// 与工序 5（预设人员 1）都在视界内无工作时间而预隔离：不进待排但仍是解码目标，平均工时只数仍待排的自制工序 0。
func TestCardSettleCandidates(t *testing.T) {
	req := solveFrame()
	req.CalPersonalDays = proveHoliday(0, monday+1, monday+6)
	f := mustAdmitFrame(t, req)
	c := f.Card(CardSpec{})
	o1 := operatorRes(1)
	want := []MachineCandidate{{Machine: 1, Operators: []RankedOperator{{Operator: o1, Rank: 11}}}}
	if !slices.EqualFunc(c.Candidates(2), want, equalCandidate) || len(c.PreExclusions()) != 0 {
		t.Fatalf("扣掉人员 0 后候选 %+v、预隔离 %+v", c.Candidates(2), c.PreExclusions())
	}
	if len(f.candidates[2]) != 2 || !slices.EqualFunc(c.Candidates(0), f.candidates[0], equalCandidate) {
		t.Fatal("收紧不改 Frame 的候选与其他工序")
	}
	if demandMaskTable(&c, 2)[0][o1] != 1<<2 || demandMaskTable(&CardEnv{Frame: f, covers: f.covers}, 2)[0][o1] != 0 {
		t.Fatal("收紧后覆盖描述按新候选，Frame 的不变")
	}

	req.CalPersonalDays = append(req.CalPersonalDays, proveHoliday(1, monday+1, monday+6)...)
	f = mustAdmitFrame(t, req)
	c = f.Card(CardSpec{})
	noTime := wire.SolvePreExcludeCalendarNoWorkingTime
	// 证明按名次推进：工序 5 的 RefRank 小于工序 2 的，先隔离。
	if got := c.PreExclusions(); !slices.Equal(got, []wire.SolveCardPreExclusionRow{{OpIdx: 5, Code: noTime}, {OpIdx: 2, Code: noTime}}) {
		t.Fatalf("预隔离 %+v", got)
	}
	if got := c.PendingOps(0); !slices.Equal(got, []uint32{0, 1}) || !slices.Equal(c.Expected(0), []uint32{0, 1, 2}) {
		t.Fatalf("预隔离后批次 0 待排 %v、目标 %v", got, c.Expected(0))
	}
	if got := c.PendingOps(1); !slices.Equal(got, []uint32{4}) || !slices.Equal(c.Expected(1), []uint32{4, 5}) {
		t.Fatalf("预隔离后批次 1 待排 %v、目标 %v", got, c.Expected(1))
	}
	if c.AvgProcUs() != 2*hourUs {
		t.Fatalf("预隔离后平均工时 %d", c.AvgProcUs())
	}
}

// demandMaskTable 以工序号为位号，把测试帧的单侧与精确配对掩码铺成表，含一对候选外的资源。
func demandMaskTable(c *CardEnv, ops ...uint32) [3][7]uint64 {
	var res [7]uint64
	var table [3][7]uint64
	for _, op := range ops {
		c.AddDemandMask(op, 1<<op, res[:], func(m, o ResourceID, bit uint64) {
			table[m][o] |= bit
		})
	}
	for m := range table {
		for o := range table[m] {
			table[m][o] |= res[m] | res[o]
		}
	}
	return table
}

// 两台设备、三名人员的全部 63 个非空候选集同时写入第 1..63 位，在全 K=1 与混合 K>1 两种容量配置下逐对枚举整张掩码表。
func TestPairCoverMatchesBruteForce(t *testing.T) {
	multiCapDiff := 0
	for _, opCaps := range [][3]uint8{{1, 1, 1}, {1, 2, 3}} {
		req := solveFrame()
		for i, k := range opCaps {
			req.CalOperators[i].MaxMachines = k
		}
		var want [3][7]uint64
		var ops []uint32
		c := CardEnv{Frame: mustAdmitFrame(t, req), covers: make([]pairCover, 64)}
		for op := uint32(1); op < 64; op++ {
			var cands []MachineCandidate
			for m := range ResourceID(2) {
				mc := MachineCandidate{Machine: m}
				for o := ResourceID(3); o < 6; o++ {
					if op&(1<<(3*m+o-3)) != 0 {
						mc.Operators = append(mc.Operators, RankedOperator{Operator: o})
					}
				}
				if len(mc.Operators) > 0 {
					cands = append(cands, mc)
				}
			}
			c.covers[op] = newPairCover(cands)
			ops = append(ops, op)
			for m := range ResourceID(3) {
				for o := ResourceID(3); o < 7; o++ {
					hit := allPairsHit(cands, m, o, req.MachineCount, req.CalOperators)
					if hit {
						want[m][o] |= 1 << op
					}
					if !hit && allPairsHit(cands, m, o, req.MachineCount, []wire.CalOperatorRow{{MaxMachines: 1}, {MaxMachines: 1}, {MaxMachines: 1}}) {
						multiCapDiff++
					}
				}
			}
		}
		got := demandMaskTable(&c, ops...)
		for m := range want {
			for o := 3; o < 7; o++ {
				if got[m][o] != want[m][o] {
					t.Fatalf("caps=%v 配对 (%d,%d) 覆盖 %064b，枚举为 %064b", opCaps, m, o, got[m][o], want[m][o])
				}
			}
		}
	}
	if multiCapDiff == 0 {
		t.Fatal("混合容量未命中 K=1 与 K>1 静态独占掩码差异")
	}
}

func allPairsHit(cands []MachineCandidate, m, o ResourceID, machineCount uint32, calOperators []wire.CalOperatorRow) bool {
	for _, mc := range cands {
		for _, ro := range mc.Operators {
			if mc.Machine != m && !(ro.Operator == o && calOperators[uint32(ro.Operator)-machineCount].MaxMachines == 1) {
				return false
			}
		}
	}
	return true
}

func dispatchEdges(c *CardEnv) (preds, succs [][]uint32) {
	for i := range c.OpCount() {
		preds = append(preds, c.DispatchPreds(i))
		succs = append(succs, c.DispatchSuccs(i))
	}
	return preds, succs
}

func equalLists(a, b [][]uint32) bool { return slices.EqualFunc(a, b, slices.Equal) }

// 分件：未裁剪前道在活动行上的导出子图，只滤不越过；前道按 OpIdx 升序；跳过与预隔离的行不在图上。
func TestCardDispatchGraphPiece(t *testing.T) {
	req := solveFrame()
	req.SolveOps[5].HasPiece = true
	req.SolveOps[2].PredCount = 2
	req.SolvePreds = slices.Insert(req.SolvePreds, 2, wire.SolvePredRow{PredOpIdx: 0}) // 工序 2 的前道宿主序 (1, 0)
	f := mustAdmitFrame(t, req)
	c := f.Card(CardSpec{})
	preds, succs := dispatchEdges(&c)
	if want := [][]uint32{nil, {0}, {0, 1}, nil, {3}, {4}, nil}; !equalLists(preds, want) {
		t.Fatalf("前道 %v，应为 %v", preds, want)
	}
	if want := [][]uint32{{1, 2}, {2}, nil, {4}, {5}, nil, nil}; !equalLists(succs, want) {
		t.Fatalf("后道 %v，应为 %v", succs, want)
	}
	// 外协工序 1 待料跳过：工序 2 只剩前道 0，工序 0 与工序 2 之间不另接边。
	skipped := req
	skipped.SolveOps = slices.Clone(req.SolveOps)
	deactivate(&skipped.SolveOps[1])
	f = mustAdmitFrame(t, skipped)
	c = f.Card(CardSpec{})
	preds, succs = dispatchEdges(&c)
	if want := [][]uint32{nil, nil, {0}, nil, {3}, {4}, nil}; !equalLists(preds, want) {
		t.Fatalf("跳过工序 1 后前道 %v，应为 %v", preds, want)
	}
	if want := [][]uint32{{2}, nil, nil, {4}, {5}, nil, nil}; !equalLists(succs, want) {
		t.Fatalf("跳过工序 1 后后道 %v，应为 %v", succs, want)
	}
	// 人员 1 从周二起休息：工序 5（预设人员 1，周三才能开工）预隔离，不在图上。
	req.CalPersonalDays = proveHoliday(1, monday+1, monday+6)
	f = mustAdmitFrame(t, req)
	c = f.Card(CardSpec{})
	if got := c.PreExclusions(); len(got) != 1 || got[0].OpIdx != 5 {
		t.Fatalf("预隔离 %+v", got)
	}
	preds, succs = dispatchEdges(&c)
	if want := [][]uint32{nil, {0}, {0, 1}, nil, {3}, nil, nil}; !equalLists(preds, want) {
		t.Fatalf("隔离工序 5 后前道 %v，应为 %v", preds, want)
	}
	if want := [][]uint32{{1, 2}, {2}, nil, {4}, nil, nil, nil}; !equalLists(succs, want) {
		t.Fatalf("隔离工序 5 后后道 %v，应为 %v", succs, want)
	}
}

// TestCardMovableExtGroupBoundsAndDispatch 核 B1：在宿主合法分件汇合图（10A/B -> 20共同m0 -> 30共同m1 -> 40A待排/40B固定）上，
// 可移动合并外协组复用超节点归并组放行下界与硬闭截止（不污染 Frame.hard），派工图让同组成员共享组外前驱（无组内边）、
// 组外后道依赖全部成员；含固定成员的组保持固定语义不被误标为可移动。
func TestCardMovableExtGroupBoundsAndDispatch(t *testing.T) {
	c := newFillCase()
	c.req.GraphSearchEnabled = true
	g := c.group(2 * hourUs)
	a := c.pending()
	b := c.pending()
	c.req.SolveOps[a].Seq, c.req.SolveOps[a].HasPiece, c.req.SolveOps[a].PieceIdx = 1, true, 0
	c.req.SolveOps[b].Seq, c.req.SolveOps[b].HasPiece, c.req.SolveOps[b].PieceIdx = 1, true, 1
	m0 := c.member(g, wire.SolveOpPending, 0, 0, 0, a, b)
	m1 := c.member(g, wire.SolveOpPending, 0, 0, 0, m0)
	c.req.SolveOps[m0].Seq = 2
	c.req.SolveOps[m1].Seq = 3
	c.req.SolveOps[m0].HasMaterialDay, c.req.SolveOps[m0].MaterialDay = true, monday+1
	c.req.SolveOps[m1].HasMaterialDay, c.req.SolveOps[m1].MaterialDay = true, monday+2
	after := c.pending(m1)
	sFixed := c.seed(wire.SolveSeedPinned, 0, 0, at(monday+3, 12), at(monday+3, 13), nil, m1)
	c.req.SolveOps[after].Seq, c.req.SolveOps[after].HasPiece, c.req.SolveOps[after].PieceIdx = 4, true, 0
	c.req.SolveOps[sFixed].Seq, c.req.SolveOps[sFixed].HasPiece, c.req.SolveOps[sFixed].PieceIdx = 4, true, 1
	f := c.frame(t)
	hardBefore := slices.Clone(f.hard.rows)
	card := f.Card(CardSpec{})

	if !card.IsMovableExtGroup(g) {
		t.Fatalf("无固定成员的合并外协组 %d 应为可移动组", g)
	}
	wantRel := at(monday+2, 0)
	if card.ReleaseUs(int(m0)) != wantRel || card.ReleaseUs(int(m1)) != wantRel {
		t.Fatalf("组放行下界 m0=%d m1=%d，均应为 %d", card.ReleaseUs(int(m0)), card.ReleaseUs(int(m1)), wantRel)
	}
	wantFin := at(monday+3, 12)
	if fb0, ok0 := card.FinishBy(int(m0)); !ok0 || fb0 != wantFin {
		t.Fatalf("m0 组硬闭截止 (%d, %t)，应为 (%d, true)", fb0, ok0, wantFin)
	}
	if fb1, ok1 := card.FinishBy(int(m1)); !ok1 || fb1 != wantFin {
		t.Fatalf("m1 组硬闭截止 (%d, %t)，应为 (%d, true)", fb1, ok1, wantFin)
	}
	// f.hard 不被原地污染（m0 帧级自身放行仍为 monday+1）。
	if !slices.Equal(f.hard.rows, hardBefore) || f.hard.releaseUs(&f, int(m0)) != at(monday+1, 0) {
		t.Fatalf("Card 派生污染了 Frame.hard：m0 release=%d", f.hard.releaseUs(&f, int(m0)))
	}
	if !slices.Equal(card.DispatchPreds(int(m0)), []uint32{a, b}) || !slices.Equal(card.DispatchPreds(int(m1)), []uint32{a, b}) {
		t.Fatalf("同组成员应共享组外前驱 [%d %d]：m0=%v m1=%v", a, b, card.DispatchPreds(int(m0)), card.DispatchPreds(int(m1)))
	}
	if !slices.Equal(card.DispatchPreds(int(after)), []uint32{m0, m1}) || !slices.Equal(card.DispatchPreds(int(sFixed)), []uint32{m0, m1}) {
		t.Fatalf("组外后道应依赖全组成员 [%d %d]：after=%v fixed=%v", m0, m1, card.DispatchPreds(int(after)), card.DispatchPreds(int(sFixed)))
	}
	if !slices.Equal(card.DispatchSuccs(int(a)), []uint32{m0, m1}) || !slices.Equal(card.DispatchSuccs(int(b)), []uint32{m0, m1}) {
		t.Fatalf("组外前驱后道应指向全组成员：a=%v b=%v", card.DispatchSuccs(int(a)), card.DispatchSuccs(int(b)))
	}
	// 松弛不改原卡且同样保持组边界。
	relaxed := card.Relax([]uint32{a})
	if relaxed.ReleaseUs(int(m0)) != wantRel || !slices.Equal(f.hard.rows, hardBefore) {
		t.Fatal("Relax 破坏组边界或污染 Frame.hard")
	}

	// 含固定成员的合并外协组（solveFrame 组 0）不是可移动组。
	sf := mustAdmitFrame(t, solveFrame())
	sc := sf.Card(CardSpec{})
	if sc.IsMovableExtGroup(0) {
		t.Fatal("含固定种子的合并外协组不应标为可移动")
	}
}

// TestCheckPublicationSameGroupFixedEndpoint 核 B2：符合宿主准入的同组固定成员（钉死/保留底盘，且无异组固定后继）阻断未排同组前道时，
// CheckPublication 不发生 int32(-1) 转 uint32 下溢，直接消费已定型固定端点（工序身份、有效首开、FixedBasis 同源），
// 且严禁把同组固定成员首开写成另一成员的普通完工截止 FinishBy。
func TestCheckPublicationSameGroupFixedEndpoint(t *testing.T) {
	cases := []struct {
		name        string
		seedKind    wire.SolveSeedKind
		useFill     bool
		wantStartUs int64
		wantBasis   wire.FixedBasis
	}{
		{"同组钉死", wire.SolveSeedPinned, false, at(monday, 10), wire.FixedBasisBatchPinned},
		{"同组保留底盘", 0, true, at(monday, 10), wire.FixedBasisBaselineFill},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := newFillCase()
			g := c.group(2 * hourUs)
			pred := c.member(g, wire.SolveOpPending, 0, 0, 0)
			var succ uint32
			var spec CardSpec
			if tc.useFill {
				succ = c.member(g, wire.SolveOpPending, 0, 0, 0, pred)
				c.extFill(succ, at(monday, 10), at(monday, 12))
				spec.Fills = []uint32{0}
			} else {
				succ = c.member(g, wire.SolveOpHardSeed, tc.seedKind, at(monday, 10), at(monday, 12), pred)
			}
			f := c.frame(t)
			card := f.Card(spec)
			if _, bounded := card.FinishBy(int(pred)); bounded {
				t.Fatalf("同组固定成员首开不得写入另一成员的普通完工截止 FinishBy")
			}
			got, rejected := card.CheckPublication(nil)
			want := wire.SolveCardRejectionRow{
				Code:        wire.SolveRejectPredBlockedByFixed,
				OpIdx:       pred,
				SuccOpIdx:   succ,
				SuccStartUs: tc.wantStartUs,
				SuccBasis:   tc.wantBasis,
			}
			if !rejected || got != want {
				t.Fatalf("得 (%+v, %t)，期望 (%+v, true)", got, rejected, want)
			}
		})
	}
}
