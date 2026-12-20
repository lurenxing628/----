package eval

import (
	"testing"

	"aps/solver_go/internal/wire"
)

func internalAdj(start, work int64) wire.EvalAdjustmentRow {
	return wire.EvalAdjustmentRow{StartUs: start, WorkUs: work}
}

func applied(estStart, end int64) wire.EvalAdjustResultRow {
	return wire.EvalAdjustResultRow{Outcome: wire.AdjustApplied, EstStartUs: estStart, EndUs: end}
}

// withUnprovenOperator 给重放或顺延帧添一名在用、绑失效班次且没有个人行的人员，交出他的下标：视界内每日都未知，
// 日历证明不了他的任何安排。
func withUnprovenOperator(req wire.EvalRequest) (wire.EvalRequest, uint32) {
	idx := req.OperatorCount
	req.OperatorCount++
	req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftInvalid, MaxMachines: 1})
	return req, idx
}

// TestReplayEstimates：净调逐条按请求开工估时、不提前开工——估算开工取日历可开工时刻，安排区间由宿主取请求开工到同一完工；
// 正工时跨夜接到次日班内；点事件的落点必须就在请求时刻；外协按自然时长跨周末；人员绑失效班次时证明不了。
func TestReplayEstimates(t *testing.T) {
	thu, sat, sun := wed+1, wed+3, wed+4
	req, unproven := withUnprovenOperator(frame(wire.EvalModeRebaseReplay, 0, 1))
	req.Adjustments = []wire.EvalAdjustmentRow{
		internalAdj(hm(8, 0), 2*hourUs),
		internalAdj(hm(7, 0), 2*hourUs),
		internalAdj(hm(16, 0), 3*hourUs),
		internalAdj(hm(12, 0), 0),
		internalAdj(hm(18, 0), 0),
		{StartUs: at(sat, 10, 0), External: true, WorkUs: 26 * hourUs},
		{StartUs: hm(10, 0), OperatorIdx: unproven, WorkUs: hourUs},
		internalAdj(hm(10, 0), hourUs),
	}
	requireEqual(t, "重放结果", run(t, req).AdjustResults, []wire.EvalAdjustResultRow{
		applied(hm(8, 0), hm(10, 0)),
		applied(hm(8, 0), hm(10, 0)),
		applied(hm(16, 0), at(thu, 10, 0)),
		applied(hm(12, 0), hm(12, 0)),
		{Outcome: wire.AdjustPointCalendarConflict},
		applied(at(sat, 10, 0), at(sun, 12, 0)),
		{Outcome: wire.AdjustCalendarUnproven},
		applied(hm(10, 0), hm(11, 0)),
	})
}
