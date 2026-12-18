package slot

import (
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
)

// gridUs 是随机用例的时间格：放行、截止、早停界、占用、停机与班段边界都落在 10 分钟格上，工时是格的整数倍（效率 50% 时耗时
// 仍是格的整数倍），于是最早可行开工也落在格上，神谕逐格扫描不会漏掉它。
const gridUs = 10 * minuteUs

// splitMix 是测试用的确定性随机源。
type splitMix struct{ state uint64 }

func (r *splitMix) next() uint64 {
	r.state += 0x9e3779b97f4a7c15
	z := r.state
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9
	z = (z ^ (z >> 27)) * 0x94d049bb133111eb
	return z ^ (z >> 31)
}

func (r *splitMix) below(n int64) int64 { return int64(r.next() % uint64(n)) }

// mergedDowntimes 是机台停机行的朴素合并（相交或首尾相接即并成一段）：放置避让的是停机并集，而不是逐行停机。
func mergedDowntimes(machine model.ResourceID) []calendar.Span {
	var rows []calendar.Span
	for _, r := range downtimeRows {
		if model.ResourceID(r.MachineIdx) == machine {
			rows = append(rows, calendar.Span{StartUs: r.StartUs, EndUs: r.EndUs})
		}
	}
	for i := 1; i < len(rows); i++ {
		for j := i; j > 0 && rows[j].StartUs < rows[j-1].StartUs; j-- {
			rows[j], rows[j-1] = rows[j-1], rows[j]
		}
	}
	var out []calendar.Span
	for _, g := range rows {
		if n := len(out); n > 0 && g.StartUs <= out[n-1].EndUs {
			out[n-1].EndUs = max(out[n-1].EndUs, g.EndUs)
			continue
		}
		out = append(out, g)
	}
	return out
}

// oraclePlace 是 Place 的暴力神谕：冲突用逐段线性扫描判（时间线用原始段，停机用朴素合并的并集），冲突后的下一起点不取段终点，
// 而是从当前起点逐格后移，直到推出的尝试避开了本轮全部冲突段。结局判定照 Place 文档的规则。
func oraclePlace(env *model.CardEnv, p Probe, bound Bound, machineSegs, operatorSegs []calendar.Span) (Slot, bool) {
	downtimes := mergedDowntimes(p.Machine)
	forward := func(cur int64) (int64, int64, calendar.ForwardStatus, bool) {
		s, e, status := env.ForwardBounded(p.Operator, p.Urgent, cur, p.WorkUs, calendar.SearchEndDay(cur), p.HasFinishBy, p.FinishByUs)
		return s, e, status, status != calendar.ForwardCalendarExhausted && (p.WorkUs == 0 || e > s)
	}
	conflicts := func(s, e int64) []calendar.Span {
		var out []calendar.Span
		for _, list := range [][]calendar.Span{machineSegs, operatorSegs, downtimes} {
			for _, g := range list {
				if g.StartUs < g.EndUs && g.StartUs < e && s < g.EndUs {
					out = append(out, g)
				}
			}
		}
		return out
	}
	placed := func(s, e int64, outcome Outcome) Slot {
		return Slot{StartUs: s, EndUs: e, Outcome: outcome, EndProven: true}
	}
	cur := p.ReleaseUs
	for {
		s, e, status, real := forward(cur)
		var blockers []calendar.Span
		if real && p.WorkUs > 0 {
			blockers = conflicts(s, e)
		}
		switch status {
		case calendar.ForwardCalendarExhausted:
			return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: CalendarExhausted}, false
		case calendar.ForwardDeadlineExceeded:
			if real && len(blockers) == 0 {
				return placed(s, e, DeadlineExceeded), false
			}
			return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: DeadlineExceeded}, false
		}
		if bound.Active && s > bound.EndUs {
			return Slot{}, true
		}
		if len(blockers) == 0 {
			return placed(s, e, Placed), false
		}
		next := cur + gridUs
		for {
			s2, e2, _, real2 := forward(next)
			clear := true
			for _, g := range blockers {
				clear = clear && !(g.StartUs < e2 && s2 < g.EndUs)
			}
			if !real2 || clear {
				break
			}
			next += gridUs
		}
		cur = next
	}
}

// randomSegs 是 n 段落在格上的正长占用（可重叠）。
func randomSegs(r *splitMix, n int) []calendar.Span {
	var out []calendar.Span
	for range n {
		start := at(monday, 0) + gridUs*r.below(6*144)
		out = append(out, calendar.Span{StartUs: start, EndUs: start + gridUs*(1+r.below(47))})
	}
	return out
}

func timelineOf(segs []calendar.Span) Timeline {
	var t Timeline
	for _, g := range segs {
		t.Occupy(g.StartUs, g.EndUs)
	}
	return t
}

func randomProbe(r *splitMix) (Probe, Bound) {
	p := Probe{
		Machine:   [...]model.ResourceID{m0, m1}[r.below(2)],
		Operator:  [...]model.ResourceID{o0, o1, o2}[r.below(3)],
		Urgent:    r.below(2) == 0,
		ReleaseUs: at(monday, 0) + gridUs*r.below(5*144),
	}
	if r.below(8) != 0 {
		p.WorkUs = gridUs * (1 + r.below(90))
	}
	if r.below(3) == 0 {
		p.HasFinishBy, p.FinishByUs = true, p.ReleaseUs+gridUs*r.below(3*144)
	}
	var bound Bound
	if r.below(4) == 0 {
		bound = Bound{Active: true, EndUs: p.ReleaseUs + gridUs*r.below(2*144)}
	}
	return p, bound
}

// TestPlaceAgainstOracle：固定种子的随机放置逐字段对拍暴力神谕，并要求各种结局（含避让后放下）都被覆盖到。
func TestPlaceAgainstOracle(t *testing.T) {
	env := slotEnv(t)
	r := splitMix{state: 2026}
	var outcomes [3]int
	aborted, proven, shifted, zeroWork := 0, 0, 0, 0
	for range 1500 {
		p, bound := randomProbe(&r)
		machineSegs, operatorSegs := randomSegs(&r, int(r.below(7))), randomSegs(&r, int(r.below(7)))
		machine, operator := timelineOf(machineSegs), timelineOf(operatorSegs)
		got, gotAborted := Place(&env, p, bound, p.ReleaseUs, &machine, &operator)
		want, wantAborted := oraclePlace(&env, p, bound, machineSegs, operatorSegs)
		if got != want || gotAborted != wantAborted {
			t.Fatalf("放置 %+v 早停界 %+v（设备占用 %v，人员占用 %v）得 %+v/%v，神谕 %+v/%v", p, bound, machineSegs, operatorSegs, got,
				gotAborted, want, wantAborted)
		}
		if gotAborted {
			aborted++
			continue
		}
		outcomes[got.Outcome]++
		if got.EndProven && got.Outcome == DeadlineExceeded {
			proven++
		}
		if first, _, status := env.ForwardBounded(p.Operator, p.Urgent, p.ReleaseUs, p.WorkUs, calendar.SearchEndDay(p.ReleaseUs), false, 0); got.Outcome == Placed && status == calendar.ForwardOK && got.StartUs > first {
			shifted++
		}
		if p.WorkUs == 0 && got.Outcome == Placed {
			zeroWork++
		}
	}
	t.Logf("结局 %v，已证越截止 %d，放弃 %d，避让后放下 %d，零工时 %d", outcomes, proven, aborted, shifted, zeroWork)
	if outcomes[Placed] < 300 || outcomes[DeadlineExceeded]-proven < 30 || proven < 30 || outcomes[CalendarExhausted] < 10 ||
		aborted < 30 || shifted < 100 || zeroWork < 30 {
		t.Fatalf("覆盖不足：结局 %v，已证越截止 %d，放弃 %d，避让后放下 %d，零工时 %d", outcomes, proven, aborted, shifted, zeroWork)
	}
}

// TestCacheMatchesDirectPlacement：多趟（每趟新时间线、新缓存）里交错写占用与放置，缓存结果逐字段等于直接放置。查询成串落在同一
// 配对上，串内每次查询前可能写入单侧一段、两侧同区间一段（像一道自制工序排在该配对上次放下的槽位附近）或任意两段；按测试侧记下的
// 两次查询之间的新增，四类输入都要充分出现：没有新增、原结局放下且新增都不碰原槽位、原结局放下且有新增与原槽位相交、原结局不是放下；
// 前两类之外的多段新增也要充分出现。
func TestCacheMatchesDirectPlacement(t *testing.T) {
	env := slotEnv(t)
	r := splitMix{state: 7}
	type pair struct{ machine, operator model.ResourceID }
	pairs := []pair{{m0, o0}, {m0, o1}, {m1, o1}, {m1, o2}}
	probeOf := func(k int, release int64) Probe {
		return Probe{
			Machine: pairs[k].machine, Operator: pairs[k].operator, Urgent: k%2 == 0, WorkUs: gridUs * (3 + 7*int64(k)),
			ReleaseUs: release, HasFinishBy: k == 3, FinishByUs: at(monday+3, 12),
		}
	}
	randomSpan := func() calendar.Span {
		start := at(monday, 0) + gridUs*r.below(3*144)
		return calendar.Span{StartUs: start, EndUs: start + gridUs*(1+r.below(12))}
	}
	type seen struct {
		machinePos, operatorPos int
		slot                    Slot
	}
	var classes [4]int // 没有新增、放下且新增不碰原槽位、放下且新增碰到原槽位、原结局不是放下
	multi := 0         // 放下的原结局之后新增了不止一段
	for range 150 {
		var timelines [5]Timeline
		var logs [5][]calendar.Span // 每条时间线按写入顺序的段
		write := func(res int, g calendar.Span) {
			timelines[res].Occupy(g.StartUs, g.EndUs)
			logs[res] = append(logs[res], g)
		}
		last := map[Probe]seen{}
		cache := NewCache()
		for range 8 {
			k := int(r.below(int64(len(pairs))))
			p := probeOf(k, at(monday+int32(r.below(2)), 9))
			mi, oi := int(p.Machine), int(p.Operator)
			for range 6 {
				prev, queried := last[p]
				near := randomSpan()
				if queried && prev.slot.Outcome == Placed {
					shift := gridUs * (r.below(9) - 4)
					near = calendar.Span{StartUs: prev.slot.StartUs + shift, EndUs: prev.slot.EndUs + shift}
				}
				switch r.below(6) {
				case 1:
					write([...]int{mi, oi}[r.below(2)], randomSpan())
				case 2, 3:
					write(mi, near)
					write(oi, near)
				case 4:
					write(int(r.below(5)), randomSpan())
					write(int(r.below(5)), randomSpan())
				}
				if queried {
					newMachine, newOperator := logs[mi][prev.machinePos:], logs[oi][prev.operatorPos:]
					class := cacheInputClass(prev.slot, newMachine, newOperator)
					classes[class]++
					if (class == 1 || class == 2) && len(newMachine)+len(newOperator) > 1 {
						multi++
					}
				}
				got, pruned := cache.Place(&env, p, Bound{}, &timelines[mi], &timelines[oi])
				want, _ := Place(&env, p, Bound{}, p.ReleaseUs, &timelines[mi], &timelines[oi])
				if got != want || pruned {
					t.Fatalf("配对 %d 放行 %d：缓存 %+v（剪掉=%v），直接放置 %+v", k, p.ReleaseUs, got, pruned, want)
				}
				last[p] = seen{machinePos: len(logs[mi]), operatorPos: len(logs[oi]), slot: got}
			}
		}
	}
	t.Logf("没有新增 %d、放下且不碰原槽位 %d、放下且碰到原槽位 %d、原结局不是放下 %d；其中多段新增 %d",
		classes[0], classes[1], classes[2], classes[3], multi)
	for c, n := range classes {
		if n < 200 {
			t.Fatalf("第 %d 类查询只有 %d 次：%v", c, n, classes)
		}
	}
	if multi < 200 {
		t.Fatalf("放下后多段新增的查询只有 %d 次", multi)
	}
}

// cacheInputClass 按两次查询之间两侧新增的段归类：0 没有新增；1 上次放下且新增段都不与上次槽位正长相交；2 上次放下且有新增段与它
// 相交；3 上次不是放下。
func cacheInputClass(prev Slot, newMachine, newOperator []calendar.Span) int {
	switch {
	case len(newMachine) == 0 && len(newOperator) == 0:
		return 0
	case prev.Outcome != Placed:
		return 3
	}
	for _, segs := range [...][]calendar.Span{newMachine, newOperator} {
		for _, g := range segs {
			if g.StartUs < prev.EndUs && prev.StartUs < g.EndUs {
				return 2
			}
		}
	}
	return 1
}

// TestCacheDeadlineTrap：有闭截止时被撞的放下结果不能从原开工续算。闭截止 14 格、放行 0、10 格工时、设备忙段 [0,4)：先放下
// [4,14)；之后设备相继写入 [5,11) 与 [12,22) 两段才首次重查。直接放置从 0 起：[0,10) 冲突跳到 11，[11,21) 越截止又撞 [12,22)，是
// 未证的越截止；若从 4 续算：[4,14) 冲突跳到 22，[22,32) 越截止且无冲突，会错成已证。
func TestCacheDeadlineTrap(t *testing.T) {
	env := slotEnv(t)
	base := at(monday, 8)
	u := func(k int64) int64 { return base + k*gridUs }
	p := Probe{Machine: m1, Operator: o0, WorkUs: 10 * gridUs, ReleaseUs: u(0), HasFinishBy: true, FinishByUs: u(14)}
	first := Slot{StartUs: u(4), EndUs: u(14), Outcome: Placed, EndProven: true}
	unproven := Slot{StartUs: u(0), EndUs: u(0), Outcome: DeadlineExceeded}
	cache := NewCache()
	var machine, operator Timeline
	machine.Occupy(u(0), u(4))
	if got, _ := cache.Place(&env, p, Bound{}, &machine, &operator); got != first {
		t.Fatalf("首查 %+v，应为 %+v", got, first)
	}
	machine.Occupy(u(5), u(11))
	machine.Occupy(u(12), u(22))
	direct, _ := Place(&env, p, Bound{}, p.ReleaseUs, &machine, &operator)
	if got, _ := cache.Place(&env, p, Bound{}, &machine, &operator); got != unproven || direct != unproven {
		t.Fatalf("重查：缓存 %+v，直接放置 %+v，应为 %+v", got, direct, unproven)
	}
}

// TestCacheResumesWithoutDeadline：没有截止、10 格工时、设备忙段 [0,4)，先放下 [4,14)。每次两段一起写入后重查，缓存与直接放置
// 逐字段相同：[30,33) 与人员上的 [40,41) 都不碰原槽位，原样复用；[5,11) 与人员上的 [12,22) 撞了原槽位，从原开工续算，一路避让到
// 14:50 的尝试跨夜又撞上设备停机（周一 22:00 到周二 01:00），最终周二 08:00 开工；[1,3) 与 [23,25) 都在新槽位之前，再次原样复用。
func TestCacheResumesWithoutDeadline(t *testing.T) {
	env := slotEnv(t)
	base := at(monday, 8)
	u := func(k int64) int64 { return base + k*gridUs }
	p := Probe{Machine: m1, Operator: o0, WorkUs: 10 * gridUs, ReleaseUs: u(0)}
	cache := NewCache()
	var machine, operator Timeline
	machine.Occupy(u(0), u(4))
	placed := func(startUs, endUs int64) Slot {
		return Slot{StartUs: startUs, EndUs: endUs, Outcome: Placed, EndProven: true}
	}
	resumed := placed(at(monday+1, 8), at(monday+1, 8)+10*gridUs)
	for _, c := range []struct {
		machine, operator [2]int64
		want              Slot
	}{
		{[2]int64{0, 0}, [2]int64{0, 0}, placed(u(4), u(14))},
		{[2]int64{30, 33}, [2]int64{40, 41}, placed(u(4), u(14))},
		{[2]int64{5, 11}, [2]int64{12, 22}, resumed},
		{[2]int64{1, 3}, [2]int64{23, 25}, resumed},
	} {
		if c.machine != c.operator {
			machine.Occupy(u(c.machine[0]), u(c.machine[1]))
			operator.Occupy(u(c.operator[0]), u(c.operator[1]))
		}
		direct, _ := Place(&env, p, Bound{}, p.ReleaseUs, &machine, &operator)
		if got, _ := cache.Place(&env, p, Bound{}, &machine, &operator); got != c.want || direct != c.want {
			t.Fatalf("写入 %v/%v 后：缓存 %+v，直接放置 %+v，应为 %+v", c.machine, c.operator, got, direct, c.want)
		}
	}
}

// TestCacheBound：早停界不进缓存键。1h 工时、设备忙段 08:00–10:00，完整槽位是 [10:00, 11:00)：界 09:00 时 10:00 的尝试越界即
// 放弃、不写缓存；不设界时放下并入缓存；再收紧到 09:00 命中剪掉，界恰为 10:00 时命中不剪；最后不设界仍交出完整槽位。
func TestCacheBound(t *testing.T) {
	env := slotEnv(t)
	p := Probe{Machine: m1, Operator: o0, WorkUs: hourUs, ReleaseUs: at(monday, 8)}
	full := Slot{StartUs: at(monday, 10), EndUs: at(monday, 11), Outcome: Placed, EndProven: true}
	cache := NewCache()
	var machine, operator Timeline
	machine.Occupy(at(monday, 8), at(monday, 10))
	for _, c := range []struct {
		bound  Bound
		pruned bool
	}{
		{Bound{Active: true, EndUs: at(monday, 9)}, true},
		{Bound{}, false},
		{Bound{Active: true, EndUs: at(monday, 9)}, true},
		{Bound{Active: true, EndUs: at(monday, 10)}, false},
		{Bound{}, false},
	} {
		got, pruned := cache.Place(&env, p, c.bound, &machine, &operator)
		if pruned != c.pruned || !pruned && got != full {
			t.Fatalf("早停界 %+v：%+v（剪掉=%v），应为 %+v（剪掉=%v）", c.bound, got, pruned, full, c.pruned)
		}
	}
}

// TestTimelineShiftEnd：乱序写入可重叠的段后，正长尝试避让到起点早于其完工的段里最大的终点；首尾相接不冲突。
func TestTimelineShiftEnd(t *testing.T) {
	var tl Timeline
	for _, g := range [][2]int64{{30, 40}, {10, 50}, {20, 25}, {10, 12}, {60, 61}, {0, 3}} {
		tl.Occupy(g[0], g[1])
	}
	for _, c := range []struct {
		s, e, to int64
		hit      bool
	}{
		{50, 60, 0, false}, // 首尾相接不冲突
		{3, 10, 0, false},
		{3, 11, 50, true},
		{49, 50, 50, true},
		{55, 70, 61, true},
		{61, 90, 0, false},
		{26, 29, 50, true}, // 落在 [10,50) 里
		{1, 2, 3, true},
	} {
		if to, hit := tl.shiftEnd(c.s, c.e); to != c.to || hit != c.hit {
			t.Fatalf("shiftEnd(%d,%d)=(%d,%v)，应为 (%d,%v)", c.s, c.e, to, hit, c.to, c.hit)
		}
	}
}
