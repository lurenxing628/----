package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

const (
	dayUs = 24 * hourUs
	// monday 是 1970-01-05；测试日历视界是策略日 monday-1 .. monday+6，可查询自然日是这一周的周一到周日。
	monday = int32(4)
)

const (
	active   = wire.CalResourceActive
	inactive = wire.CalResourceInactive
	missing  = wire.CalResourceMissing
)

func at(day int32, hour int64) int64 { return int64(day)*dayUs + hour*hourUs }

// calendarFrame 是一帧只带日历上下文的请求：默认时段 08:00–16:00（工作日两类许可都开、周末休息），机台与人员按给定状态，
// 人员不绑班次。ValidateOnly 时按人员数补齐未声明技能的资质行。
func calendarFrame(mode wire.EvalMode, machines, operators []wire.CalResourceState) wire.EvalRequest {
	req := wire.EvalRequest{
		Mode:          mode,
		MachineCount:  uint32(len(machines)),
		OperatorCount: uint32(len(operators)),
		CalFirstDay:   monday - 1,
		CalLastDay:    monday + 6,
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 16 * 60}},
	}
	for _, s := range machines {
		req.CalMachines = append(req.CalMachines, wire.CalMachineRow{State: s})
	}
	for _, s := range operators {
		var maxMachines uint8
		if s != missing {
			maxMachines = 1
		}
		req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: s, Shift: wire.CalShiftNone, MaxMachines: maxMachines})
	}
	if mode == wire.EvalModeValidateOnly {
		req.QualOperators = make([]wire.RcOperatorInputRow, len(operators))
	}
	return req
}

// 目录：机台 0 在用、1 停用、2 已不在目录；人员 0 在用、1 停用、2 已不在目录、3 在用。
var (
	catalogMachines  = []wire.CalResourceState{active, inactive, missing}
	catalogOperators = []wire.CalResourceState{active, inactive, missing, active}
)

const (
	catalogM = uint32(3)
	catalogP = uint32(4)
)

// validateFrame 是一帧带齐 model 名下全部 ValidateOnly 表的合法请求，每张表两行，两行都合法。
func validateFrame() wire.EvalRequest {
	req := calendarFrame(wire.EvalModeValidateOnly, catalogMachines, catalogOperators)
	req.Downtimes = []wire.DowntimeInputRow{
		{MachineIdx: 0, StartUs: at(monday, 10), EndUs: at(monday, 11), RowID: 1},
		{MachineIdx: 1, StartUs: at(monday, 12), EndUs: at(monday, 13), RowID: 2},
	}
	req.QualMachineTypes = []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 5}, {MachineIdx: 1, WorkTypeIdx: 1 << 31}}
	req.QualAuthorizations = []wire.RcAuthorizationInputRow{{OperatorIdx: 0, MachineIdx: 1}, {OperatorIdx: 3, MachineIdx: 0}}
	req.QualOperators[0].SkillsDeclared = true
	req.QualOperators[3].SkillsDeclared = true
	req.QualSkills = []wire.RcSkillInputRow{{OperatorIdx: 0, WorkTypeIdx: 5}, {OperatorIdx: 3, WorkTypeIdx: 1 << 31}}
	req.QualQueries = []wire.EvalQualQueryRow{
		{Kind: wire.QualPlanned, HasWorkType: true, WorkTypeIdx: 5, HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 3},
		{Kind: wire.QualExternal},
	}
	req.DurQueries = []wire.EvalDurQueryRow{
		{Subject: wire.DurSubjectExternal, StartUs: 1, EndUs: 2, WorkUs: 1},
		{Subject: wire.DurSubjectOperator, OperatorIdx: 3, StartUs: at(monday, 8), EndUs: at(monday, 9), WorkUs: hourUs},
	}
	req.DowntimeQueries = []wire.EvalDowntimeQueryRow{
		{MachineIdx: 0, StartUs: at(monday, 9), EndUs: at(monday, 10)},
		{MachineIdx: 2, StartUs: 1, EndUs: 2},
	}
	req.OccIntervals = []wire.EvalOccIntervalRow{
		{HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 3},
		{},
	}
	req.OccHolders = []wire.EvalOccHolderRow{
		{HasMachine: true, MachineIdx: 2},
		{HasOperator: true, OperatorIdx: 3},
	}
	req.OccChecks = []wire.EvalOccCheckRow{
		{HasMachine: true, MachineIdx: 2},
		{HasOperator: true, OperatorIdx: 3},
	}
	req.AdoptSegments = []wire.EvalAdoptSegmentRow{
		{HasOperator: true, OperatorIdx: 3},
		{HasMachine: true, MachineIdx: 2},
	}
	return req
}

// replayFrame 是一帧合法的重放请求：一条外协调整、一条自制调整。
func replayFrame() wire.EvalRequest {
	req := calendarFrame(wire.EvalModeRebaseReplay, catalogMachines, catalogOperators)
	req.Adjustments = []wire.EvalAdjustmentRow{{External: true}, {OperatorIdx: 3}}
	return req
}

// cascadeFrame 是一帧合法的顺延请求：拖动行一条调整，顺延行依次是被拒行、外协行、自制行。
func cascadeFrame() wire.EvalRequest {
	req := calendarFrame(wire.EvalModeCascadeDrag, catalogMachines, catalogOperators)
	req.Adjustments = []wire.EvalAdjustmentRow{{OperatorIdx: 3}}
	req.CascadeRows = []wire.EvalCascadeRow{{Blocked: true}, {External: true}, {OperatorIdx: 3}}
	return req
}

func mustAdmit(t *testing.T, req wire.EvalRequest) Env {
	t.Helper()
	env, rejection, ok := AdmitEval(req)
	if !ok {
		t.Fatalf("合法请求被拒：%+v", rejection)
	}
	return env
}
