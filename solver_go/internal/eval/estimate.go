package eval

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// slotWork 是一条安排的估时口径：外协按自然时长排满周期，自制从开工时刻起按人员日历
// 推有效工时，0 工时是点事件。
type slotWork struct {
	external bool
	urgent   bool
	operator model.ResourceID
	workUs   int64
}

// place 从 startUs 起估一段安排：外协是 (startUs, startUs+周期)；自制正工时是 (首个可开工时刻, 完工)，点事件是落点
// (t0, t0)。日历证明不了时 ok 为 false。
func (w slotWork) place(env *model.Env, startUs int64) (slotStartUs, endUs int64, ok bool) {
	if w.external {
		return startUs, startUs + w.workUs, true
	}
	return env.Forward(w.operator, w.urgent, startUs, w.workUs)
}

// adjust 按请求开工估一条调整、不提前开工：安排区间保留请求开工、终点取估算完工，估算区间是日历给出的
// (可开工时刻, 完工)，两者共用终点，所以结果只交估算开工与完工；自制点事件（工时为 0）的落点不在请求时刻是点冲突。
func adjust(env *model.Env, a wire.EvalAdjustmentRow, operator model.ResourceID) wire.EvalAdjustResultRow {
	w := slotWork{external: a.External, urgent: a.Urgent, operator: operator, workUs: a.WorkUs}
	slot, end, ok := w.place(env, a.StartUs)
	switch {
	case !ok:
		return wire.EvalAdjustResultRow{Outcome: wire.AdjustCalendarUnproven}
	case !a.External && a.WorkUs == 0 && slot != a.StartUs:
		return wire.EvalAdjustResultRow{Outcome: wire.AdjustPointCalendarConflict}
	}
	return wire.EvalAdjustResultRow{Outcome: wire.AdjustApplied, EstStartUs: slot, EndUs: end}
}

// replay 是试调新底稿重放净调的估时：逐条调整按请求开工估时。合并外协组整组同进退由宿主在发帧前结算（外协按周期估时
// 恒成功，不会在这里产生新的失败组）。
func replay(env *model.Env, adjustments []wire.EvalAdjustmentRow) []wire.EvalAdjustResultRow {
	results := make([]wire.EvalAdjustResultRow, len(adjustments))
	for i, a := range adjustments {
		results[i] = adjust(env, a, env.AdjustmentOperator(i))
	}
	return results
}
