package project

import (
	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 行约束与占用测试共用的帧：日历视界 [occTestDay0-1, occTestDay0+5]，occTestDay0 是周一；默认时段集 08:00-12:00、13:00-17:00。
const (
	occTestMinute int64 = 60_000_000
	occTestDay    int64 = 1440 * occTestMinute
	occTestDay0   int32 = 20801
)

// at 是 occTestDay0+day 当日第 minute 分钟的时刻。
func occAt(day int, minute int64) int64 {
	return (int64(occTestDay0)+int64(day))*occTestDay + minute*occTestMinute
}

// occTestFrame 组装一帧组合请求：日历上下文、窗口与安排；各位的表由用例自己填。
type occTestFrame struct {
	req wire.ProjectRequest
}

func newOccTestFrame(mask uint16, machines []wire.CalResourceState, operators []wire.CalOperatorRow) *occTestFrame {
	f := &occTestFrame{}
	f.req.OutputMask = mask
	f.req.MachineCount, f.req.OperatorCount = uint32(len(machines)), uint32(len(operators))
	f.req.CalFirstDay, f.req.CalLastDay = occTestDay0-1, occTestDay0+5
	f.req.CalPeriodSets = []wire.CalPeriodSetRow{{Count: 2}, {Count: 1}, {Count: 0}}
	f.req.CalPeriods = []wire.CalPeriodRow{{LowMin: 480, HighMin: 720}, {LowMin: 780, HighMin: 1020}, {LowMin: 1320, HighMin: 1800}}
	for _, m := range machines {
		f.req.CalMachines = append(f.req.CalMachines, wire.CalMachineRow{State: m})
	}
	f.req.CalOperators = operators
	return f
}

func occUnreadFrame(mask uint16, machines, operators int) *occTestFrame {
	f := &occTestFrame{}
	f.req.OutputMask = mask
	f.req.MachineCount, f.req.OperatorCount = uint32(machines), uint32(operators)
	f.req.CalUnread = true
	if machines > 0 {
		f.req.CalMachines = make([]wire.CalMachineRow, machines)
	}
	if operators > 0 {
		f.req.CalOperators = make([]wire.CalOperatorRow, operators)
	}
	return f
}

func (f *occTestFrame) window(lo, hi int64) uint32 {
	f.req.Windows = append(f.req.Windows, wire.WindowInputRow{StartUs: lo, EndExclUs: hi})
	return uint32(len(f.req.Windows) - 1)
}

// arrangement 登记一条安排；machine、operator 为负表示没有该资源。
func (f *occTestFrame) arrangement(lo, hi int64, op uint32, machine, operator int) uint32 {
	a := wire.ArrangementInputRow{StartUs: lo, EndUs: hi, OpIdx: op}
	if machine >= 0 {
		a.HasMachine, a.MachineIdx = true, uint32(machine)
	}
	if operator >= 0 {
		a.HasOperator, a.OperatorIdx = true, uint32(operator)
	}
	f.req.Arrangements = append(f.req.Arrangements, a)
	return uint32(len(f.req.Arrangements) - 1)
}

func occActiveOperator() wire.CalOperatorRow {
	return wire.CalOperatorRow{State: wire.CalResourceActive, MaxMachines: 1}
}

// admittedCalendar 是测试直接用到的准入日历（与 runCombined 同一组装）。
func (f *occTestFrame) admittedCalendar() calendar.Calendar {
	cal, _, ok := calendar.Admit(calendarTables(&f.req))
	if !ok {
		panic("测试日历上下文未通过准入")
	}
	return cal
}

func (f *occTestFrame) run() (wire.ProjectResponse, string) {
	resp, rejection, ok := Run(f.req)
	if !ok {
		return resp, rejectNames[rejection.Code]
	}
	return resp, "ok"
}
