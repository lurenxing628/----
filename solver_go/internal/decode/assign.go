package decode

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

// opMemo 是 SGS 就绪集里单道活跃工序的记忆槽：复用底层数组的候选配对几何记忆、上轮估算与赢家坐标、以及上次派键输入与结果。
// est.found 兼作“是否持有上轮可行/固定估算”标记（双预设/钉选首次估算恒置 found=true，自动派工可行置 found=true、失败置 false）。
type opMemo struct {
	pairs           []slot.PairMemo
	est             estimate
	unique          bool // 自动派工上次可行赢家是否严格唯一最早完工
	winCand         int
	winOp           int
	winPairIdx      int
	winMachineSegs  int
	winOperatorSegs int
	hasKey          bool
	lastKeyIn       keyInput
	lastKey         dispatchKey
}

// borrowMemo 取得工序 op 的活跃记忆槽；首次评分时按需从空闲池或尾部借槽并清零状态（保留 pairs 底层数组容量）。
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
	*m = opMemo{pairs: m.pairs[:0]}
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

// place 放置配对：SGS 传入活跃槽经 PairMemo 复用，批次序传 nil 直调 slot.Place；已有最优配对时以它的完工为早停界，pruned 为真时
// 这一配对被剪掉（开工晚于当前最优完工），不参与比较也不计入阻塞归因。
func (d *decoder) place(m *opMemo, pairIdx int, p slot.Probe, hasBest bool, bestEndUs int64) (s slot.Slot, pruned bool) {
	bound := slot.Bound{Active: hasBest, EndUs: bestEndUs}
	if m == nil {
		s, pruned, _ = slot.Place(&d.c, p, bound, p.ReleaseUs, &d.timelines[p.Machine], &d.timelines[p.Operator])
		return s, pruned
	}
	return m.pairs[pairIdx].Place(&d.c, p, bound, &d.timelines[p.Machine], &d.timelines[p.Operator])
}

// changeoverOf 是放下的槽位的换型增量：只有放下的正长槽位才算。
func (d *decoder) changeoverOf(op uint32, machine model.ResourceID, s slot.Slot) int32 {
	if s.Outcome != slot.Placed || s.StartUs == s.EndUs {
		return 0
	}
	row := d.c.Request().SolveOps[op]
	return d.insertionPenalty(machine, s.StartUs, s.EndUs, row.OpID, int64(row.WorkTypeIdx))
}

// estimateInternal 估算待排自制工序：本趟有双侧资源（钉选，或本卡双侧预设）时就在这一对上放置；否则自动派工。m 非 nil 时复用活跃槽。
func (d *decoder) estimateInternal(op uint32, prevEndUs int64, m *opMemo) estimate {
	machine, operator := d.c.OpResources(int(op))
	if k := d.pinOf[op]; k >= 0 {
		machine, operator = d.dec.Pins[k].Machine, d.dec.Pins[k].Operator
	}
	if machine != model.NoResource && operator != model.NoResource {
		pair := resourcePair{machine: machine, operator: operator}
		if m != nil {
			mSegs, oSegs := d.timelines[machine].Len(), d.timelines[operator].Len()
			if m.est.found && mSegs == m.winMachineSegs && oSegs == m.winOperatorSegs {
				return m.est
			}
			if len(m.pairs) == 0 {
				m.pairs = slices.Grow(m.pairs, 1)[:1]
				clear(m.pairs)
			}
			s, _ := d.place(m, 0, d.probe(op, pair, prevEndUs), false, 0)
			est := estimate{found: true, pair: pair, slot: s, changeover: d.changeoverOf(op, machine, s)}
			m.est, m.winMachineSegs, m.winOperatorSegs = est, mSegs, oSegs
			return est
		}
		s, _ := d.place(nil, 0, d.probe(op, pair, prevEndUs), false, 0)
		return estimate{found: true, pair: pair, slot: s, changeover: d.changeoverOf(op, machine, s)}
	}
	return d.autoAssign(op, prevEndUs, m)
}

// blocksAllPairs 报告配对 (machine, operator) 是否挡住工序 op 的全部候选配对：钉选工序的资源需求声明只有钉定的那一对，挡住它即用
// 到同一台设备或同一名人员。
func (d *decoder) blocksAllPairs(op uint32, machine, operator model.ResourceID) bool {
	if k := d.pinOf[op]; k >= 0 {
		p := d.dec.Pins[k]
		return p.Machine == machine || p.Operator == operator
	}
	return d.c.BlocksAllPairs(op, machine, operator)
}

// pairScore 是候选配对的比较元组（越小越优）：(完工, 换型, 设备与人员忙时之和, 授权秩, 设备, 人员)。
type pairScore struct {
	endUs      int64
	changeover int32
	loadUs     int64
	rank       int32
	pair       resourcePair
}

// prefers 是同完工候选配对 a 是否优于当前最优 b：先比换型，换型相同时看资源需求提示，仍平再按 (负荷, 授权秩, 设备, 人员) 破平。
func (d *decoder) prefers(op uint32, a, b pairScore) bool {
	if c := cmp.Compare(a.changeover, b.changeover); c != 0 {
		return c == -1
	}
	return cmp.Or(d.demandCompare(op, a.pair, b.pair), cmp.Compare(a.loadUs, b.loadUs), cmp.Compare(a.rank, b.rank),
		cmp.Compare(a.pair.machine, b.pair.machine), cmp.Compare(a.pair.operator, b.pair.operator)) == -1
}

// autoAssign 是缺设备或人员时的自动派工：逐对放置合格候选，按 pairScore 与资源需求提示取最优。比较是 (完工, 换型, 需求提示, 负荷,
// 授权秩, 设备, 人员) 的全序，最优配对与遍历顺序无关：m 非 nil 时先复用上次严格唯一最早完工且两侧段数未变的赢家，否则先探上轮可行
// 赢家压紧早停界，再遍历其余候选跳过该坐标；可行槽位完工晚于当前最优完工时跳过换型与元组构造。没有可放置的配对时按阻塞归因失败：越
// 出排产窗口一旦出现就定为窗口阻塞；越截止优先取已证的、已证里完工最早的；日历耗尽只在还没有归因时记。归因同样与遍历顺序无关。
func (d *decoder) autoAssign(op uint32, prevEndUs int64, m *opMemo) estimate {
	if m != nil && m.est.found && m.unique &&
		d.timelines[m.est.pair.machine].Len() == m.winMachineSegs &&
		d.timelines[m.est.pair.operator].Len() == m.winOperatorSegs {
		return m.est
	}
	cands := d.c.Candidates(int(op))
	if m != nil && len(m.pairs) == 0 {
		total := 0
		for _, c := range cands {
			total += len(c.Operators)
		}
		m.pairs = slices.Grow(m.pairs, total)[:total]
		clear(m.pairs)
	}
	base := d.probe(op, resourcePair{}, prevEndUs)
	var best pairScore
	var bestSlot slot.Slot
	hasBest, unique := false, false
	winCand, winOp, winPairIdx := 0, 0, 0
	var block slot.Slot
	blockKind := blockNone
	probePair := func(ci, oi, pairIdx int) {
		c := cands[ci]
		ro := c.Operators[oi]
		p := base
		p.Machine, p.Operator = c.Machine, ro.Operator
		s, pruned := d.place(m, pairIdx, p, hasBest, best.endUs)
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
		score := pairScore{
			endUs: s.EndUs, changeover: d.changeoverOf(op, c.Machine, s),
			loadUs: d.busyUs[c.Machine] + d.busyUs[ro.Operator], rank: ro.Rank,
			pair: resourcePair{machine: c.Machine, operator: ro.Operator},
		}
		if !hasBest || score.endUs < best.endUs {
			best, bestSlot, hasBest, unique = score, s, true, true
			winCand, winOp, winPairIdx = ci, oi, pairIdx
			return
		}
		unique = false
		if d.prefers(op, score, best) {
			best, bestSlot = score, s
			winCand, winOp, winPairIdx = ci, oi, pairIdx
		}
	}
	skipCand, skipOp := -1, -1
	if m != nil && m.est.found {
		skipCand, skipOp = m.winCand, m.winOp
		probePair(m.winCand, m.winOp, m.winPairIdx)
	}
	pairIdx := 0
	for ci, c := range cands {
		for oi := range c.Operators {
			if ci != skipCand || oi != skipOp {
				probePair(ci, oi, pairIdx)
			}
			pairIdx++
		}
	}
	if hasBest {
		est := estimate{found: true, pair: best.pair, slot: bestSlot, changeover: best.changeover}
		if m != nil {
			m.est, m.unique = est, unique
			m.winCand, m.winOp, m.winPairIdx = winCand, winOp, winPairIdx
			m.winMachineSegs, m.winOperatorSegs = d.timelines[best.pair.machine].Len(), d.timelines[best.pair.operator].Len()
		}
		return est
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
	if m != nil {
		m.est, m.unique = est, false
	}
	return est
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

// boundViolation 是区间 [startUs, endUs) 对排产半开窗口与本卡固定后道闭截止的越界：完工晚于截止先记固定后道截止；否则开工不早于窗
// 口止点或完工晚于窗口止点记越出窗口。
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
