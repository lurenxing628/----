package decode

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

type tieCoord struct{ ci, oi, pairIdx int }

// opMemo 只在一道工序停留在就绪集时有效。自动派工保留全部最早完工坐标，预设和钉选只有一个配对。
type opMemo struct {
	pairs           []slot.PairMemo
	ties            []tieCoord
	est             estimate
	winPendingRight int32
	winMachineSegs  int
	winOperatorSegs int
	hasKey          bool
	lastKeyIn       keyInput
	lastKey         dispatchKey
}

// borrowMemo 取得工序 op 的活跃记忆槽；首次评分时按需从空闲池或尾部借槽并清零状态（复用配对和并列集缓冲）。
func (d *decoder) borrowMemo(op uint32) *opMemo {
	if ref := d.memoOf[op]; ref != 0 {
		return &d.activeOps[ref-1]
	}
	var idx int32
	if n := len(d.freeSlots); n > 0 {
		idx = d.freeSlots[n-1]
		d.freeSlots = d.freeSlots[:n-1]
	} else {
		idx = int32(len(d.activeOps))
		d.activeOps = append(d.activeOps, opMemo{})
	}
	d.memoOf[op] = idx + 1
	m := &d.activeOps[idx]
	*m = opMemo{pairs: m.pairs[:0], ties: m.ties[:0]}
	return m
}

// resourcePair 是一对设备与人员。
type resourcePair struct{ machine, operator model.ResourceID }

// estimate 是一道自制工序在当前状态下的安排估算：found 时 pair 与 slot 是选定的配对与它的几何放置，changeover 是放下时的换型增量
// （没放下为 0）；!found 是自动派工找不到可放置的配对，failCode 与 hasEstEnd/estEndUs 是失败归因。
type estimate struct {
	found      bool
	pair       resourcePair
	slot       slot.Slot
	changeover int32
	failCode   wire.SolveFailCode
	hasEstEnd  bool
	estEndUs   int64
}

// probe 是工序 op 在配对 pair 上的放置输入：放行是 max(进度下界, 本卡放行下界)，截止是本卡可达固定后道闭截止。
func (d *decoder) probe(op uint32, pair resourcePair, prevEndUs int64) slot.Probe {
	row := d.c.Request().SolveOps[op]
	finishByUs, hasFinishBy := d.c.FinishBy(int(op))
	return slot.Probe{
		Machine: pair.machine, Operator: pair.operator, Urgent: d.c.RushBatch(row.BatchIdx), WorkUs: row.WorkUs,
		ReleaseUs: max(prevEndUs, d.c.ReleaseUs(int(op))), HasFinishBy: hasFinishBy, FinishByUs: finishByUs,
	}
}

// 最高效率 20000bp，开工恰好在界上仍可能并列完工。
func (d *decoder) place(m *opMemo, pairIdx int, p slot.Probe, hasBest bool, bestEndUs int64) (s slot.Slot, pruned bool) {
	bound := slot.Bound{Active: hasBest, EndUs: bestEndUs - (p.WorkUs+1)/2}
	if m == nil {
		s, pruned, _ = slot.Place(&d.c, p, bound, p.ReleaseUs, &d.timelines[p.Machine], &d.timelines[p.Operator])
		return s, pruned
	}
	return m.pairs[pairIdx].Place(&d.c, p, bound, &d.timelines[p.Machine], &d.timelines[p.Operator])
}

// changeoverOf 是放下的槽位的换型增量：只有放下的正长槽位才算。
func (d *decoder) changeoverOf(op uint32, machine model.ResourceID, s slot.Slot) (penalty, pendingRight int32) {
	if s.Outcome != slot.Placed || s.StartUs == s.EndUs {
		return 0, -1
	}
	row := d.c.Request().SolveOps[op]
	return d.insertionPenalty(machine, s.StartUs, s.EndUs, row.OpID, int64(row.WorkTypeIdx))
}

// canReuseEstimate 要求单一赢家的几何和换型均未改变；并列时仍须重比需求、负荷与换型。
func (d *decoder) canReuseEstimate(m *opMemo) bool {
	if m == nil || !m.est.found || len(m.ties) > 1 {
		return false
	}
	pair := m.est.pair
	return d.timelines[pair.machine].Len() == m.winMachineSegs &&
		d.timelines[pair.operator].Len() == m.winOperatorSegs &&
		(m.winPendingRight < 0 || !d.done[m.winPendingRight])
}

func (d *decoder) estimateInternal(op uint32, prevEndUs int64, m *opMemo) estimate {
	if d.canReuseEstimate(m) {
		return m.est
	}
	machine, operator := d.c.OpResources(int(op))
	if k := d.pinOf[op]; k >= 0 {
		machine, operator = d.dec.Pins[k].Machine, d.dec.Pins[k].Operator
	}
	var est estimate
	var pendingRight int32
	if machine == model.NoResource || operator == model.NoResource {
		est, pendingRight = d.autoAssign(op, prevEndUs, m)
	} else {
		if m != nil && len(m.pairs) == 0 {
			m.pairs = append(m.pairs, slot.PairMemo{})
		}
		est = estimate{found: true, pair: resourcePair{machine: machine, operator: operator}}
		est.slot, _ = d.place(m, 0, d.probe(op, est.pair, prevEndUs), false, 0)
		est.changeover, pendingRight = d.changeoverOf(op, machine, est.slot)
	}
	if m != nil {
		m.est = est
		if est.found {
			m.winMachineSegs = d.timelines[est.pair.machine].Len()
			m.winOperatorSegs = d.timelines[est.pair.operator].Len()
			m.winPendingRight = pendingRight
		}
	}
	return est
}

// pairScore 是候选配对的比较元组（越小越优）：(完工, 换型, 归一化忙时 busy(m)+busy(o)/K_o, 授权秩, 设备, 人员)。
type pairScore struct {
	endUs          int64
	changeover     int32
	machineBusyUs  int64
	operatorBusyUs int64
	operatorCap    uint8
	rank           int32
	pair           resourcePair
}

// prefers 是同完工候选配对 a 是否优于当前最优 b：先比换型，换型相同时看资源需求提示，仍平再按 (归一化负荷, 授权秩, 设备, 人员) 破平。
func (d *decoder) prefers(op uint32, a, b pairScore) bool {
	if c := cmp.Compare(a.changeover, b.changeover); c != 0 {
		return c == -1
	}
	return cmp.Or(d.demandCompare(op, a.pair, b.pair),
		model.CompareNormalizedBusy(a.machineBusyUs, a.operatorBusyUs, a.operatorCap, b.machineBusyUs, b.operatorBusyUs, b.operatorCap),
		cmp.Compare(a.rank, b.rank),
		cmp.Compare(a.pair.machine, b.pair.machine), cmp.Compare(a.pair.operator, b.pair.operator)) == -1
}

// autoAssign 先重探上轮并列集。时间线只增，若仍可达到上轮最早完工，原来的慢配对就不可能追平。
func (d *decoder) autoAssign(op uint32, prevEndUs int64, m *opMemo) (estimate, int32) {
	cands := d.c.Candidates(int(op))
	var previous []tieCoord
	if m != nil {
		if len(m.pairs) == 0 {
			total := 0
			for _, c := range cands {
				total += len(c.Operators)
			}
			m.pairs = slices.Grow(m.pairs, total)[:total]
			clear(m.pairs)
		}
		previous = append(d.prevTies[:0], m.ties...)
		d.prevTies = previous
		m.ties = m.ties[:0]
	}
	base := d.probe(op, resourcePair{}, prevEndUs)
	var best pairScore
	var bestSlot slot.Slot
	var bestRight int32
	hasBest := false
	var block slot.Slot
	blockKind := blockNone
	evalPair := func(coord tieCoord) {
		c := cands[coord.ci]
		ro := c.Operators[coord.oi]
		p := base
		p.Machine, p.Operator = c.Machine, ro.Operator
		s, pruned := d.place(m, coord.pairIdx, p, hasBest, best.endUs)
		if pruned {
			return
		}
		if kind := d.blockKindOf(op, s); kind != blockNone {
			block, blockKind = preferBlock(block, blockKind, s, kind)
			return
		}
		if hasBest && s.EndUs > best.endUs {
			return
		}
		earlier := !hasBest || s.EndUs < best.endUs
		if m != nil {
			if earlier {
				m.ties = m.ties[:0]
			}
			m.ties = append(m.ties, coord)
		}
		penalty, right := d.changeoverOf(op, c.Machine, s)
		score := pairScore{
			endUs: s.EndUs, changeover: penalty,
			machineBusyUs: d.busyUs[c.Machine], operatorBusyUs: d.busyUs[ro.Operator],
			operatorCap: d.c.Capacity(ro.Operator), rank: ro.Rank,
			pair: resourcePair{machine: c.Machine, operator: ro.Operator},
		}
		if earlier || d.prefers(op, score, best) {
			best, bestSlot, bestRight, hasBest = score, s, right, true
		}
	}
	for _, coord := range previous {
		evalPair(coord)
	}
	if len(previous) == 0 || !hasBest || best.endUs != m.est.slot.EndUs {
		slices.SortFunc(previous, func(a, b tieCoord) int { return cmp.Compare(a.pairIdx, b.pairIdx) })
		pairIdx, skip := 0, 0
		for ci, c := range cands {
			for oi := range c.Operators {
				if skip < len(previous) && previous[skip].pairIdx == pairIdx {
					skip++
				} else {
					evalPair(tieCoord{ci, oi, pairIdx})
				}
				pairIdx++
			}
		}
	}
	if hasBest {
		return estimate{found: true, pair: best.pair, slot: bestSlot, changeover: best.changeover}, bestRight
	}
	var est estimate
	switch blockKind {
	case blockDeadline:
		est = estimate{failCode: wire.SolveFailFixedSuccessorDeadline, hasEstEnd: block.EndProven, estEndUs: provenEnd(block)}
	case blockCalendar:
		est = estimate{failCode: wire.SolveFailCalendarNoWorkingTime}
	case blockNone, blockWindow:
		est = estimate{failCode: wire.SolveFailAutoAssignWindowBlocked}
	}
	return est, -1
}

// provenEnd 是已证槽位的完工，未证为 0。
func provenEnd(s slot.Slot) int64 {
	if s.EndProven {
		return s.EndUs
	}
	return 0
}

// blockKind 是一次放置不能入选的原因。
type blockKind uint8

const (
	blockNone     blockKind = iota // 可入选
	blockWindow                    // 放下了但越出排产窗口
	blockDeadline                  // 越过固定后道截止
	blockCalendar                  // 日历耗尽
)

// blockKindOf 归类放置结局；放下的槽位按 boundViolation 判窗口（放下的槽位不会越截止）。
func (d *decoder) blockKindOf(op uint32, s slot.Slot) blockKind {
	switch s.Outcome {
	case slot.Placed:
		if _, violated := d.boundViolation(op, s.StartUs, s.EndUs); violated {
			return blockWindow
		}
		return blockNone
	case slot.DeadlineExceeded:
		return blockDeadline
	case slot.CalendarExhausted:
		return blockCalendar
	}
	return blockNone
}

// preferBlock 更新自动派工的阻塞归因：归因只用到槽位的 EndProven 与 EndUs。
func preferBlock(cur slot.Slot, curKind blockKind, s slot.Slot, kind blockKind) (slot.Slot, blockKind) {
	if curKind == blockWindow {
		return cur, curKind
	}
	switch kind {
	case blockWindow:
		return s, kind
	case blockDeadline:
		switch {
		case curKind != blockDeadline || s.EndProven && !cur.EndProven:
			return s, kind
		case s.EndProven && cur.EndProven:
			cur.EndUs = min(cur.EndUs, s.EndUs)
		}
	case blockCalendar:
		if curKind == blockNone {
			return s, kind
		}
	case blockNone:
	}
	return cur, curKind
}

// boundViolation 是区间 [startUs, endUs) 对排产半开窗口与本卡硬闭截止（可移动合并外协组已归并为全组最早闭截止）的越界：
// 完工晚于截止先记固定后道截止；否则开工不早于窗口止点或完工晚于窗口止点记越出窗口。
func (d *decoder) boundViolation(op uint32, startUs, endUs int64) (wire.SolveFailCode, bool) {
	windowEndUs := d.c.Request().WindowEndExclUs
	finishByUs, hasFinishBy := d.c.FinishBy(int(op))
	switch {
	case hasFinishBy && endUs > finishByUs:
		return wire.SolveFailFixedSuccessorDeadline, true
	case startUs >= windowEndUs || endUs > windowEndUs:
		return wire.SolveFailScheduleWindowExceeded, true
	}
	return 0, false
}
