package calendar

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// Forward 的 ±1µs 差分：参照实现在没有截止时逐自然日推进。自然日的班段由 refModel 的基本区间涂色给出主人、同一策略日相接的合并，
// 过滤许可后逐段消耗缩放余量，终段向上取整；视界是起点所在自然日起 3660 日，且不越出日历末日。起点取全部边界点 ±1µs，工时取 0、
// 1µs、逐段累计容量整除后的值及其 +1µs。参照实现不复用被测实现的任何函数与常量。

const (
	refMaxCalendarDates = 3660  // 单次推进的自然日视界，与宿主 MAX_CALENDAR_DATES 同值
	refBpScale          = 10000 // 效率基点刻度：帧内效率按基点编码，10000 即 100%
)

type refSeg struct {
	start, end int64
	pd         int32
	eff        int64
	normal     bool
	urgent     bool
}

func (g refSeg) permits(urgent bool) bool {
	if urgent {
		return g.urgent
	}
	return g.normal
}

// refDaySegments 是自然日 day 的有效班段：当日每个有主人的基本区间，同一策略日首尾相接的合并。
func (m refModel) refDaySegments(s Subject, day int32) []refSeg {
	cuts := m.cuts(s, dayStart(day), dayStart(day+1))
	var out []refSeg
	for i := 0; i+1 < len(cuts); i++ {
		p, pd, ok := m.owner(s, cuts[i])
		if !ok {
			continue
		}
		if n := len(out); n > 0 && out[n-1].end == cuts[i] && out[n-1].pd == pd {
			out[n-1].end = cuts[i+1]
			continue
		}
		out = append(out, refSeg{start: cuts[i], end: cuts[i+1], pd: pd, eff: int64(p.eff), normal: p.normal, urgent: p.urgent})
	}
	return out
}

// refPieces 逐自然日给出从 start 起到自然日 maxDay（不越出日历末日）依次遇到的许可班段：跳过终点不晚于游标的段，首段从游标截起，
// 每过一日游标至少到次日零点。daySegs 按 day-FirstDay 下标存自然日班段。
func refPieces(t Tables, daySegs [][]refSeg, urgent bool, start int64, maxDay int32) []refSeg {
	if start < dayStart(t.FirstDay+1) {
		return nil
	}
	day := refFloorDay(start)
	maxDay = min(maxDay, t.LastDay)
	cur := start
	var out []refSeg
	for ; day <= maxDay; day++ {
		for _, g := range daySegs[day-t.FirstDay] {
			if !g.permits(urgent) || g.end <= cur {
				continue
			}
			g.start = max(cur, g.start)
			out = append(out, g)
			cur = g.end
		}
		cur = max(cur, dayStart(day+1))
	}
	return out
}

// refStep 是一次参照推进的结局：consumed 是用到的班段数，rounded 是终段余量除不尽，exact 是余量恰好吃满终段。
type refStep struct {
	slot, end int64
	ok        bool
	consumed  int
	rounded   bool
	exact     bool
}

func refForward(pieces []refSeg, work int64) refStep {
	if len(pieces) == 0 {
		return refStep{}
	}
	if work == 0 {
		return refStep{slot: pieces[0].start, end: pieces[0].start, ok: true}
	}
	remaining := work * refBpScale
	for i, g := range pieces {
		capacity := (g.end - g.start) * g.eff
		if remaining <= capacity {
			return refStep{slot: pieces[0].start, end: g.start + (remaining+g.eff-1)/g.eff, ok: true, consumed: i + 1,
				rounded: remaining%g.eff != 0, exact: remaining == capacity}
		}
		remaining -= capacity
	}
	return refStep{}
}

// refWorks 是一组起点上的候选工时：0、1µs，以及每段累计容量整除后的值与它 +1µs（最后一项即“视界内容量多 1µs”）。
func refWorks(pieces []refSeg) []int64 {
	works := []int64{0, 1}
	var total int64
	for _, g := range pieces {
		total += (g.end - g.start) * g.eff
		works = append(works, total/refBpScale, total/refBpScale+1)
	}
	return works
}

type fwdHit int

const (
	fwdPointOK fwdHit = iota
	fwdPointNone
	fwdWorkOK
	fwdWorkNone
	fwdBeforeFirstDay
	fwdSnapped
	fwdStartAtSegEnd
	fwdExactWithNext
	fwdRounded
	fwdMultiSeg
	fwdCrossMidnight
	fwdUrgencyDiffers
	fwdInactive
	fwdInvalidTail
	fwdHitKinds
)

var fwdHitNames = [fwdHitKinds]string{
	fwdPointOK: "点事件可推", fwdPointNone: "点事件推不出", fwdWorkOK: "正工时可推", fwdWorkNone: "正工时视界内班段不够",
	fwdBeforeFirstDay: "起点早于首个可查询日", fwdSnapped: "开工吸附到段起点",
	fwdStartAtSegEnd: "起点恰在许可段终点", fwdExactWithNext: "恰好吃满终段且其后还有段", fwdRounded: "终段向上取整",
	fwdMultiSeg: "跨多段推进", fwdCrossMidnight: "开工与完工跨自然日", fwdUrgencyDiffers: "普通与急件结果不同",
	fwdInactive: "停用人员可推", fwdInvalidTail: "开工落在跨进 Invalid 日的尾段",
}

type fwdHits [fwdHitKinds]int

func (h *fwdHits) check(t *testing.T) {
	t.Helper()
	parts := make([]string, len(h))
	for k, n := range h {
		parts[k] = fmt.Sprintf("%s=%d", fwdHitNames[k], n)
		if fwdHitNames[k] == "" {
			t.Errorf("命中项 %d 没有登记名字", k)
		}
		if n == 0 {
			t.Errorf("命中计数器“%s”为 0：随机用例没有覆盖这个分支", fwdHitNames[k])
		}
	}
	t.Logf("%s", strings.Join(parts, " "))
}

func checkForwardScenario(t *testing.T, name string, sc scenario, h *fwdHits) {
	t.Helper()
	c, rejection, ok := AdmitEval(sc.t)
	if !ok {
		t.Fatalf("%s：生成的上下文被拒 %s", name, renderRejection(rejection))
	}
	m := newRefModel(sc.t)
	first, last := sc.t.FirstDay, sc.t.LastDay
	starts := append(probes(sc, m), dayStart(first+1)-1, dayStart(last+1))
	for _, s := range sc.subjects {
		daySegs := make([][]refSeg, last-first+1)
		for d := first + 1; d <= last; d++ {
			daySegs[d-first] = m.refDaySegments(s, d)
		}
		for _, start := range starts {
			maxDay := refFloorDay(start) + refMaxCalendarDates - 1
			normal, urgent := refPieces(sc.t, daySegs, false, start, maxDay), refPieces(sc.t, daySegs, true, start, maxDay)
			for _, work := range append(refWorks(normal), refWorks(urgent)...) {
				var results [2]refStep
				for u, pieces := range [2][]refSeg{normal, urgent} {
					isUrgent := u == 1
					want := refForward(pieces, work)
					slot, end, ok := c.Forward(s, isUrgent, start, work)
					if ok != want.ok || ok && (slot != want.slot || end != want.end) {
						t.Fatalf("%s：主体 %+v 急件=%v 起点 %s 工时 %s\ngot  %v %s..%s\nwant %v %s..%s", name, s, isUrgent, clock(start),
							duration(work), ok, clock(slot), clock(end), want.ok, clock(want.slot), clock(want.end))
					}
					results[u] = want
					if start >= dayStart(first+1) {
						by := dayStart(refFloorDay(start) + 1)
						_, _, bounded := c.ForwardBounded(s, isUrgent, start, work, maxDay, true, by)
						checkLatestStart(t, &c, s, isUrgent, start, work, maxDay, by, bounded == ForwardOK)
						if want.ok {
							checkLatestStart(t, &c, s, isUrgent, start, work, maxDay, want.end, true)
							_, _, tight := c.ForwardBounded(s, isUrgent, start, work, maxDay, true, want.end-1)
							checkLatestStart(t, &c, s, isUrgent, start, work, maxDay, want.end-1, tight == ForwardOK)
						}
					}
					countForward(m, s, daySegs, isUrgent, start, work, pieces, want, h)
				}
				if results[0] != results[1] {
					h[fwdUrgencyDiffers]++
				}
			}
		}
	}
}

func checkLatestStart(t *testing.T, c *Calendar, s Subject, urgent bool, lower, work int64, maxDay int32, by int64, feasible bool) {
	t.Helper()
	latest, ok := c.BackwardLatestStart(s, urgent, lower, by, work, maxDay)
	if ok != feasible || !ok && latest != 0 {
		t.Fatalf("主体 %+v 急件=%v 起点 %s 工时 %s 末日 %s 截止 %s：可行=%v，逆推得 (%d, %v)",
			s, urgent, clock(lower), duration(work), dateText(maxDay), clock(by), feasible, latest, ok)
	}
	if !ok {
		return
	}
	wantDeficit := latest
	if by > dayStart(maxDay+1) {
		wantDeficit = by - work
	}
	if got := c.BackwardLatestStartDeficit(s, urgent, lower, by, work, maxDay); got != wantDeficit {
		t.Fatalf("主体 %+v 急件=%v 起点 %s 工时 %s 末日 %s 截止 %s：可行时 BackwardLatestStartDeficit=%s != 期望 %s",
			s, urgent, clock(lower), duration(work), dateText(maxDay), clock(by), clock(got), clock(wantDeficit))
	}
	slot, end, status := c.ForwardBounded(s, urgent, latest, work, maxDay, true, by)
	if latest < lower || status != ForwardOK || slot != latest || end > by {
		t.Fatalf("逆推开工 %s 不可行，下界 %s 截止 %s，正推得 %s..%s 状态 %v", clock(latest), clock(lower), clock(by), clock(slot), clock(end), status)
	}
	if latest < by {
		if _, _, next := c.ForwardBounded(s, urgent, latest+1, work, maxDay, true, by); next == ForwardOK {
			t.Fatalf("逆推开工 %s 延后 1µs 仍能在 %s 前完工", clock(latest), clock(by))
		}
	}
}

func countForward(m refModel, s Subject, daySegs [][]refSeg, urgent bool, start, work int64, pieces []refSeg, r refStep, h *fwdHits) {
	switch {
	case start < dayStart(m.t.FirstDay+1):
		h[fwdBeforeFirstDay]++
	case work == 0 && r.ok:
		h[fwdPointOK]++
	case work == 0:
		h[fwdPointNone]++
	case r.ok:
		h[fwdWorkOK]++
	default:
		h[fwdWorkNone]++
	}
	if !r.ok {
		return
	}
	if work > 0 && r.slot > start {
		h[fwdSnapped]++
	}
	if day := refFloorDay(start); day <= m.t.LastDay {
		for _, g := range daySegs[day-m.t.FirstDay] {
			if g.permits(urgent) && g.end == start {
				h[fwdStartAtSegEnd]++
			}
		}
	}
	if r.exact && r.consumed < len(pieces) {
		h[fwdExactWithNext]++
	}
	if r.rounded {
		h[fwdRounded]++
	}
	if r.consumed > 1 {
		h[fwdMultiSeg]++
	}
	if work > 0 && refFloorDay(r.slot) != refFloorDay(r.end-1) {
		h[fwdCrossMidnight]++
	}
	if s.Kind == wire.CalSubjectOperator && m.state(s) == wire.CalResourceInactive {
		h[fwdInactive]++
	}
	if d0 := refFloorDay(r.slot); d0 <= m.t.LastDay {
		if _, pd, owned := m.owner(s, r.slot); owned && pd == d0-1 && m.policy(s, d0).invalid {
			h[fwdInvalidTail]++
		}
	}
}

func TestForwardAgainstReference(t *testing.T) {
	var h fwdHits
	r := &source{state: 20261215}
	n := 300
	if testing.Short() {
		n = 60
	}
	for i := 0; i < n; i++ {
		checkForwardScenario(t, fmt.Sprintf("随机用例 %d", i), genScenario(r), &h)
	}
	h.check(t)
}

func FuzzForward(f *testing.F) {
	for _, seed := range [][]byte{
		{},
		{0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0},
		{3, 4, 5, 1, 2, 0, 6, 1, 1, 2, 2, 0, 3, 1, 4, 2, 1, 2, 1, 0, 2, 2, 1, 1, 3, 0, 2, 1, 2, 0, 1, 1, 3, 2, 0, 1},
		{13, 0, 4, 2, 5, 47, 10, 2, 0, 1, 2, 3, 4, 0, 1, 2, 3, 4, 2, 1, 0, 2, 2, 1, 2, 1, 1, 3, 2, 0, 1, 2, 2, 0, 1, 1, 2, 3},
		{7, 3, 6, 0, 46, 15, 2, 2, 1, 2, 0, 3, 3, 2, 2, 1, 1, 0, 2, 1, 2, 2, 0, 1, 1, 1, 2, 2, 3, 3, 2, 1, 0, 0, 1, 2, 2, 1},
	} {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		var h fwdHits
		checkForwardScenario(t, "模糊用例", genScenario(&source{data: data, fuzz: true}), &h)
	})
}
