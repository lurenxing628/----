package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// 经真实准入与解码得到卡状态的样例车间：在硬底卡上按显式批次次序（批次序派工，覆盖次序的决策由改进搜索的算子产出）单趟解码，
// 得到生产可达的完整、不完整、被拒与分量未知的解码。每日 08:00-17:00，时刻是距 09-09 00:00 的小时。

// twoMachineShop 是两台机台的车间：机台 0 只做工种 0，机台 1 做工种 0 与 1，人员 k 只授权机台 k；视界止于第 days 天（09-09 是第 1
// 天）的 17:00。批次次序决定机台 1 先被谁占去，于是同一批工序有的次序排得完、有的排不完。
func twoMachineShop(days int64, batches []chassisBatch) wire.SolveRequest {
	req := chassisRequest(batches)
	withResources(&req, [][]uint32{{0}, {0, 1}}, 2, [][2]uint32{{0, 0}, {1, 1}})
	req.WindowEndExclUs = dayBase + (days-1)*dayUs + 17*hourUs
	return req
}

// partialShop 是一天视界、24 小时工时的车间，任何次序都排不完：批 0（特急，工序 0 工种 1 六小时）、批 1（工序 1-3 工种 0 各两小时
// 串行）、批 2（工序 4 工种 0 四小时）、批 3（工序 5 工种 0 五小时）、批 4（工序 6 工种 1 三小时），交期都是 09-09。下列次序的评分
// 范围（已排工序/完整批次）：
//
//	[2 0 3 1 4]、[0 2 3 1 4]  工序 0 1 4 5 / 批 0 2 3（4 道、3 批），急单按期
//	[4 2 0 3 1]、[2 0 4 3 1]  工序 0 4 5 6 / 批 0 2 3 4（4 道、4 批），急单按期
//	[4 1 0 3 2]               工序 0 1 2 3 6 / 批 0 1 4（5 道、3 批），急单按期
//	[4 2 1 3 0]、[2 4 1 3 0]  工序 1 2 3 4 6 / 批 1 2 4（5 道、3 批），跨度 9 小时，急单无从判定
//	[2 1 4 3 0]、[4 1 2 3 0]  同上范围，跨度 7 小时
//	[4 2 3 1 0]               工序 1 2 4 5 6 / 批 2 3 4（5 道、3 批），跨度 8 小时
//	[4 3 1 2 0]               工序 1-6 / 批 1 2 3 4（6 道、4 批）
func partialShop() wire.SolveRequest {
	normal := wire.SolvePriorityNormal
	return twoMachineShop(1, []chassisBatch{
		{wire.SolvePriorityCritical, 0, false, []chassisOp{{1, 6}}},
		{normal, 0, false, []chassisOp{{0, 2}, {0, 2}, {0, 2}}},
		{normal, 0, false, []chassisOp{{0, 4}}},
		{normal, 0, false, []chassisOp{{0, 5}}},
		{normal, 0, false, []chassisOp{{1, 3}}},
	})
}

// unknownShop 是 partialShop 加一个只有一道待料未排工序的批 5：它没有期望工序、也没有失败证据，任何解码都是分量未知；批 5 没有
// 待排工序、不进批次次序，各次序的评分范围同 partialShop。
func unknownShop() wire.SolveRequest {
	req := partialShop()
	n := uint32(len(req.SolveOps))
	req.SolveBatches = append(req.SolveBatches, wire.SolveBatchRow{
		Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: day0, BaseUs: dayBase + 8*hourUs,
	})
	req.SolveOps = append(req.SolveOps, wire.SolveOpRow{
		BatchIdx: 5, OpID: int64(10 * (n + 1)), Seq: 1, RefRank: n, OrderRank: n, Role: wire.SolveOpInactive, HasWorkType: true,
	})
	return req
}

// completableShop 是两天视界、31 小时工时的车间，有的次序排得完：批 0（工序 0 工种 1 九小时，交期 09-09）、批 1（工序 1 工种 1 四小时，
// 交期 09-10）、批 2（工序 2 工种 0 九小时，交期 09-09）、批 3（工序 3、4 工种 0 两小时、三小时串行，交期 09-10）、批 4（工序 5 工种 0
// 四小时，交期 09-10）。下列次序：
//
//	[3 2 4 1 0]               不完整：工序 1-5 / 批 1 2 3 4，超期 0、换型 1
//	[2 1 0 4 3]               完整：超期 1、拖期 12 小时、换型 0、跨度 33 小时
//	[2 0 3 1 4]、[0 2 3 1 4]  完整：超期 0、拖期 0、换型 1、跨度 32 小时
//	[2 0 4 1 3]               完整：超期 0、拖期 0、换型 0、跨度 33 小时
func completableShop() wire.SolveRequest {
	normal := wire.SolvePriorityNormal
	return twoMachineShop(2, []chassisBatch{
		{normal, 0, false, []chassisOp{{1, 9}}},
		{normal, 1, false, []chassisOp{{1, 4}}},
		{normal, 0, false, []chassisOp{{0, 9}}},
		{normal, 1, false, []chassisOp{{0, 2}, {0, 3}}},
		{normal, 1, false, []chassisOp{{0, 4}}},
	})
}

// rejectingShop 是 completableShop 加批 5（交期 09-10）：工序 6 工种 0 九小时，后道工序 7 工时为 0 却不是点事件候选。排出工序 7 的
// 解码都被 PointDurationNonzero 拒绝，工序 6 排不进视界时工序 7 随批跳过、解码有效。下列次序：
//
//	[3 2 5 4 1 0]  被拒：工序 1-7 / 批 1-5（7 道）
//	[4 3 2 1 0 5]  有效：工序 0-5 / 批 0-4（6 道），超期 2、拖期 29 小时
//	[2 1 0 4 5 3]  有效：同上范围，超期 1、拖期 12 小时、换型 0
func rejectingShop() wire.SolveRequest {
	req := completableShop()
	n := uint32(len(req.SolveOps))
	req.SolveBatches = append(req.SolveBatches, wire.SolveBatchRow{
		Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: day0 + 1, BaseUs: dayBase + 8*hourUs,
	})
	req.SolveOps = append(req.SolveOps,
		wire.SolveOpRow{
			BatchIdx: 5, OpID: int64(10 * (n + 1)), Seq: 1, RefRank: n, OrderRank: n, Role: wire.SolveOpPending, HasWorkType: true,
			WorkUs: 9 * hourUs,
		},
		wire.SolveOpRow{
			BatchIdx: 5, OpID: int64(10 * (n + 2)), Seq: 2, RefRank: n + 1, OrderRank: n + 1, Role: wire.SolveOpPending,
			HasWorkType: true, PredCount: 1,
		})
	req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: n})
	return req
}

// processShop 是 completableShop 加批 5（交期 09-10）：工序 6 工种 0 两小时，是硬底种子工序 7（机台 0/人员 0，钉在 09-10
// 10:00-12:00）的前道。工序 6 赶不上种子开工的解码被 PredBlockedByFixed 拒绝，于是同一帧里有被拒、不完整与完整的解码。下列次序
// （配置构造按优先级和交期排批次）：
//
//	配置构造 [0 2 1 3 4 5]  被拒：工序 6 没排上
//	[3 4 5 0 1 2]            不完整：工序 0 3-7 / 批 0 3 4 5（6 道、4 批），未安排 2、超期 1、拖期 14 小时、跨度 30 小时、换型 1
//	[1 0 3 2 4 5]            不完整：工序 0 1 3-7 / 批 0 1 3 4 5（7 道、5 批），未安排 1、超期 1、拖期 12 小时、跨度 28 小时、换型 0
//	[3 5 0 1 2 4]            同上范围：超期 1、拖期 10 小时、跨度 30 小时、换型 1
//	[0 1 3 2 4 5]            同上范围：超期 0、拖期 0、跨度 28 小时、换型 0
//	[2 5 0 1 3 4]            不完整：工序 0-4 6 7 / 批 0-3 5（7 道、5 批）
//	[0 1 5 2 3 4]            完整：超期 1、拖期 10 小时、跨度 33 小时、换型 1
//	[0 2 3 1 4 5]、[0 2 3 1 5 4]  完整：超期 0、拖期 0、跨度 33 小时、换型 2
func processShop() wire.SolveRequest {
	req := completableShop()
	req.DispatchMode = wire.SolveDispatchBatchOrder
	n := uint32(len(req.SolveOps))
	req.SolveBatches = append(req.SolveBatches, wire.SolveBatchRow{
		Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: day0 + 1, BaseUs: dayBase + 8*hourUs,
	})
	req.SolveOps = append(req.SolveOps,
		wire.SolveOpRow{
			BatchIdx: 5, OpID: int64(10 * (n + 1)), Seq: 1, RefRank: n, OrderRank: n, Role: wire.SolveOpPending, HasWorkType: true,
			WorkUs: 2 * hourUs,
		},
		wire.SolveOpRow{
			BatchIdx: 5, OpID: int64(10 * (n + 2)), Seq: 2, RefRank: n + 1, OrderRank: n + 1, Role: wire.SolveOpHardSeed,
			HasWorkType: true, WorkUs: 2 * hourUs, PredCount: 1, HasMachine: true, HasOperator: true,
		})
	req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: n})
	req.SolveSeeds = append(req.SolveSeeds, wire.SolveSeedRow{
		OpIdx: n + 1, Kind: wire.SolveSeedPinned, HasMachine: true, HasOperator: true, StartUs: dayBase + 34*hourUs,
		EndUs: dayBase + 36*hourUs,
	})
	return req
}

// tradeoffShop 是一台机台（做工种 0 与 1）、一名人员的车间，视界足够、任何次序都排得完：批 0（工种 0 五小时，交期 09-10）、批 1（工种 1）、
// 批 2、批 3（工种 0），后三批五小时、交期 09-09。主目标最少超期的三个方向各有最优：
//
//	[2 1 0 3]  超期 2、拖期 43 小时、换型 2（超期方向最优）
//	[3 2 1 0]  超期 3、拖期 33 小时、换型 2（拖期方向最优）
//	[1 0 3 2]  超期 2、拖期 48 小时、换型 1（换型方向最优）
func tradeoffShop() wire.SolveRequest {
	normal := wire.SolvePriorityNormal
	req := chassisRequest([]chassisBatch{
		{normal, 1, false, []chassisOp{{0, 5}}}, {normal, 0, false, []chassisOp{{1, 5}}},
		{normal, 0, false, []chassisOp{{0, 5}}}, {normal, 0, false, []chassisOp{{0, 5}}},
	})
	withResources(&req, [][]uint32{{0, 1}}, 1, [][2]uint32{{0, 0}})
	return req
}

// orderDecision 是按批次次序 order 派工的决策（批次序派工规范成 SLACK）。
func orderDecision(order ...uint32) decode.Decision {
	return decode.Decision{Mode: wire.SolveDispatchBatchOrder, Sort: wire.SolveSortPriority, Rule: wire.SolveRuleSlack, BatchOrder: order}
}

// decodeOrder 在硬底卡上按批次次序 order 单趟解码一次（计入过程账）。
func decodeOrder(s *solver, r *chassisRun, order ...uint32) decodedCard {
	return s.decodeOn(r, 0, orderDecision(order...), wire.SolveStageRepair)
}

// mustScope 核解码 dc 的评分范围是 ops/batches 与给定的发布结论，样例车间的注释表与真实解码对得上才往下用。
func mustScope(t *testing.T, dc decodedCard, rejected bool, ops, batches []uint32) {
	t.Helper()
	a := &dc.found.a
	if a.rejected != rejected || !slices.Equal(a.out.Scope.ScheduledOps, ops) || !slices.Equal(a.out.Scope.CompleteBatches, batches) {
		t.Fatalf("次序 %v：被拒 %t、范围 %v/%v，期望被拒 %t、范围 %v/%v", a.dec.BatchOrder, a.rejected, a.out.Scope.ScheduledOps,
			a.out.Scope.CompleteBatches, rejected, ops, batches)
	}
}
