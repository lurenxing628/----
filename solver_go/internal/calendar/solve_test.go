package calendar

import (
	"fmt"
	"strings"
	"sync"
	"testing"

	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// dec18 是视界末日 12-17 的次日（可查询范围的止点）。
const dec18 = dec17 + 1

func admitSolve(t *testing.T, tables Tables) Calendar {
	t.Helper()
	c, rejection, ok := AdmitSolve(tables)
	if !ok {
		t.Fatalf("求解准入被拒：%s", renderRejection(rejection))
	}
	return c
}

// TestGoldenWorkingUsBetween：每行写“主体 优先级 [起点, 止点) = 时长”。12-14（周一）是效率 5000 的 08:00-12:00 与跨零点的
// 22:00-06:00，12-16 只许普通件，其余工作日走默认时段；有个人行的人员 12-15 整日换成 07:00-08:00，前一日的夜班尾段照样跨入；
// 失效班次人员恒为 0。时长不按效率折算，止点早于起点为负，跨零点的班段按归属计入。
func TestGoldenWorkingUsBetween(t *testing.T) {
	f := newFixture(dec13, dec17)
	f.global(dec14, workday(f.set(period(8, 0, 12, 0), period(22, 0, 6, 0))).withEff(5000))
	f.global(dec16, workday(0).normalOnly())
	personal := f.operator(wire.CalResourceActive, wire.CalShiftNone, 0)
	f.personal(personal.Idx, dec15, workday(f.set(period(7, 0, 8, 0))).withEff(5000))
	rest := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
	c := admitSolve(t, f.tables())
	var lines []string
	between := func(label string, s Subject, urgent bool, a, b int64) {
		kind := "N"
		if urgent {
			kind = "U"
		}
		lines = append(lines, fmt.Sprintf("%s %s [%s, %s) = %s", label, kind, clock(a), clock(b), duration(c.WorkingUsBetween(s, urgent, a, b))))
	}
	between("G", global, false, at(dec14, 9, 0), at(dec14, 10, 0))
	between("G", global, false, at(dec14, 10, 0), at(dec14, 9, 0))
	between("G", global, false, at(dec14, 11, 0), at(dec15, 9, 0))
	between("G", global, false, at(dec14, 23, 0), at(dec15, 1, 0))
	between("G", global, false, at(dec15, 12, 0), at(dec15, 12, 0))
	between("G", global, false, at(dec15, 12, 0), at(dec15, 13, 0))
	between("G", global, false, dayStart(dec16), dayStart(dec17))
	between("G", global, true, dayStart(dec16), dayStart(dec17))
	between("G", global, false, dayStart(dec14), dayStart(dec18))
	between("G", global, true, dayStart(dec14), dayStart(dec18))
	between("G", global, false, dayStart(dec18), dayStart(dec14))
	between("P", personal, false, dayStart(dec15), dayStart(dec16))
	between("P", personal, false, at(dec15, 7, 30), at(dec15, 5, 0))
	between("R", rest, false, dayStart(dec14), dayStart(dec18))
	expectText(t, "工作时长", strings.Join(lines, "\n"), `
G N [12-14 09:00, 12-14 10:00) = 1h
G N [12-14 10:00, 12-14 09:00) = -1h
G N [12-14 11:00, 12-15 09:00) = 9h30m
G N [12-14 23:00, 12-15 01:00) = 2h
G N [12-15 12:00, 12-15 12:00) = 0
G N [12-15 12:00, 12-15 13:00) = 0
G N [12-16 00:00, 12-17 00:00) = 7h20m
G U [12-16 00:00, 12-17 00:00) = 0
G N [12-14 00:00, 12-18 00:00) = 34h
G U [12-14 00:00, 12-18 00:00) = 26h40m
G N [12-18 00:00, 12-14 00:00) = -34h
P N [12-15 00:00, 12-16 00:00) = 7h
P N [12-15 07:30, 12-15 05:00) = -1h30m
R N [12-14 00:00, 12-18 00:00) = 0`)
}

// refWorking 是 WorkingUsBetween 的参照：自然日 FirstDay+1..LastDay 上许可该优先级的班段（refDaySegments，按 day-FirstDay 下标
// 存在 daySegs）与 [lo, hi) 的交集总长，两端颠倒时取相反数。不复用被测实现的任何函数。
func refWorking(daySegs [][]refSeg, urgent bool, a, b int64) int64 {
	lo, hi, sign := a, b, int64(1)
	if b < a {
		lo, hi, sign = b, a, -1
	}
	var total int64
	for _, segs := range daySegs {
		for _, g := range segs {
			if g.permits(urgent) {
				total += max(0, min(g.end, hi)-max(g.start, lo))
			}
		}
	}
	return sign * total
}

type workingHit int

const (
	workingPositive workingHit = iota
	workingNegative
	workingSamePoint
	workingEmptySpan
	workingPartialEnds
	workingScaledSeg
	workingCrossMidnight
	workingUrgencyDiffers
	workingInactive
	workingHitKinds
)

var workingHitNames = [workingHitKinds]string{
	workingPositive: "正跨度", workingNegative: "负跨度", workingSamePoint: "两端相等", workingEmptySpan: "区间内没有许可班段",
	workingPartialEnds: "两端都落在许可班段内部", workingScaledSeg: "区间含效率不是 10000 的班段",
	workingCrossMidnight: "区间含跨零点的班段", workingUrgencyDiffers: "普通与急件结果不同", workingInactive: "停用人员非零",
}

// checkWorkingScenario：随机日历上，求解准入后对每个主体、两种优先级，取探针点（边界点 ±1µs 与视界两端）两两组成的区间（每个
// 起点配 5 个止点，含它自己），结果与参照逐项相同。
func checkWorkingScenario(t *testing.T, name string, sc scenario, h *[workingHitKinds]int) {
	t.Helper()
	c := admitSolve(t, sc.t)
	m := newRefModel(sc.t)
	first, last := sc.t.FirstDay, sc.t.LastDay
	points := append(probes(sc, m), dayStart(first+1), dayStart(last+1))
	for _, s := range sc.subjects {
		daySegs := make([][]refSeg, 0, last-first)
		for d := first + 1; d <= last; d++ {
			daySegs = append(daySegs, m.refDaySegments(s, d))
		}
		inside := func(urgent bool, at int64) bool {
			for _, segs := range daySegs {
				for _, g := range segs {
					if g.permits(urgent) && g.start < at && at < g.end {
						return true
					}
				}
			}
			return false
		}
		for i, a := range points {
			for k := range 5 {
				b := points[(i*37+k*11)%len(points)]
				if k == 0 {
					b = a
				}
				var results [2]int64
				for u := range 2 {
					urgent := u == 1
					want := refWorking(daySegs, urgent, a, b)
					if got := c.WorkingUsBetween(s, urgent, a, b); got != want {
						t.Fatalf("%s：主体 %+v 急件=%v [%s, %s) got %s want %s", name, s, urgent, clock(a), clock(b), duration(got), duration(want))
					}
					results[u] = want
					countWorking(m, s, daySegs, urgent, a, b, want, inside, h)
				}
				if results[0] != results[1] {
					h[workingUrgencyDiffers]++
				}
			}
		}
	}
}

func countWorking(m refModel, s Subject, daySegs [][]refSeg, urgent bool, a, b, got int64, inside func(bool, int64) bool, h *[workingHitKinds]int) {
	switch {
	case a == b:
		h[workingSamePoint]++
	case got > 0:
		h[workingPositive]++
	case got < 0:
		h[workingNegative]++
	default:
		h[workingEmptySpan]++
	}
	if a != b && inside(urgent, a) && inside(urgent, b) {
		h[workingPartialEnds]++
	}
	lo, hi := min(a, b), max(a, b)
	for _, segs := range daySegs {
		for _, g := range segs {
			if !g.permits(urgent) || min(g.end, hi) <= max(g.start, lo) {
				continue
			}
			if g.eff != FullEffBp {
				h[workingScaledSeg]++
			}
			if _, pd, _ := m.owner(s, g.start); refFloorDay(g.start) != pd {
				h[workingCrossMidnight]++
			}
		}
	}
	if got != 0 && s.Kind == wire.CalSubjectOperator && m.state(s) == wire.CalResourceInactive {
		h[workingInactive]++
	}
}

func checkWorkingHits(t *testing.T, h [workingHitKinds]int) {
	t.Helper()
	parts := make([]string, len(h))
	for k, n := range h {
		parts[k] = fmt.Sprintf("%s=%d", workingHitNames[k], n)
		if n == 0 {
			t.Errorf("命中计数器“%s”为 0：随机用例没有覆盖这个情形", workingHitNames[k])
		}
	}
	t.Logf("%s", strings.Join(parts, " "))
}

func TestWorkingUsBetweenAgainstReference(t *testing.T) {
	var h [workingHitKinds]int
	r := &source{state: 20261216}
	for i := 0; i < 200; i++ {
		checkWorkingScenario(t, fmt.Sprintf("随机用例 %d", i), genScenario(r), &h)
	}
	checkWorkingHits(t, h)
}

func FuzzWorkingUsBetween(f *testing.F) {
	for _, seed := range [][]byte{
		{},
		{3, 4, 5, 1, 2, 0, 6, 1, 1, 2, 2, 0, 3, 1, 4, 2, 1, 2, 1, 0, 2, 2, 1, 1, 3, 0, 2, 1, 2, 0, 1, 1, 3, 2, 0, 1},
		{13, 0, 4, 2, 5, 47, 10, 2, 0, 1, 2, 3, 4, 0, 1, 2, 3, 4, 2, 1, 0, 2, 2, 1, 2, 1, 1, 3, 2, 0, 1, 2, 2, 0, 1, 1, 2, 3},
	} {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		var h [workingHitKinds]int
		checkWorkingScenario(t, "模糊用例", genScenario(&source{data: data, fuzz: true}), &h)
	})
}

// scaledText 把缩放有效产能写成有效时长（effective），缩放量须落在 int64。
func scaledText(t *testing.T, v num.U128) string {
	t.Helper()
	if v.Hi != 0 || v.Lo > 1<<62 {
		t.Fatalf("缩放产能 %+v 越出测试渲染范围", v)
	}
	return effective(int64(v.Lo))
}

// TestGoldenEffectiveScaledBetween：每行写“主体 优先级 [起点, 止点) = 有效产能”（按各段效率折算回有效时长，除不尽的余数照写）。
// 12-14（周一）是效率 5000 的 08:00-12:00 与跨零点的 22:00-06:00，12-15 默认时段效率 12000，12-16 默认时段只许普通件，12-17
// 默认时段全效率，视界末日是 12-17；有个人行的人员 12-15 整日换成效率 5000 的 07:00-08:00，前一日的夜班尾段照样跨入。
func TestGoldenEffectiveScaledBetween(t *testing.T) {
	f := newFixture(dec13, dec17)
	f.global(dec14, workday(f.set(period(8, 0, 12, 0), period(22, 0, 6, 0))).withEff(5000))
	f.global(dec15, workday(0).withEff(12000))
	f.global(dec16, workday(0).normalOnly())
	personal := f.operator(wire.CalResourceActive, wire.CalShiftNone, 0)
	f.personal(personal.Idx, dec15, workday(f.set(period(7, 0, 8, 0))).withEff(5000))
	c := admitSolve(t, f.tables())
	var lines []string
	between := func(label string, s Subject, urgent bool, a, b int64) {
		kind := "N"
		if urgent {
			kind = "U"
		}
		got := scaledText(t, c.EffectiveScaledBetween(s, urgent, a, b))
		lines = append(lines, fmt.Sprintf("%s %s [%s, %s) = %s", label, kind, clock(a), clock(b), got))
	}
	dec20 := dec17 + 3
	between("G", global, false, at(dec14, 9, 0), at(dec14, 10, 0))
	between("G", global, false, at(dec14, 9, 0), at(dec14, 9, 0)+1)
	between("G", global, false, at(dec14, 12, 0)-1, at(dec14, 22, 0)+1)
	between("G", global, false, at(dec14, 11, 0), at(dec15, 9, 0))
	between("G", global, false, at(dec15, 12, 0), at(dec15, 12, 0))
	between("G", global, false, at(dec15, 12, 0), at(dec15, 13, 0))
	between("G", global, false, dayStart(dec16), dayStart(dec17))
	between("G", global, true, dayStart(dec16), dayStart(dec17))
	between("G", global, false, dayStart(dec14), dayStart(dec18))
	between("G", global, true, dayStart(dec14), dayStart(dec18))
	between("G", global, false, at(dec17, 9, 0), dayStart(dec18))
	between("G", global, false, at(dec17, 9, 0), dayStart(dec20))
	between("G", global, false, dayStart(dec18), dayStart(dec20))
	between("P", personal, false, dayStart(dec15), dayStart(dec16))
	expectText(t, "有效产能", strings.Join(lines, "\n"), `
G N [12-14 09:00, 12-14 10:00) = 30m
G N [12-14 09:00, 12-14 09:00:00.000001) = 0+5000/10000µs
G N [12-14 11:59:59.999999, 12-14 22:00:00.000001) = 0.000001s
G N [12-14 11:00, 12-15 09:00) = 5h6m
G N [12-15 12:00, 12-15 12:00) = 0
G N [12-15 12:00, 12-15 13:00) = 0
G N [12-16 00:00, 12-17 00:00) = 7h20m
G U [12-16 00:00, 12-17 00:00) = 0
G N [12-14 00:00, 12-18 00:00) = 29h28m
G U [12-14 00:00, 12-18 00:00) = 22h8m
G N [12-17 09:00, 12-18 00:00) = 6h50m
G N [12-17 09:00, 12-20 00:00) = 6h50m
G N [12-18 00:00, 12-20 00:00) = 0
P N [12-15 00:00, 12-16 00:00) = 3h30m`)
}

type effectiveHit int

const (
	effectivePositive effectiveHit = iota
	effectiveSamePoint
	effectiveEmptySpan
	effectivePartialEnds
	effectiveMixedEff
	effectiveFullEff
	effectiveBeyondEnd
	effectiveUrgencyDiffers
	effectiveHitKinds
)

var effectiveHitNames = [effectiveHitKinds]string{
	effectivePositive: "正产能", effectiveSamePoint: "两端相等", effectiveEmptySpan: "区间内没有许可班段",
	effectivePartialEnds: "两端都落在许可班段内部", effectiveMixedEff: "区间含两种以上效率的班段",
	effectiveFullEff: "区间只含全效率班段且产能非零", effectiveBeyondEnd: "止点越出视界末日零点且产能非零",
	effectiveUrgencyDiffers: "普通与急件结果不同",
}

// checkEffectiveScenario：随机日历上，求解准入后对每个主体、两种优先级，取探针点两两组成的有序区间（止点另取视界末日零点之后的
// 点），有效产能与参照 Σ 重叠长度 × 效率逐项相同；区间只含全效率班段时就是 WorkingUsBetween × FullEffBp。参照只用 refModel 的
// 自然日班段，不复用被测实现的任何函数。
func checkEffectiveScenario(t *testing.T, name string, sc scenario, h *[effectiveHitKinds]int) {
	t.Helper()
	c := admitSolve(t, sc.t)
	m := newRefModel(sc.t)
	first, last := sc.t.FirstDay, sc.t.LastDay
	limit := dayStart(last + 1)
	points := append(probes(sc, m), dayStart(first+1), limit)
	beyond := []int64{limit, limit + 1, limit + 7*hourUs, dayStart(last + 3)}
	for _, s := range sc.subjects {
		var segs []refSeg
		for d := first + 1; d <= last; d++ {
			segs = append(segs, m.refDaySegments(s, d)...)
		}
		for i, a := range points {
			for k := range 6 {
				b := points[(i*29+k*13)%len(points)]
				switch {
				case k == 0:
					b = a
				case k == 5:
					b = beyond[(i+k)%len(beyond)]
				}
				lo, hi := min(a, b), max(a, b)
				var results [2]int64
				for u := range 2 {
					urgent := u == 1
					want, effs, partial := int64(0), map[int64]bool{}, 0
					for _, g := range segs {
						if !g.permits(urgent) {
							continue
						}
						if g.start < lo && lo < g.end {
							partial++
						}
						if g.start < hi && hi < g.end {
							partial++
						}
						if overlap := min(g.end, hi) - max(g.start, lo); overlap > 0 {
							want += overlap * g.eff
							effs[g.eff] = true
						}
					}
					got := c.EffectiveScaledBetween(s, urgent, lo, hi)
					if got != (num.U128{Lo: uint64(want)}) {
						t.Fatalf("%s：主体 %+v 急件=%v [%s, %s) got %+v want %s", name, s, urgent, clock(lo), clock(hi), got, effective(want))
					}
					if len(effs) == 1 && effs[FullEffBp] {
						h[effectiveFullEff]++
						if w := c.WorkingUsBetween(s, urgent, lo, min(hi, limit)); want != w*FullEffBp {
							t.Fatalf("%s：主体 %+v 急件=%v [%s, %s) 全效率产能 %s，工作时长 %s", name, s, urgent, clock(lo), clock(hi),
								effective(want), duration(w))
						}
					}
					results[u] = want
					switch {
					case lo == hi:
						h[effectiveSamePoint]++
					case want > 0:
						h[effectivePositive]++
					default:
						h[effectiveEmptySpan]++
					}
					if partial == 2 && lo != hi {
						h[effectivePartialEnds]++
					}
					if len(effs) > 1 {
						h[effectiveMixedEff]++
					}
					if hi > limit && want > 0 {
						h[effectiveBeyondEnd]++
					}
				}
				if results[0] != results[1] {
					h[effectiveUrgencyDiffers]++
				}
			}
		}
	}
}

func TestEffectiveScaledBetweenAgainstReference(t *testing.T) {
	var h [effectiveHitKinds]int
	r := &source{state: 20261217}
	for i := 0; i < 200; i++ {
		checkEffectiveScenario(t, fmt.Sprintf("随机用例 %d", i), genScenario(r), &h)
	}
	parts := make([]string, len(h))
	for k, n := range h {
		parts[k] = fmt.Sprintf("%s=%d", effectiveHitNames[k], n)
		if n == 0 {
			t.Errorf("命中计数器“%s”为 0：随机用例没有覆盖这个情形", effectiveHitNames[k])
		}
	}
	t.Logf("%s", strings.Join(parts, " "))
}

// TestSolveLongHorizon：求解视界 40180 日、每个策略日 24 小时班、效率 20000：整条轴的累计缩放工时约 6.9×10^19，越过 uint64，
// 轴尾的推进要在越过 uint64 的前缀上做差。每微秒折 2 微秒工时：从末日零点推 2 天工时恰好在视界末完工（少 1µs 终段向上取整仍落在
// 视界末），多 1µs 推不完；越过截止时照实交出视界内的完工；整条视界的未缩放工作时长是它的微秒跨度，有效产能是跨度 × 20000，轴尾
// 的有效产能在越过 uint64 的前缀上做差。
func TestSolveLongHorizon(t *testing.T) {
	const days = 40180
	first, last := dec10, dec10+days-1
	f := newFixture(first, last)
	full := f.set(period(0, 0, 0, 0))
	for d := first; d <= last; d++ {
		f.global(d, workday(full).withEff(maxEffBp))
	}
	c := admitSolve(t, f.tables())
	if total := c.buckets[globalBucket].prefixes[0].prefix; total[len(total)-1].Hi == 0 {
		t.Fatalf("整条轴的累计缩放工时 %x 没有越过 uint64，用例没有覆盖长视界", total[len(total)-1])
	}
	start, horizonEnd := dayStart(first+1), dayStart(last+1)
	span, lastDay := horizonEnd-start, dayStart(last)
	for _, tc := range []struct {
		name       string
		start      int64
		work       int64
		hasBy      bool
		by         int64
		slot, end  int64
		wantStatus ForwardStatus
	}{
		{"首日推进", start, 2 * dayUs, false, 0, start, start + dayUs, ForwardOK},
		{"末日推满", lastDay, 2 * dayUs, false, 0, lastDay, horizonEnd, ForwardOK},
		{"末日少 1µs 向上取整", lastDay, 2*dayUs - 1, false, 0, lastDay, horizonEnd, ForwardOK},
		{"末日多 1µs 推不完", lastDay, 2*dayUs + 1, false, 0, 0, 0, ForwardCalendarExhausted},
		{"完工越过截止", lastDay + 1, 2*dayUs - 2, true, horizonEnd - 1, lastDay + 1, horizonEnd, ForwardDeadlineExceeded},
		{"完工恰在截止", lastDay + 1, 2*dayUs - 2, true, horizonEnd, lastDay + 1, horizonEnd, ForwardOK},
		{"末日推到视界前 1µs", lastDay, 2*dayUs - 3, false, 0, lastDay, horizonEnd - 1, ForwardOK},
	} {
		slot, end, status := c.ForwardBounded(global, false, tc.start, tc.work, last, tc.hasBy, tc.by)
		if slot != tc.slot || end != tc.end || status != tc.wantStatus {
			t.Errorf("%s：got %s..%s %s，want %s..%s %s", tc.name, clock(slot), clock(end), statusNames[status],
				clock(tc.slot), clock(tc.end), statusNames[tc.wantStatus])
		}
	}
	if got := c.WorkingUsBetween(global, true, start, horizonEnd); got != span {
		t.Errorf("整条视界的工作时长 %d，want %d", got, span)
	}
	if got := c.WorkingUsBetween(global, false, horizonEnd-1, start+1); got != -(span - 2) {
		t.Errorf("倒置的整条视界工作时长 %d，want %d", got, -(span - 2))
	}
	if got, want := c.EffectiveScaledBetween(global, true, start, horizonEnd), num.Mul64(uint64(span), maxEffBp); got != want {
		t.Errorf("整条视界的有效产能 %+v，want %+v", got, want)
	}
	if got, want := c.EffectiveScaledBetween(global, false, lastDay+1, horizonEnd), num.Mul64(uint64(dayUs-1), maxEffBp); got != want {
		t.Errorf("轴尾越过 uint64 的前缀上取差 %+v，want %+v", got, want)
	}
}

// solveFixture 是带全部桶种类的求解日历：全局夜班与停机、两个班次档、一名带个人行的人员、一名失效班次人员与一名停用人员。
func solveFixture() (*fixture, []Subject) {
	f := newFixture(dec13, dec17)
	night := f.set(period(22, 0, 6, 0))
	f.global(dec14, workday(f.set(period(8, 0, 12, 0), period(22, 0, 6, 0))).withEff(8000))
	f.global(dec16, workday(night).normalOnly())
	machine := f.machine(wire.CalResourceActive)
	f.downtime(machine, at(dec15, 9, 0), at(dec15, 10, 0))
	shifted := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec13, 0, night))
	other := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec14, night))
	personal := f.operator(wire.CalResourceActive, wire.CalShiftNone, 0)
	f.personal(personal.Idx, dec15, workday(f.set(period(7, 0, 8, 0))).withEff(5000).normalOnly())
	rest := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
	inactive := f.operator(wire.CalResourceInactive, wire.CalShiftNone, 0)
	return f, []Subject{global, machine, shifted, other, personal, rest, inactive}
}

// TestAdmitSolveWarmsEveryBucket：求解准入交出的日历全部桶（全局、失效、两个班次档、带个人行人员）都已展开班段与两条工作轴；
// 此后对每个主体、两种优先级的推进与工作时长查询 0 堆分配，不再构建任何缓存。
func TestAdmitSolveWarmsEveryBucket(t *testing.T) {
	f, subjects := solveFixture()
	c := admitSolve(t, f.tables())
	if len(c.buckets) != firstShiftBucket+2+1 {
		t.Fatalf("求解日历有 %d 个桶，want %d", len(c.buckets), firstShiftBucket+3)
	}
	for i, b := range c.buckets {
		if !b.built || len(b.prefixes[0].prefix) == 0 || len(b.prefixes[1].prefix) == 0 {
			t.Fatalf("求解准入后桶 %d 没有展开：built=%v 普通轴 %d 项、急件轴 %d 项", i, b.built, len(b.prefixes[0].prefix), len(b.prefixes[1].prefix))
		}
	}
	for _, s := range subjects {
		for _, urgent := range []bool{false, true} {
			if n := testing.AllocsPerRun(10, func() {
				c.ForwardBounded(s, urgent, at(dec14, 9, 0), 3*hourUs, dec17, true, at(dec15, 12, 0))
				c.WorkingUsBetween(s, urgent, at(dec14, 9, 0), at(dec16, 23, 0))
			}); n != 0 {
				t.Errorf("主体 %+v 急件=%v 预热后查询分配 %v 次", s, urgent, n)
			}
		}
	}
}

// renderSolveQueries 在日历 c 上跑一批只读查询并逐行写出结果：每个主体在全部整点上的有界推进（三档工时、有无截止）、整点两两的
// 工作时长、日游标逐日班段、主人班段与投影。
func renderSolveQueries(c *Calendar, subjects []Subject) string {
	var b strings.Builder
	var hours []int64
	for us := dayStart(dec14); us <= dayStart(dec18); us += hourUs {
		hours = append(hours, us)
	}
	for _, s := range subjects {
		for _, urgent := range []bool{false, true} {
			for i, start := range hours {
				for _, work := range []int64{0, 90 * minuteUs, 20 * hourUs} {
					slot, end, status := c.ForwardBounded(s, urgent, start, work, dec17, i%2 == 0, start+6*hourUs)
					fmt.Fprintf(&b, "F %v %v %d %d %d %d %d\n", s, urgent, start, work, slot, end, status)
				}
				for j := i; j < len(hours); j += 5 {
					fmt.Fprintf(&b, "W %v %v %d %d %d\n", s, urgent, start, hours[j], c.WorkingUsBetween(s, urgent, hours[j], start))
				}
			}
		}
		cursor := c.Days(s, dec14)
		for range 4 {
			fmt.Fprintf(&b, "D %v %v\n", s, cursor.Next())
		}
		for _, at := range hours {
			p, ok := c.Owner(s, at)
			fmt.Fprintf(&b, "O %v %d %v %v\n", s, at, p, ok)
		}
		fmt.Fprintf(&b, "P %v %+v\n", s, c.Project(s, dayStart(dec14), dayStart(dec18)))
	}
	return b.String()
}

// TestSolveCalendarConcurrentReads：求解日历在多个 goroutine 间并发只读——半数直接查询同一份日历、半数查询各自的按值副本——
// 结果与另一份独立准入的日历单线程逐字节相同。配合 go test -race 证明预热之后的查询不写任何共享槽位。
func TestSolveCalendarConcurrentReads(t *testing.T) {
	f, subjects := solveFixture()
	reference := admitSolve(t, f.tables())
	want := renderSolveQueries(&reference, subjects)
	if !strings.Contains(want, "F ") || !strings.Contains(want, "W ") {
		t.Fatal("查询清单为空")
	}
	shared := admitSolve(t, f.tables())
	const workers = 8
	got := make([]string, workers)
	var wg sync.WaitGroup
	for g := range workers {
		wg.Go(func() {
			if g%2 == 0 {
				got[g] = renderSolveQueries(&shared, subjects)
				return
			}
			copied := shared
			got[g] = renderSolveQueries(&copied, subjects)
		})
	}
	wg.Wait()
	for g, text := range got {
		if text != want {
			t.Fatalf("goroutine %d 的查询结果与单线程不同", g)
		}
	}
}
