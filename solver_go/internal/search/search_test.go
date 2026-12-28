package search

import (
	"fmt"
	"runtime"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// 端到端测试：经真实准入、卡派生、解码与发布复核跑 Run。

const (
	hourUs   = int64(3_600_000_000)
	minuteUs = int64(60_000_000)
	dayUs    = 24 * hourUs
	day0     = int32(20705) // 2026-09-09
	dayBase  = int64(day0) * dayUs
)

// scenarioRequest 是一帧确定生成的无底盘请求（贪心、快速档、主目标最少超期、SGS + SLACK、自动派工）：视界 09-08 至 09-29、每日
// 08:00-17:00；三台机台、三名人员，人员 k 是机台 k 的主授权（熟练），其余组合普通授权；机台 0 只做工种 0、机台 2 只做工种 1、
// 机台 1 两种都做。batches 个批次、每批 ops 道串行自制，工种按批次交替，工时 1-5 小时、交期 09-09 起 4 天轮转、优先级三档轮转，
// 都由下标确定地铺开。
func scenarioRequest(batches, ops int) wire.SolveRequest {
	active := wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 1}
	machine := wire.CalMachineRow{State: wire.CalResourceActive}
	req := wire.SolveRequest{
		AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: wire.SolveDepthFast, Objective: wire.SolveObjMinOverdue,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		AutoAssign: true, PriorityWeight: 160, DueWeight: 160,
		MachineCount: 3, OperatorCount: 3, CalFirstDay: day0 - 1, CalLastDay: day0 + 20,
		WindowStartUs: dayBase + 8*hourUs, WindowEndExclUs: dayBase + 20*dayUs,
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}}, CalPeriods: []wire.CalPeriodRow{{LowMin: 480, HighMin: 1020}},
		CalMachines:  []wire.CalMachineRow{machine, machine, machine},
		CalOperators: []wire.CalOperatorRow{active, active, active},
		QualMachineTypes: []wire.RcMachineTypeInputRow{
			{MachineIdx: 0, WorkTypeIdx: 0}, {MachineIdx: 1, WorkTypeIdx: 0}, {MachineIdx: 1, WorkTypeIdx: 1},
			{MachineIdx: 2, WorkTypeIdx: 1},
		},
		QualOperators: make([]wire.RcOperatorInputRow, 3),
	}
	for m := range uint32(3) {
		for o := range uint32(3) {
			row := wire.SolveAuthorizationRow{MachineIdx: m, OperatorIdx: o, IsPrimary: m == o, SkillLevel: wire.SolveSkillNormal}
			if m == o {
				row.SkillLevel = wire.SolveSkillExpert
			}
			req.SolveAuthorizations = append(req.SolveAuthorizations, row)
		}
	}
	for b := range batches {
		req.SolveBatches = append(req.SolveBatches, wire.SolveBatchRow{
			Priority: wire.SolvePriority(b % 3), HasDueDay: true, DueDay: day0 + int32(b%4), BaseUs: dayBase + 8*hourUs,
		})
		for k := range ops {
			i := uint32(len(req.SolveOps))
			row := wire.SolveOpRow{
				BatchIdx: uint32(b), OpID: int64(10 * (i + 1)), Seq: int64(k + 1), RefRank: i, OrderRank: i, Role: wire.SolveOpPending,
				HasWorkType: true, WorkTypeIdx: uint32(b % 2), WorkUs: hourUs * int64(1+(7*b+3*k)%5),
			}
			if k > 0 {
				row.PredCount = 1
				req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: i - 1})
			}
			req.SolveOps = append(req.SolveOps, row)
		}
	}
	return req
}

// solveRun 跑一次 Run，返回响应与进度帧；准入拒绝即失败。
func solveRun(t testing.TB, req wire.SolveRequest) (wire.SolveResponse, []wire.SolveProgress) {
	t.Helper()
	var frames []wire.SolveProgress
	resp, rejection, ok := Run(req, func(p wire.SolveProgress) { frames = append(frames, p) })
	if !ok {
		t.Fatalf("样例被准入拒绝: code=%d subject=%d", rejection.Code, rejection.SubjectIdx)
	}
	return resp, frames
}

// renderSolve 把响应渲染成可读文本：响应标量、各卡卡头要点与本卡安排（工序 设备/人员 开工-完工，时刻是距 09-09 00:00 的小时）、
// 方向行。时刻写成 小时:分钟。
func renderSolve(resp *wire.SolveResponse) string {
	var b strings.Builder
	fmt.Fprintf(&b, "selected=%t:%d budget=%d consumed=%d reused=%d stop=%d firstComplete=%t:%d\n", resp.HasSelectedCard,
		resp.SelectedCardIdx, resp.ProcBudgetDecodes, resp.ProcConsumedDecodes, resp.ProcReusedDecodes, resp.ProcStopReason,
		resp.ProcHasFirstComplete, resp.ProcFirstCompleteSeq)
	planResults := make([][]wire.SolveResultRow, len(resp.SolvePlans))
	results := resp.SolveResults
	for i, p := range resp.SolvePlans {
		planResults[i], results = results[:p.ResultCount], results[p.ResultCount:]
	}
	rejections := resp.SolveCardRejections
	hours := func(us int64) string {
		return fmt.Sprintf("%d:%02d", (us-dayBase)/hourUs, (us-dayBase)%hourUs/minuteUs)
	}
	for _, c := range resp.SolveCards {
		if c.HasPlan {
			p := &resp.SolvePlans[c.PlanIdx]
			span := fmt.Sprintf("%d:%02d", p.MakespanUs/hourUs, p.MakespanUs%hourUs/minuteUs)
			fmt.Fprintf(&b, "card role=%d pub=%d plan=%d seq=%d stage=%d from=%d mode=%d sort=%d rule=%d kind=%d scope=%d failed=%d overdue=%d tard=%d "+
				"makespan=%s changeovers=%d batches=%d machines=%d operators=%d results=%d failures=%d preExcl=%d\n", c.Role, c.PubStatus,
				c.PlanIdx, p.FirstFoundSeq, p.OriginStage, p.OriginObjective, p.DispatchMode, p.SortStrategy, p.DispatchRule, p.CompletionKind,
				p.ScopeIdx, p.FailedOps, p.OverdueCount, p.TotalTardinessLo, span, p.ChangeoverCount, resp.ProcScopes[p.ScopeIdx].BatchCount,
				p.MachineUsedCount, p.OperatorUsedCount, p.ResultCount, p.FailureCount, p.PreExcludedCount)
			for _, r := range planResults[c.PlanIdx] {
				fmt.Fprintf(&b, "  op %d m%d/o%d %s-%s\n", r.OpIdx, r.MachineIdx, r.OperatorIdx, hours(r.StartUs), hours(r.EndUs))
			}
			continue
		}
		fmt.Fprintf(&b, "card role=%d pub=%d\n", c.Role, c.PubStatus)
		if c.HasRejection {
			rej := rejections[0]
			rejections = rejections[1:]
			fmt.Fprintf(&b, "  rejection code=%d op=%d failures=%d preExcl=%d\n", rej.Code, rej.OpIdx, rej.FailureCount, rej.PreExcludedCount)
		}
	}
	for _, d := range resp.ProcDirections {
		fmt.Fprintf(&b, "dir obj=%d status=%d allot=%d used=%d win=%t:%d:%d events=%d\n", d.Objective, d.Status, d.AllottedDecodes,
			d.ConsumedDecodes, d.HasWinner, d.WinnerCardIdx, d.WinnerReason, d.EventTotalCount)
	}
	return b.String()
}

// TestRunGreedyGolden：贪心只做一次配置构造（解码序号 1、构造阶段、主目标），三个方向选中同一解码去重成一张业务代表卡，三方向赢家
// 都是它；预算 1、停于配置单次构造，只写一帧进度。金标里的数是协议枚举码：role 0 业务代表、pub 0 Valid、stage 1 构造、
// from/obj 1 超期 2 拖期 4 换型、mode 2 SGS、sort 1 优先级、rule 1 SLACK、kind 1 完整、方向 status 1 已搜 3 不适用、赢家原因 0 选中；
// makespan 是距视界起点 08:00 的时长。
func TestRunGreedyGolden(t *testing.T) {
	resp, frames := solveRun(t, scenarioRequest(3, 2))
	want := `selected=true:0 budget=1 consumed=1 reused=0 stop=1 firstComplete=true:1
card role=0 pub=0 plan=0 seq=1 stage=1 from=1 mode=2 sort=1 rule=1 kind=1 scope=0 failed=0 overdue=0 tard=0 makespan=26:00 changeovers=0 batches=3 machines=3 operators=3 results=6 failures=0 preExcl=0
  op 0 m0/o0 8:00-9:00
  op 1 m1/o1 9:00-13:00
  op 2 m2/o2 8:00-11:00
  op 3 m2/o0 11:00-12:00
  op 4 m0/o2 11:00-16:00
  op 5 m1/o0 16:00-34:00
dir obj=1 status=1 allot=1 used=1 win=true:0:0 events=2
dir obj=2 status=3 allot=0 used=0 win=true:0:0 events=2
dir obj=4 status=3 allot=0 used=0 win=true:0:0 events=2
`
	if got := renderSolve(&resp); got != want {
		t.Fatalf("贪心响应:\n%s\n期望:\n%s", got, want)
	}
	if !slices.Equal(frames, []wire.SolveProgress{{CompletedDecodes: 1, TotalBudgetDecodes: 1, Stage: wire.SolveStageConstruct}}) {
		t.Fatalf("贪心进度帧 %+v", frames)
	}
}

// fixedTailShop 将末批最后一道工序钉在指定日的 16:00。
func fixedTailShop(batches []chassisBatch, day int64) wire.SolveRequest {
	req := chassisRequest(batches)
	req.GraphSearchEnabled = true
	i := len(req.SolveOps) - 1
	op := &req.SolveOps[i]
	op.Role, op.HasMachine, op.HasOperator = wire.SolveOpHardSeed, true, true
	start := dayBase + day*dayUs + 16*hourUs
	req.SolveSeeds = []wire.SolveSeedRow{{
		OpIdx: uint32(i), Kind: wire.SolveSeedPinned, HasMachine: true, HasOperator: true, StartUs: start, EndUs: start + op.WorkUs,
	}}
	return req
}

// 普通批的 4h 自制必须在中午前完工，留足 4h 外协。两台设备每天共 18h 产能。
func TestFixedTailCapacity(t *testing.T) {
	for _, tc := range []struct {
		name    string
		urgent  int
		lastDay int64
		algo    wire.SolveAlgoMode
	}{
		{"85h/108h", 8, 7, wire.SolveAlgoGreedy},
		{"105h/90h", 10, 6, wire.SolveAlgoImprove},
	} {
		batches := make([]chassisBatch, tc.urgent)
		for b := range batches {
			batches[b] = chassisBatch{wire.SolvePriorityUrgent, int32(b % 2), false, []chassisOp{{0, 2}, {0, 2}, {0, 2}, {0, 2}, {0, 2}}}
		}
		req := fixedTailShop(append(batches, chassisBatch{wire.SolvePriorityNormal, 4, false, []chassisOp{{0, 4}, {0, 4}, {0, 1}}}), 0)
		ext := &req.SolveOps[len(req.SolveOps)-2]
		ext.External, ext.HasWorkType = true, false
		withResources(&req, [][]uint32{{0}, {0}}, 2, [][2]uint32{{0, 0}, {1, 1}})
		req.WindowEndExclUs = dayBase + tc.lastDay*dayUs + 17*hourUs
		req.AlgoMode, req.SearchDepthTier = tc.algo, wire.SolveDepthStandard
		resp, _ := solveRun(t, req)
		if !resp.HasSelectedCard {
			t.Fatalf("%s 固定链未排通：%s", tc.name, renderSolve(&resp))
		}
		p := resp.SolvePlans[resp.SolveCards[resp.SelectedCardIdx].PlanIdx]
		if tc.algo == wire.SolveAlgoGreedy {
			if !resp.ProcHasFirstComplete || resp.ProcFirstCompleteSeq != 1 || p.FailedOps != 0 {
				t.Fatalf("%s 贪心首趟应完整：%s", tc.name, renderSolve(&resp))
			}
		} else if resp.ProcHasFirstComplete || p.FailedOps == 0 {
			t.Fatalf("%s 产能不足却排出完整解：%s", tc.name, renderSolve(&resp))
		}
	}
}

func TestFixedTailLeavesRoomForUrgent(t *testing.T) {
	req := fixedTailShop([]chassisBatch{
		{wire.SolvePriorityUrgent, 1, false, []chassisOp{{0, 10}}},
		{wire.SolvePriorityNormal, 4, false, []chassisOp{{0, 16}, {0, 1}}},
	}, 2)
	withResources(&req, [][]uint32{{0}}, 1, [][2]uint32{{0, 0}})
	resp, _ := solveRun(t, req)
	if !resp.HasSelectedCard || !resp.ProcHasFirstComplete || resp.SolvePlans[resp.SolveCards[resp.SelectedCardIdx].PlanIdx].OverdueCount != 0 {
		t.Fatalf("10h 急单应先于 16h 普通工序，两个批次都能按期完成：%s", renderSolve(&resp))
	}
}

// sameAcrossProcs 在 GOMAXPROCS = 1/2/8/16 下各跑一次 Run，核结果体与进度帧逐字节相同（每次之后还原 GOMAXPROCS）。
func sameAcrossProcs(t *testing.T, name string, req wire.SolveRequest) {
	t.Helper()
	var body []byte
	var frames []wire.SolveProgress
	for _, n := range []int{1, 2, 8, 16} {
		old := runtime.GOMAXPROCS(n)
		resp, got := solveRun(t, req)
		runtime.GOMAXPROCS(old)
		if !resp.HasSelectedCard {
			t.Fatalf("%s：GOMAXPROCS=%d 未产出推荐卡：%s", name, n, renderSolve(&resp))
		}
		enc := wire.EncodeSolveResponse(resp)
		if body == nil {
			body, frames = enc, got
			continue
		}
		if !slices.Equal(enc, body) || !slices.Equal(got, frames) {
			t.Fatalf("%s：GOMAXPROCS=%d 的结果体或进度帧与 GOMAXPROCS=1 不同", name, n)
		}
	}
}

// TestRunIdenticalAcrossProcs：improve 的结果体与进度帧与 GOMAXPROCS 无关（1/2/8/16 逐字节相同），四个主目标各一帧。
func TestRunIdenticalAcrossProcs(t *testing.T) {
	for _, obj := range []wire.SolveObjective{
		wire.SolveObjMinOverdue, wire.SolveObjMinTardiness, wire.SolveObjMinWeightedTardiness, wire.SolveObjMinChangeover,
	} {
		req := scenarioRequest(8, 3)
		req.AlgoMode, req.SearchDepthTier, req.Objective = wire.SolveAlgoImprove, wire.SolveDepthStandard, obj
		sameAcrossProcs(t, fmt.Sprintf("目标 %d", obj), req)
	}
}

// TestImproveProgressAndBudget：improve 三档的进度帧分母恒为逻辑预算、帧数不超过 128 + 1；每代至多 genSlots 次解码、提交后核一次进度，
// 于是相邻两帧（起点 0）的累计解码数之差在 [步长, 步长 + genSlots − 1] 里，终帧实际解码与末帧之差不足一步（步长 ⌈预算/128⌉）；实际
// 解码不超过预算，各方向已用之和等于实际解码；同决策复用不耗预算。
func TestImproveProgressAndBudget(t *testing.T) {
	for _, tier := range []wire.SolveDepthTier{wire.SolveDepthFast, wire.SolveDepthStandard, wire.SolveDepthDeep} {
		req := scenarioRequest(6, 3)
		req.AlgoMode, req.SearchDepthTier = wire.SolveAlgoImprove, tier
		resp, frames := solveRun(t, req)
		budget := depthOf(tier).budget
		if resp.ProcBudgetDecodes != budget || resp.ProcConsumedDecodes > budget || resp.ProcConsumedDecodes == 0 {
			t.Fatalf("档 %d：预算 %d 实际 %d，期望预算 %d", tier, resp.ProcBudgetDecodes, resp.ProcConsumedDecodes, budget)
		}
		if len(frames) == 0 || len(frames) > maxProgressFrames+1 {
			t.Fatalf("档 %d：进度帧 %d 帧", tier, len(frames))
		}
		step, prev := (budget+127)/128, uint32(0)
		for k, p := range frames {
			if p.TotalBudgetDecodes != budget || p.CompletedDecodes > resp.ProcConsumedDecodes ||
				p.CompletedDecodes < prev+step || p.CompletedDecodes > prev+step+genSlots-1 {
				t.Fatalf("档 %d：第 %d 帧 %+v 越界或与上一帧（%d）之差不在 [%d, %d]", tier, k, p, prev, step, step+genSlots-1)
			}
			prev = p.CompletedDecodes
		}
		if resp.ProcConsumedDecodes-prev >= step {
			t.Fatalf("档 %d：实际解码 %d 比末帧 %d 多出一步 %d 以上却没有帧", tier, resp.ProcConsumedDecodes, prev, step)
		}
		if len(resp.ProcDirections) != dirCount {
			t.Fatalf("档 %d：方向行 %d 行，期望 %d", tier, len(resp.ProcDirections), dirCount)
		}
		var used, allotted uint32
		for _, d := range resp.ProcDirections {
			used += d.ConsumedDecodes
			allotted += d.AllottedDecodes
		}
		if used != resp.ProcConsumedDecodes || allotted != budget {
			t.Fatalf("档 %d：方向已用之和 %d、配额之和 %d，期望 %d 与 %d", tier, used, allotted, resp.ProcConsumedDecodes, budget)
		}
	}
}

// planScore 是方案行在方向 obj 上的完整评分分量：未安排工序数在前，其后按宿主 core/models/objective.py OBJECTIVE_SPECS 的指标序（独
// 立于 wire.ObjectiveSpecOf 手写）。
func planScore(p *wire.SolvePlanRow, obj wire.SolveObjective) []num.U128 {
	u := func(v uint64) num.U128 { return num.U128{Lo: v} }
	overdue, makespan, changeover := u(uint64(p.OverdueCount)), u(uint64(p.MakespanUs)), u(uint64(p.ChangeoverCount))
	total := num.U128{Hi: p.TotalTardinessHi, Lo: p.TotalTardinessLo}
	weighted := num.U128{Hi: p.WeightedTardinessHi, Lo: p.WeightedTardinessLo}
	var metrics []num.U128
	switch obj {
	case wire.SolveObjMinOverdue:
		metrics = []num.U128{overdue, weighted, total, makespan, changeover}
	case wire.SolveObjMinTardiness:
		metrics = []num.U128{total, overdue, weighted, makespan, changeover}
	case wire.SolveObjMinWeightedTardiness:
		metrics = []num.U128{weighted, total, makespan, changeover}
	case wire.SolveObjMinChangeover:
		metrics = []num.U128{changeover, overdue, total, weighted, makespan}
	}
	return append([]num.U128{u(uint64(p.FailedOps))}, metrics...)
}

// checkPrimaryFinal 核响应 resp 的主方向（第一个方向，主目标 obj）有赢家、恰有一个最终点，最终点的评分范围完整，评分分量逐项等于
// 赢家方案的完整评分（planScore）：分量截断或错位都对不上。
func checkPrimaryFinal(t *testing.T, name string, resp *wire.SolveResponse, obj wire.SolveObjective) {
	t.Helper()
	d := resp.ProcDirections[0]
	if d.Objective != obj || !d.HasWinner {
		t.Fatalf("%s：主方向行 %+v 应是目标 %d 且有赢家", name, d, obj)
	}
	winCard := &resp.SolveCards[d.WinnerCardIdx]
	if !winCard.HasPlan {
		t.Fatalf("%s：主方向赢家卡 %+v 应带有效方案", name, *winCard)
	}
	want := planScore(&resp.SolvePlans[winCard.PlanIdx], obj)
	scores := resp.ProcPointScores
	var finals [][]num.U128
	for _, p := range resp.ProcPoints[:d.PointCount] {
		row := scores[:p.ScoreCount]
		scores = scores[p.ScoreCount:]
		if p.Flags&wire.ProcPointFinal == 0 {
			continue
		}
		if !resp.ProcScopes[p.ScopeIdx].IsComplete {
			t.Fatalf("%s：主方向最终点 %+v 的评分范围不完整", name, p)
		}
		vs := make([]num.U128, len(row))
		for k, v := range row {
			vs[k] = num.U128{Hi: v.Hi, Lo: v.Lo}
		}
		finals = append(finals, vs)
	}
	if len(finals) != 1 || !slices.Equal(finals[0], want) {
		t.Fatalf("%s：主方向最终点评分 %v，应恰有一个且等于赢家方案的完整评分 %v", name, finals, want)
	}
}

// TestImproveNotWorseThanConstruction：四个主目标下 improve 的首个过程点与同请求贪心的单次构造逐字段相同（同一配置构造、同一评分与
// 评分范围）；两边推荐卡都是完整解，improve 推荐卡的主目标首要指标不高于贪心（构造解本身也在 improve 的档案里）；两边主方向的最终点
// 评分都逐项等于赢家方案的完整评分。
func TestImproveNotWorseThanConstruction(t *testing.T) {
	for _, obj := range []wire.SolveObjective{
		wire.SolveObjMinOverdue, wire.SolveObjMinTardiness, wire.SolveObjMinWeightedTardiness, wire.SolveObjMinChangeover,
	} {
		req := scenarioRequest(8, 3)
		req.Objective = obj
		greedy, _ := solveRun(t, req)
		req.AlgoMode = wire.SolveAlgoImprove
		improve, _ := solveRun(t, req)
		if !greedy.HasSelectedCard || !improve.HasSelectedCard || len(greedy.ProcPoints) == 0 || len(improve.ProcPoints) == 0 {
			t.Fatalf("目标 %d：两边都应有推荐卡与过程点（贪心 %t/%d，improve %t/%d）", obj, greedy.HasSelectedCard,
				len(greedy.ProcPoints), improve.HasSelectedCard, len(improve.ProcPoints))
		}
		g := &greedy.SolvePlans[greedy.SolveCards[greedy.SelectedCardIdx].PlanIdx]
		im := &improve.SolvePlans[improve.SolveCards[improve.SelectedCardIdx].PlanIdx]
		if g.CompletionKind != wire.SolveComplete || im.CompletionKind != wire.SolveComplete {
			t.Fatalf("目标 %d：样例应排得完（贪心 %d，improve %d）", obj, g.CompletionKind, im.CompletionKind)
		}
		if planScore(g, obj)[1].Less(planScore(im, obj)[1]) {
			t.Fatalf("目标 %d：improve 推荐方案 %+v 比贪心 %+v 差", obj, *im, *g)
		}
		checkPrimaryFinal(t, fmt.Sprintf("目标 %d 贪心", obj), &greedy, obj)
		checkPrimaryFinal(t, fmt.Sprintf("目标 %d improve", obj), &improve, obj)
		gp, ip := greedy.ProcPoints[0], improve.ProcPoints[0]
		if gp.Seq != 1 || gp.Stage != wire.SolveStageConstruct || gp != ip ||
			!slices.Equal(greedy.ProcPointScores[:gp.ScoreCount], improve.ProcPointScores[:ip.ScoreCount]) ||
			greedy.ProcScopes[gp.ScopeIdx] != improve.ProcScopes[ip.ScopeIdx] {
			t.Fatalf("目标 %d：improve 的首个过程点 %+v 与贪心的构造 %+v 不同", obj, ip, gp)
		}
	}
}

// TestEmptyPlanRejectsWithoutDecoding：全部工序都不在本次范围时是空方案：一次都不解码、不写进度帧，出一张带 EmptyPlan 拒绝行的
// Rejected 业务代表卡且不产出有效方案，不推荐；预算归 0，停止原因贪心是配置单次构造、improve 是搜索穷尽；三方向都没有赢家。
func TestEmptyPlanRejectsWithoutDecoding(t *testing.T) {
	for _, c := range []struct {
		algo wire.SolveAlgoMode
		stop wire.SolveStopReason
	}{{wire.SolveAlgoGreedy, wire.SolveStopGreedySingleConstruction}, {wire.SolveAlgoImprove, wire.SolveStopSearchExhausted}} {
		req := scenarioRequest(2, 2)
		req.AlgoMode, req.SortStrategy = c.algo, wire.SolveSortDue
		for i := range req.SolveOps {
			req.SolveOps[i].Role, req.SolveOps[i].WorkUs = wire.SolveOpInactive, 0
		}
		resp, frames := solveRun(t, req)
		wantCard := wire.SolveCardRow{
			Role: wire.SolveCardBusinessRepresentative, PubStatus: wire.SolvePubRejected, HasRejection: true,
		}
		switch {
		case len(frames) != 0 || resp.HasSelectedCard || resp.ProcBudgetDecodes != 0 || resp.ProcConsumedDecodes != 0 ||
			resp.ProcStopReason != c.stop || resp.ProcHasFirstComplete || len(resp.ProcDirections) != dirCount ||
			len(resp.SolvePlans) != 0:
			t.Fatalf("算法 %d：空方案标量 %+v，进度帧 %+v", c.algo, resp, frames)
		case !slices.Equal(resp.SolveCards, []wire.SolveCardRow{wantCard}) ||
			!slices.Equal(resp.SolveCardRejections, []wire.SolveCardRejectionRow{{Code: wire.SolveRejectEmptyPlan}}):
			t.Fatalf("算法 %d：空方案卡 %+v 拒绝 %+v", c.algo, resp.SolveCards, resp.SolveCardRejections)
		}
		for _, d := range resp.ProcDirections {
			if d.HasWinner || d.WinnerReason != wire.SolveWinnerScoreComponentsUnavailable || d.Status != wire.SolveDirNotApplicable ||
				d.AllottedDecodes != 0 || d.EventTotalCount != 0 {
				t.Fatalf("算法 %d：空方案方向行 %+v", c.algo, d)
			}
		}
	}
}

// TestConfiguredDecision：配置构造决策的规范化——批次序派工不读规则（取 SLACK、k 为 0），SGS + ATC 取 k = 2/1，加权策略取请求的
// 量化权重，其余策略权重为 0。
func TestConfiguredDecision(t *testing.T) {
	cases := []struct {
		mode wire.SolveDispatchMode
		rule wire.SolveDispatchRule
		sort wire.SolveSortStrategy
		want decode.Decision
	}{
		{wire.SolveDispatchBatchOrder, wire.SolveRuleAtc, wire.SolveSortPriority,
			decode.Decision{Mode: wire.SolveDispatchBatchOrder, Sort: wire.SolveSortPriority, Rule: wire.SolveRuleSlack}},
		{wire.SolveDispatchSgs, wire.SolveRuleAtc, wire.SolveSortDue,
			decode.Decision{Mode: wire.SolveDispatchSgs, Sort: wire.SolveSortDue, Rule: wire.SolveRuleAtc, AtcKNum: 2, AtcKDen: 1}},
		{wire.SolveDispatchSgs, wire.SolveRuleCr, wire.SolveSortWeighted,
			decode.Decision{Mode: wire.SolveDispatchSgs, Sort: wire.SolveSortWeighted, Rule: wire.SolveRuleCr, PriorityWeight: 300,
				DueWeight: 160}},
		{wire.SolveDispatchBatchOrder, wire.SolveRuleCr, wire.SolveSortFifo,
			decode.Decision{Mode: wire.SolveDispatchBatchOrder, Sort: wire.SolveSortFifo, Rule: wire.SolveRuleSlack}},
	}
	for _, c := range cases {
		req := scenarioRequest(2, 2)
		req.DispatchMode, req.DispatchRule, req.SortStrategy, req.PriorityWeight = c.mode, c.rule, c.sort, 300
		frame, rejection, ok := model.AdmitFrame(&req)
		if !ok {
			t.Fatalf("样例被准入拒绝: %+v", rejection)
		}
		s := newSolver(frame, nil)
		if got := s.configured(c.sort); !sameDecision(got, c.want) {
			t.Fatalf("派工 %d 规则 %d 策略 %d 的配置决策 %+v，期望 %+v", c.mode, c.rule, c.sort, got, c.want)
		}
	}
}
