package decode

import (
	"cmp"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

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

// place 经几何槽位缓存放置配对：已有最优配对时以它的完工为早停界，pruned 为真时这一配对被剪掉（开工晚于当前最优完工），不参与比较
// 也不计入阻塞归因。
func (d *decoder) place(p slot.Probe, hasBest bool, bestEndUs int64) (s slot.Slot, pruned bool) {
	return d.cache.Place(&d.c, p, slot.Bound{Active: hasBest, EndUs: bestEndUs}, &d.timelines[p.Machine], &d.timelines[p.Operator])
}

// changeoverOf 是放下的槽位的换型增量：只有放下的正长槽位才算。
func (d *decoder) changeoverOf(op uint32, machine model.ResourceID, s slot.Slot) int32 {
	if s.Outcome != slot.Placed || s.StartUs == s.EndUs {
		return 0
	}
	row := d.c.Request().SolveOps[op]
	return d.insertionPenalty(machine, s.StartUs, s.EndUs, row.OpID, int64(row.WorkTypeIdx))
}

// estimateInternal 估算待排自制工序：本趟有双侧资源（钉选，或本卡双侧预设）时就在这一对上放置；否则自动派工。
func (d *decoder) estimateInternal(op uint32, prevEndUs int64) estimate {
	machine, operator := d.c.OpResources(int(op))
	if k := d.pinOf[op]; k >= 0 {
		machine, operator = d.dec.Pins[k].Machine, d.dec.Pins[k].Operator
	}
	if machine != model.NoResource && operator != model.NoResource {
		pair := resourcePair{machine: machine, operator: operator}
		s, _ := d.place(d.probe(op, pair, prevEndUs), false, 0)
		return estimate{found: true, pair: pair, slot: s, changeover: d.changeoverOf(op, machine, s)}
	}
	return d.autoAssign(op, prevEndUs)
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

func comparePairScore(a, b pairScore) int {
	return cmp.Or(cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.changeover, b.changeover), cmp.Compare(a.loadUs, b.loadUs),
		cmp.Compare(a.rank, b.rank), cmp.Compare(a.pair.machine, b.pair.machine), cmp.Compare(a.pair.operator, b.pair.operator))
}

// prefers 是候选配对 a 是否优于当前最优 b：完工与换型相同时先看资源需求提示，提示分不出再按元组比较。
func (d *decoder) prefers(op uint32, a, b pairScore) bool {
	c := comparePairScore(a, b)
	if a.endUs == b.endUs && a.changeover == b.changeover {
		c = cmp.Or(d.demandCompare(op, a.pair, b.pair), c)
	}
	return c == -1 // 两个候选的配对不同，c 恒为 ±1
}

// autoAssign 是缺设备或人员时的自动派工：逐对放置合格候选，按 pairScore 与资源需求提示取最优。比较是 (完工, 换型, 需求提示, 负荷,
// 授权秩, 设备, 人员) 的全序，最优配对与遍历顺序无关：按候选的 ResourceID 升序遍历，剪枝（开工晚于当前最优完工的配对不可能入选）
// 照样成立。没有可放置的配对时按阻塞归因失败：越出排产窗口一旦出现就定为窗口阻塞；越截止优先取已证的、已证里完工最早的；日历耗尽
// 只在还没有归因时记。归因同样与遍历顺序无关。
func (d *decoder) autoAssign(op uint32, prevEndUs int64) estimate {
	var best pairScore
	var bestSlot slot.Slot
	hasBest := false
	var block slot.Slot
	blockKind := blockNone
	for _, c := range d.c.Candidates(int(op)) {
		for _, ro := range c.Operators {
			pair := resourcePair{machine: c.Machine, operator: ro.Operator}
			s, pruned := d.place(d.probe(op, pair, prevEndUs), hasBest, best.endUs)
			if pruned {
				continue
			}
			if kind := d.blockKindOf(op, s); kind != blockNone {
				block, blockKind = preferBlock(block, blockKind, s, kind)
				continue
			}
			score := pairScore{
				endUs: s.EndUs, changeover: d.changeoverOf(op, c.Machine, s),
				loadUs: d.busyUs[c.Machine] + d.busyUs[ro.Operator], rank: ro.Rank, pair: pair,
			}
			if !hasBest || d.prefers(op, score, best) {
				best, bestSlot, hasBest = score, s, true
			}
		}
	}
	if hasBest {
		return estimate{found: true, pair: best.pair, slot: bestSlot, changeover: best.changeover}
	}
	switch blockKind {
	case blockDeadline:
		return estimate{failCode: wire.SolveFailFixedSuccessorDeadline, hasEstEnd: block.EndProven, estEndUs: provenEnd(block)}
	case blockCalendar:
		return estimate{failCode: wire.SolveFailCalendarNoWorkingTime}
	case blockNone, blockWindow:
	}
	return estimate{failCode: wire.SolveFailAutoAssignWindowBlocked}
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
