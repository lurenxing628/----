package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// solveFrame 是一帧合法的 CMD_SOLVE 请求（贪心、标准档、主目标最少超期、SGS + SLACK、优先级排序、AutoAssign）：日历同
// calendarFrame（策略日 monday-1..monday+6，工作日 08:00–16:00），机台 0、1 与人员 0、1、2 在用、机台 2 停用；工种 7 由机台
// 0、1、2 做，工种 9 只由机台 1 做；授权 (机0,人0) 主 Normal 秩 1、(机0,人2) 非主 Beginner 秩 12、(机1,人0) 主 Expert 秩 0、
// (机1,人1) 非主 Normal 秩 11；人员 2 声明了技能但只有工种 9。
//
// 批次 0（normal，交期 monday+3）：工序 0（OpID 10）自制双固定 (机0,人0)；工序 1（OpID 20）外协单道，前道 0；工序 2（OpID 30）
// 自制自动派工工种 7，前道 1。批次 1（critical，无交期）：工序 3（OpID 40）是硬底种子（外协合并组 0 成员，不重排时段）；工序 4
// （OpID 50）是待排外协合并组 0 成员，前道 3；工序 5（OpID 60）自制只预设人员 1、工种 9，前道 4；工序 6（OpID 70）跳过，前道 5。
// RefRank 与行序相反，OrderRank 与行序相同。
func solveFrame() wire.SolveRequest {
	return wire.SolveRequest{
		AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: wire.SolveDepthStandard, Objective: wire.SolveObjMinOverdue,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		AutoAssign: true, DueWeight: 160, PriorityWeight: 40,
		MachineCount: 3, OperatorCount: 3, CalFirstDay: monday - 1, CalLastDay: monday + 6,
		WindowStartUs: at(monday, 8), WindowEndExclUs: at(monday+5, 0),
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 16 * 60}},
		CalMachines:   []wire.CalMachineRow{{State: active}, {State: active}, {State: inactive}},
		CalOperators: []wire.CalOperatorRow{
			{State: active, Shift: wire.CalShiftNone, MaxMachines: 1}, {State: active, Shift: wire.CalShiftNone, MaxMachines: 1}, {State: active, Shift: wire.CalShiftNone, MaxMachines: 1},
		},
		Downtimes: []wire.DowntimeInputRow{{MachineIdx: 1, StartUs: at(monday, 10), EndUs: at(monday, 11), RowID: 1}},
		QualMachineTypes: []wire.RcMachineTypeInputRow{
			{MachineIdx: 0, WorkTypeIdx: 7}, {MachineIdx: 1, WorkTypeIdx: 7}, {MachineIdx: 1, WorkTypeIdx: 9}, {MachineIdx: 2, WorkTypeIdx: 7},
		},
		SolveAuthorizations: []wire.SolveAuthorizationRow{
			{MachineIdx: 0, OperatorIdx: 0, IsPrimary: true, SkillLevel: wire.SolveSkillNormal},
			{MachineIdx: 0, OperatorIdx: 2, SkillLevel: wire.SolveSkillBeginner},
			{MachineIdx: 1, OperatorIdx: 0, IsPrimary: true, SkillLevel: wire.SolveSkillExpert},
			{MachineIdx: 1, OperatorIdx: 1, SkillLevel: wire.SolveSkillNormal},
		},
		QualOperators: []wire.RcOperatorInputRow{{}, {}, {SkillsDeclared: true}},
		QualSkills:    []wire.RcSkillInputRow{{OperatorIdx: 2, WorkTypeIdx: 9}},
		SolveBatches: []wire.SolveBatchRow{
			{Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: monday + 3, BaseUs: at(monday, 8)},
			{Priority: wire.SolvePriorityCritical, HasCreatedAt: true, CreatedAtUs: 5, BaseUs: at(monday, 9)},
		},
		SolveOps: []wire.SolveOpRow{
			{BatchIdx: 0, OpID: 10, Seq: 1, RefRank: 6, OrderRank: 0, Role: wire.SolveOpPending, HasWorkType: true, WorkTypeIdx: 7,
				HasMachine: true, HasOperator: true, WorkUs: 2 * hourUs},
			{BatchIdx: 0, OpID: 20, Seq: 2, RefRank: 5, OrderRank: 1, Role: wire.SolveOpPending, External: true, WorkUs: dayUs,
				PredCount: 1},
			{BatchIdx: 0, OpID: 30, Seq: 3, RefRank: 4, OrderRank: 2, Role: wire.SolveOpPending, HasWorkType: true, WorkTypeIdx: 7,
				WorkUs: hourUs, PredCount: 1},
			{BatchIdx: 1, OpID: 40, Seq: 1, RefRank: 3, OrderRank: 3, Role: wire.SolveOpHardSeed, External: true, HasExtGroup: true},
			{BatchIdx: 1, OpID: 50, Seq: 2, RefRank: 2, OrderRank: 4, Role: wire.SolveOpPending, External: true, HasExtGroup: true,
				PredCount: 1},
			{BatchIdx: 1, OpID: 60, Seq: 3, RefRank: 1, OrderRank: 5, Role: wire.SolveOpPending, HasWorkType: true, WorkTypeIdx: 9,
				HasOperator: true, OperatorIdx: 1, WorkUs: hourUs, PredCount: 1},
			{BatchIdx: 1, OpID: 70, Seq: 4, RefRank: 0, OrderRank: 6, Role: wire.SolveOpInactive, HasWorkType: true, WorkTypeIdx: 7,
				PredCount: 1},
		},
		SolvePreds:     []wire.SolvePredRow{{PredOpIdx: 0}, {PredOpIdx: 1}, {PredOpIdx: 3}, {PredOpIdx: 4}, {PredOpIdx: 5}},
		SolveExtGroups: []wire.SolveExtGroupRow{{TotalUs: dayUs}},
		SolveSeeds: []wire.SolveSeedRow{
			{OpIdx: 3, Kind: wire.SolveSeedHoldWindow, StartUs: at(monday, 8), EndUs: at(monday+1, 8)},
		},
		SolveOutside: []wire.SolveOutsideRow{
			{OpID: 99, MachineIdx: 1, OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 9)},
		},
		SolveChangeoverBg: []wire.SolveChangeoverBgRow{{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 7, OpID: 98, StartUs: 1, EndUs: 2}},
	}
}

// deactivate 把工序行改成待料或跳过：非活动行没有工时与预设机人。
func deactivate(op *wire.SolveOpRow) {
	op.Role, op.WorkUs = wire.SolveOpInactive, 0
	op.HasMachine, op.MachineIdx, op.HasOperator, op.OperatorIdx = false, 0, false, 0
}

func mustAdmitFrame(t *testing.T, req wire.SolveRequest) Frame {
	t.Helper()
	f, rejection, ok := AdmitFrame(&req)
	if !ok {
		t.Fatalf("合法请求被拒：%+v", rejection)
	}
	return f
}

func expectFrameRejection(t *testing.T, req wire.SolveRequest, code wire.RejectCode, subject uint32) {
	t.Helper()
	_, got, ok := AdmitFrame(&req)
	if ok {
		t.Fatalf("应拒绝 %v（行 %d），却通过了", code, subject)
	}
	if want := (wire.AdmissionRejection{Code: code, SubjectIdx: subject}); got != want {
		t.Fatalf("拒绝 %+v，应为 %+v", got, want)
	}
}

// operatorRes 是人员下标 o 在 solveFrame 目录（3 台设备）里的 ResourceID。
func operatorRes(o uint32) ResourceID { return ResourceID(3 + o) }
