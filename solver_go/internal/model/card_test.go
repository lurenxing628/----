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

// 急单争用资源测试的工种下标：B 排在最前，没有工种的行 WorkTypeIdx 缺省为 0，正落在资源池有键的 B 上。
const (
	rushB = iota
	rushA
	rushC
	rushD
)

// rushPoolCase 是 MarkHardRushResources 测试共用的帧（fillCase 的日历、窗口与人机状态，自动派工）：设备 m0 做 A、m1 做 A 与 B、m2 做 C；
// 人员 o0 未声明技能、o1 只有 A、o2 只有 B；授权 (m0,o0)(m0,o1)(m0,o2)(m1,o0)(m1,o2)(m2,o0)。待排自制工序 p1 两侧都不预设、工种 A，
// p2 只预设人员 o2、工种 B。于是硬底资源池的工种键是 A（m0、m1）与 B（m1），C 没有待排工序消费；p1 消费 m0、m1 上的授权（(m0,o2)
// 不算数：o2 不能做 m0 的任何工种），p2 消费 (m1,o2)；(m2,o0) 没有被消费。m1 做两个工种，设备上的人员还要按工种资格筛。
func rushPoolCase() (c *fillCase, p1, p2 uint32) {
	c = newFillCase()
	c.req.QualMachineTypes = []wire.RcMachineTypeInputRow{
		{MachineIdx: 0, WorkTypeIdx: rushA}, {MachineIdx: 1, WorkTypeIdx: rushB}, {MachineIdx: 1, WorkTypeIdx: rushA},
		{MachineIdx: 2, WorkTypeIdx: rushC},
	}
	c.req.SolveAuthorizations = []wire.SolveAuthorizationRow{
		{MachineIdx: 0, OperatorIdx: 0}, {MachineIdx: 0, OperatorIdx: 1}, {MachineIdx: 0, OperatorIdx: 2},
		{MachineIdx: 1, OperatorIdx: 0}, {MachineIdx: 1, OperatorIdx: 2}, {MachineIdx: 2, OperatorIdx: 0},
	}
	c.req.QualOperators[1].SkillsDeclared, c.req.QualOperators[2].SkillsDeclared = true, true
	c.req.QualSkills = []wire.RcSkillInputRow{{OperatorIdx: 1, WorkTypeIdx: rushA}, {OperatorIdx: 2, WorkTypeIdx: rushB}}
	p1 = c.pending()
	c.req.SolveOps[p1].WorkTypeIdx = rushA
	p2 = c.pending()
	c.req.SolveOps[p2].HasOperator, c.req.SolveOps[p2].OperatorIdx = true, 2
	return c, p1, p2
}

// rushProbe 追加一道自制硬底种子行（点种子，不占资源）作探针：typ 小于 0 表示没有工种，m、o 小于 0 表示该侧不预设。
func rushProbe(c *fillCase, typ, m, o int) uint32 {
	i := c.seed(wire.SolveSeedPinned, 0, 0, at(monday, 9), at(monday, 9), nil)
	op := &c.req.SolveOps[i]
	op.HasWorkType, op.WorkTypeIdx = typ >= 0, uint32(max(typ, 0))
	op.HasMachine, op.MachineIdx = m >= 0, uint32(max(m, 0))
	op.HasOperator, op.OperatorIdx = o >= 0, uint32(max(o, 0))
	return i
}

type rushCase struct {
	name string
	row  uint32
	want []ResourceID
}

// checkRushMarks 准入 c，逐条核硬底卡上 MarkHardRushResources 给行标记的资源（ResourceID 升序）。
func checkRushMarks(t *testing.T, c *fillCase, cases []rushCase) {
	t.Helper()
	f := c.frame(t)
	card := f.Card(CardSpec{})
	for _, k := range cases {
		used := make([]bool, card.ResourceCount())
		card.MarkHardRushResources(int(k.row), used)
		var got []ResourceID
		for r, on := range used {
			if on {
				got = append(got, ResourceID(r))
			}
		}
		if !slices.Equal(got, k.want) {
			t.Errorf("%s：标记 %v，应为 %v", k.name, got, k.want)
		}
	}
}

const rushNone = -1

var (
	rm0, rm1, rm2 = ResourceID(0), ResourceID(1), ResourceID(2)
	ro0, ro1, ro2 = operatorRes(0), operatorRes(1), operatorRes(2)
)

// TestMarkHardRushResources 核急单争用资源在硬底资源池上的全矩阵（口径见 rushPoolCase）：有效预设总算；两侧都不预设取工种键下的
// 设备，没有键（未消费的工种、没有工种）时什么都不标；只预设设备时键下有它才带上它的人员，没有键时照样带上；只预设人员时取他的消费
// 授权设备，有键时限在键下；设备上只算消费授权人员，m1 做两个工种时还要有该工种资格；双预设只标预设。
func TestMarkHardRushResources(t *testing.T) {
	c, p1, p2 := rushPoolCase()
	checkRushMarks(t, c, []rushCase{
		{"待排两侧都不预设：工种 A 的 m0、m1 与其上有 A 资格的人员（o2 只有 B）", p1, []ResourceID{rm0, rm1, ro0, ro1}},
		{"待排只预设人员：他的消费授权设备限在工种 B 的 m1", p2, []ResourceID{rm1, ro2}},
		{"两侧都不预设、未消费工种 C：不标（m2 做 C、(m2,o0) 有授权也不算）", rushProbe(c, rushC, rushNone, rushNone), nil},
		{"两侧都不预设、没有工种：不标", rushProbe(c, rushNone, rushNone, rushNone), nil},
		{"两侧都不预设、工种 B：m1 与其上有 B 资格的人员", rushProbe(c, rushB, rushNone, rushNone), []ResourceID{rm1, ro0, ro2}},
		{"只预设设备 m0、工种 B 有键但 m0 不在键下：只标预设", rushProbe(c, rushB, 0, rushNone), []ResourceID{rm0}},
		{"只预设设备 m1、工种 B 键下有它：带上 m1 的人员", rushProbe(c, rushB, 1, rushNone), []ResourceID{rm1, ro0, ro2}},
		{"只预设设备 m0、工种 C 没有键：带上 m0 上有 C 资格的人员（o1 只有 A）", rushProbe(c, rushC, 0, rushNone), []ResourceID{rm0, ro0}},
		{"只预设设备 m0、没有工种：只有未声明技能的人员算合格", rushProbe(c, rushNone, 0, rushNone), []ResourceID{rm0, ro0}},
		{"只预设设备 m2：它的授权没有被消费，没有人员", rushProbe(c, rushC, 2, rushNone), []ResourceID{rm2}},
		{"只预设人员 o0、工种 B：消费授权设备 m0、m1 限在键下的 m1", rushProbe(c, rushB, rushNone, 0), []ResourceID{rm1, ro0}},
		{"只预设人员 o0、工种 C 没有键：全部消费授权设备（不含未消费的 m2）", rushProbe(c, rushC, rushNone, 0), []ResourceID{rm0, rm1, ro0}},
		{"只预设人员 o0、没有工种：全部消费授权设备", rushProbe(c, rushNone, rushNone, 0), []ResourceID{rm0, rm1, ro0}},
		{"只预设人员 o2、工种 C 没有键：不算数的 (m0,o2) 不在内", rushProbe(c, rushC, rushNone, 2), []ResourceID{rm1, ro2}},
		{"只预设人员 o1、工种 A：消费授权设备 m0", rushProbe(c, rushA, rushNone, 1), []ResourceID{rm0, ro1}},
		{"双预设只标预设", rushProbe(c, rushA, 2, 1), []ResourceID{rm2, ro1}},
	})

	// 消费授权只收在用、可用时刻已证的人员：o1 停用或不明时 p1 在 m0 上只剩 o0，只预设 o1 的行没有消费授权设备。
	for _, k := range []struct {
		name string
		edit func(r *wire.SolveRequest)
	}{
		{"停用", func(r *wire.SolveRequest) { r.CalOperators[1].State = inactive }},
		{"不明", func(r *wire.SolveRequest) {
			r.SolveUnproven = []wire.SolveUnprovenRow{{IsOperator: true, ResourceIdx: 1}}
		}},
	} {
		c, p1, _ := rushPoolCase()
		k.edit(&c.req)
		checkRushMarks(t, c, []rushCase{
			{"人员 o1 " + k.name + "：p1", p1, []ResourceID{rm0, rm1, ro0}},
			{"人员 o1 " + k.name + "：只预设 o1", rushProbe(c, rushA, rushNone, 1), []ResourceID{ro1}},
		})
	}
}

// TestMarkHardRushResourcesSkillFilter 核工种资格筛的开关按相关设备（工种键下的设备）的完整工种数定：只预设设备 m0、工种 C（没有键）的
// 行带上 m0 上的人员，开关打开时只有有 C 资格的 o0，关闭时 o0、o1 都算。
func TestMarkHardRushResourcesSkillFilter(t *testing.T) {
	cases := []struct {
		name  string
		types []wire.RcMachineTypeInputRow
		want  []ResourceID
	}{
		{"m1 做 A、B：打开", nil, []ResourceID{rm0, ro0}},
		{"相关设备都只做一个工种：关闭", []wire.RcMachineTypeInputRow{
			{MachineIdx: 0, WorkTypeIdx: rushA}, {MachineIdx: 1, WorkTypeIdx: rushB}, {MachineIdx: 2, WorkTypeIdx: rushC},
		}, []ResourceID{rm0, ro0, ro1}},
		{"做多个工种的 m2 不是相关设备：仍关闭", []wire.RcMachineTypeInputRow{
			{MachineIdx: 0, WorkTypeIdx: rushA}, {MachineIdx: 1, WorkTypeIdx: rushB}, {MachineIdx: 2, WorkTypeIdx: rushC},
			{MachineIdx: 2, WorkTypeIdx: rushD},
		}, []ResourceID{rm0, ro0, ro1}},
		{"相关设备 m0 另做键外工种 C：按完整工种数打开", []wire.RcMachineTypeInputRow{
			{MachineIdx: 0, WorkTypeIdx: rushA}, {MachineIdx: 0, WorkTypeIdx: rushC}, {MachineIdx: 1, WorkTypeIdx: rushB},
			{MachineIdx: 2, WorkTypeIdx: rushC},
		}, []ResourceID{rm0, ro0}},
	}
	for _, k := range cases {
		c, _, _ := rushPoolCase()
		if k.types != nil {
			c.req.QualMachineTypes = k.types
		}
		checkRushMarks(t, c, []rushCase{{k.name, rushProbe(c, rushC, 0, rushNone), k.want}})
	}
}

