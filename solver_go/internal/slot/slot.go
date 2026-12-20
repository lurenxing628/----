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

// Timeline 按起点存正长占用，并按容量 cap（须先 Init，cap >= 1）维护严格递增的饱和推进记录 steps。固定占用的 owner 为 -1。
type Timeline struct {
	cap    uint8
	segs   []calendar.Span
	owners []int32
	steps  []calendar.Span
}

// Init 设定时间线容量（cap >= 1）并清空占用，保留底层数组复用。
func (t *Timeline) Init(cap uint8) {
	t.cap = cap
	t.Reset()
}

// Occupy 写入正长占用并更新饱和推进记录。
func (t *Timeline) Occupy(startUs, endUs int64, owner int32) {
	k := sort.Search(len(t.segs), func(i int) bool { return t.segs[i].StartUs > startUs })
	tail := k == len(t.segs)
	t.segs = slices.Insert(t.segs, k, calendar.Span{StartUs: startUs, EndUs: endUs})
	t.owners = slices.Insert(t.owners, k, owner)
	if t.cap == 1 && tail {
		if n := len(t.steps); n == 0 || endUs > t.steps[n-1].EndUs {
			if n > 0 && t.steps[n-1].StartUs == startUs {
				t.steps[n-1].EndUs = endUs
			} else {
				t.steps = append(t.steps, calendar.Span{StartUs: startUs, EndUs: endUs})
			}
		}
		return
	}
	t.rebuildSteps()
}

// rebuildSteps 按起点合批扫描原始占用段，维护截至当前起点已开始段中第 cap 大的终点，仅保留严格递升的新高推进记录。
func (t *Timeline) rebuildSteps() {
	t.steps = t.steps[:0]
	cap := int(t.cap)
	var top [calendar.MaxOperatorMachines]int64
	count := 0
	for i := 0; i < len(t.segs); {
		at := t.segs[i].StartUs
		for ; i < len(t.segs) && t.segs[i].StartUs == at; i++ {
			end := t.segs[i].EndUs
			if count < cap {
				top[count] = end
				count++
				if count == cap {
					slices.Sort(top[:cap])
				}
			} else {
				top[0] = max(top[0], end)
				slices.Sort(top[:cap])
			}
		}
		if count == cap {
			e := top[0]
			if e > at && (len(t.steps) == 0 || e > t.steps[len(t.steps)-1].EndUs) {
				t.steps = append(t.steps, calendar.Span{StartUs: at, EndUs: e})
			}
		}
	}
}

// Len 是时间线当前已写入的占用段数，供槽位记忆判断该资源是否新增过占用。
func (t *Timeline) Len() int { return len(t.segs) }

// shiftEnd 是正长尝试 [startUs, endUs) 须避让到的时刻：取最后一个起点早于 endUs 的饱和推进记录，其终点晚于 startUs 时命中。
func (t *Timeline) shiftEnd(startUs, endUs int64) (to int64, hit bool) {
	n := len(t.steps)
	if n == 0 || t.steps[n-1].EndUs <= startUs || t.steps[0].StartUs >= endUs {
		return 0, false
	}
	if t.steps[n-1].StartUs < endUs {
		return t.steps[n-1].EndUs, true
	}
	k := sort.Search(n, func(k int) bool { return t.steps[k].StartUs >= endUs })
	if t.steps[k-1].EndUs > startUs {
		return t.steps[k-1].EndUs, true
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

// downtimeShiftEnd 是正长尝试 [startUs, endUs) 在停机并集（升序、互不相交也不相接）上须避让到的时刻。
func downtimeShiftEnd(spans []calendar.Span, startUs, endUs int64) (int64, bool) {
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
			mTo, mHit := machine.shiftEnd(start, end)
			oTo, oHit := operator.shiftEnd(start, end)
			dtTo, dtHit := downtimeShiftEnd(env.Downtimes(p.Machine), start, end)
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
}
