package slot

import (
	"testing"

	"aps/solver_go/internal/model"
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

// 测试目录：机台 0、1；人员 0、1、2 的 ResourceID 是 2+o。
const (
	m0 = model.ResourceID(0)
	m1 = model.ResourceID(1)
	o0 = model.ResourceID(2)
	o1 = model.ResourceID(3)
	o2 = model.ResourceID(4)
)

// 停机（按行，未合并）：机台 0 周一 10:00–11:00、周二 14:00 到周三 09:00、周三 09:00–09:30（与前一段首尾相接，并集合为一段）；
// 机台 1 周一 22:00 到周二 01:00。
var downtimeRows = []wire.DowntimeInputRow{
	{MachineIdx: 0, StartUs: at(monday, 10), EndUs: at(monday, 11), RowID: 1},
	{MachineIdx: 0, StartUs: at(monday+1, 14), EndUs: at(monday+2, 9), RowID: 2},
	{MachineIdx: 0, StartUs: at(monday+2, 9), EndUs: at(monday+2, 9) + 30*minuteUs, RowID: 3},
	{MachineIdx: 1, StartUs: at(monday, 22), EndUs: at(monday+1, 1), RowID: 4},
}

// slotEnv 是放置测试用的卡（只用到日历与停机，没有工序；经 model.AdmitFrame 准入、派生不保留底盘的卡）：默认时段集 0 是 08:00–16:00；时段集 1 是 08:00–12:00、
// 13:00–17:00；时段集 2 是夜班 20:00–次日 04:00。人员 0 不绑班次；人员 1 周二按时段集 1、效率 50%，周三只许急件；人员 2 周一到
// 周五上夜班，周六按时段集 0 加班。
func slotEnv(t *testing.T) model.CardEnv {
	t.Helper()
	personal := []wire.CalPersonalDayRow{
		{OperatorIdx: 1, Day: monday + 1, AllowNormal: true, AllowUrgent: true, EffBp: 5000, PeriodSet: 1},
		{OperatorIdx: 1, Day: monday + 2, AllowUrgent: true, EffBp: 10000},
	}
	for d := monday; d <= monday+4; d++ {
		personal = append(personal, wire.CalPersonalDayRow{
			OperatorIdx: 2, Day: d, AllowNormal: true, AllowUrgent: true, EffBp: 10000, PeriodSet: 2,
		})
	}
	personal = append(personal, wire.CalPersonalDayRow{
		OperatorIdx: 2, Day: monday + 5, AllowNormal: true, AllowUrgent: true, EffBp: 10000,
	})
	none := wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 1}
	req := wire.SolveRequest{
		AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: wire.SolveDepthFast, Objective: wire.SolveObjMinOverdue,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		MachineCount: 2, OperatorCount: 3, CalFirstDay: monday - 1, CalLastDay: monday + 6,
		WindowStartUs: at(monday, 0), WindowEndExclUs: at(monday+7, 0),
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}, {Count: 2}, {Count: 1}},
		CalPeriods: []wire.CalPeriodRow{
			{LowMin: 8 * 60, HighMin: 16 * 60},
			{LowMin: 8 * 60, HighMin: 12 * 60}, {LowMin: 13 * 60, HighMin: 17 * 60},
			{LowMin: 20 * 60, HighMin: 28 * 60},
		},
		CalPersonalDays: personal,
		CalMachines:     []wire.CalMachineRow{{State: wire.CalResourceActive}, {State: wire.CalResourceActive}},
		CalOperators:    []wire.CalOperatorRow{none, none, none},
		QualOperators:   make([]wire.RcOperatorInputRow, 3),
		Downtimes:       downtimeRows,
	}
	frame, rejection, ok := model.AdmitFrame(&req)
	if !ok {
		t.Fatalf("放置测试环境被拒：%+v", rejection)
	}
	return frame.Card(model.CardSpec{})
}
