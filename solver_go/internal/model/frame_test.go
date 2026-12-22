package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

func TestAdmitFrameAcceptsFixture(t *testing.T) {
	f := mustAdmitFrame(t, solveFrame())
	if f.OpCount() != 7 || f.Request().OperatorCount != 3 {
		t.Fatalf("工序数 %d、人员数 %d", f.OpCount(), f.Request().OperatorCount)
	}
	if f.StrategyCards() || f.PieceGraph() {
		t.Fatal("夹具没有底盘批次、没有分件")
	}
}

// 拓扑序按 (BatchIdx, Seq, OpIdx)（即 OrderRank）而不是行序；后道按 OpIdx 升序（与前道宿主原序无关）。
func TestFrameTopoFollowsOrderRankAndSuccsAscend(t *testing.T) {
	req := solveFrame()
	// 工序 2 的前道改成 0（原为 1），工序 1 的前道仍是 0：0 的后道是 {1, 2}；工序 1、2 互换 Seq，OrderRank 随之换成 0,2,1,...。
	req.SolvePreds[1].PredOpIdx = 0
	req.SolveOps[1].Seq, req.SolveOps[2].Seq = 3, 2
	req.SolveOps[1].OrderRank, req.SolveOps[2].OrderRank = 2, 1
	f := mustAdmitFrame(t, req)
	if got := f.TopoOrder(); !slices.Equal(got, []int{0, 2, 1, 3, 4, 5, 6}) {
		t.Fatalf("拓扑序 %v", got)
	}
	if got := f.Succs(0); !slices.Equal(got, []uint32{1, 2}) {
		t.Fatalf("工序 0 后道 %v", got)
	}
	// 两条前道：宿主原序 (1, 0) 保留，后道仍升序。
	req = solveFrame()
	req.SolveOps[2].PredCount = 2
	req.SolvePreds = slices.Insert(req.SolvePreds, 2, wire.SolvePredRow{PredOpIdx: 0})
	f = mustAdmitFrame(t, req)
	if got := f.Preds(2); !slices.Equal(got, []uint32{1, 0}) {
		t.Fatalf("工序 2 前道 %v", got)
	}
	if got := f.Succs(0); !slices.Equal(got, []uint32{1, 2}) {
		t.Fatalf("工序 0 后道 %v", got)
	}
}

func equalCandidate(a, b MachineCandidate) bool {
	return a.Machine == b.Machine && slices.Equal(a.Operators, b.Operators)
}

func TestDueExclusive(t *testing.T) {
	for _, c := range []struct {
		has   bool
		day   int32
		want  int64
		known bool
	}{
		{false, 0, 253_402_300_799_999_999, false}, // datetime.max（9999-12-31 23:59:59.999999）的纪元微秒
		{true, NoDueDay, NoDueUs, false},
		{true, NoDueDay - 1, int64(NoDueDay) * DayUs, true},
		{true, monday, at(monday+1, 0), true},
		{true, -2, -DayUs, true}, // 纪元前的交期
	} {
		if got, known := DueExclusive(c.has, c.day); got != c.want || known != c.known {
			t.Fatalf("DueExclusive(%v, %d) = (%d, %v)，应为 (%d, %v)", c.has, c.day, got, known, c.want, c.known)
		}
	}
}

// seedsFrame：工序 3 是自制实绩种子（两段历史：前一日 (机0,人0) 与自身 (机1,人1)），工序 6 是自制续占种子（一段历史 (机1,人1) 加
// 自身续占尾段 (机0,人0)）。
func seedsFrame() wire.SolveRequest {
	req := solveFrame()
	withSegs(wire.SolveSeedCompleted,
		wire.SolveSeedSegRow{MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday-1, 8), EndUs: at(monday-1, 9)}, ownTail)(&req)
	req.SolveOps[6].Role = wire.SolveOpHardSeed
	req.SolveSeeds = append(req.SolveSeeds, wire.SolveSeedRow{OpIdx: 6, Kind: wire.SolveSeedContinuation, HasMachine: true,
		HasOperator: true, StartUs: at(monday+1, 8), EndUs: at(monday+1, 9), SegCount: 2})
	req.SolveSeedSegs = append(req.SolveSeedSegs,
		wire.SolveSeedSegRow{MachineIdx: 1, OperatorIdx: 1, StartUs: at(monday-1, 10), EndUs: at(monday-1, 11)},
		wire.SolveSeedSegRow{MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday+1, 8), EndUs: at(monday+1, 9)})
	withActualStart(&req, 1)
	return req
}

func TestFrameSeedOccupanciesAndHistory(t *testing.T) {
	f := mustAdmitFrame(t, seedsFrame())
	o0, o1 := operatorRes(0), operatorRes(1)
	hist3 := []Occupancy{
		{Machine: 0, Operator: o0, StartUs: at(monday-1, 8), EndUs: at(monday-1, 9)},
		{Machine: 1, Operator: o1, StartUs: at(monday, 8), EndUs: at(monday, 9)},
	}
	if got := f.SeedOccupancies(0); !slices.Equal(got, hist3) || !slices.Equal(f.SeedHistory(0), hist3) {
		t.Fatalf("实绩种子占用 %+v、历史 %+v", got, f.SeedHistory(0))
	}
	occ6 := []Occupancy{
		{Machine: 1, Operator: o1, StartUs: at(monday-1, 10), EndUs: at(monday-1, 11)},
		{Machine: 0, Operator: o0, StartUs: at(monday+1, 8), EndUs: at(monday+1, 9)},
	}
	if got := f.SeedOccupancies(1); !slices.Equal(got, occ6) || !slices.Equal(f.SeedHistory(1), occ6[:1]) {
		t.Fatalf("续占种子占用 %+v、历史 %+v", got, f.SeedHistory(1))
	}
	if s, ok := f.SeedOf(6); !ok || s != 1 {
		t.Fatalf("工序 6 种子 (%d, %v)", s, ok)
	}

	// 正长自制的钉死与不重排时段整段占原设备、人员、没有历史；只有尾段的续占只占尾段、没有历史；点种子不占。
	whole := []Occupancy{{Machine: 1, Operator: o1, StartUs: at(monday, 8), EndUs: at(monday, 9)}}
	for _, c := range []struct {
		kind      wire.SolveSeedKind
		segs      []wire.SolveSeedSegRow
		point     bool
		occ, hist []Occupancy
	}{
		{wire.SolveSeedPinned, nil, false, whole, nil},
		{wire.SolveSeedHoldWindow, nil, false, whole, nil},
		{wire.SolveSeedContinuation, []wire.SolveSeedSegRow{ownTail}, false, whole, nil},
		{wire.SolveSeedCompleted, nil, true, nil, nil},
		{wire.SolveSeedPinned, nil, true, nil, nil},
	} {
		req := solveFrame()
		withSegs(c.kind, c.segs...)(&req)
		if c.point {
			req.SolveSeeds[0].EndUs = req.SolveSeeds[0].StartUs
		}
		f := mustAdmitFrame(t, req)
		if got := f.SeedOccupancies(0); !slices.Equal(got, c.occ) || !slices.Equal(f.SeedHistory(0), c.hist) {
			t.Fatalf("%v 点=%v：占用 %+v、历史 %+v", c.kind, c.point, got, f.SeedHistory(0))
		}
	}
}

func TestFrameChangeoverBgOrder(t *testing.T) {
	req := solveFrame()
	req.SolveChangeoverBg = []wire.SolveChangeoverBgRow{
		{MachineIdx: 1, OpID: 3, StartUs: 5, EndUs: 6},
		{MachineIdx: 0, OpID: 2, StartUs: 1, EndUs: 3},
		{MachineIdx: 0, OpID: 9, StartUs: 1, EndUs: 2},
		{MachineIdx: 0, OpID: 4, StartUs: 1, EndUs: 2},
		{MachineIdx: 0, OpID: 1, StartUs: 0, EndUs: 9},
	}
	f := mustAdmitFrame(t, req)
	ids := func(rows []wire.SolveChangeoverBgRow) []int64 {
		var out []int64
		for _, r := range rows {
			out = append(out, r.OpID)
		}
		return out
	}
	if got := ids(f.ChangeoverBg(0)); !slices.Equal(got, []int64{1, 4, 9, 2}) {
		t.Fatalf("设备 0 背景 %v", got)
	}
	if got := ids(f.ChangeoverBg(1)); !slices.Equal(got, []int64{3}) {
		t.Fatalf("设备 1 背景 %v", got)
	}
	if got := f.ChangeoverBg(2); len(got) != 0 {
		t.Fatalf("设备 2 背景 %v", got)
	}
}

// 候选扣掉未证资源；预设人员的候选逐授权行（设备升序）取；非 AutoAssign 不建设备索引与覆盖描述。
func TestFrameCandidatesVariants(t *testing.T) {
	m0, m1 := ResourceID(0), ResourceID(1)
	o0 := operatorRes(0)
	req := solveFrame()
	req.SolveOps[5].OperatorIdx = 0
	req.SolveUnproven = []wire.SolveUnprovenRow{{IsOperator: true, ResourceIdx: 1}}
	f := mustAdmitFrame(t, req)
	want2 := []MachineCandidate{
		{Machine: m0, Operators: []RankedOperator{{Operator: o0, Rank: 1}}},
		{Machine: m1, Operators: []RankedOperator{{Operator: o0, Rank: 0}}},
	}
	if got := f.candidates[2]; !slices.EqualFunc(got, want2, equalCandidate) {
		t.Fatalf("人员 1 未证时工序 2 候选 %+v", got)
	}
	if got := f.candidates[5]; !slices.EqualFunc(got, want2[1:], equalCandidate) {
		t.Fatalf("工序 5 候选 %+v", got)
	}

	req = solveFrame()
	req.SolveOps[5].WorkTypeIdx, req.SolveOps[5].OperatorIdx = 7, 0
	f = mustAdmitFrame(t, req)
	if got := f.candidates[5]; !slices.EqualFunc(got, want2, equalCandidate) {
		t.Fatalf("预设人员 0 做工种 7 的候选 %+v", got)
	}

	req = solveFrame()
	req.AutoAssign = false
	req.SolveOps[2].HasMachine, req.SolveOps[2].MachineIdx, req.SolveOps[2].HasOperator = true, 1, true
	req.SolveOps[5].HasMachine, req.SolveOps[5].MachineIdx = true, 1
	f = mustAdmitFrame(t, req)
	if got := f.candidates[2]; !slices.EqualFunc(got, want2[1:], equalCandidate) {
		t.Fatalf("非自动派工工序 2 候选 %+v", got)
	}
	if f.covers != nil || f.authLo != nil || f.typeMachines != nil {
		t.Fatal("非自动派工不建设备索引与覆盖描述")
	}
}

