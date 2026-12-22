package decode

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// 黄金表：每个场景写明输入与逐行期望；期望按 render 的格式（隔离/排/败/冲突固定/指标/范围）。

// TestGoldenBatchOrderFixed：批次序派工、双固定。Priority 策略下 critical 批次 1 先排；工序 10 在机台 0 上避让工序 30 到 14:00，
// 跨夜推到周二 10:00；批次 0 交期周一，完工周二 12:00 超期 12h；机台 0 上工种 0→1 换型一次。
func TestGoldenBatchOrderFixed(t *testing.T) {
	w := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {0, 1}, {1, 1}}, auths: [][3]int32{{0, 0, 1}, {1, 1, 1}}}
	req := w.request()
	req.DispatchMode = wire.SolveDispatchBatchOrder
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityCritical, monday+3)}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 1, 4*hourUs), 0, 0),
		fixed(internalOp(0, 20, 2, 1, 2*hourUs), 1, 1),
		fixed(internalOp(1, 30, 1, 0, 6*hourUs), 0, 0),
		externalOp(1, 40, 2, dayUs),
	}
	expectRender(t, req, chain(&req), configured(&req), `
排 30 机0 人0 周一 08:00..周一 14:00
排 40 周一 14:00..周二 14:00
排 10 机0 人0 周一 14:00..周二 10:00
排 20 机1 人1 周二 10:00..周二 12:00
指标 完整 完工批2 未排批0 失败0 超期1 拖期12h 加权12h 跨度30h 换型1
范围 工序[10 20 30 40] 批[0 1] 已知=true 完整=true
`)
}

// TestGoldenSgsAutoAssignDemand：SGS 线性、自动派工。两批批头同为 2h：第一轮两道工序的四个候选完工相同，资源需求提示让 (机1,人0)
// 退让（它挡住另一批批头的全部候选），按授权秩选 (机1,人1)；批次 0 余量更小先派。第二轮批次 1 的批头在机台 1 上要等到 10:00，
// 机台 0 上 08:00 即可开工。
func TestGoldenSgsAutoAssignDemand(t *testing.T) {
	req := demandWorld().request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityUrgent, monday+2)}
	req.SolveOps = []wire.SolveOpRow{internalOp(0, 10, 1, 0, 2*hourUs), internalOp(1, 20, 1, 0, 2*hourUs)}
	expectRender(t, req, nil, configured(&req), `
排 10 机1 人1 周一 08:00..周一 10:00
排 20 机0 人0 周一 08:00..周一 10:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0
范围 工序[10 20] 批[0 1] 已知=true 完整=true
`)
}

// demandWorld 是两台同工种设备、两名人员的授权：(人0,机0) 秩 10、(人0,机1) 秩 1、(人1,机1) 秩 2。
func demandWorld() world {
	return world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 10}, {0, 1, 1}, {1, 1, 2}}}
}

// TestGoldenPins：钉选让自动派工工序本趟在钉定的一对上直接放置。同 TestGoldenSgsAutoAssignDemand 的请求，把工序 10 钉在
// (机0,人0)：它在机台 0 上 08:00 开工；工序 20 的 (机0,人0)、(机1,人0) 都要等到 10:00，(机1,人1) 08:00 即可开工。
func TestGoldenPins(t *testing.T) {
	req := demandWorld().request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityUrgent, monday+2)}
	req.SolveOps = []wire.SolveOpRow{internalOp(0, 10, 1, 0, 2*hourUs), internalOp(1, 20, 1, 0, 2*hourUs)}
	dec := configured(&req)
	dec.Pins = []Pin{{Op: 0, Machine: 0, Operator: 2}} // 人员 0 的 ResourceID 是设备数 + 0
	expectRender(t, req, nil, dec, `
排 10 机0 人0 周一 08:00..周一 10:00
排 20 机1 人1 周一 08:00..周一 10:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0
范围 工序[10 20] 批[0 1] 已知=true 完整=true
`)
}

// 50，周二 08:00 完工），执行放行周二 09:00 更晚。批次 0 的组 0 由首个排出的成员按组周期 2 天定下组块。批次 1 交期周一：批头
// 余量为 0、工序 70 余量为负（-3h，urgent 乘 12），都先于批次 0 派出；批次 1 完工周二 11:00，超期 11h、加权 22h。
func TestGoldenExternalGroups(t *testing.T) {
	w := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 1}}}
	req := w.request()
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+3), batch(wire.SolvePriorityUrgent, monday)}
	req.SolveOps = []wire.SolveOpRow{
		externalOp(0, 10, 1, dayUs),
		groupMember(0, 20, 2, 0),
		groupMember(0, 30, 3, 0),
		fixed(internalOp(0, 40, 4, 0, hourUs), 0, 0),
		seedOp(groupMember(1, 50, 1, 1)),
		groupMember(1, 60, 2, 1),
		released(externalOp(1, 70, 3, 2*hourUs), at(monday+1, 9)),
	}
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 2 * dayUs}, {TotalUs: hourUs}}
	seed := pinnedSeed(4, at(monday, 8), at(monday+1, 8))
	seed.Kind = wire.SolveSeedGroupDerived
	req.SolveSeeds = []wire.SolveSeedRow{seed}
	expectRender(t, req, chain(&req), configured(&req), `
排 60 周一 08:00..周二 08:00
排 70 周二 09:00..周二 11:00
排 10 周一 08:00..周二 08:00
排 20 周二 08:00..周四 08:00
排 30 周二 08:00..周四 08:00
排 40 机0 人0 周四 08:00..周四 09:00
指标 完整 完工批2 未排批0 失败0 超期1 拖期11h 加权22h 跨度73h 换型0
范围 工序[10 20 30 40 50 60 70] 批[0 1] 已知=true 完整=true
`)
}

// TestGoldenSeedBusyDuration：固定种子按时段长度（EndUs-StartUs）计忙时；机0 较早占 3h、机1 较晚占 1h，自动派工按忙时轻重选机1。
func TestGoldenSeedBusyDuration(t *testing.T) {
	w := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 1}, {1, 1, 1}}}
	req := w.request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+2)}
	req.SolveOps = []wire.SolveOpRow{
		seedOp(fixed(internalOp(0, 10, 1, 0, 0), 0, 0)),
		seedOp(fixed(internalOp(0, 20, 2, 0, 0), 1, 1)),
		released(internalOp(0, 30, 3, 0, hourUs), at(monday, 15)),
	}
	s0 := pinnedSeed(0, at(monday, 8), at(monday, 11))
	s0.HasMachine, s0.MachineIdx, s0.HasOperator, s0.OperatorIdx = true, 0, true, 0
	s1 := pinnedSeed(1, at(monday, 14), at(monday, 15))
	s1.HasMachine, s1.MachineIdx, s1.HasOperator, s1.OperatorIdx = true, 1, true, 1
	req.SolveSeeds = []wire.SolveSeedRow{s0, s1}
	expectRender(t, req, nil, configured(&req), `
排 30 机1 人1 周一 15:00..周一 16:00
指标 完整 完工批1 未排批0 失败0 超期0 拖期0h 加权0h 跨度8h 换型0
范围 工序[10 20 30] 批[0] 已知=true 完整=true
`)
}
