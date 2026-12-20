package eval

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// TestBoundViolations：开工早于下界才违反，恰在下界上合法。
func TestBoundViolations(t *testing.T) {
	req := frame(wire.EvalModeValidateOnly, 0, 0)
	req.BoundQueries = []wire.EvalBoundQueryRow{
		{StartUs: hm(9, 0), BoundUs: hm(10, 0)},
		{StartUs: hm(10, 0), BoundUs: hm(10, 0)},
		{StartUs: hm(11, 0), BoundUs: hm(10, 0)},
		{StartUs: hm(7, 59), BoundUs: hm(8, 0)},
	}
	requireEqual(t, "下界违反", run(t, req).BoundViolations, []wire.EvalIndexRow{{Idx: 0}, {Idx: 3}})
}

// TestPredIssuesOrder：先草稿行的前序边（逐边先缺失/失效、后完工下界倒挂），再逐组比较合并外协组相邻成员，最后已开工无槽工序的
// 前序边；完工下界恰等于目标开工不算倒挂，没有下界的边不比。
func TestPredIssuesOrder(t *testing.T) {
	req := frame(wire.EvalModeValidateOnly, 0, 0)
	req.PredRowEdgeCount = 3
	req.PredEdges = []wire.EvalPredEdgeRow{
		{TargetStartUs: hm(10, 0), Presence: wire.PredPresent, HasBound: true, BoundFinishUs: hm(11, 0)},
		{TargetStartUs: hm(10, 0), Presence: wire.PredInactive, HasBound: true, BoundFinishUs: hm(10, 0)},
		{TargetStartUs: hm(10, 0), Presence: wire.PredMissing, BoundFinishUs: hm(12, 0)},
		{TargetStartUs: hm(9, 0), Presence: wire.PredMissing, HasBound: true, BoundFinishUs: hm(9, 30)},
		{TargetStartUs: hm(9, 0), Presence: wire.PredPresent},
	}
	a, b := wire.EvalSpanRow{StartUs: hm(8, 0), EndUs: hm(20, 0)}, wire.EvalSpanRow{StartUs: hm(8, 0), EndUs: hm(21, 0)}
	req.SplitGroups = []wire.EvalCountRow{{Count: 3}, {Count: 2}, {Count: 2}}
	req.SplitMembers = []wire.EvalSpanRow{a, a, b, a, a, b, {StartUs: hm(9, 0), EndUs: hm(21, 0)}}
	requireEqual(t, "前序问题", run(t, req).PredIssues, []wire.EvalPredIssueRow{
		{Code: wire.ViolationPrecedence, Idx: 0},
		{Code: wire.ViolationPredecessorInactive, Idx: 1},
		{Code: wire.ViolationPredecessorMissing, Idx: 2},
		{Code: wire.ViolationExternalGroupSplit, Idx: 2},
		{Code: wire.ViolationExternalGroupSplit, Idx: 6},
		{Code: wire.ViolationPredecessorMissing, Idx: 3},
		{Code: wire.ViolationPrecedence, Idx: 3},
	})

	allRows := frame(wire.EvalModeValidateOnly, 0, 0)
	allRows.PredRowEdgeCount = 2
	allRows.PredEdges = []wire.EvalPredEdgeRow{
		{TargetStartUs: hm(10, 0), Presence: wire.PredInactive},
		{TargetStartUs: hm(10, 0), HasBound: true, BoundFinishUs: hm(10, 1)},
	}
	requireEqual(t, "全部是行边", run(t, allRows).PredIssues, []wire.EvalPredIssueRow{
		{Code: wire.ViolationPredecessorInactive, Idx: 0}, {Code: wire.ViolationPrecedence, Idx: 1},
	})
}

func adoptSeg(start, end int64, history bool, machine, operator int) wire.EvalAdoptSegmentRow {
	s := wire.EvalAdoptSegmentRow{StartUs: start, EndUs: end, IsHistory: history}
	if machine != none {
		s.HasMachine, s.MachineIdx = true, uint32(machine)
	}
	if operator != none {
		s.HasOperator, s.OperatorIdx = true, uint32(operator)
	}
	return s
}

// TestAdoptOverlap：计划段互撞或计划段与历史实占互撞拦下；历史实占彼此重叠、端点相接、不同资源上的段都合法；同一段的设备
// 与人员各进一条时间轴。
func TestAdoptOverlap(t *testing.T) {
	cases := []struct {
		name string
		segs []wire.EvalAdoptSegmentRow
		want bool
	}{
		{"计划段互撞", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(10, 0), false, 0, none), adoptSeg(hm(9, 0), hm(11, 0), false, 0, none)}, true},
		{"计划段首尾相接", []wire.EvalAdoptSegmentRow{adoptSeg(hm(9, 0), hm(11, 0), false, 0, none), adoptSeg(hm(8, 0), hm(9, 0), false, 0, none)}, false},
		{"历史段彼此重叠", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(10, 0), true, 0, none), adoptSeg(hm(9, 0), hm(11, 0), true, 0, none)}, false},
		{"历史段之后开工的计划段", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(10, 0), true, 0, none), adoptSeg(hm(9, 0), hm(11, 0), false, 0, none)}, true},
		{"计划段之后开工的历史段", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(10, 0), false, 0, none), adoptSeg(hm(9, 0), hm(11, 0), true, 0, none)}, true},
		{"历史段与计划段首尾相接", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(9, 0), true, 0, none), adoptSeg(hm(9, 0), hm(10, 0), false, 0, none)}, false},
		{"计划段与历史段首尾相接", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(9, 0), false, 0, none), adoptSeg(hm(9, 0), hm(10, 0), true, 0, none)}, false},
		{"不同设备", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(10, 0), false, 0, none), adoptSeg(hm(9, 0), hm(11, 0), false, 1, none)}, false},
		{"不同设备同一人员", []wire.EvalAdoptSegmentRow{adoptSeg(hm(8, 0), hm(10, 0), false, 0, 0), adoptSeg(hm(9, 0), hm(11, 0), false, 1, 0)}, true},
		{"长计划段包住后面的历史段", []wire.EvalAdoptSegmentRow{
			adoptSeg(hm(8, 0), hm(12, 0), false, 0, none), adoptSeg(hm(8, 0), hm(9, 0), true, 0, none), adoptSeg(hm(10, 0), hm(11, 0), true, 0, none),
		}, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := frame(wire.EvalModeValidateOnly, 2, 1)
			req.AdoptSegments = c.segs
			if got := run(t, req).AdoptOverlap; got != c.want {
				t.Fatalf("采用占用重叠 %t，期望 %t", got, c.want)
			}
		})
	}
}

// TestEvalAdmissionRejections：eval 名下各表的结构准入逐条给出拒绝码与出错行下标。
func TestEvalAdmissionRejections(t *testing.T) {
	// cascade 是外协 A→B→C 的合法顺延帧：被拖行 A 的当前区间与估时口径同调整行（08:00 起 1 小时），B 接在 A 之后，C 没有行。
	cascade := func() wire.EvalRequest {
		req := frame(wire.EvalModeCascadeDrag, 0, 0)
		req.Adjustments = []wire.EvalAdjustmentRow{{StartUs: hm(8, 0), External: true, WorkUs: hourUs}}
		req.CascadePrimaryUnchanged = true
		req.CascadeOps = []wire.EvalCascadeOpRow{{}, {PredCount: 1}, {PredCount: 1}}
		req.CascadePreds = []wire.EvalIndexRow{{Idx: 0}, {Idx: 1}}
		req.CascadeRows = []wire.EvalCascadeRow{ext(0, hm(8, 0), hm(9, 0)), ext(1, hm(9, 0), hm(10, 0))}
		return req
	}
	run(t, cascade())
	cases := []struct {
		name    string
		edit    func(*wire.EvalRequest)
		code    wire.RejectCode
		subject uint32
	}{
		{"顺延模式带校验表", func(r *wire.EvalRequest) { r.BoundQueries = make([]wire.EvalBoundQueryRow, 1) }, wire.RejectInvalidMode, 0},
		{"顺延模式两条调整", func(r *wire.EvalRequest) { r.Adjustments = append(r.Adjustments, r.Adjustments[0]) }, wire.RejectInvalidEvalAdjustment, 0},
		{"前序数与前序表不符", func(r *wire.EvalRequest) { r.CascadeOps[2].PredCount = 2 }, wire.RejectInvalidEvalCascadeOp, 0},
		{"前序下标越界", func(r *wire.EvalRequest) { r.CascadePreds[1].Idx = 3 }, wire.RejectInvalidEvalCascadePred, 1},
		{"被拖行越界", func(r *wire.EvalRequest) { r.CascadePrimaryRow = 2 }, wire.RejectInvalidEvalCascadeRow, 2},
		{"行的工序越界", func(r *wire.EvalRequest) { r.CascadeRows[1].OpIdx = 3 }, wire.RejectInvalidEvalCascadeRow, 1},
		{"两行同一工序", func(r *wire.EvalRequest) { r.CascadeRows[1].OpIdx = 0 }, wire.RejectInvalidEvalCascadeRow, 1},
		{"单元成环", func(r *wire.EvalRequest) {
			r.CascadeOps[0].PredCount = 1
			r.CascadeOps[1].PredCount = 0
			r.CascadePreds = []wire.EvalIndexRow{{Idx: 2}, {Idx: 0}}
		}, wire.RejectInvalidEvalCascadeOp, 0},
		{"组单元与组外工序成环", func(r *wire.EvalRequest) {
			r.CascadeOps = []wire.EvalCascadeOpRow{{}, {HasGroup: true, GroupIdx: 0}, {PredCount: 1}, {HasGroup: true, GroupIdx: 0, PredCount: 1}}
			r.CascadePreds = []wire.EvalIndexRow{{Idx: 1}, {Idx: 2}}
		}, wire.RejectInvalidEvalCascadeOp, 1},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := cascade()
			c.edit(&req)
			requireRejected(t, req, c.code, c.subject)
		})
	}

	validate := func() wire.EvalRequest {
		req := frame(wire.EvalModeValidateOnly, 0, 0)
		req.PredRowEdgeCount = 1
		req.PredEdges = make([]wire.EvalPredEdgeRow, 1)
		req.SplitGroups = []wire.EvalCountRow{{Count: 2}, {Count: 2}}
		req.SplitMembers = make([]wire.EvalSpanRow, 4)
		return req
	}
	run(t, validate())
	for _, c := range []struct {
		name    string
		edit    func(*wire.EvalRequest)
		code    wire.RejectCode
		subject uint32
	}{
		{"校验模式带调整", func(r *wire.EvalRequest) { r.Adjustments = []wire.EvalAdjustmentRow{{External: true}} }, wire.RejectInvalidMode, 0},
		{"校验模式带顺延工序", func(r *wire.EvalRequest) { r.CascadeOps = make([]wire.EvalCascadeOpRow, 1) }, wire.RejectInvalidMode, 0},
		{"行边计数超过前序边", func(r *wire.EvalRequest) { r.PredRowEdgeCount = 2 }, wire.RejectInvalidEvalPredEdge, 0},
		{"空的合并外协组", func(r *wire.EvalRequest) { r.SplitGroups[1].Count = 0; r.SplitMembers = r.SplitMembers[:2] }, wire.RejectInvalidEvalSplitGroup, 1},
		{"组成员数与成员表不符", func(r *wire.EvalRequest) { r.SplitMembers = r.SplitMembers[:3] }, wire.RejectInvalidEvalSplitGroup, 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			req := validate()
			c.edit(&req)
			requireRejected(t, req, c.code, c.subject)
		})
	}

	replayFrame := frame(wire.EvalModeRebaseReplay, 0, 0)
	run(t, replayFrame)
	for name, edit := range map[string]func(*wire.EvalRequest){
		"重放带采用段":   func(r *wire.EvalRequest) { r.AdoptSegments = make([]wire.EvalAdoptSegmentRow, 1) },
		"重放带顺延行":   func(r *wire.EvalRequest) { r.CascadeRows = []wire.EvalCascadeRow{{External: true}} },
		"重放带顺延前序":  func(r *wire.EvalRequest) { r.CascadePreds = make([]wire.EvalIndexRow, 1) },
		"重放带释放核对":  func(r *wire.EvalRequest) { r.OccChecks = make([]wire.EvalOccCheckRow, 1) },
		"重放带资源持有者": func(r *wire.EvalRequest) { r.OccHolders = []wire.EvalOccHolderRow{{HasMachine: true}} },
	} {
		t.Run(name, func(t *testing.T) {
			req := replayFrame
			req.MachineCount, req.CalMachines = 1, []wire.CalMachineRow{{State: wire.CalResourceActive}}
			edit(&req)
			requireRejected(t, req, wire.RejectInvalidMode, 0)
		})
	}
}

// TestAdoptOverlapMultiMachineCapacity：验证 adoptOverlap 在人员容量 K=2 下的 P > 0 && P + H > K 判据：
// 2 计划不冲突、1 计划+1 历史不冲突、3 纯历史不冲突、首尾相接不冲突；2 计划+1 历史、1 计划+2 历史、3 计划均报重叠。
func TestAdoptOverlapMultiMachineCapacity(t *testing.T) {
	opSeg := func(start, end int64, hist bool) wire.EvalAdoptSegmentRow {
		return wire.EvalAdoptSegmentRow{StartUs: start, EndUs: end, IsHistory: hist, HasOperator: true, OperatorIdx: 0}
	}
	cases := []struct {
		name string
		segs []wire.EvalAdoptSegmentRow
		want bool
	}{
		{"双计划并行合法", []wire.EvalAdoptSegmentRow{opSeg(hm(8, 0), hm(10, 0), false), opSeg(hm(9, 0), hm(11, 0), false)}, false},
		{"一计划一历史合法", []wire.EvalAdoptSegmentRow{opSeg(hm(8, 0), hm(10, 0), false), opSeg(hm(9, 0), hm(11, 0), true)}, false},
		{"三纯历史豁免", []wire.EvalAdoptSegmentRow{opSeg(hm(8, 0), hm(10, 0), true), opSeg(hm(8, 0), hm(10, 0), true), opSeg(hm(8, 0), hm(10, 0), true)}, false},
		{"首尾相接合法", []wire.EvalAdoptSegmentRow{opSeg(hm(8, 0), hm(9, 0), false), opSeg(hm(8, 0), hm(9, 0), false), opSeg(hm(9, 0), hm(10, 0), false)}, false},
		{"三计划超容", []wire.EvalAdoptSegmentRow{opSeg(hm(8, 0), hm(10, 0), false), opSeg(hm(8, 30), hm(10, 30), false), opSeg(hm(9, 0), hm(10, 0), false)}, true},
		{"双计划加一历史超容", []wire.EvalAdoptSegmentRow{opSeg(hm(8, 0), hm(10, 0), false), opSeg(hm(8, 0), hm(10, 0), false), opSeg(hm(9, 0), hm(9, 30), true)}, true},
		{"一计划加双历史超容", []wire.EvalAdoptSegmentRow{opSeg(hm(8, 0), hm(10, 0), true), opSeg(hm(8, 0), hm(10, 0), true), opSeg(hm(9, 0), hm(9, 30), false)}, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := frame(wire.EvalModeValidateOnly, 0, 1)
			req.CalOperators[0].MaxMachines = 2
			req.AdoptSegments = tc.segs
			if got := run(t, req).AdoptOverlap; got != tc.want {
				t.Fatalf("%s：AdoptOverlap=%v，want %v", tc.name, got, tc.want)
			}
		})
	}
}
