package eval

import (
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// instant 是可缺的时刻下界：set 为假表示没有下界。
type instant struct {
	set bool
	us  int64
}

// later 取两个下界中较晚者，没有下界的一侧不参与。
func later(l, r instant) instant {
	switch {
	case !l.set:
		return r
	case !r.set:
		return l
	}
	return instant{set: true, us: max(l.us, r.us)}
}

// pushedBy：有推挤下界 moved 时，向后道输出的推挤下界就是 b，否则没有。
func pushedBy(moved, b instant) instant {
	if moved.set {
		return b
	}
	return instant{}
}

func done(us int64) instant { return instant{set: true, us: us} }

// cascadeDrag 先按请求开工估被拖行（Adjustments[0]）；估时成功、带顺延行、且不是“设备人员没换（CascadePrimaryUnchanged）
// 而区间也没变”（只变工时依据照样不顺延）时，沿单元拓扑序走一遍同批后道。任一后道被阻断时整次顺延作废：只报阻断原因与对象，
// 不交出顺延结果。
func cascadeDrag(env *model.Env, req *wire.EvalRequest, g cascadeGraph, resp *wire.EvalResponse) {
	drag := adjust(env, req.Adjustments[0], env.AdjustmentOperator(0))
	resp.AdjustResults = []wire.EvalAdjustResultRow{drag}
	if drag.Outcome != wire.AdjustApplied || len(req.CascadeRows) == 0 {
		return
	}
	primary := req.CascadeRows[req.CascadePrimaryRow]
	if req.CascadePrimaryUnchanged && req.Adjustments[0].StartUs == primary.CurStartUs && drag.EndUs == primary.CurEndUs {
		return
	}
	w := newWalk(*env, req, g)
	if w.run(drag.EndUs) {
		resp.CascadeApplied = w.applied
		return
	}
	resp.CascadeBlocked, resp.CascadeBlockKind, resp.CascadeBlockIdx = true, w.blockKind, uint32(w.blockIdx)
}

// walk 是一次顺延：out 是每道工序向后道输出的完工下界，outMoved 是其中由挪动推出的部分。每条顺延行只在它所属的单元里
// 读，重估后不再回读，所以行的当前区间与完工直接读 rows。env 与 g 按值持有：只读，日历的惰性工作轴槽位随值复制共享。
type walk struct {
	env        model.Env
	rows       []wire.EvalCascadeRow
	ops        []wire.EvalCascadeOpRow
	g          cascadeGraph
	primaryRow int
	out        []instant
	outMoved   []instant
	applied    []wire.EvalCascadeAppliedRow
	blockKind  wire.CascadeBlock
	blockIdx   int
}

func newWalk(env model.Env, req *wire.EvalRequest, g cascadeGraph) *walk {
	return &walk{
		env: env, rows: req.CascadeRows, ops: req.CascadeOps, g: g, primaryRow: int(req.CascadePrimaryRow),
		out:      make([]instant, len(req.CascadeOps)),
		outMoved: make([]instant, len(req.CascadeOps)),
	}
}

func (w *walk) rowOp(r int) int { return int(w.rows[r].OpIdx) }

func (w *walk) bound(op int, out, moved instant) { w.out[op], w.outMoved[op] = out, moved }

func (w *walk) stop(kind wire.CascadeBlock, idx int) { w.blockKind, w.blockIdx = kind, idx }

func outsideEnd(o wire.EvalCascadeOpRow) instant {
	return instant{set: o.HasOutsideEnd, us: o.OutsideEndUs}
}

// run 按拓扑序处理每个单元；被阻断时返回 false。被拖行所在单元向后道输出它的新完工 primaryEnd，被拖行属于合并外协组时
// 取它与同组前道下界之大者。
func (w *walk) run(primaryEnd int64) bool {
	primaryOp := w.rowOp(w.primaryRow)
	for _, u := range w.g.order {
		incoming, moved := w.incoming(u)
		unit := &w.g.units[u]
		if u == w.g.unitOf[primaryOp] {
			end := done(primaryEnd)
			if w.g.group.has {
				end = later(end, incoming)
			}
			w.bound(primaryOp, end, end)
			continue
		}
		ok := true
		switch unit.kind {
		case unitUnarranged:
			ok = w.unarranged(unit.ops[0], incoming, moved)
		case unitRow, unitGroup:
			ok = w.arranged(unit, incoming, moved)
		}
		if !ok {
			return false
		}
	}
	return true
}

// incoming 是从单元外进入单元 u 的最晚完工下界，以及其中最晚的推挤下界。
func (w *walk) incoming(u int) (bound, moved instant) {
	for _, op := range w.g.units[u].ops {
		for _, p := range w.g.preds[op] {
			if w.g.unitOf[p.Idx] != u {
				bound = later(bound, w.out[p.Idx])
				moved = later(moved, w.outMoved[p.Idx])
			}
		}
	}
	return bound, moved
}

// startedBefore 在推挤下界越过无槽工序的实际开工时阻断，返回是否已阻断。
func (w *walk) startedBefore(op int, moved instant) bool {
	o := w.ops[op]
	if moved.set && o.HasStarted && moved.us > o.StartedAtUs {
		w.stop(wire.CascadeBlockUnarrangedStarted, op)
		return true
	}
	return false
}

// unarranged 处理一道无槽工序：属于主组时不拿同组前道卡它，但照常透传下界与推挤信号；否则先核已开工，有范围外完工就输出它
// 且截断推挤，没有就原样透传。
func (w *walk) unarranged(op int, incoming, moved instant) bool {
	o := w.ops[op]
	if w.g.group.holds(o) {
		b := later(outsideEnd(o), incoming)
		w.bound(op, b, pushedBy(moved, b))
		return true
	}
	if w.startedBefore(op, moved) {
		return false
	}
	if o.HasOutsideEnd {
		w.bound(op, outsideEnd(o), instant{})
	} else {
		w.bound(op, incoming, moved)
	}
	return true
}

// arranged 处理一个行单元或非主组的合并外协组单元：组单元受推挤时先核组内无槽成员已开工；与被拖行同组的行不替用户挪，
// 只透传下界与推挤信号；随后在未推早退之前先核所有有行成员的实际首开（恰在实际开工合法；越过首开时宿主已拒的报行被拒，
// 其余如暂停余段报行已实际开工）；其余单元按受推挤与否顺延成员，组单元再向组外输出整组完工下界。
func (w *walk) arranged(unit *cascadeUnit, incoming, moved instant) bool {
	if unit.kind == unitGroup {
		for _, op := range unit.ops {
			if !w.g.hasRow(op) && w.startedBefore(op, moved) {
				return false
			}
		}
	}
	if unit.kind == unitRow && w.g.group.holds(w.ops[w.rowOp(unit.rows[0])]) {
		r := unit.rows[0]
		b := later(done(w.rows[r].FinishUs), incoming)
		w.bound(w.rowOp(r), b, pushedBy(moved, b))
		return true
	}
	if moved.set {
		for _, r := range unit.rows {
			if o := w.ops[w.rowOp(r)]; o.HasStarted && moved.us > o.StartedAtUs {
				if w.rows[r].Blocked {
					w.stop(wire.CascadeBlockRowRejected, r)
				} else {
					w.stop(wire.CascadeBlockRowStarted, r)
				}
				return false
			}
		}
	}
	if !w.pushMembers(unit, incoming, moved) {
		return false
	}
	if unit.kind == unitGroup {
		w.groupOut(unit, incoming, moved)
	}
	return true
}

// pushed 判断行 r 是否被推挤下界 movedUs 推到：可挪的行比当前开工，受保护的行还比结算出的拓扑开工。
func (w *walk) pushed(r int, movedUs int64) bool {
	row := w.rows[r]
	return row.CurStartUs < movedUs || row.SettledStartUs < movedUs && row.Protected
}

// pushMembers：没有推挤或没有成员被推到时，各成员照原完工输出；否则目标开工取进入下界与成员当前开工最大值之大者
// （绝不把原已更晚的成员反向拉早），组单元整组对齐，行单元重估这一行。
func (w *walk) pushMembers(unit *cascadeUnit, incoming, moved instant) bool {
	if !moved.set || !slices.ContainsFunc(unit.rows, func(r int) bool { return w.pushed(r, moved.us) }) {
		for _, r := range unit.rows {
			w.bound(w.rowOp(r), done(w.rows[r].FinishUs), instant{})
		}
		return true
	}
	target := incoming.us
	for _, r := range unit.rows {
		target = max(target, w.rows[r].CurStartUs)
	}
	if unit.kind == unitGroup {
		return w.pushGroup(unit.rows, target)
	}
	_, ok := w.apply(unit.rows[0], target)
	return ok
}

// pushGroup 整组对齐到 target：合并外协组的成员都不占内部资源，已在目标开工的成员留到最后，组内外协按周期从 target 开工，
// 其完工与首个重估出的完工相同就不再重估。
func (w *walk) pushGroup(rows []int, target int64) bool {
	var needMove, atStart []int
	for _, r := range rows {
		if w.rows[r].CurStartUs == target {
			atStart = append(atStart, r)
		} else {
			needMove = append(needMove, r)
		}
	}
	var targetEnd int64
	aligned := false
	for _, r := range needMove {
		end, ok := w.apply(r, target)
		if !ok {
			return false
		}
		if !aligned {
			targetEnd, aligned = end, true
		}
	}
	for _, r := range atStart {
		if row := w.rows[r]; aligned && row.CurEndUs == targetEnd {
			w.bound(w.rowOp(r), done(row.FinishUs), instant{})
		} else if _, ok := w.apply(r, target); !ok {
			return false
		}
	}
	return true
}

// groupOut 向组外输出整组完工下界：组内有行成员取它的输出下界，无槽成员取范围外完工；整组有成员被挪动时
// 全组统一输出带推挤的整组下界，否则有行成员只改输出下界，无槽成员有整组下界就输出它，再没有就原样透传。
func (w *walk) groupOut(unit *cascadeUnit, incoming, moved instant) {
	var out instant
	shifted := false
	for _, op := range unit.ops {
		if w.g.hasRow(op) {
			out = later(out, w.out[op])
			shifted = shifted || w.outMoved[op].set
		} else {
			out = later(out, outsideEnd(w.ops[op]))
		}
	}
	for _, op := range unit.ops {
		switch {
		case shifted:
			w.bound(op, out, out)
		case w.g.hasRow(op):
			w.out[op] = out
		case out.set:
			w.bound(op, out, instant{})
		default:
			w.bound(op, incoming, moved)
		}
	}
}

// apply 按最早可开工把行 r 重估到 target 之后：宿主已拒绝的行阻断；暂停余段先推到可重排时刻；日历证明不了的阻断。
// 成功时交出新完工并记入顺延结果，向后道输出带推挤的新完工下界。
func (w *walk) apply(r int, target int64) (int64, bool) {
	row := w.rows[r]
	if row.Blocked {
		w.stop(wire.CascadeBlockRowRejected, r)
		return 0, false
	}
	start := target
	if row.HasPause {
		start = max(start, row.PauseReleaseUs)
	}
	work := slotWork{external: row.External, urgent: row.Urgent, operator: w.env.CascadeOperator(r), workUs: row.WorkUs}
	slot, end, ok := work.place(&w.env, start)
	if !ok {
		w.stop(wire.CascadeBlockCalendarUnproven, r)
		return 0, false
	}
	w.applied = append(w.applied, wire.EvalCascadeAppliedRow{RowIdx: uint32(r), StartUs: slot, EndUs: end})
	w.bound(w.rowOp(r), done(end), done(end))
	return end, true
}
