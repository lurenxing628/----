package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// respScalars 是响应的推荐与过程标量。
type respScalars struct {
	has                        bool
	selected, budget, consumed uint32
	reused                     uint32
	stop                       wire.SolveStopReason
	hasFirst                   bool
	first                      uint32
}

func scalarsOf(r *wire.SolveResponse) respScalars {
	return respScalars{
		has: r.HasSelectedCard, selected: r.SelectedCardIdx, budget: r.ProcBudgetDecodes, consumed: r.ProcConsumedDecodes,
		reused: r.ProcReusedDecodes, stop: r.ProcStopReason, hasFirst: r.ProcHasFirstComplete, first: r.ProcFirstCompleteSeq,
	}
}

// TestRespondLaysOutCardsInOrder：真实 Run 出的响应。卡头取各卡来源解码的元数据与指标、出卡的复用/切点结论与资源事实；结果行、
// 保留底盘与资源事实只给 Valid 卡（被拒卡零底盘）；失败、预隔离与拒绝行按卡序连续铺满；响应标量取账本与停止原因。
//
// 有底盘样例“前道悬空”配置 ATC 规则：预算是 A 卡 1、B 卡 1、松弛 1 与贪心搜索 1，实耗 A、B、C 三次。A、B 卡在保留候选 0 的卡上被拒
// （工序 0 求解前隔离：固定后道 08:00 开工，估算 09:00 完工；拒绝行指向工序 1 的保留底盘），被拒卡不带保留底盘；C 卡在硬底卡上排出
// 两道（机台 0 08:00-09:00、机台 1 09:00-10:00），保留底盘为空。无底盘的 partialShop 一天排不完：业务代表卡排出 5 道、
// 完整批 3 个，工序 3、4 自动派工找不到视界内的配对（2 败）。
func TestRespondLaysOutCardsInOrder(t *testing.T) {
	h := func(x int64) int64 { return dayBase + x*hourUs }
	cases := []struct {
		name       string
		req        wire.SolveRequest
		scalars    respScalars
		rows       []wire.SolveCardRow
		results    []wire.SolveResultRow
		failures   []wire.SolveFailureRow
		pre        []wire.SolveCardPreExclusionRow
		rejections []wire.SolveCardRejectionRow
	}{{
		name: "有底盘",
		req: func() wire.SolveRequest {
			req := chassisCaseRequest(t, "前道悬空")
			req.DispatchRule = wire.SolveRuleAtc
			return req
		}(),
		scalars: respScalars{
			has: true, selected: 2, budget: 4, consumed: 3, stop: wire.SolveStopGreedySingleConstruction, hasFirst: true, first: 3,
		},
		rows: []wire.SolveCardRow{
			{
				Role: wire.SolveCardInsertOnly, PubStatus: wire.SolvePubRejected, FirstFoundSeq: 1, OriginStage: wire.SolveStageInsertOnly,
				OriginObjective: wire.SolveObjMinOverdue, DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority,
				DispatchRule: wire.SolveRuleAtc, AtcKNum: 2, AtcKDen: 1, CompletionKind: wire.SolvePartialKnown, FailedOps: 1,
				MakespanUs: hourUs, PreExcludedCount: 1, HasRejection: true,
			},
			{
				Role: wire.SolveCardRushMinimalShift, PubStatus: wire.SolvePubRejected, CutStatus: wire.SolveCutUnavailable,
				FirstFoundSeq: 2, OriginStage: wire.SolveStageCutpoints, OriginObjective: wire.SolveObjMinOverdue,
				DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleAtc, AtcKNum: 2,
				AtcKDen: 1, CompletionKind: wire.SolvePartialKnown, FailedOps: 1, MakespanUs: hourUs, PreExcludedCount: 1,
				HasRejection: true,
			},
			{
				Role: wire.SolveCardGlobalReoptimize, PubStatus: wire.SolvePubValid, FirstFoundSeq: 3, OriginStage: wire.SolveStageConstruct,
				OriginObjective: wire.SolveObjMinOverdue, DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority,
				DispatchRule: wire.SolveRuleAtc, AtcKNum: 2, AtcKDen: 1, CompletionKind: wire.SolveComplete, MakespanUs: 2 * hourUs,
				CompletedBatches: 1, MakespanInternalUs: 2 * hourUs, MachineUsedCount: 2, OperatorUsedCount: 2,
				OperatorUsedCapacityTotal: 2, MachineBusyUsTotal: 2 * hourUs, OperatorBusyUsTotal: 2 * hourUs,
				OperatorEffectiveBusyUsTotal: 2 * hourUs, ResultCount: 2,
			},
		},
		results: []wire.SolveResultRow{
			{OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0, StartUs: h(8), EndUs: h(9)},
			{OpIdx: 1, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1, StartUs: h(9), EndUs: h(10)},
		},
		pre: slices.Repeat([]wire.SolveCardPreExclusionRow{{
			OpIdx: 0, Code: wire.SolvePreExcludeFixedSuccessorDeadline, HasEstimatedEnd: true, EstimatedEndUs: h(9),
			HasDeadline: true, DeadlineUs: h(8),
		}}, 2),
		rejections: slices.Repeat([]wire.SolveCardRejectionRow{{
			Code: wire.SolveRejectPredBlockedByFixed, OpIdx: 0, SuccOpIdx: 1, SuccStartUs: h(8), SuccBasis: wire.FixedBasisBaselineFill,
		}}, 2),
	}, {
		name:    "无底盘",
		req:     partialShop(),
		scalars: respScalars{has: true, budget: 1, consumed: 1, stop: wire.SolveStopGreedySingleConstruction},
		rows: []wire.SolveCardRow{{
			Role: wire.SolveCardBusinessRepresentative, PubStatus: wire.SolvePubValid, FirstFoundSeq: 1,
			OriginStage: wire.SolveStageConstruct, OriginObjective: wire.SolveObjMinOverdue, DispatchMode: wire.SolveDispatchSgs,
			SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack, CompletionKind: wire.SolvePartialKnown, FailedOps: 2,
			MakespanUs: 9 * hourUs, CompletedBatches: 3, UnscheduledBatches: 1, MakespanInternalUs: 9 * hourUs, MachineUsedCount: 2,
			OperatorUsedCount: 2, OperatorUsedCapacityTotal: 2, MachineBusyUsTotal: 18 * hourUs,
			OperatorBusyUsTotal: 18 * hourUs, OperatorEffectiveBusyUsTotal: 18 * hourUs, ResultCount: 5, FailureCount: 2,
		}},
		results: []wire.SolveResultRow{
			{OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0, StartUs: h(8), EndUs: h(10)},
			{OpIdx: 2, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0, StartUs: h(10), EndUs: h(12)},
			{OpIdx: 0, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1, StartUs: h(8), EndUs: h(14)},
			{OpIdx: 6, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1, StartUs: h(14), EndUs: h(17)},
			{OpIdx: 5, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0, StartUs: h(12), EndUs: h(17)},
		},
		failures: []wire.SolveFailureRow{
			{OpIdx: 3, Code: wire.SolveFailAutoAssignWindowBlocked},
			{OpIdx: 4, Code: wire.SolveFailAutoAssignWindowBlocked},
		},
	}}
	for _, c := range cases {
		resp, _ := solveRun(t, c.req)
		switch {
		case scalarsOf(&resp) != c.scalars || len(resp.HeldIssues) != 0 || len(resp.SolveFillIssues) != 0:
			t.Errorf("%s：响应标量 %+v、底盘可行性问题 %+v %+v", c.name, scalarsOf(&resp), resp.HeldIssues, resp.SolveFillIssues)
		case !slices.Equal(resp.SolveCards, c.rows):
			t.Errorf("%s：卡头\n%+v\n期望\n%+v", c.name, resp.SolveCards, c.rows)
		case !slices.Equal(resp.SolveResults, c.results) || len(resp.SolveCardFills) != 0 || len(resp.SolveCardRushBatches) != 0:
			t.Errorf("%s：结果 %+v、保留底盘 %+v、急单 %+v", c.name, resp.SolveResults, resp.SolveCardFills, resp.SolveCardRushBatches)
		case !slices.Equal(resp.SolveFailures, c.failures) || len(resp.SolveFailureConflicts) != 0 ||
			!slices.Equal(resp.SolveCardPreExclusions, c.pre) || !slices.Equal(resp.SolveCardRejections, c.rejections):
			t.Errorf("%s：失败 %+v、冲突 %+v、预隔离 %+v、拒绝 %+v", c.name, resp.SolveFailures, resp.SolveFailureConflicts,
				resp.SolveCardPreExclusions, resp.SolveCardRejections)
		}
	}
}
