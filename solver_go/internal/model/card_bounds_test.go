package model

import (
	"cmp"
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// boundRequest 是一帧合法的 CMD_SOLVE 请求：两周日历（策略日 monday-1 .. monday+13，工作日 08:00–16:00、周末休息），机台 2 台、
// 人员 3 名都在用，两台机台都做工种 0、六对机人都有主授权；批次 0 普通、批次 1 急件，都在在用底盘里，进度起点都是排产起点
// monday 08:00。各行 PredCount 按 preds 填，RefRank 取行号（要别的名次的测试自己改），OrderRank 按宿主口径取 (BatchIdx, Seq,
// OpIdx) 升序的名次（夹具让前道在这个序里在前），没给工时的活动单道外协取 1 小时周期。
func boundRequest(ops []wire.SolveOpRow, preds [][]uint32) wire.SolveRequest {
	req := wire.SolveRequest{
		AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: wire.SolveDepthFast, Objective: wire.SolveObjMinTardiness,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		AutoAssign: true, MachineCount: 2, OperatorCount: 3, CalFirstDay: monday - 1, CalLastDay: monday + 13,
		WindowStartUs: at(monday, 8), WindowEndExclUs: at(monday+14, 0),
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 16 * 60}},
		CalMachines:   []wire.CalMachineRow{{State: active}, {State: active}},
		CalOperators: []wire.CalOperatorRow{
			{State: active, Shift: wire.CalShiftNone, MaxMachines: 1}, {State: active, Shift: wire.CalShiftNone, MaxMachines: 1}, {State: active, Shift: wire.CalShiftNone, MaxMachines: 1},
		},
		QualMachineTypes: []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 0}, {MachineIdx: 1, WorkTypeIdx: 0}},
		QualOperators:    make([]wire.RcOperatorInputRow, 3),
		SolveBatches: []wire.SolveBatchRow{
			{Priority: wire.SolvePriorityNormal, BaseUs: at(monday, 8), InChassis: true},
			{Priority: wire.SolvePriorityUrgent, BaseUs: at(monday, 8), InChassis: true},
		},
		SolveOps: ops,
	}
	for m := range uint32(2) {
		for o := range uint32(3) {
			req.SolveAuthorizations = append(req.SolveAuthorizations, wire.SolveAuthorizationRow{MachineIdx: m, OperatorIdx: o, IsPrimary: true})
		}
	}
	for i := range req.SolveOps {
		op := &req.SolveOps[i]
		op.OpID, op.RefRank, op.OrderRank = int64(10*(i+1)), uint32(i), uint32(i)
		if !op.External {
			op.HasWorkType = true
		}
		if op.Role != wire.SolveOpInactive && op.External && !op.HasExtGroup && op.WorkUs == 0 {
			op.WorkUs = hourUs
		}
		if i < len(preds) {
			op.PredCount = uint32(len(preds[i]))
			for _, p := range preds[i] {
				req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: p})
			}
		}
	}
	order := make([]int, len(req.SolveOps))
	for i := range order {
		order[i] = i
	}
	slices.SortFunc(order, func(i, j int) int {
		a, b := &req.SolveOps[i], &req.SolveOps[j]
		return cmp.Or(cmp.Compare(a.BatchIdx, b.BatchIdx), cmp.Compare(a.Seq, b.Seq), cmp.Compare(i, j))
	})
	for rank, i := range order {
		req.SolveOps[i].OrderRank = uint32(rank)
	}
	return req
}

func boundAdmit(t *testing.T, req wire.SolveRequest) Frame {
	t.Helper()
	f, rejection, ok := AdmitFrame(&req)
	if !ok {
		t.Fatalf("合法请求被拒：%+v", rejection)
	}
	return f
}

// boundClock 把时刻写成相对 monday 的“d天 时:分”。
func boundClock(us int64) string {
	day, rest := us/dayUs, us%dayUs
	return fmt.Sprintf("d%d %02d:%02d", day-int64(monday), rest/hourUs, rest%hourUs/(hourUs/60))
}

var boundBasisName = map[wire.FixedBasis]string{
	wire.FixedBasisActual: "实开", wire.FixedBasisMergedExternalGroup: "组派生", wire.FixedBasisBatchPinned: "钉死",
	wire.FixedBasisHoldWindow: "不重排", wire.FixedBasisBaselineFill: "沿用原计划",
}

// boundFormat 是一张卡固定端点的可读快照：每行一条，固定安排写完工，其余写放行下界；有可达异组固定前道写其完工，有可达异组固定
// 后继写行号、首开与依据。
func boundFormat(f *Frame, b *boundResult) string {
	var lines []string
	for i, r := range b.rows {
		var s strings.Builder
		fmt.Fprintf(&s, "行%d", i)
		if r.seeded {
			fmt.Fprintf(&s, " 固定至%s", boundClock(r.seedEndUs))
		} else {
			fmt.Fprintf(&s, " 放行%s", boundClock(b.releaseUs(f, i)))
		}
		if r.hasPred {
			fmt.Fprintf(&s, " 前道完工%s", boundClock(r.predEndUs))
		}
		if by, ok := b.finishBy(i); ok {
			fmt.Fprintf(&s, " 后继行%d@%s(%s)", r.succ, boundClock(by), boundBasisName[r.succBasis])
		}
		lines = append(lines, s.String())
	}
	return strings.Join(lines, "\n")
}

func boundExpect(t *testing.T, name, got, want string) {
	t.Helper()
	if got != want {
		t.Fatalf("%s\n得：\n%s\n应为：\n%s", name, got, want)
	}
}

// boundChainRequest：批次 0 一条链 行0→1→2→3→4→5。行0 是已完工外协种子 [d0 08:00, d0 10:00)（实开 d0 08:00）；行1 待排自制，物料
// d1 到齐；行2 待料跳过（Inactive）；行3 是暂停的待排自制（实开 d1 09:00，执行放行 d1 12:00）；行4 待排外协，底盘原安排
// [d2 08:00, d2 12:00)；行5 是钉死外协种子 [d3 08:00, d3 10:00)。
func boundChainRequest() wire.SolveRequest {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpHardSeed, External: true, Seq: 1, HasFirstStart: true, FirstStartUs: at(monday, 8)},
		{Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs, HasMaterialDay: true, MaterialDay: monday + 1},
		{Role: wire.SolveOpInactive, Seq: 3},
		{Role: wire.SolveOpPending, Seq: 4, WorkUs: hourUs, HasFirstStart: true, FirstStartUs: at(monday+1, 9),
			HasExecRelease: true, ExecReleaseUs: at(monday+1, 12)},
		{Role: wire.SolveOpPending, External: true, Seq: 5, WorkUs: 4 * hourUs},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 6, WorkUs: 2 * hourUs},
	}, [][]uint32{nil, {0}, {1}, {2}, {3}, {4}})
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 0, Kind: wire.SolveSeedCompleted, StartUs: at(monday, 8), EndUs: at(monday, 10)},
		{OpIdx: 5, Kind: wire.SolveSeedPinned, StartUs: at(monday+3, 8), EndUs: at(monday+3, 10)},
	}
	req.SolveFills = []wire.SolveFillRow{{OpIdx: 4, StartUs: at(monday+2, 8), EndUs: at(monday+2, 12)}}
	return req
}

// TestBoundWindowsChain：固定端点穿过待料行传播；暂停工序的实开是上游的截止、它自己的放行取执行放行；保留底盘后它成为上游更早的
// 截止与下游更晚的前道完工。
func TestBoundWindowsChain(t *testing.T) {
	f := boundAdmit(t, boundChainRequest())
	hard := f.boundWindows(nil)
	boundExpect(t, "硬底卡", boundFormat(&f, &hard), strings.Join([]string{
		"行0 固定至d0 10:00 后继行3@d1 09:00(实开)",
		"行1 放行d1 00:00 前道完工d0 10:00 后继行3@d1 09:00(实开)",
		"行2 放行d0 10:00 前道完工d0 10:00 后继行3@d1 09:00(实开)",
		"行3 放行d1 12:00 前道完工d0 10:00 后继行5@d3 08:00(钉死)",
		"行4 放行d0 10:00 前道完工d0 10:00 后继行5@d3 08:00(钉死)",
		"行5 固定至d3 10:00 前道完工d0 10:00",
	}, "\n"))
	card := f.boundWindows([]uint32{0})
	boundExpect(t, "保留底盘行4", boundFormat(&f, &card), strings.Join([]string{
		"行0 固定至d0 10:00 后继行3@d1 09:00(实开)",
		"行1 放行d1 00:00 前道完工d0 10:00 后继行3@d1 09:00(实开)",
		"行2 放行d0 10:00 前道完工d0 10:00 后继行3@d1 09:00(实开)",
		"行3 放行d1 12:00 前道完工d0 10:00 后继行4@d2 08:00(沿用原计划)",
		"行4 固定至d2 12:00 前道完工d0 10:00 后继行5@d3 08:00(钉死)",
		"行5 固定至d3 10:00 前道完工d2 12:00",
	}, "\n"))
	boundExpect(t, "准入时建的硬底", boundFormat(&f, &f.hard), boundFormat(&f, &hard))
}

// TestBoundWindowsGroups：同合并外协组的固定端点不约束组内成员，取异组的那一槽；本行无组时组内端点照常约束。批次 1：行0 是组 0 派生
// 种子 [d0 08:00, d1 08:00)，行1 待排组 0 成员，行2 待排自制，行3 是组 1 派生种子 [d2 08:00, d3 08:00)，行4 待排组 1 成员；另有
// 不相连的行5（组 1 不重排时段种子 [d4 08:00, d4 09:00)）。
func TestBoundWindowsGroups(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, External: true, Seq: 1, HasExtGroup: true, ExtGroupIdx: 0},
		{BatchIdx: 1, Role: wire.SolveOpPending, External: true, Seq: 2, HasExtGroup: true, ExtGroupIdx: 0},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 3, WorkUs: hourUs},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, External: true, Seq: 4, HasExtGroup: true, ExtGroupIdx: 1},
		{BatchIdx: 1, Role: wire.SolveOpPending, External: true, Seq: 5, HasExtGroup: true, ExtGroupIdx: 1},
		{BatchIdx: 0, Role: wire.SolveOpHardSeed, External: true, Seq: 1, WorkUs: hourUs},
	}, [][]uint32{nil, {0}, {1}, {2}, {3}})
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: dayUs}, {TotalUs: dayUs}}
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 0, Kind: wire.SolveSeedGroupDerived, StartUs: at(monday, 8), EndUs: at(monday+1, 8)},
		{OpIdx: 3, Kind: wire.SolveSeedGroupDerived, StartUs: at(monday+2, 8), EndUs: at(monday+3, 8)},
		{OpIdx: 5, Kind: wire.SolveSeedHoldWindow, StartUs: at(monday+4, 8), EndUs: at(monday+4, 9)},
	}
	f := boundAdmit(t, req)
	hard := f.boundWindows(nil)
	boundExpect(t, "合并外协组", boundFormat(&f, &hard), strings.Join([]string{
		"行0 固定至d1 08:00 后继行3@d2 08:00(组派生)",
		"行1 放行d0 08:00 后继行3@d2 08:00(组派生)",
		"行2 放行d1 08:00 前道完工d1 08:00 后继行3@d2 08:00(组派生)",
		"行3 固定至d3 08:00 前道完工d1 08:00",
		"行4 放行d1 08:00 前道完工d1 08:00",
		"行5 固定至d4 09:00",
	}, "\n"))
}

// TestBoundSuccTie：两道固定后继首开相同时取工序行小者，与传播先后无关；工序行 0 也能是后继。
func TestBoundSuccTie(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpHardSeed, External: true, Seq: 2},
		{Role: wire.SolveOpPending, External: true, Seq: 1, WorkUs: hourUs},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 3},
	}, [][]uint32{{1}, nil, {1}})
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 2, Kind: wire.SolveSeedPinned, StartUs: at(monday, 10), EndUs: at(monday, 11)},
		{OpIdx: 0, Kind: wire.SolveSeedHoldWindow, StartUs: at(monday, 10), EndUs: at(monday, 12)},
	}
	f := boundAdmit(t, req)
	b := f.boundWindows(nil)
	if by, ok := b.finishBy(1); !ok || by != at(monday, 10) || b.rows[1].succ != 0 || b.rows[1].succBasis != wire.FixedBasisHoldWindow {
		t.Fatalf("并列首开应取行 0：%+v", b.rows[1])
	}
}

// TestBoundReleaseUs：放行下界取批次进度起点、物料到齐日零点、执行放行与固定前道完工之大者，各项都可能是最大者。
func TestBoundReleaseUs(t *testing.T) {
	base := at(monday, 9)
	cases := []struct {
		name string
		op   wire.SolveOpRow
		pred int64
		want int64
	}{
		{"只有进度起点", wire.SolveOpRow{}, 0, base},
		{"物料日零点早于进度起点", wire.SolveOpRow{HasMaterialDay: true, MaterialDay: monday}, 0, base},
		{"物料日零点最晚", wire.SolveOpRow{HasMaterialDay: true, MaterialDay: monday + 2}, at(monday+1, 0), at(monday+2, 0)},
		{"执行放行最晚", wire.SolveOpRow{HasMaterialDay: true, MaterialDay: monday + 1, HasExecRelease: true, ExecReleaseUs: at(monday+1, 3)},
			at(monday, 20), at(monday+1, 3)},
		{"固定前道完工最晚", wire.SolveOpRow{HasExecRelease: true, ExecReleaseUs: at(monday, 10)}, at(monday, 11), at(monday, 11)},
	}
	for _, c := range cases {
		op := c.op
		op.Role, op.WorkUs = wire.SolveOpPending, hourUs
		req := boundRequest([]wire.SolveOpRow{op}, nil)
		req.SolveBatches[0].BaseUs = base
		f := boundAdmit(t, req)
		b := boundResult{rows: []boundRow{{hasPred: c.pred != 0, predEndUs: c.pred, succ: -1}}}
		if got := b.releaseUs(&f, 0); got != c.want {
			t.Errorf("%s：放行 %s，应为 %s", c.name, boundClock(got), boundClock(c.want))
		}
	}
}

// TestBoundViolatesOrder：底盘原安排越过硬底固定端点的前后顺序（A 卡 S4）。行0 是组 0 派生种子 [d0 08:00, d1 08:00)，行1 是待排组 0
// 成员、前道行0；行2 是已完工外协种子 [d0 08:00, d0 10:00)，行3 待排外协、前道行2、后道行4；行4 是钉死种子 [d0 14:00, d0 16:00)。
func TestBoundViolatesOrder(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpHardSeed, External: true, Seq: 1, HasExtGroup: true},
		{Role: wire.SolveOpPending, External: true, Seq: 2, HasExtGroup: true},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, External: true, Seq: 1, HasFirstStart: true, FirstStartUs: at(monday, 8)},
		{BatchIdx: 1, Role: wire.SolveOpPending, External: true, Seq: 2, WorkUs: hourUs},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, External: true, Seq: 3},
	}, [][]uint32{nil, {0}, nil, {2}, {3}})
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: dayUs}}
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 0, Kind: wire.SolveSeedGroupDerived, StartUs: at(monday, 8), EndUs: at(monday+1, 8)},
		{OpIdx: 2, Kind: wire.SolveSeedCompleted, StartUs: at(monday, 8), EndUs: at(monday, 10)},
		{OpIdx: 4, Kind: wire.SolveSeedPinned, StartUs: at(monday, 14), EndUs: at(monday, 16)},
	}
	f := boundAdmit(t, req)
	cases := []struct {
		name       string
		row        int
		start, end int64
		bad        bool
	}{
		{"同组固定前道不约束", 1, at(monday, 8), at(monday+1, 8), false},
		{"恰在前道完工时开工", 3, at(monday, 10), at(monday, 11), false},
		{"早于前道完工开工", 3, at(monday, 10) - 1, at(monday, 11), true},
		{"恰在后道首开时完工", 3, at(monday, 13), at(monday, 14), false},
		{"晚于后道首开完工", 3, at(monday, 13), at(monday, 14) + 1, true},
	}
	for _, c := range cases {
		if bad := f.hard.violatesOrder(c.row, c.start, c.end); bad != c.bad {
			t.Errorf("%s：越过前后顺序 %v，应为 %v", c.name, bad, c.bad)
		}
	}
}

// boundRandom 是一帧随机请求：n 行分属两批，前道只取同批更早的行（无环，序号即行号），外协行随机进三个合并外协组之一（组成员工时为 0，周期是组的
// 1 小时，同组的种子与底盘候选复用组里先出现那条安排的起止）；待料跳过的行没有工时；硬底种子（自制的已完工带一段历史实占，续占只给自制、只有它自身这一段）、执行
// 首次实开（已完工与续占种子、暂停的待排行）与底盘候选各随机，时刻都在两周日历内。
func boundRandom(next func(int) int, n int) wire.SolveRequest {
	ops := make([]wire.SolveOpRow, n)
	preds := make([][]uint32, n)
	times := boundRand(next, 4*n)
	tick := func() int64 { v := times[0]; times = times[1:]; return at(monday, 8) + int64(v)*hourUs/2 }
	var seeds []wire.SolveSeedRow
	var fills []wire.SolveFillRow
	var groupCycle [3][2]int64
	var segs []wire.SolveSeedSegRow
	for i := range ops {
		op := &ops[i]
		op.BatchIdx, op.Seq, op.WorkUs = uint32(next(2)), int64(i), hourUs
		op.External = next(2) == 0
		if op.External && next(3) > 0 {
			op.HasExtGroup, op.ExtGroupIdx, op.WorkUs = true, uint32(next(3)), 0
		}
		for _, p := range boundRand(next, i) {
			if next(3) == 0 && ops[p].BatchIdx == op.BatchIdx {
				preds[i] = append(preds[i], uint32(p))
			}
		}
		switch next(4) {
		case 0:
			op.Role, op.WorkUs = wire.SolveOpInactive, 0
		case 1:
			op.Role = wire.SolveOpHardSeed
			kind := wire.SolveSeedKind(1 + next(5))
			if kind == wire.SolveSeedGroupDerived && !op.HasExtGroup {
				kind = wire.SolveSeedPinned
			}
			if kind == wire.SolveSeedContinuation && op.External {
				kind = wire.SolveSeedCompleted
			}
			start := tick()
			end := start + int64(1+next(4))*hourUs/4
			if op.HasExtGroup {
				if span := groupCycle[op.ExtGroupIdx]; span[1] != 0 {
					start, end = span[0], span[1]
				}
				groupCycle[op.ExtGroupIdx] = [2]int64{start, end}
			}
			if kind == wire.SolveSeedCompleted || kind == wire.SolveSeedContinuation {
				op.HasFirstStart, op.FirstStartUs = true, start
			}
			seed := wire.SolveSeedRow{OpIdx: uint32(i), Kind: kind, StartUs: start, EndUs: end}
			seed.HasMachine, seed.HasOperator = !op.External, !op.External
			if kind == wire.SolveSeedContinuation || kind == wire.SolveSeedCompleted && !op.External {
				seed.SegCount = 1
				segs = append(segs, wire.SolveSeedSegRow{StartUs: start, EndUs: end})
			}
			seeds = append(seeds, seed)
		default:
			op.Role = wire.SolveOpPending
			if next(3) == 0 {
				op.HasFirstStart, op.FirstStartUs = true, tick()
				op.HasExecRelease, op.ExecReleaseUs = true, tick()
			}
			if next(2) == 0 {
				start := tick()
				end := start + int64(1+next(4))*hourUs/4
				if op.HasExtGroup {
					if span := groupCycle[op.ExtGroupIdx]; span[1] != 0 {
						start, end = span[0], span[1]
					}
					groupCycle[op.ExtGroupIdx] = [2]int64{start, end}
				}
				fill := wire.SolveFillRow{OpIdx: uint32(i), StartUs: start, EndUs: end}
				fill.HasMachine, fill.HasOperator = !op.External, !op.External
				fills = append(fills, fill)
			}
		}
	}
	slices.SortFunc(fills, func(a, b wire.SolveFillRow) int {
		return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.OpIdx, b.OpIdx))
	})
	req := boundRequest(ops, preds)
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: hourUs}, {TotalUs: hourUs}, {TotalUs: hourUs}}
	req.SolveSeeds, req.SolveSeedSegs, req.SolveFills = seeds, segs, fills
	return req
}

// boundRand 是 0..n-1 的一个随机排列。
func boundRand(next func(int) int, n int) []int {
	out := make([]int, n)
	for i := range out {
		out[i] = i
	}
	for i := n - 1; i > 0; i-- {
		j := next(i + 1)
		out[i], out[j] = out[j], out[i]
	}
	return out
}

func boundNext(seed uint64) func(int) int {
	state := seed
	return func(n int) int {
		state = state*6364136223846793005 + 1442695040888963407
		return int(state>>33) % n
	}
}

// boundOracle 是逐行暴力求的固定端点：沿前道（后道）做深度优先，取全部可达且与本行异组的固定完工最大者（固定首开按 (首开, 工序行)
// 最小者）。
func boundOracle(f *Frame, fills []uint32) []boundRow {
	req := f.Request()
	n := len(req.SolveOps)
	end, start := make([]int64, n), make([]int64, n)
	hasEnd, hasStart := make([]bool, n), make([]bool, n)
	basis := make([]wire.FixedBasis, n)
	fixed := func(row int, s, e int64, b wire.FixedBasis, planned bool) {
		end[row], hasEnd[row] = e, true
		if planned && !req.SolveOps[row].HasFirstStart {
			start[row], hasStart[row], basis[row] = s, true, b
		}
	}
	// 执行实绩种子的首开只取执行首次实开；其余固定安排没有实开时取原安排起点，依据按种子来源。
	planBasis := map[wire.SolveSeedKind]wire.FixedBasis{
		wire.SolveSeedGroupDerived: wire.FixedBasisMergedExternalGroup,
		wire.SolveSeedPinned:       wire.FixedBasisBatchPinned,
		wire.SolveSeedHoldWindow:   wire.FixedBasisHoldWindow,
	}
	for i, op := range req.SolveOps {
		if op.HasFirstStart {
			start[i], hasStart[i], basis[i] = op.FirstStartUs, true, wire.FixedBasisActual
		}
	}
	for _, s := range req.SolveSeeds {
		b, planned := planBasis[s.Kind]
		fixed(int(s.OpIdx), s.StartUs, s.EndUs, b, planned)
	}
	for _, k := range fills {
		fl := req.SolveFills[k]
		fixed(int(fl.OpIdx), fl.StartUs, fl.EndUs, wire.FixedBasisBaselineFill, true)
	}
	reach := func(from int, next func(int) []uint32) []int {
		seen := make([]bool, n)
		var out []int
		var visit func(int)
		visit = func(r int) {
			for _, q := range next(r) {
				if !seen[q] {
					seen[q] = true
					out = append(out, int(q))
					visit(int(q))
				}
			}
		}
		visit(from)
		return out
	}
	rows := make([]boundRow, n)
	for i := range rows {
		g := f.Group(i)
		rows[i] = boundRow{seeded: hasEnd[i], succ: -1}
		if hasEnd[i] {
			rows[i].seedEndUs = end[i]
		}
		for _, q := range reach(i, f.Preds) {
			if hasEnd[q] && !f.Group(q).Same(g) && (!rows[i].hasPred || end[q] > rows[i].predEndUs) {
				rows[i].hasPred, rows[i].predEndUs = true, end[q]
			}
		}
		for _, q := range reach(i, f.Succs) {
			r := &rows[i]
			if hasStart[q] && !f.Group(q).Same(g) && (r.succ < 0 || start[q] < r.succStartUs || start[q] == r.succStartUs && q < int(r.succ)) {
				r.succ, r.succStartUs, r.succBasis = int32(q), start[q], basis[q]
			}
		}
	}
	return rows
}

// TestBoundWindowsOracle：随机工艺图、合并外协组、硬底种子、执行实开与底盘保留子集上，boundWindows 与逐行暴力参照逐字段相同；
// 准入时建的硬底端点就是 boundWindows(nil)。
func TestBoundWindowsOracle(t *testing.T) {
	next := boundNext(20261216)
	groupedPred, groupedSucc, filled := 0, 0, 0
	for round := 0; round < 300; round++ {
		f := boundAdmit(t, boundRandom(next, 1+next(16)))
		var fills []uint32
		for k := range f.Request().SolveFills {
			if next(2) == 0 {
				fills = append(fills, uint32(k))
			}
		}
		filled += len(fills)
		for _, set := range [][]uint32{nil, fills} {
			got, want := f.boundWindows(set).rows, boundOracle(&f, set)
			for i := range want {
				if got[i] != want[i] {
					t.Fatalf("第 %d 轮 fills=%v 行 %d：得 %+v，参照 %+v", round, set, i, got[i], want[i])
				}
				if f.Group(i).Has && want[i].hasPred {
					groupedPred++
				}
				if f.Group(i).Has && want[i].succ >= 0 {
					groupedSucc++
				}
			}
		}
		if !slices.Equal(f.hard.rows, f.boundWindows(nil).rows) {
			t.Fatalf("第 %d 轮：准入时建的硬底端点与 boundWindows(nil) 不同", round)
		}
	}
	if groupedPred == 0 || groupedSucc == 0 || filled == 0 {
		t.Fatalf("随机样本没有覆盖有组行的异组端点或底盘保留：%d %d %d", groupedPred, groupedSucc, filled)
	}
}

// TestBoundFillsTighten：保留更多底盘只会收紧时窗——两张卡都不是固定安排的行，放行下界不降、截止不升（有截止的仍有截止）。
func TestBoundFillsTighten(t *testing.T) {
	next := boundNext(7)
	tightened := 0
	for round := 0; round < 300; round++ {
		f := boundAdmit(t, boundRandom(next, 1+next(16)))
		var small, large []uint32
		for k := range f.Request().SolveFills {
			switch next(3) {
			case 0:
				small = append(small, uint32(k))
				large = append(large, uint32(k))
			case 1:
				large = append(large, uint32(k))
			}
		}
		a, b := f.boundWindows(small), f.boundWindows(large)
		for i := range a.rows {
			if a.rows[i].seeded || b.rows[i].seeded {
				continue
			}
			ra, rb := a.releaseUs(&f, i), b.releaseUs(&f, i)
			fa, oka := a.finishBy(i)
			fb, okb := b.finishBy(i)
			if rb < ra || oka && (!okb || fb > fa) {
				t.Fatalf("第 %d 轮行 %d：%v 的时窗 [%d, %d %v] 比 %v 的 [%d, %d %v] 松", round, i, large, rb, fb, okb, small, ra, fa, oka)
			}
			if rb > ra || okb && (!oka || fb < fa) {
				tightened++
			}
		}
	}
	if tightened == 0 {
		t.Fatal("随机样本里保留底盘从未收紧过时窗")
	}
}
