// Package slot 是 CMD_SOLVE 单趟解码的几何放置：给一道自制工序与一对设备、人员，在约束族上求最早可行槽位的不动点（停机已是合并并
// 集）。它只管几何：许可工作时长、换型惩罚、负荷、授权秩与资源需求由 decode 另算。
package slot

import (
	"cmp"
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
)

// Family 是放置不动点里的一族约束。每轮尝试按 families 的顺序过一遍：日历族先在人员日历上推进工时得出尝试槽位，或以越截止、日历
// 耗尽终止放置；两类互斥族再各自给出尝试槽位须避让到的时刻。没有族要求避让时槽位即为不动点。
type Family uint8

const (
	FamilyCalendar Family = iota // 日历班段与截止族
	FamilyTimeline               // 资源时间线互斥族：设备、人员已有的正长占用
	FamilyDowntime               // 设备停机互斥族
)

var families = [...]Family{FamilyCalendar, FamilyTimeline, FamilyDowntime}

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

// Timeline 是一个资源的占用时间线：正长占用段按 StartUs 升序（同起点的段先后不影响查询），maxEnd[k] 是 segs[:k+1] 的最大终点（段
// 可互相重叠，前缀最大终点让重叠查询只需一次二分）。时间线只增不减，段数 len(segs) 供槽位缓存判断它是否变过。
type Timeline struct {
	segs   []calendar.Span
	maxEnd []int64
}

// Occupy 写入一段正长占用 [startUs, endUs)（startUs < endUs；零长的点事件不占时间线，由调用方不写入）。
func (t *Timeline) Occupy(startUs, endUs int64) {
	k, _ := slices.BinarySearchFunc(t.segs, startUs, func(s calendar.Span, v int64) int { return cmp.Compare(s.StartUs, v) })
	t.segs = append(t.segs, calendar.Span{})
	copy(t.segs[k+1:], t.segs[k:])
	t.segs[k] = calendar.Span{StartUs: startUs, EndUs: endUs}
	t.maxEnd = append(t.maxEnd, 0)
	for ; k < len(t.segs); k++ {
		t.maxEnd[k] = t.segs[k].EndUs
		if k > 0 {
			t.maxEnd[k] = max(t.maxEnd[k], t.maxEnd[k-1])
		}
	}
}

// Len 是时间线当前已写入的占用段数，供槽位记忆判断该资源是否新增过占用。
func (t *Timeline) Len() int { return len(t.segs) }

// shiftEnd 是正长尝试 [startUs, endUs) 须避让到的时刻：起点早于 endUs 的段里最大的终点晚于 startUs 时就是它。
func (t *Timeline) shiftEnd(startUs, endUs int64) (int64, bool) {
	n := len(t.segs)
	if n == 0 || t.maxEnd[n-1] <= startUs || t.segs[0].StartUs >= endUs {
		return 0, false
	}
	if t.segs[n-1].StartUs < endUs {
		return t.maxEnd[n-1], true
	}
	k := sort.Search(n, func(k int) bool { return t.segs[k].StartUs >= endUs })
	if t.maxEnd[k-1] > startUs {
		return t.maxEnd[k-1], true
	}
	return 0, false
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
	cur := startCur
	for {
		var slotUs, endUs, shiftUs int64
		var status calendar.ForwardStatus
		real, blocked := false, false
		for _, f := range families {
			switch f {
			case FamilyCalendar:
				slotUs, endUs, status = env.ForwardBounded(p.Operator, p.Urgent, cur, p.WorkUs,
					calendar.SearchEndDay(cur), p.HasFinishBy, p.FinishByUs)
				if status == calendar.ForwardOK && bound.prunes(slotUs) {
					return Slot{}, true, slotUs
				}
				// 正工时推不完时 ForwardBounded 交出 (0, 0)；其余越截止交出真实槽位，正工时的真实槽位完工晚于开工。
				real = status != calendar.ForwardCalendarExhausted && (p.WorkUs == 0 || endUs > slotUs)
			case FamilyTimeline:
				if real && p.WorkUs > 0 {
					for _, t := range [...]*Timeline{machine, operator} {
						if to, hit := t.shiftEnd(slotUs, endUs); hit {
							shiftUs, blocked = max(shiftUs, to), true
						}
					}
				}
			case FamilyDowntime:
				if real && p.WorkUs > 0 {
					if to, hit := downtimeShiftEnd(env.Downtimes(p.Machine), slotUs, endUs); hit {
						shiftUs, blocked = max(shiftUs, to), true
					}
				}
			}
		}
		switch status {
		case calendar.ForwardCalendarExhausted:
			return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: CalendarExhausted}, false, 0
		case calendar.ForwardDeadlineExceeded:
			if real && !blocked {
				return Slot{StartUs: slotUs, EndUs: endUs, Outcome: DeadlineExceeded, EndProven: true}, false, 0
			}
			return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: DeadlineExceeded}, false, 0
		case calendar.ForwardOK:
			if !blocked {
				return Slot{StartUs: slotUs, EndUs: endUs, Outcome: Placed, EndProven: true}, false, 0
			}
		}
		cur = shiftUs
	}
}

// Reset 清空时间线，保留底层数组供下一趟解码复用。
func (t *Timeline) Reset() {
	t.segs, t.maxEnd = t.segs[:0], t.maxEnd[:0]
}
