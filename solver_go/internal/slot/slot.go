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

// Timeline 按起点存正长占用，maxEnd、maxOwner 记每个前缀的最大终点及其归属。固定占用的 owner 为 -1。
type Timeline struct {
	segs     []calendar.Span
	owners   []int32
	maxEnd   []int64
	maxOwner []int32
}

// Occupy 写入正长占用。同终点保留先达段。
func (t *Timeline) Occupy(startUs, endUs int64, owner int32) {
	k := sort.Search(len(t.segs), func(i int) bool { return t.segs[i].StartUs > startUs })
	t.segs = slices.Insert(t.segs, k, calendar.Span{StartUs: startUs, EndUs: endUs})
	t.owners = slices.Insert(t.owners, k, owner)
	t.maxEnd = append(t.maxEnd, 0)
	t.maxOwner = append(t.maxOwner, 0)
	for ; k < len(t.segs); k++ {
		end, who := t.segs[k].EndUs, t.owners[k]
		if k > 0 {
			prev, prior := t.maxEnd[k-1], t.maxOwner[k-1]
			if end <= prev {
				end, who = prev, prior
			}
		}
		t.maxEnd[k], t.maxOwner[k] = end, who
	}
}

// Len 是时间线当前已写入的占用段数，供槽位记忆判断该资源是否新增过占用。
func (t *Timeline) Len() int { return len(t.segs) }

// shiftEnd 是正长尝试 [startUs, endUs) 须避让到的时刻：起点早于 endUs 的段里最大的终点晚于 startUs 时就是它。
func (t *Timeline) shiftEnd(startUs, endUs int64) (to int64, owner int32, hit bool) {
	n := len(t.segs)
	if n == 0 || t.maxEnd[n-1] <= startUs || t.segs[0].StartUs >= endUs {
		return 0, -1, false
	}
	if t.segs[n-1].StartUs < endUs {
		return t.maxEnd[n-1], t.maxOwner[n-1], true
	}
	k := sort.Search(n, func(k int) bool { return t.segs[k].StartUs >= endUs })
	if t.maxEnd[k-1] > startUs {
		return t.maxEnd[k-1], t.maxOwner[k-1], true
	}
	return 0, -1, false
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

// Place 求 Probe 在两条时间线上的最早可行槽位，从起点 startCur 出发：从放行下界出发时传 ReleaseUs，无截止续算时可传一个不早于
// 放行下界且 [ReleaseUs, startCur) 里没有可行开工的起点（有截止时须从 ReleaseUs 重算，结局取决于首次越截止的尝试），结局与从
// 放行下界出发相同，未证的结局照旧交出 (ReleaseUs, ReleaseUs)。每轮从当前起点 cur 出发：日历族在人员日历上推进 WorkUs 得出尝
// 试槽位（搜索视界见 calendar.SearchEndDay），日历耗尽即 CalendarExhausted；尝试越过截止时，若视界内推出了真实槽位且它不与任
// 何互斥族冲突，就是已证的 DeadlineExceeded，否则是未证的。其余尝试与互斥族冲突时 cur 移到各族避让时刻的最大者再推（避让时刻都
// 晚于尝试开工，cur 严格递增，至多经过每个占用段一次）；不冲突时尝试即槽位（Placed）。
//
// 能放下的尝试开工越过早停界 bound 即在互斥族之前放弃（aborted 为真，Slot 无意义，lbStartUs 是该次尝试开工的合法开工下界；未放弃
// 时 lbStartUs 为 0）：起点只增不减，被放弃的尝试最终的开工也必然不早于 lbStartUs，调用方本就会剪掉它（只在已有最优配对时设界，此
// 时越截止或日历耗尽的配对同样不会入选）。
func Place(env *model.CardEnv, p Probe, bound Bound, startCur int64, machine, operator *Timeline) (s Slot, aborted bool, lbStartUs int64) {
	var b blockers
	return b.place(env, p, bound, startCur, machine, operator)
}

// PlaceWithBlockers 从放行时刻完整放置，Placed 时返回最后一次推进到最远终点的机台和人员占用者，非 Placed 返回 (-1, -1)。
func PlaceWithBlockers(env *model.CardEnv, p Probe, machine, operator *Timeline) (s Slot, machBlocker, operBlocker int32) {
	b := blockers{-1, -1}
	s, _, _ = b.place(env, p, Bound{}, p.ReleaseUs, machine, operator)
	if s.Outcome != Placed {
		return s, -1, -1
	}
	return s, b.machine, b.operator
}

type blockers struct{ machine, operator int32 }

func (b *blockers) place(env *model.CardEnv, p Probe, bound Bound, cur int64, machine, operator *Timeline) (Slot, bool, int64) {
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
			mTo, mOwner, mHit := machine.shiftEnd(start, end)
			oTo, oOwner, oHit := operator.shiftEnd(start, end)
			dtTo, dtHit := downtimeShiftEnd(env.Downtimes(p.Machine), start, end)
			if mHit || oHit || dtHit {
				if outcome == DeadlineExceeded {
					return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: outcome}, false, 0
				}
				*b = blockers{-1, -1}
				if mHit {
					cur, b.machine = mTo, mOwner
				}
				if oHit && oTo >= cur {
					if oTo > cur {
						b.machine = -1
					}
					cur, b.operator = oTo, oOwner
				}
				if dtHit && dtTo >= cur {
					cur, *b = dtTo, blockers{-1, -1}
				}
				continue
			}
		}
		return Slot{StartUs: start, EndUs: end, Outcome: outcome, EndProven: true}, false, 0
	}
}

// Reset 清空时间线，保留底层数组供下一趟解码复用。
func (t *Timeline) Reset() {
	t.segs, t.maxEnd = t.segs[:0], t.maxEnd[:0]
	t.owners, t.maxOwner = t.owners[:0], t.maxOwner[:0]
}
