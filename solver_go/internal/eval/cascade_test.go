package eval

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// cop 是一道顺延工序与它的直接前序工序下标。
type cop struct {
	row   wire.EvalCascadeOpRow
	preds []uint32
}

func after(preds ...uint32) cop { return cop{preds: preds} }

func (c cop) inGroup(g uint32) cop {
	c.row.HasGroup, c.row.GroupIdx = true, g
	return c
}

func (c cop) outsideEnd(end int64) cop {
	c.row.HasOutsideEnd, c.row.OutsideEndUs = true, end
	return c
}

func (c cop) startedAt(us int64) cop {
	c.row.HasStarted, c.row.StartedAtUs = true, us
	return c
}

// ext 是工序 op 上一条外协顺延行，当前区间 [start, end)，周期就是区间长度；宿主只准入不占内部资源的外协行，所以它未占资源。
func ext(op uint32, start, end int64) wire.EvalCascadeRow {
	return wire.EvalCascadeRow{
		OpIdx: op, CurStartUs: start, CurEndUs: end, FinishUs: end, SettledStartUs: start,
		External: true, WorkUs: end - start,
	}
}

// inner 是工序 op 上一条自制顺延行（占人员 0），当前区间 [start, end) 落在同一班内，工时就是区间长度。
func inner(op uint32, start, end int64) wire.EvalCascadeRow {
	r := ext(op, start, end)
	r.External = false
	return r
}

// refused 是宿主准入已拒绝的顺延行 r：宿主不交它的估时口径，不算外协、不加急、人员与工时清零。
func refused(r wire.EvalCascadeRow) wire.EvalCascadeRow {
	r.Blocked = true
	r.External, r.Urgent, r.OperatorIdx, r.WorkUs = false, false, 0, 0
	return r
}

// dragFrame 拼一帧顺延：被拖行是第 primary 行，宿主给它的估时口径与调整行相同。外协被拖行的调整与现安排都不带本厂设备人员（宿主
// 拒绝给外协调整带内部资源），宿主恒判设备人员没换；自制被拖行默认按换了设备（帧里没有设备，人员下标可以不变），要按没换核的用例
// 自己置位。
func dragFrame(drag wire.EvalAdjustmentRow, primary uint32, rows []wire.EvalCascadeRow, ops ...cop) wire.EvalRequest {
	req := frame(wire.EvalModeCascadeDrag, 0, 1)
	req.Adjustments = []wire.EvalAdjustmentRow{drag}
	req.CascadePrimaryRow = primary
	req.CascadePrimaryUnchanged = drag.External
	req.CascadeRows = rows
	for _, o := range ops {
		o.row.PredCount = uint32(len(o.preds))
		req.CascadeOps = append(req.CascadeOps, o.row)
		for _, p := range o.preds {
			req.CascadePreds = append(req.CascadePreds, wire.EvalIndexRow{Idx: p})
		}
	}
	return req
}

func extDrag(start, work int64) wire.EvalAdjustmentRow {
	return wire.EvalAdjustmentRow{StartUs: start, External: true, WorkUs: work}
}

func moved(r uint32, start, end int64) wire.EvalCascadeAppliedRow {
	return wire.EvalCascadeAppliedRow{RowIdx: r, StartUs: start, EndUs: end}
}

func requireCascade(t *testing.T, req wire.EvalRequest, want []wire.EvalCascadeAppliedRow) {
	t.Helper()
	resp := run(t, req)
	if resp.CascadeBlocked || len(resp.AdjustResults) != 1 || resp.AdjustResults[0].Outcome != wire.AdjustApplied {
		t.Fatalf("被拖行估时或顺延不对: blocked=%t kind=%d idx=%d results=%+v",
			resp.CascadeBlocked, resp.CascadeBlockKind, resp.CascadeBlockIdx, resp.AdjustResults)
	}
	requireEqual(t, "顺延套用", resp.CascadeApplied, want)
}

func requireBlocked(t *testing.T, req wire.EvalRequest, kind wire.CascadeBlock, idx uint32) {
	t.Helper()
	resp := run(t, req)
	if !resp.CascadeBlocked || resp.CascadeBlockKind != kind || resp.CascadeBlockIdx != idx || resp.CascadeApplied != nil {
		t.Fatalf("阻断结果 blocked=%t kind=%d idx=%d applied=%+v，期望阻断 kind=%d idx=%d 且不交出顺延结果",
			resp.CascadeBlocked, resp.CascadeBlockKind, resp.CascadeBlockIdx, resp.CascadeApplied, kind, idx)
	}
}

// chain 是同批 A→B→C 三道自制工序：A 08-10、B 10-12、C 13-15，被拖行是 A。
func chain() []wire.EvalCascadeRow {
	return []wire.EvalCascadeRow{inner(0, hm(8, 0), hm(10, 0)), inner(1, hm(10, 0), hm(12, 0)), inner(2, hm(13, 0), hm(15, 0))}
}

var chainOps = []cop{after(), after(0), after(1)}

// TestCascadeChainShiftsSuccessors：拖 A 晚 4 小时，B、C 依次按最早可开工顺延，C 跨夜接到次日班内；按拓扑序走，与行序无关。
func TestCascadeChainShiftsSuccessors(t *testing.T) {
	thu := wed + 1
	drag := internalAdj(hm(12, 0), 2*hourUs)
	req := dragFrame(drag, 0, chain(), chainOps...)
	if got := run(t, req).AdjustResults; len(got) != 1 || got[0] != applied(hm(12, 0), hm(14, 0)) {
		t.Fatalf("被拖行估时 %+v", got)
	}
	requireCascade(t, req, []wire.EvalCascadeAppliedRow{
		moved(1, hm(14, 0), hm(16, 0)), moved(2, hm(16, 0), at(thu, 9, 0)),
	})

	rows := chain()
	reversed := []wire.EvalCascadeRow{rows[2], rows[1], rows[0]}
	requireCascade(t, dragFrame(drag, 2, reversed, chainOps...), []wire.EvalCascadeAppliedRow{
		moved(1, hm(14, 0), hm(16, 0)), moved(0, hm(16, 0), at(thu, 9, 0)),
	})
}

// TestCascadeStopsAtLaterSuccessor：后继当前开工不早于推挤下界就止步，止步后的后道即使与前道倒挂也不挪；开工恰在下界上不算被推。
func TestCascadeStopsAtLaterSuccessor(t *testing.T) {
	thu := wed + 1
	rows := append(chain(), inner(3, hm(15, 0), hm(16, 0)))
	rows[2] = inner(2, at(thu, 10, 0), at(thu, 12, 0))
	requireCascade(t, dragFrame(internalAdj(hm(12, 0), 2*hourUs), 0, rows, append(chainOps, after(2))...),
		[]wire.EvalCascadeAppliedRow{moved(1, hm(14, 0), hm(16, 0))})

	touching := chain()
	touching[1] = inner(1, hm(11, 0), hm(13, 0))
	requireCascade(t, dragFrame(internalAdj(hm(9, 0), 2*hourUs), 0, touching, chainOps...), nil)
}

// TestCascadeProtectedAndBlockedRows：已开工的有行成员无论受保护还是暂停余段（即使当前排期比推挤下界更晚），推挤下界严格越过
// 实际首开一律原子阻断（恰在首开合法）：宿主已拒绝的受保护行按行被拒报出，可重排的暂停余段按行已实际开工报出。中途阻断时已套用的
// 顺延一并作废。
func TestCascadeProtectedAndBlockedRows(t *testing.T) {
	drag := internalAdj(hm(12, 0), 2*hourUs)
	// startedB 把 B 换成 15:00-17:00 上一条首开 firstActual 的行：结算出的拓扑开工就是首开。
	startedB := func(firstActual int64) ([]wire.EvalCascadeRow, []cop) {
		rows := chain()
		rows[1] = inner(1, hm(15, 0), hm(17, 0))
		rows[1].SettledStartUs = firstActual
		return rows, []cop{chainOps[0], chainOps[1].startedAt(firstActual), chainOps[2]}
	}
	protected := func(firstActual int64) wire.EvalRequest {
		rows, ops := startedB(firstActual)
		rows[1] = refused(rows[1])
		rows[1].Protected = true
		return dragFrame(drag, 0, rows, ops...)
	}
	requireBlocked(t, protected(hm(10, 0)), wire.CascadeBlockRowRejected, 1)
	requireCascade(t, protected(hm(14, 0)), nil)

	pausedOver, pausedOverOps := startedB(hm(10, 0))
	pausedOver[1].HasPause, pausedOver[1].PauseReleaseUs = true, hm(13, 0)
	requireBlocked(t, dragFrame(drag, 0, pausedOver, pausedOverOps...), wire.CascadeBlockRowStarted, 1)

	pausedExact, pausedExactOps := startedB(hm(14, 0))
	pausedExact[1].HasPause, pausedExact[1].PauseReleaseUs = true, hm(14, 0)
	requireCascade(t, dragFrame(drag, 0, pausedExact, pausedExactOps...), nil)

	rejectedTail := chain()
	rejectedTail[2] = refused(rejectedTail[2])
	requireBlocked(t, dragFrame(drag, 0, rejectedTail, chainOps...), wire.CascadeBlockRowRejected, 2)
}

// TestCascadeCalendarUnproven：后道的人员绑失效班次、没有个人行，视界内每日都未知，日历证明不了而阻断。
func TestCascadeCalendarUnproven(t *testing.T) {
	req, unproven := withUnprovenOperator(dragFrame(internalAdj(hm(12, 0), 2*hourUs), 0, chain(), chainOps...))
	req.CascadeRows[1].OperatorIdx = unproven
	requireBlocked(t, req, wire.CascadeBlockCalendarUnproven, 1)
}

// TestCascadePauseRelease：建稿排在 10:00 的暂停余段在 14:00 实际开工并暂停：推挤下界严格早于 14:00 或恰在 14:00（未越首开）时按
// 可重排时刻顺延（晚于目标时取可重排时刻，等于目标时照目标开工）；推挤下界越过 14:00 1µs 即按行已实际开工阻断。
func TestCascadePauseRelease(t *testing.T) {
	drag := internalAdj(hm(12, 0), 2*hourUs)
	rows := chain()[:2]
	rows[1].SettledStartUs, rows[1].HasPause, rows[1].PauseReleaseUs = hm(14, 0), true, hm(15, 0)
	ops := []cop{chainOps[0], chainOps[1].startedAt(hm(14, 0))}
	requireCascade(t, dragFrame(drag, 0, rows, ops...), []wire.EvalCascadeAppliedRow{moved(1, hm(15, 0), hm(17, 0))})
	requireCascade(t, dragFrame(internalAdj(hm(11, 0), 2*hourUs), 0, rows, ops...), []wire.EvalCascadeAppliedRow{moved(1, hm(15, 0), hm(17, 0))})
	rows[1].PauseReleaseUs = hm(14, 0)
	requireCascade(t, dragFrame(drag, 0, rows, ops...), []wire.EvalCascadeAppliedRow{moved(1, hm(14, 0), hm(16, 0))})
	requireBlocked(t, dragFrame(internalAdj(hm(12, 0)+1, 2*hourUs), 0, rows, ops...), wire.CascadeBlockRowStarted, 1)
}

// TestCascadeUnarrangedNodes：无槽工序已实际开工而推挤越过实际开工时阻断（恰在实际开工上不阻断、照常透传）；有范围外完工的无槽
// 工序输出它并截断推挤。
func TestCascadeUnarrangedNodes(t *testing.T) {
	drag := internalAdj(hm(12, 0), 2*hourUs)
	rows := []wire.EvalCascadeRow{inner(0, hm(8, 0), hm(10, 0)), inner(2, hm(13, 0), hm(15, 0))}
	requireBlocked(t, dragFrame(drag, 0, rows, after(), after(0).startedAt(hm(13, 0)), after(1)), wire.CascadeBlockUnarrangedStarted, 1)
	requireCascade(t, dragFrame(drag, 0, rows, after(), after(0).startedAt(hm(14, 0)), after(1)),
		[]wire.EvalCascadeAppliedRow{moved(1, hm(14, 0), hm(16, 0))})
	requireCascade(t, dragFrame(drag, 0, rows, after(), after(0).outsideEnd(hm(11, 0)), after(1)), nil)
}

// TestCascadePrimaryGroupPassthrough：被拖行属于合并外协组时不替用户挪同组其他成员，但组外后道照常收到推挤；同组无槽成员不以范围外
// 完工截断推挤；被拖行向组外输出它与同组前道下界之大者。外协被拖行按宿主口径带着设备人员没换，区间变了照常顺延。
func TestCascadePrimaryGroupPassthrough(t *testing.T) {
	drag := extDrag(hm(12, 0), 2*hourUs)
	rows := []wire.EvalCascadeRow{ext(0, hm(8, 0), hm(10, 0)), ext(1, hm(10, 0), hm(12, 0)), inner(2, hm(13, 0), hm(15, 0))}
	requireCascade(t, dragFrame(drag, 0, rows, after().inGroup(0), after(0).inGroup(0), after(1)),
		[]wire.EvalCascadeAppliedRow{moved(2, hm(14, 0), hm(16, 0))})

	unarranged := []wire.EvalCascadeRow{ext(0, hm(8, 0), hm(10, 0)), inner(2, hm(13, 0), hm(15, 0))}
	requireCascade(t, dragFrame(drag, 0, unarranged, after().inGroup(0), after(0).inGroup(0).outsideEnd(hm(13, 0)), after(1)),
		[]wire.EvalCascadeAppliedRow{moved(1, hm(14, 0), hm(16, 0))})

	earlier := []wire.EvalCascadeRow{ext(0, hm(9, 0), hm(11, 0)), ext(1, hm(9, 0), hm(11, 0)), inner(2, hm(10, 30), hm(12, 30))}
	requireCascade(t, dragFrame(extDrag(hm(8, 0), 2*hourUs), 1, earlier, after().inGroup(0), after(0).inGroup(0), after(1)),
		[]wire.EvalCascadeAppliedRow{moved(2, hm(11, 0), hm(13, 0))})
}

// groupCase 是 A→{B1,B2,B3}→C：B1、B2、B3 是非主组的合并外协组（B3 无槽），组内有行成员排在行表最前；被拖行 A 在第 2 行。
func groupCase(b1, b2 wire.EvalCascadeRow, b3 cop) wire.EvalRequest {
	rows := []wire.EvalCascadeRow{b1, b2, ext(0, hm(8, 0), hm(10, 0)), inner(4, hm(13, 0), hm(15, 0))}
	return dragFrame(extDrag(hm(12, 0), 2*hourUs), 2, rows, after(), after(0).inGroup(0), after(1).inGroup(0), b3, after(3))
}

// TestCascadeGroupAlignment：非主组的合并外协组受推挤时整组对齐到 max(进入下界, 成员最晚开工)：已在目标开工、区间与首个
// 重估区间相同的成员不再重估；整组向组外输出带推挤的整组完工下界。
func TestCascadeGroupAlignment(t *testing.T) {
	thu := wed + 1
	requireCascade(t, groupCase(ext(1, hm(10, 0), hm(12, 0)), ext(2, hm(14, 0), hm(16, 0)), after(2).inGroup(0)),
		[]wire.EvalCascadeAppliedRow{moved(0, hm(14, 0), hm(16, 0)), moved(3, hm(16, 0), at(thu, 9, 0))})
}

// TestCascadeGroupBlocks：已开工的有行成员受保护（宿主已拒绝），已对齐在目标区间、不必重估时，推挤越过其实际开工照样按行
// 被拒阻断，恰在实际开工上放行；组内无槽成员已开工按无槽工序阻断。
func TestCascadeGroupBlocks(t *testing.T) {
	thu := wed + 1
	startedCase := func(firstActual int64) wire.EvalRequest {
		started := refused(ext(1, hm(14, 0), hm(16, 0)))
		started.Protected, started.SettledStartUs = true, firstActual
		rows := []wire.EvalCascadeRow{started, ext(2, hm(10, 0), hm(12, 0)), ext(0, hm(8, 0), hm(10, 0)), inner(4, hm(13, 0), hm(15, 0))}
		return dragFrame(extDrag(hm(12, 0), 2*hourUs), 2, rows,
			after(), after(0).inGroup(0).startedAt(firstActual), after(1).inGroup(0), after(2).inGroup(0), after(3))
	}
	requireBlocked(t, startedCase(hm(13, 0)), wire.CascadeBlockRowRejected, 0)
	requireCascade(t, startedCase(hm(14, 0)),
		[]wire.EvalCascadeAppliedRow{moved(1, hm(14, 0), hm(16, 0)), moved(3, hm(16, 0), at(thu, 9, 0))})
	requireBlocked(t, groupCase(ext(1, hm(10, 0), hm(12, 0)), ext(2, hm(14, 0), hm(16, 0)), after(2).inGroup(0).startedAt(hm(13, 0))),
		wire.CascadeBlockUnarrangedStarted, 3)
}

// TestCascadeGroupOutUnpushed：组未受推挤时成员照原完工，整组下界取有行成员完工与无槽成员范围外完工之大者并改写每个成员的输出；
// 另一前序推挤到的组外后道按整组下界对齐。
func TestCascadeGroupOutUnpushed(t *testing.T) {
	rows := []wire.EvalCascadeRow{
		ext(1, hm(15, 0), hm(17, 0)), ext(2, hm(15, 0), hm(17, 0)), ext(0, hm(8, 0), hm(10, 0)),
		ext(4, hm(13, 0), hm(14, 0)), ext(5, hm(14, 30), hm(15, 30)),
	}
	req := dragFrame(extDrag(hm(12, 0), 2*hourUs), 2, rows,
		after(), after(0).inGroup(0), after(1).inGroup(0), after(2).inGroup(0).outsideEnd(hm(18, 0)), after(0), after(1, 4))
	requireCascade(t, req, []wire.EvalCascadeAppliedRow{moved(3, hm(14, 0), hm(15, 0)), moved(4, hm(18, 0), hm(19, 0))})
}

// TestCascadeUnarrangedOnlyGroup：只有无槽成员的组：有范围外完工时向组外输出它并截断推挤，没有时原样透传进入下界与推挤。
func TestCascadeUnarrangedOnlyGroup(t *testing.T) {
	drag := internalAdj(hm(12, 0), 2*hourUs)
	rows := []wire.EvalCascadeRow{inner(0, hm(8, 0), hm(10, 0)), inner(3, hm(13, 0), hm(15, 0))}
	requireCascade(t, dragFrame(drag, 0, rows, after(), after(0).inGroup(0), after(1).inGroup(0).outsideEnd(hm(15, 0)), after(2)), nil)
	requireCascade(t, dragFrame(drag, 0, rows, after(), after(0).inGroup(0), after(1).inGroup(0), after(2)),
		[]wire.EvalCascadeAppliedRow{moved(1, hm(14, 0), hm(16, 0))})
}

// TestCascadeSkipped：被拖行设备人员没换、新区间又就是当前区间时不顺延（换了设备人员、或区间变了照常顺延）；外协被拖行原地不动
// 同样不顺延，挪动 1 小时才推后道。被拖行换到绑失效班次的人员上（换了人员，宿主给被拖行的估时口径与调整行一样是新人员）估时失败时
// 只报失败；没有顺延行时只估被拖行。
func TestCascadeSkipped(t *testing.T) {
	rows := []wire.EvalCascadeRow{inner(0, hm(12, 0), hm(14, 0)), inner(1, hm(13, 0), hm(15, 0))}
	frameAt := func(drag wire.EvalAdjustmentRow, unchanged bool) wire.EvalRequest {
		req := dragFrame(drag, 0, rows, after(), after(0))
		req.CascadePrimaryUnchanged = unchanged
		return req
	}
	drag := internalAdj(hm(12, 0), 2*hourUs)
	requireCascade(t, frameAt(drag, true), nil)
	requireCascade(t, frameAt(drag, false), []wire.EvalCascadeAppliedRow{moved(1, hm(14, 0), hm(16, 0))})
	requireCascade(t, frameAt(internalAdj(hm(13, 0), 2*hourUs), true), []wire.EvalCascadeAppliedRow{moved(1, hm(15, 0), hm(17, 0))})

	outsourced := []wire.EvalCascadeRow{ext(0, hm(12, 0), hm(14, 0)), inner(1, hm(13, 0), hm(15, 0))}
	requireCascade(t, dragFrame(extDrag(hm(12, 0), 2*hourUs), 0, outsourced, after(), after(0)), nil)
	requireCascade(t, dragFrame(extDrag(hm(13, 0), 2*hourUs), 0, outsourced, after(), after(0)),
		[]wire.EvalCascadeAppliedRow{moved(1, hm(15, 0), hm(17, 0))})

	failedDrag, unproven := withUnprovenOperator(frameAt(drag, false))
	failedDrag.Adjustments[0].OperatorIdx = unproven
	failedDrag.CascadeRows[0].OperatorIdx = unproven
	failed := run(t, failedDrag)
	if len(failed.AdjustResults) != 1 || failed.AdjustResults[0].Outcome != wire.AdjustCalendarUnproven || failed.CascadeApplied != nil || failed.CascadeBlocked {
		t.Fatalf("被拖行估时失败: %+v", failed)
	}
	alone := dragFrame(drag, 0, nil)
	if got := run(t, alone); len(got.AdjustResults) != 1 || got.AdjustResults[0].Outcome != wire.AdjustApplied || got.CascadeApplied != nil {
		t.Fatalf("没有顺延行: %+v", got)
	}
}
