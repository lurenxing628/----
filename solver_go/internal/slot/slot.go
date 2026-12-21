// Package slot 是 CMD_SOLVE 单趟解码的几何放置：给一道自制工序与一对设备、人员，在约束族上求最早可行槽位的不动点（停机已是合并并
// 集）。它只管几何：许可工作时长、换型惩罚、负荷、授权秩与资源需求由 decode 另算。
package slot

import (
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
)

// Outcome 是一次放置的结局。
type Outcome uint8

const (
	Placed            Outcome = iota // 放下（是否越出排产窗口由调用方判定）
	DeadlineExceeded                 // 越过固定后道截止
	CalendarExhausted                // 搜索视界内没有足够的工作班段
)

// Probe 是一次放置的几何输入：Operator 按其日历推进工时，Machine 的停机与两侧时间线要避让；WorkUs 是必需标准工时（0 是点事件，
// 不避让任何占用与停机）；ReleaseUs 是放行下界；HasFinishBy 时 FinishByUs 是固定后道闭截止。
type Probe struct {
	Machine, Operator model.ResourceID
	Urgent            bool
	WorkUs            int64
	ReleaseUs         int64
	HasFinishBy       bool
	FinishByUs        int64
}

// Bound 是放置的早停界：Active 时能放下的尝试开工晚于 EndUs 即放弃。它只用于剪枝，不改变被选中的结果。
type Bound struct {
	Active bool
	EndUs  int64
}

// prunes 是开工 startUs 是否越过早停界；恰在界上不剪：零工时配对开工等于当前最优完工时仍要按负荷与授权秩破平。
func (b Bound) prunes(startUs int64) bool {
	return b.Active && startUs > b.EndUs
}

// Slot 是一次放置的几何结果。Placed 与已证的 DeadlineExceeded 交出真实槽位 [StartUs, EndUs)，EndProven 为真；未证的
// DeadlineExceeded 与 CalendarExhausted 是 (release, release)、EndProven 为假。
type Slot struct {
	StartUs, EndUs int64
	Outcome        Outcome
	EndProven      bool
}

// BlockerSet 是冷路径人员侧最后一次有效推进覆盖阻塞点的可移动工序集合（值类型、上限 16）。
type BlockerSet struct {
	Ops [calendar.MaxOperatorMachines]int32
	N   uint8
}

// Timeline 按起点存正长占用，并按容量 cap（须先 Init，cap == 0 表示无容量不产出推进记录）维护严格递增的饱和推进记录 steps。固定占用的 owner 为 -1。
type Timeline struct {
	cap     uint8
	segs    []calendar.Span
	owners  []int32
	steps   []calendar.Span
	tailTop []int64
}

// Init 设定时间线容量并清空占用，保留底层数组复用。
func (t *Timeline) Init(cap uint8) {
	t.cap = cap
	t.Reset()
	t.tailTop = slices.Grow(t.tailTop, int(cap))
}

// Occupy 写入正长占用并更新饱和推进记录。
func (t *Timeline) Occupy(startUs, endUs int64, owner int32) {
	k := sort.Search(len(t.segs), func(i int) bool { return t.segs[i].StartUs > startUs })
	tail := k == len(t.segs)
	t.segs = slices.Insert(t.segs, k, calendar.Span{StartUs: startUs, EndUs: endUs})
	t.owners = slices.Insert(t.owners, k, owner)
	if t.cap == 0 {
		return
	}
	cap := int(t.cap)
	t.tailTop = insertTop(t.tailTop, cap, endUs)
	if tail {
		if len(t.tailTop) == cap && t.tailTop[0] > startUs {
			t.steps = appendStep(t.steps, startUs, t.tailTop[0])
		}
		return
	}
	t.repairSteps(startUs, endUs)
}

func insertTop(top []int64, cap int, endUs int64) []int64 {
	pos, _ := slices.BinarySearch(top, endUs)
	if len(top) < cap {
		return slices.Insert(top, pos, endUs)
	}
	if pos > 0 {
		copy(top, top[1:pos])
		top[pos-1] = endUs
	}
	return top
}

func appendStep(steps []calendar.Span, startUs, endUs int64) []calendar.Span {
	if n := len(steps); n > 0 {
		last := &steps[n-1]
		if endUs <= last.EndUs {
			return steps
		}
		if last.StartUs == startUs {
			last.EndUs = endUs
			return steps
		}
	}
	return append(steps, calendar.Span{StartUs: startUs, EndUs: endUs})
}

// 不变量：新增段只改变起点落在 [startUs, endUs) 的推进记录。[TestTimelineSaturationStepsAndMultiBlockers]
func (t *Timeline) repairSteps(startUs, endUs int64) {
	lo := sort.Search(len(t.steps), func(i int) bool { return t.steps[i].StartUs >= startUs })
	hi := sort.Search(len(t.steps), func(i int) bool { return t.steps[i].StartUs >= endUs })
	prevEnd := startUs
	if lo > 0 {
		prevEnd = t.steps[lo-1].EndUs
	}
	cap := int(t.cap)
	var buf [calendar.MaxOperatorMachines]int64
	top := buf[:0]
	var patch []calendar.Span
	for _, seg := range t.segs {
		at := seg.StartUs
		if at >= endUs {
			break
		}
		top = insertTop(top, cap, seg.EndUs)
		if at >= startUs && len(top) == cap && top[0] > max(at, prevEnd) {
			patch = appendStep(patch, at, top[0])
		}
	}
	t.steps = slices.Replace(t.steps, lo, hi, patch...)
}

// Len 是时间线当前已写入的占用段数，供槽位记忆判断该资源是否新增过占用。
func (t *Timeline) Len() int { return len(t.segs) }

// shiftEnd 是正长尝试 [startUs, endUs) 在起点、终点严格递增的推进表（时间线饱和推进记录或停机并集）上须避让到的时刻：
// 取最后一个起点早于 endUs 的记录，其终点晚于 startUs 时命中。
func shiftEnd(spans []calendar.Span, startUs, endUs int64) (int64, bool) {
	n := len(spans)
	if n == 0 || spans[n-1].EndUs <= startUs || spans[0].StartUs >= endUs {
		return 0, false
	}
	if spans[n-1].StartUs < endUs {
		return spans[n-1].EndUs, true
	}
	k := sort.Search(n, func(k int) bool { return spans[k].StartUs >= endUs })
	if spans[k-1].EndUs > startUs {
		return spans[k-1].EndUs, true
	}
	return 0, false
}

// firstBlocker 提取机台时间线（cap=1）上首个终点等于 to 的段归属（t.segs 按起点升序，且存在起点早于 endUs 且终点为 to 的段）。
func (t *Timeline) firstBlocker(to int64) int32 {
	for i, seg := range t.segs {
		if seg.EndUs == to {
			return t.owners[i]
		}
	}
	return -1
}

// collectBlockers 提取人员时间线上参与覆盖最后阻塞点 to-1 的全部可移动工序（起点早于 min(endUs, to)、终点不早于 to 且 owner >= 0），
// 按原始段序收集，上限 16 个。
func (t *Timeline) collectBlockers(endUs, to int64) BlockerSet {
	var set BlockerSet
	cutoff := min(endUs, to)
	for i, seg := range t.segs {
		if seg.StartUs >= cutoff {
			break
		}
		owner := t.owners[i]
		if seg.EndUs < to || owner < 0 {
			continue
		}
		set.Ops[set.N] = owner
		set.N++
		if int(set.N) == len(set.Ops) {
			break
		}
	}
	return set
}

// Place 求 Probe 在两条时间线上的最早可行槽位，从起点 startCur 出发。
func Place(env *model.CardEnv, p Probe, bound Bound, startCur int64, machine, operator *Timeline) (s Slot, aborted bool, lbStartUs int64) {
	var b blockers
	return b.place(env, p, bound, startCur, machine, operator, false)
}

// PlaceWithBlockers 从放行时刻完整放置，Placed 时返回最后一次推进到最远终点的机台阻塞者与人员阻塞集合，非 Placed 返回 (-1, 空集合)。
func PlaceWithBlockers(env *model.CardEnv, p Probe, machine, operator *Timeline) (s Slot, machBlocker int32, operBlockers BlockerSet) {
	b := blockers{machine: -1}
	s, _, _ = b.place(env, p, Bound{}, p.ReleaseUs, machine, operator, true)
	if s.Outcome != Placed {
		return s, -1, BlockerSet{}
	}
	return s, b.machine, b.oper
}

type blockers struct {
	machine int32
	oper    BlockerSet
}

func (b *blockers) place(env *model.CardEnv, p Probe, bound Bound, cur int64, machine, operator *Timeline, record bool) (Slot, bool, int64) {
	for {
		start, end, status := env.ForwardBounded(p.Operator, p.Urgent, cur, p.WorkUs,
			calendar.SearchEndDay(cur), p.HasFinishBy, p.FinishByUs)
		outcome := Placed
		switch status {
		case calendar.ForwardCalendarExhausted:
			return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: CalendarExhausted}, false, 0
		case calendar.ForwardDeadlineExceeded:
			outcome = DeadlineExceeded
			if p.WorkUs > 0 && end == start {
				return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: outcome}, false, 0
			}
		case calendar.ForwardOK:
			if bound.prunes(start) {
				return Slot{}, true, start
			}
		}
		if p.WorkUs > 0 {
			mTo, mHit := shiftEnd(machine.steps, start, end)
			oTo, oHit := shiftEnd(operator.steps, start, end)
			dtTo, dtHit := shiftEnd(env.Downtimes(p.Machine), start, end)
			if mHit || oHit || dtHit {
				if outcome == DeadlineExceeded {
					return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: outcome}, false, 0
				}
				next := cur
				if mHit {
					next = mTo
				}
				if oHit {
					next = max(next, oTo)
				}
				if dtHit {
					next = max(next, dtTo)
				}
				if record {
					b.machine, b.oper = -1, BlockerSet{}
					if !(dtHit && dtTo == next) {
						if mHit && mTo == next {
							b.machine = machine.firstBlocker(mTo)
						}
						if oHit && oTo == next {
							b.oper = operator.collectBlockers(end, oTo)
						}
					}
				}
				cur = next
				continue
			}
		}
		return Slot{StartUs: start, EndUs: end, Outcome: outcome, EndProven: true}, false, 0
	}
}

// Reset 清空时间线占用与饱和推进记录，保留容量配置与底层数组供下一趟解码复用。
func (t *Timeline) Reset() {
	t.segs = t.segs[:0]
	t.owners = t.owners[:0]
	t.steps = t.steps[:0]
	t.tailTop = t.tailTop[:0]
}
