package decode

import (
	"cmp"
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

const (
	minuteUs = int64(60_000_000)
	hourUs   = 60 * minuteUs
	dayUs    = 24 * hourUs
	// monday 是 1970-01-05；日历视界是策略日 monday-1 .. monday+6，可查询自然日是这一周的周一到周日。
	monday = int32(4)
)

func at(day int32, hour int64) int64 { return int64(day)*dayUs + hour*hourUs }

// world 是测试请求的资源与日历：全局与人员都按默认时段 08:00–16:00（周一到周五），排产窗口 [周一 08:00, 周六 00:00)。授权秩是
// 协议口径 (IsPrimary ? 0 : 1) × 10 + SkillLevel，取值 0、1、2、10、11、12。
type world struct {
	machines, operators int
	types               [][2]uint32 // (设备, 工种)
	auths               [][3]int32  // (人员, 设备, 授权秩)
}

func (w world) request() wire.SolveRequest {
	req := wire.SolveRequest{
		AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: wire.SolveDepthFast, Objective: wire.SolveObjMinOverdue,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		MachineCount: uint32(w.machines), OperatorCount: uint32(w.operators), CalFirstDay: monday - 1, CalLastDay: monday + 6,
		WindowStartUs: at(monday, 8), WindowEndExclUs: at(monday+5, 0),
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 16 * 60}},
	}
	for range w.machines {
		req.CalMachines = append(req.CalMachines, wire.CalMachineRow{State: wire.CalResourceActive})
	}
	for range w.operators {
		req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 1})
		req.QualOperators = append(req.QualOperators, wire.RcOperatorInputRow{})
	}
	for _, t := range w.types {
		req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: t[0], WorkTypeIdx: t[1]})
	}
	slices.SortFunc(req.QualMachineTypes, func(a, b wire.RcMachineTypeInputRow) int {
		return cmp.Or(cmp.Compare(a.MachineIdx, b.MachineIdx), cmp.Compare(a.WorkTypeIdx, b.WorkTypeIdx))
	})
	auths := slices.Clone(w.auths)
	slices.SortFunc(auths, func(a, b [3]int32) int { return cmp.Or(cmp.Compare(a[1], b[1]), cmp.Compare(a[0], b[0])) })
	for _, a := range auths {
		req.SolveAuthorizations = append(req.SolveAuthorizations, wire.SolveAuthorizationRow{
			MachineIdx: uint32(a[1]), OperatorIdx: uint32(a[0]), IsPrimary: a[2] < 10, SkillLevel: wire.SolveSkillLevel(a[2] % 10),
		})
	}
	return req
}

// 工序行构造：自制、外协、合并外协成员与硬底种子行；fixed 预设设备与人员。
func internalOp(batch uint32, opID, seq int64, typ uint32, workUs int64) wire.SolveOpRow {
	return wire.SolveOpRow{BatchIdx: batch, OpID: opID, Seq: seq, Role: wire.SolveOpPending, HasWorkType: true, WorkTypeIdx: typ, WorkUs: workUs}
}

func fixed(op wire.SolveOpRow, machine, operator uint32) wire.SolveOpRow {
	op.HasMachine, op.MachineIdx, op.HasOperator, op.OperatorIdx = true, machine, true, operator
	return op
}

func externalOp(batch uint32, opID, seq int64, workUs int64) wire.SolveOpRow {
	return wire.SolveOpRow{BatchIdx: batch, OpID: opID, Seq: seq, Role: wire.SolveOpPending, External: true, WorkUs: workUs}
}

func groupMember(batch uint32, opID, seq int64, group uint32) wire.SolveOpRow {
	return wire.SolveOpRow{BatchIdx: batch, OpID: opID, Seq: seq, Role: wire.SolveOpPending, External: true, HasExtGroup: true, ExtGroupIdx: group}
}

// inactiveOp 把行改成待料或跳过的工序：非活动行没有工时与预设机人。
func inactiveOp(op wire.SolveOpRow) wire.SolveOpRow {
	op.Role, op.WorkUs = wire.SolveOpInactive, 0
	op.HasMachine, op.MachineIdx, op.HasOperator, op.OperatorIdx = false, 0, false, 0
	return op
}

// seedOp 把行改成硬底种子行（资源与起止在种子表，工序行不带预设）。
func seedOp(op wire.SolveOpRow) wire.SolveOpRow {
	op.Role, op.HasMachine, op.MachineIdx, op.HasOperator, op.OperatorIdx = wire.SolveOpHardSeed, false, 0, false, 0
	return op
}

// released 给待排行一个执行放行（暂停工序的最早重排时刻），它进本卡放行下界。
func released(op wire.SolveOpRow, us int64) wire.SolveOpRow {
	op.HasExecRelease, op.ExecReleaseUs = true, us
	return op
}

// pinnedSeed 是外协硬底种子（钉死，没有资源与分段）；internalSeed 是自制硬底种子（钉死，占设备与人员）。
func pinnedSeed(op uint32, startUs, endUs int64) wire.SolveSeedRow {
	return wire.SolveSeedRow{OpIdx: op, Kind: wire.SolveSeedPinned, StartUs: startUs, EndUs: endUs}
}

func internalSeed(op, machine, operator uint32, startUs, endUs int64) wire.SolveSeedRow {
	return wire.SolveSeedRow{OpIdx: op, Kind: wire.SolveSeedPinned, HasMachine: true, MachineIdx: machine, HasOperator: true,
		OperatorIdx: operator, StartUs: startUs, EndUs: endUs}
}

func batch(priority wire.SolvePriority, dueDay int32) wire.SolveBatchRow {
	return wire.SolveBatchRow{Priority: priority, HasDueDay: true, DueDay: dueDay, BaseUs: at(monday, 8)}
}

// finalize 补齐工序表的身份列：RefRank 取行号，OrderRank 是 (批次, Seq, OpID) 名次；preds 按工序行给出直接前道（铺满 SolvePreds）。
func finalize(req *wire.SolveRequest, preds map[uint32][]uint32) {
	ops := req.SolveOps
	order := make([]int, len(ops))
	for i := range order {
		order[i] = i
	}
	slices.SortFunc(order, func(x, y int) int {
		return cmp.Or(cmp.Compare(ops[x].BatchIdx, ops[y].BatchIdx), cmp.Compare(ops[x].Seq, ops[y].Seq), cmp.Compare(ops[x].OpID, ops[y].OpID))
	})
	for rank, i := range order {
		ops[i].OrderRank = uint32(rank)
	}
	req.SolvePreds = nil
	for i := range ops {
		ops[i].RefRank = uint32(i)
		ps := preds[uint32(i)]
		ops[i].PredCount = uint32(len(ps))
		for _, p := range ps {
			req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: p})
		}
	}
}

// chain 是把各批行按 Seq 连成链的前道表（宿主的普通工艺链）。
func chain(req *wire.SolveRequest) map[uint32][]uint32 {
	ops := req.SolveOps
	order := make([]uint32, len(ops))
	for i := range order {
		order[i] = uint32(i)
	}
	slices.SortFunc(order, func(x, y uint32) int {
		return cmp.Or(cmp.Compare(ops[x].BatchIdx, ops[y].BatchIdx), cmp.Compare(ops[x].Seq, ops[y].Seq), cmp.Compare(x, y))
	})
	preds := map[uint32][]uint32{}
	for k := 1; k < len(order); k++ {
		if ops[order[k]].BatchIdx == ops[order[k-1]].BatchIdx {
			preds[order[k]] = []uint32{order[k-1]}
		}
	}
	return preds
}

// cardOf 准入请求并派生不保留底盘的卡。
func cardOf(t *testing.T, req *wire.SolveRequest) model.CardEnv {
	t.Helper()
	frame, rejection, ok := model.AdmitFrame(req)
	if !ok {
		t.Fatalf("请求被拒：%+v", rejection)
	}
	return frame.Card(model.CardSpec{})
}

// configured 是请求配置的构造决策（派工模式取请求的配置）。
func configured(req *wire.SolveRequest) Decision { return decisionFor(req, req.DispatchMode) }

// decisionFor 是请求在派工模式 mode 下的构造决策（口径同 search.configured；活动分件图强制 SGS 要看卡，由调用方给 mode）：批次序
// 不读派工规则，取 SLACK、k 为 0；SGS + ATC 的 k 默认 2/1；Weighted 带请求的量化权重。
func decisionFor(req *wire.SolveRequest, mode wire.SolveDispatchMode) Decision {
	d := Decision{Mode: mode, Sort: req.SortStrategy, Rule: req.DispatchRule}
	switch {
	case mode == wire.SolveDispatchBatchOrder:
		d.Rule = wire.SolveRuleSlack
	case d.Rule == wire.SolveRuleAtc:
		d.AtcKNum, d.AtcKDen = 2, 1
	}
	if d.Sort == wire.SolveSortWeighted {
		d.PriorityWeight, d.DueWeight = req.PriorityWeight, req.DueWeight
	}
	return d
}

func decodeOnce(c *model.CardEnv, d Decision) Outcome {
	ws := NewWorkspace(c)
	return Decode(c, &d, &ws)
}

var weekdayNames = [...]string{"周一", "周二", "周三", "周四", "周五", "周六", "周日"}

func clockText(us int64) string {
	day := calendar.DayOf(us)
	rest := us - int64(day)*dayUs
	return fmt.Sprintf("%s %02d:%02d", weekdayNames[day-monday], rest/hourUs, rest%hourUs/minuteUs)
}

func durationText(us int64) string {
	if us%hourUs == 0 {
		return fmt.Sprintf("%dh", us/hourUs)
	}
	return fmt.Sprintf("%dm", us/minuteUs)
}

var failNames = map[wire.SolveFailCode]string{
	wire.SolveFailScheduleWindowExceeded:           "越出窗口",
	wire.SolveFailFixedSuccessorDeadline:           "越截止",
	wire.SolveFailCalendarNoWorkingTime:            "无工作时间",
	wire.SolveFailAutoAssignWindowBlocked:          "自动派工受阻",
	wire.SolveFailSkippedAfterBatchFailure:         "批内跳过",
	wire.SolveFailGraphBlockedAfterFailure:         "图阻塞",
	wire.SolveFailGraphFixedSuccessorOrderConflict: "顺序冲突",
}

var preExcludeNames = map[wire.SolvePreExcludeCode]string{
	wire.SolvePreExcludeCalendarNoWorkingTime:  "无工作时间",
	wire.SolvePreExcludeFixedSuccessorDeadline: "越截止",
	wire.SolvePreExcludePredecessorExcluded:    "前道隔离",
}

var completionNames = map[wire.SolveCompletionKind]string{
	wire.SolveComplete: "完整", wire.SolvePartialKnown: "部分已知", wire.SolvePartialUnknown: "部分未知",
}

// render 把一趟解码写成可读文本：求解前隔离、结果、失败、冲突按各自顺序，OpID 取请求工序行，时刻按周几写，时长按小时或分钟写；
// 最后是指标与评分范围（有结果的工序 OpID 与完工批次下标）。
func render(req *wire.SolveRequest, c *model.CardEnv, out Outcome) string {
	var lines []string
	id := func(op uint32) int64 { return req.SolveOps[op].OpID }
	for _, p := range c.PreExclusions() {
		line := fmt.Sprintf("隔离 %d %s", id(p.OpIdx), preExcludeNames[p.Code])
		if p.HasEstimatedEnd {
			line += " 估计完工" + clockText(p.EstimatedEndUs)
		}
		if p.HasRootOp {
			line += fmt.Sprintf(" 源%d", id(p.RootOpIdx))
		}
		lines = append(lines, line)
	}
	for _, r := range out.Results {
		line := fmt.Sprintf("排 %d", id(r.OpIdx))
		if r.HasMachine {
			line += fmt.Sprintf(" 机%d", r.MachineIdx)
		}
		if r.HasOperator {
			line += fmt.Sprintf(" 人%d", r.OperatorIdx)
		}
		lines = append(lines, line+" "+clockText(r.StartUs)+".."+clockText(r.EndUs))
	}
	for _, f := range out.Failures {
		line := fmt.Sprintf("败 %d %s", id(f.OpIdx), failNames[f.Code])
		if f.HasEstimatedEnd {
			line += " 估计完工" + clockText(f.EstimatedEndUs)
		}
		if f.HasSourceOp {
			line += fmt.Sprintf(" 源%d", id(f.SourceOpIdx))
		}
		if f.ConflictCount > 0 {
			line += fmt.Sprintf(" 冲突%d", f.ConflictCount)
		}
		lines = append(lines, line)
	}
	for _, x := range out.Conflicts {
		lines = append(lines, fmt.Sprintf("冲突固定 %d", id(x.FixedOpIdx)))
	}
	m := out.Metrics
	tardiness := func(v num.U128) string {
		if v.Hi != 0 {
			return fmt.Sprintf("%d:%d", v.Hi, v.Lo)
		}
		return durationText(int64(v.Lo))
	}
	lines = append(lines, fmt.Sprintf("指标 %s 完工批%d 未排批%d 失败%d 超期%d 拖期%s 加权%s 跨度%s 换型%d",
		completionNames[m.CompletionKind], m.CompletedBatches, m.UnscheduledBatches, m.FailedOps, m.OverdueCount,
		tardiness(m.TotalTardiness), tardiness(m.WeightedTardiness), durationText(m.MakespanUs), m.ChangeoverCount))
	var scheduled []string
	for _, op := range out.Scope.ScheduledOps {
		scheduled = append(scheduled, fmt.Sprint(id(op)))
	}
	lines = append(lines, fmt.Sprintf("范围 工序[%s] 批%v 已知=%v 完整=%v", strings.Join(scheduled, " "), out.Scope.CompleteBatches,
		out.Scope.ComponentsKnown, out.Scope.IsComplete))
	return strings.Join(lines, "\n")
}

// expectRender 补齐身份列后按配置的构造决策解码一趟，与期望文本逐行比较。
func expectRender(t *testing.T, req wire.SolveRequest, preds map[uint32][]uint32, dec Decision, want string) {
	t.Helper()
	finalize(&req, preds)
	card := cardOf(t, &req)
	if got, want := render(&req, &card, decodeOnce(&card, dec)), strings.TrimSpace(want); got != want {
		t.Fatalf("解码结果不符：\n%s\n应为：\n%s", got, want)
	}
}
