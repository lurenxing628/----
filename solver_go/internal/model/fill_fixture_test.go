package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// fillCase 是 W4 各测试共用的 CMD_SOLVE 请求构造器：日历同 calendarFrame（策略日 monday-1..monday+6，工作日 08:00–16:00），设备
// 0..2 与人员 0..2 都在用、设备都做工种 0、全部人机授权、人员未声明技能；排产窗口 [monday 08:00, monday+5 00:00)，自动派工。批次 0
// （normal）与批次 1（critical）都在在用底盘里，进度起点是窗口起点。工序按添加顺序编号：OpID = 10·(下标+1)，RefRank 与 OrderRank
// 都是下标（于是前道只能指向先添加的工序）。
type fillCase struct{ req wire.SolveRequest }

func newFillCase() *fillCase {
	req := wire.SolveRequest{
		AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: wire.SolveDepthFast, Objective: wire.SolveObjMinOverdue,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		AutoAssign: true, MachineCount: 3, OperatorCount: 3, CalFirstDay: monday - 1, CalLastDay: monday + 6,
		WindowStartUs: at(monday, 8), WindowEndExclUs: at(monday+5, 0),
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 16 * 60}},
		QualOperators: make([]wire.RcOperatorInputRow, 3),
		SolveBatches: []wire.SolveBatchRow{
			{Priority: wire.SolvePriorityNormal, BaseUs: at(monday, 8), InChassis: true},
			{Priority: wire.SolvePriorityCritical, BaseUs: at(monday, 8), InChassis: true},
		},
	}
	for m := range uint32(3) {
		req.CalMachines = append(req.CalMachines, wire.CalMachineRow{State: active})
		req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: active, Shift: wire.CalShiftNone, MaxMachines: 1})
		req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: m})
		for o := range uint32(3) {
			req.SolveAuthorizations = append(req.SolveAuthorizations, wire.SolveAuthorizationRow{MachineIdx: m, OperatorIdx: o})
		}
	}
	return &fillCase{req: req}
}

// add 追加一行工序（补齐编号、名次、批次内序号与前道）并返回它的工序行。
func (c *fillCase) add(op wire.SolveOpRow, preds ...uint32) uint32 {
	i := uint32(len(c.req.SolveOps))
	op.OpID, op.RefRank, op.OrderRank, op.Seq = 10*int64(i+1), i, i, int64(i+1)
	op.PredCount = uint32(len(preds))
	for _, p := range preds {
		c.req.SolvePreds = append(c.req.SolvePreds, wire.SolvePredRow{PredOpIdx: p})
	}
	c.req.SolveOps = append(c.req.SolveOps, op)
	return i
}

// pending 追加一道批次 0 的待排自制工序（工种 0，必需工时 1 小时）。
func (c *fillCase) pending(preds ...uint32) uint32 {
	return c.add(wire.SolveOpRow{Role: wire.SolveOpPending, HasWorkType: true, WorkUs: hourUs}, preds...)
}

// paused 追加一道暂停的待排自制工序（执行放行在窗口起点）。
func (c *fillCase) paused(preds ...uint32) uint32 {
	return c.add(wire.SolveOpRow{
		Role: wire.SolveOpPending, HasWorkType: true, WorkUs: hourUs, HasExecRelease: true, ExecReleaseUs: at(monday, 8),
	}, preds...)
}

// inactive 追加一道待料或跳过的自制工序（非活动行没有工时）。
func (c *fillCase) inactive(preds ...uint32) uint32 {
	return c.add(wire.SolveOpRow{Role: wire.SolveOpInactive, HasWorkType: true}, preds...)
}

// seed 追加一道自制硬底种子工序：依据 kind、在设备 m、人员 o 上占 [startUs, endUs)，分段 segs 按序铺满（正长的确认完工与续占
// 至少一段，钉死与不重排时段没有）。
func (c *fillCase) seed(kind wire.SolveSeedKind, m, o uint32, startUs, endUs int64, segs []wire.SolveSeedSegRow, preds ...uint32) uint32 {
	i := c.add(wire.SolveOpRow{Role: wire.SolveOpHardSeed, HasWorkType: true}, preds...)
	if kind == wire.SolveSeedCompleted || kind == wire.SolveSeedContinuation {
		first := startUs
		if len(segs) > 0 {
			first = segs[0].StartUs
		}
		c.req.SolveOps[i].HasFirstStart, c.req.SolveOps[i].FirstStartUs = true, first
	}
	c.req.SolveSeeds = append(c.req.SolveSeeds, wire.SolveSeedRow{
		OpIdx: i, Kind: kind, HasMachine: true, MachineIdx: m, HasOperator: true, OperatorIdx: o,
		StartUs: startUs, EndUs: endUs, SegCount: uint32(len(segs)),
	})
	c.req.SolveSeedSegs = append(c.req.SolveSeedSegs, segs...)
	return i
}

// group 追加一个合并外协组（周期 totalUs）并返回组号。
func (c *fillCase) group(totalUs int64) uint32 {
	c.req.SolveExtGroups = append(c.req.SolveExtGroups, wire.SolveExtGroupRow{TotalUs: totalUs})
	return uint32(len(c.req.SolveExtGroups) - 1)
}

// member 追加一道合并外协组 g 的成员：role 为 HardSeed 时按依据 kind 占组周期 [startUs, endUs)。
func (c *fillCase) member(g uint32, role wire.SolveOpRole, kind wire.SolveSeedKind, startUs, endUs int64, preds ...uint32) uint32 {
	i := c.add(wire.SolveOpRow{Role: role, External: true, HasExtGroup: true, ExtGroupIdx: g}, preds...)
	if role == wire.SolveOpHardSeed {
		c.req.SolveSeeds = append(c.req.SolveSeeds, wire.SolveSeedRow{OpIdx: i, Kind: kind, StartUs: startUs, EndUs: endUs})
	}
	return i
}

// fill 追加自制工序行 op 的底盘候选 [startUs, endUs)：底盘版本原安排在设备 m、人员 o 上。须按 (startUs, op) 升序添加。
func (c *fillCase) fill(op uint32, startUs, endUs int64, m, o uint32) uint32 {
	return c.addFill(wire.SolveFillRow{
		OpIdx: op, StartUs: startUs, EndUs: endUs, HasMachine: true, MachineIdx: m, HasOperator: true, OperatorIdx: o,
	})
}

// extFill 追加外协工序行 op 的底盘候选 [startUs, endUs)：外协原安排不占本厂资源。须按 (startUs, op) 升序添加。
func (c *fillCase) extFill(op uint32, startUs, endUs int64) uint32 {
	return c.addFill(wire.SolveFillRow{OpIdx: op, StartUs: startUs, EndUs: endUs})
}

func (c *fillCase) addFill(row wire.SolveFillRow) uint32 {
	c.req.SolveFills = append(c.req.SolveFills, row)
	return uint32(len(c.req.SolveFills) - 1)
}

// frame 准入请求；合法请求被拒即失败。
func (c *fillCase) frame(t *testing.T) Frame {
	t.Helper()
	f, rejection, ok := AdmitFrame(&c.req)
	if !ok {
		t.Fatalf("合法请求被拒：%+v", rejection)
	}
	return f
}

// fillSeg1 是一段分段。
func fillSeg1(m, o uint32, startUs, endUs int64) wire.SolveSeedSegRow {
	return wire.SolveSeedSegRow{MachineIdx: m, OperatorIdx: o, StartUs: startUs, EndUs: endUs}
}
