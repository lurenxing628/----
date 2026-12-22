package calendar

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// ForwardBounded 黄金表：每行写“主体 @起点 work=工时 max=视界末日 by=截止 = 开工..完工 | deadline 开工..完工 | deadline | exhausted”，
// 没有截止写 by=-；视界内算得出终点的越截止照实写出开工与完工，推不完的越截止与班段不够只写结局。

type boundedScript struct {
	c     Calendar
	lines []string
}

func (s *boundedScript) bounded(startUs, workUs int64, maxDay int32, hasBy bool, byUs int64) {
	by := "-"
	if hasBy {
		by = clock(byUs)
	}
	slot, end, status := s.c.ForwardBounded(global, false, startUs, workUs, maxDay, hasBy, byUs)
	result := map[ForwardStatus]string{ForwardDeadlineExceeded: "deadline", ForwardCalendarExhausted: "exhausted"}[status]
	switch {
	case status == ForwardOK:
		result = clock(slot) + ".." + clock(end)
	case slot != 0 || end != 0:
		result += " " + clock(slot) + ".." + clock(end)
	}
	s.lines = append(s.lines, fmt.Sprintf("G @%s work=%s max=%s by=%s = %s", clock(startUs), duration(workUs), dateText(maxDay), by, result))
}

func runBounded(t *testing.T, f *fixture, body func(s *boundedScript)) string {
	t.Helper()
	s := &boundedScript{c: admitEval(t, f)}
	body(s)
	return strings.Join(s.lines, "\n")
}

func TestGoldenForwardBounded(t *testing.T) {
	const us = int64(1)
	cases := []goldenCase{
		{
			name: "1 截止的四个相等边界：点事件开工恰在截止可推、晚 1µs 越界并交出越界点事件；完工恰在截止可推、晚 1µs 越界并交出越界完工；推不完时视界内末段裁后终点恰在截止越界、早 1µs 是班段不够",
			run: func(t *testing.T) string {
				return runBounded(t, newFixture(dec13, dec16), func(s *boundedScript) {
					s.bounded(at(dec14, 9, 0), 0, dec16, true, at(dec14, 9, 0))
					s.bounded(at(dec14, 9, 0), 0, dec16, true, at(dec14, 9, 0)-us)
					s.bounded(at(dec14, 12, 0), 0, dec16, true, at(dec14, 13, 0))
					s.bounded(at(dec14, 9, 0), hourUs, dec16, true, at(dec14, 10, 0))
					s.bounded(at(dec14, 9, 0), hourUs, dec16, true, at(dec14, 10, 0)-us)
					s.bounded(at(dec14, 16, 30), 2*hourUs, dec14, true, at(dec14, 17, 30))
					s.bounded(at(dec14, 16, 30), 2*hourUs, dec14, true, at(dec14, 17, 30)+us)
					s.bounded(at(dec14, 16, 30), 2*hourUs, dec14, false, 0)
					s.bounded(at(dec14, 16, 30), 2*hourUs, dec15, true, at(dec15, 9, 30))
					s.bounded(at(dec14, 16, 30), 2*hourUs, dec15, true, at(dec15, 9, 30)-us)
				})
			},
			want: `
G @12-14 09:00 work=0 max=12-16 by=12-14 09:00 = 12-14 09:00..12-14 09:00
G @12-14 09:00 work=0 max=12-16 by=12-14 08:59:59.999999 = deadline 12-14 09:00..12-14 09:00
G @12-14 12:00 work=0 max=12-16 by=12-14 13:00 = deadline 12-14 13:30..12-14 13:30
G @12-14 09:00 work=1h max=12-16 by=12-14 10:00 = 12-14 09:00..12-14 10:00
G @12-14 09:00 work=1h max=12-16 by=12-14 09:59:59.999999 = deadline 12-14 09:00..12-14 10:00
G @12-14 16:30 work=2h max=12-14 by=12-14 17:30 = deadline
G @12-14 16:30 work=2h max=12-14 by=12-14 17:30:00.000001 = exhausted
G @12-14 16:30 work=2h max=12-14 by=- = exhausted
G @12-14 16:30 work=2h max=12-15 by=12-15 09:30 = 12-14 16:30..12-15 09:30
G @12-14 16:30 work=2h max=12-15 by=12-15 09:29:59.999999 = deadline 12-14 16:30..12-15 09:30`,
		},
		{
			name: "2 视界末日：跨零点的夜班恰好在次日零点完工可推、多 1µs 推不完，末段裁到零点后与截止比较；截止在视界之外仍是班段不够；越截止的点事件交出首段开工；起点在视界外或早于首个可查询日推不出",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec16)
				f.global(dec14, workday(f.set(period(22, 0, 6, 0))))
				return runBounded(t, f, func(s *boundedScript) {
					s.bounded(at(dec14, 22, 0), 2*hourUs, dec14, false, 0)
					s.bounded(at(dec14, 22, 0), 2*hourUs+us, dec14, true, dayStart(dec15))
					s.bounded(at(dec14, 22, 0), 2*hourUs+us, dec14, true, dayStart(dec15)+us)
					s.bounded(at(dec14, 22, 0), 2*hourUs+us, dec15, true, at(dec15, 9, 0))
					s.bounded(at(dec14, 22, 0), 30*hourUs, dec16, true, at(dec16, 23, 0))
					s.bounded(dayStart(dec15), 0, dec14, false, 0)
					s.bounded(at(dec14, 7, 0), 0, dec14, true, at(dec14, 21, 0))
					s.bounded(at(dec13, 12, 0), 0, dec16, false, 0)
				})
			},
			want: `
G @12-14 22:00 work=2h max=12-14 by=- = 12-14 22:00..12-15 00:00
G @12-14 22:00 work=2h0.000001s max=12-14 by=12-15 00:00 = deadline
G @12-14 22:00 work=2h0.000001s max=12-14 by=12-15 00:00:00.000001 = exhausted
G @12-14 22:00 work=2h0.000001s max=12-15 by=12-15 09:00 = 12-14 22:00..12-15 00:00:00.000001
G @12-14 22:00 work=30h max=12-16 by=12-16 23:00 = exhausted
G @12-15 00:00 work=0 max=12-14 by=- = exhausted
G @12-14 07:00 work=0 max=12-14 by=12-14 21:00 = deadline 12-14 22:00..12-14 22:00
G @12-13 12:00 work=0 max=12-16 by=- = exhausted`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			expectText(t, tc.name, tc.run(t), tc.want)
		})
	}
}

// refBounded 是截止判定的朴素参照（不做跨段早停，单独记下是否触及截止）：点事件看首段开工，晚于截止照实交出越界的点事件；正工时逐
// 段（已按自然日切开、首段从起点截起）消耗缩放余量，开工已到截止或吃不完而段尾已到截止都记作触及截止；吃完时照实交出开工与完工，
// 完工晚于截止越界；直到视界末日都吃不完时，触及过截止为越界，否则是班段不够，两者都不交出开工与完工。
func refBounded(pieces []refSeg, work int64, hasBy bool, by int64) (int64, int64, string) {
	if work == 0 {
		switch {
		case len(pieces) == 0:
			return 0, 0, "exhausted"
		case hasBy && pieces[0].start > by:
			return pieces[0].start, pieces[0].start, "deadline"
		}
		return pieces[0].start, pieces[0].start, "ok"
	}
	remaining := work * refBpScale
	touched := false
	for _, g := range pieces {
		touched = touched || hasBy && g.start >= by
		capacity := (g.end - g.start) * g.eff
		if remaining <= capacity {
			end := g.start + (remaining+g.eff-1)/g.eff
			if hasBy && end > by {
				return pieces[0].start, end, "deadline"
			}
			return pieces[0].start, end, "ok"
		}
		remaining -= capacity
		touched = touched || hasBy && g.end >= by
	}
	if touched {
		return 0, 0, "deadline"
	}
	return 0, 0, "exhausted"
}

var statusNames = map[ForwardStatus]string{ForwardOK: "ok", ForwardDeadlineExceeded: "deadline", ForwardCalendarExhausted: "exhausted"}

// TestForwardBoundedAgainstReference：随机日历上，起点取 probes（边界点及其 ±1µs）里下标为 3 的倍数者，按下标奇偶分普通与急件；
// 工时取 refWorks（0、1µs 与逐段累计容量附近）；视界末日取起点当日、次日与日历末日；截止取无截止，以及无截止参照的完工、前 3 段与
// 末 2 段的起止各自 ±1µs。结局、开工与完工与参照逐项相同，八类结局都要命中。
func TestForwardBoundedAgainstReference(t *testing.T) {
	hits := map[string]int{}
	r := &source{state: 20261216}
	n := 80
	if testing.Short() {
		n = 16
	}
	for i := 0; i < n; i++ {
		sc := genScenario(r)
		c, rejection, ok := AdmitEval(sc.t)
		if !ok {
			t.Fatalf("生成的上下文被拒 %s", renderRejection(rejection))
		}
		m := newRefModel(sc.t)
		first, last := sc.t.FirstDay, sc.t.LastDay
		for _, s := range sc.subjects {
			daySegs := make([][]refSeg, last-first+1)
			for d := first + 1; d <= last; d++ {
				daySegs[d-first] = m.refDaySegments(s, d)
			}
			for k, start := range probes(sc, m) {
				if k%3 != 0 {
					continue
				}
				urgent := k%2 == 1
				day := refFloorDay(start)
				for _, maxDay := range []int32{day, day + 1, last} {
					pieces := refPieces(sc.t, daySegs, urgent, start, maxDay)
					for _, work := range refWorks(pieces) {
						_, unboundedEnd, _ := refBounded(pieces, work, false, 0)
						bys := []int64{unboundedEnd}
						for j, g := range pieces {
							if j < 3 || j >= len(pieces)-2 {
								bys = append(bys, g.start, g.end)
							}
						}
						checkBounded(t, c, s, urgent, start, work, maxDay, pieces, false, 0, hits)
						for _, by := range bys {
							for _, d := range []int64{-1, 0, 1} {
								checkBounded(t, c, s, urgent, start, work, maxDay, pieces, true, by+d, hits)
							}
						}
					}
				}
			}
		}
	}
	for _, name := range []string{
		"ok", "ok 完工恰在截止", "deadline 点事件", "deadline 开工已到截止仍交出完工", "deadline 完工晚于截止", "deadline 推不完",
		"exhausted 有截止", "exhausted",
	} {
		if hits[name] == 0 {
			t.Errorf("命中计数器“%s”为 0：随机用例没有覆盖这个结局", name)
		}
	}
	t.Logf("%v", hits)
}

func checkBounded(t *testing.T, c Calendar, s Subject, urgent bool, start, work int64, maxDay int32, pieces []refSeg, hasBy bool, by int64, hits map[string]int) {
	t.Helper()
	wantSlot, wantEnd, want := refBounded(pieces, work, hasBy, by)
	slot, end, status := c.ForwardBounded(s, urgent, start, work, maxDay, hasBy, by)
	got := statusNames[status]
	if got != want || slot != wantSlot || end != wantEnd {
		t.Fatalf("主体 %+v 急件=%v 起点 %s 工时 %s 末日 %s 截止 %v/%s\ngot  %s %s..%s\nwant %s %s..%s", s, urgent, clock(start),
			duration(work), dateText(maxDay), hasBy, clock(by), got, clock(slot), clock(end), want, clock(wantSlot), clock(wantEnd))
	}
	if hasBy {
		checkLatestStart(t, &c, s, urgent, start, work, maxDay, by, status == ForwardOK)
	}
	switch {
	case want == "ok" && hasBy && end == by:
		hits["ok 完工恰在截止"]++
	case want == "ok":
		hits["ok"]++
	case want == "deadline" && work == 0:
		hits["deadline 点事件"]++
	case want == "deadline" && end != 0 && slot >= by:
		hits["deadline 开工已到截止仍交出完工"]++
	case want == "deadline" && end != 0:
		hits["deadline 完工晚于截止"]++
	case want == "deadline":
		hits["deadline 推不完"]++
	case hasBy:
		hits["exhausted 有截止"]++
	default:
		hits["exhausted"]++
	}
}

// TestDayCursor：日游标逐自然日交出许可任一优先级的班段，跨零点的夜班按零点切开，两类许可都关的段不交出；从视界中间的日起建
// 游标直接定位；同桶主体共用一份班段，个人日历与班次绑定各成一桶。
func TestDayCursor(t *testing.T) {
	f := newFixture(dec13, dec17)
	f.global(dec14, workday(f.set(period(8, 0, 12, 0), period(22, 0, 6, 0))))
	f.global(dec15, rowSpec{eff: FullEffBp, set: f.set(period(9, 0, 10, 0))})
	plain := f.operator(wire.CalResourceActive, wire.CalShiftNone, 0)
	other := f.operator(wire.CalResourceInactive, wire.CalShiftNone, 0)
	personal := f.operator(wire.CalResourceActive, wire.CalShiftNone, 0)
	f.personal(personal.Idx, dec16, workday(f.set(period(7, 0, 8, 0))).normalOnly().withEff(5000))
	shifted := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec13, 0))
	machine := f.machine(wire.CalResourceActive)
	c := admitEval(t, f)
	render := func(s Subject, from int32, days int) string {
		cursor := c.Days(s, from)
		var lines []string
		for d := from; d < from+int32(days); d++ {
			var parts []string
			for _, p := range cursor.Next() {
				parts = append(parts, fmt.Sprintf("%s..%s@%d/%v%v", clock(p.StartUs), clock(p.EndUs), p.EffBp, p.AllowNormal, p.AllowUrgent))
			}
			lines = append(lines, dateText(d)+": "+strings.Join(parts, " "))
		}
		return strings.Join(lines, "\n")
	}
	expectText(t, "全局", render(global, dec14, 3), `
12-14: 12-14 08:00..12-14 12:00@10000/truetrue 12-14 22:00..12-15 00:00@10000/truetrue
12-15: 12-15 00:00..12-15 06:00@10000/truetrue
12-16: 12-16 08:30..12-16 11:50@10000/truetrue 12-16 13:30..12-16 17:30@10000/truetrue`)
	expectText(t, "个人日历", render(personal, dec16, 2), `
12-16: 12-16 07:00..12-16 08:00@5000/truefalse
12-17: 12-17 08:30..12-17 11:50@10000/truetrue 12-17 13:30..12-17 17:30@10000/truetrue`)
	if c.Bucket(plain) != c.Bucket(global) || c.Bucket(other) != c.Bucket(global) || c.Bucket(machine) != c.Bucket(global) {
		t.Error("没有个人日历、没绑班次的人员与机台应在全局桶")
	}
	if b := c.Bucket(personal); b == c.Bucket(global) || b == c.Bucket(shifted) {
		t.Error("有个人日历的人员应单独成桶")
	}
	if c.Bucket(shifted) == c.Bucket(global) {
		t.Error("绑班次档的人员应在班次档的桶")
	}
}

// TestForwardBoundedScanAndFastPathBoundaries 定向核对首段快路径（含首段恰满）、跨第 1~8 段局部线性探查、跨超过 8 段转后缀
// 二分、跨午夜视界截断与闭截止判定，逐项与逐段参考算法 refBounded 对账。
func TestForwardBoundedScanAndFastPathBoundaries(t *testing.T) {
	firstDay, lastDay := dec10, dec10+12
	nightDay := dec10 + 11
	f := newFixture(firstDay, lastDay)
	daySet := f.set(period(8, 0, 11, 0), period(13, 0, 17, 0))
	nightSet := f.set(period(22, 0, 6, 0))
	tailSet := f.set(period(8, 0, 12, 0))
	effs := []uint16{10000, 7500, 12500, 5000, 8000}
	for d := dec11; d <= dec10+10; d++ {
		f.global(d, workday(daySet).withEff(effs[int(d-dec11)%len(effs)]))
	}
	f.global(nightDay, workday(nightSet).withEff(7500))
	f.global(lastDay, workday(tailSet).withEff(10000))

	tables := f.tables()
	c, rejection, ok := AdmitEval(tables)
	if !ok {
		t.Fatalf("准入被拒 %s", renderRejection(rejection))
	}
	m := newRefModel(tables)
	daySegs := make([][]refSeg, lastDay-firstDay+1)
	for d := firstDay + 1; d <= lastDay; d++ {
		daySegs[d-firstDay] = m.refDaySegments(global, d)
	}

	hits := map[string]int{}
	verify := func(start, work int64, maxDay int32, extraBys ...int64) (int64, string) {
		t.Helper()
		pieces := refPieces(tables, daySegs, false, start, maxDay)
		_, wantEnd, want := refBounded(pieces, work, false, 0)
		checkBounded(t, c, global, false, start, work, maxDay, pieces, false, 0, hits)
		bys := append([]int64{}, extraBys...)
		if wantEnd != 0 {
			bys = append(bys, wantEnd)
		}
		for _, by := range bys {
			for _, delta := range []int64{-1, 0, 1} {
				checkBounded(t, c, global, false, start, work, maxDay, pieces, true, by+delta, hits)
			}
		}
		return wantEnd, want
	}

	// 1. 首段恰满、跨第 1~8 段局部线性探查、跨超过 8 段转后缀二分（分别从首段起点与中段内部出发）。
	scanOffsets := make([]int, 9)
	fastExactHits, bsearchFirstHits, bsearchLaterHits, overTotalHits := 0, 0, 0, 0
	for _, start := range []int64{at(dec11, 8, 0), at(dec12, 9, 30)} {
		pieces := refPieces(tables, daySegs, false, start, lastDay)
		if len(pieces) < 18 {
			t.Fatalf("测试夹具班段数不足：%d", len(pieces))
		}
		var cumScaled int64
		for segIdx, g := range pieces {
			segCap := (g.end - g.start) * g.eff
			if segCap%refBpScale != 0 {
				t.Fatalf("测试夹具第 %d 段容量应整除基点刻度：%d", segIdx, segCap)
			}
			prevWork := cumScaled / refBpScale
			cumScaled += segCap
			exactWork := cumScaled / refBpScale
			midWork := prevWork + (exactWork-prevWork)/2

			if segIdx == 0 {
				verify(start, 1, lastDay)
				verify(start, exactWork-1, lastDay)
			} else {
				verify(start, prevWork+1, lastDay)
				verify(start, midWork, lastDay)
			}
			end, st := verify(start, exactWork, lastDay)
			if st != "ok" || end != g.end {
				t.Fatalf("第 %d 段恰满期望 ok 且止于段尾 %s，得 %s %s", segIdx, clock(g.end), st, clock(end))
			}
			switch {
			case segIdx == 0:
				fastExactHits++
			case segIdx <= 8:
				scanOffsets[segIdx]++
			case segIdx == 9:
				bsearchFirstHits++
			default:
				bsearchLaterHits++
			}
		}
		totalWork := cumScaled / refBpScale
		_, st := verify(start, totalWork+1, lastDay, pieces[len(pieces)-1].end)
		if st != "exhausted" {
			t.Fatalf("超出全轴容量应为 exhausted，得 %s", st)
		}
		overTotalHits++
	}

	// 2. 跨午夜视界截断与闭截止判定：首段快路径、局部扫描路径、后缀二分路径各覆盖一次。
	midnight := dayStart(nightDay + 1)
	crossMidnightHits := 0
	for _, start := range []int64{at(nightDay, 22, 0), at(nightDay-2, 13, 0), at(dec11, 8, 0)} {
		pieces := refPieces(tables, daySegs, false, start, nightDay)
		var capToMidnight int64
		for _, g := range pieces {
			capToMidnight += (g.end - g.start) * g.eff
		}
		workToMidnight := capToMidnight / refBpScale
		verify(start, workToMidnight-1, nightDay, midnight)
		end, st := verify(start, workToMidnight, nightDay, midnight)
		if st != "ok" || end != midnight {
			t.Fatalf("恰止于午夜视界期望 ok %s，得 %s %s", clock(midnight), st, clock(end))
		}
		_, stOver := verify(start, workToMidnight+1, nightDay, midnight)
		if stOver != "exhausted" {
			t.Fatalf("越过午夜视界 1µs（无截止）期望 exhausted，得 %s", stOver)
		}
		verify(start, workToMidnight+10*hourUs, nightDay, midnight)
		crossMidnightHits++
	}

	if fastExactHits == 0 || bsearchFirstHits == 0 || bsearchLaterHits == 0 || overTotalHits == 0 || crossMidnightHits != 3 {
		t.Fatalf("边界覆盖计数异常：fastExact=%d bsearchFirst=%d bsearchLater=%d overTotal=%d crossMidnight=%d",
			fastExactHits, bsearchFirstHits, bsearchLaterHits, overTotalHits, crossMidnightHits)
	}
	for d := 1; d <= 8; d++ {
		if scanOffsets[d] == 0 {
			t.Errorf("局部探查第 %d 段命中计数为 0", d)
		}
	}
	for _, name := range []string{"ok", "ok 完工恰在截止", "deadline 完工晚于截止", "deadline 推不完", "exhausted 有截止", "exhausted"} {
		if hits[name] == 0 {
			t.Errorf("命中计数器“%s”为 0", name)
		}
	}
}

// TestSearchEndDay：单次推进的搜索视界是起点所在自然日起的 3660 个自然日；零点前一刻仍属前一日。
func TestSearchEndDay(t *testing.T) {
	for _, c := range []struct {
		us   int64
		want int32
	}{{0, 3659}, {-1, 3658}, {dayUs - 1, 3659}, {dayUs, 3660}, {-dayUs, 3658}} {
		if got := SearchEndDay(c.us); got != c.want {
			t.Fatalf("SearchEndDay(%d) = %d，应为 %d", c.us, got, c.want)
		}
	}
}

// TestBackwardLatestStartDeficit 核无夹断逆推的各边界：区间够排、产能不足跨下界、已早于或等于下界、越视界与恰在视界、
// 零工时在午休/开班点/首班前/早于下界/跨夜视界右端。
func TestBackwardLatestStartDeficit(t *testing.T) {
	f := newFixture(dec13, dec16)
	daySet := f.set(period(8, 0, 12, 0), period(13, 0, 17, 0))
	f.global(dec14, workday(daySet))
	f.global(dec15, workday(daySet))
	f.global(dec16, workday(daySet))
	c := admitEval(t, f)
	lo := dayStart(dec14)
	cases := []struct {
		name           string
		lower, by, w   int64
		maxDay         int32
		want           int64
	}{
		{"区间够排跨午休", lo, at(dec14, 15, 0), 4 * hourUs, dec15, at(dec14, 10, 0)},
		{"区间够排恰落段首", lo, at(dec14, 12, 0), 4 * hourUs, dec15, at(dec14, 8, 0)},
		{"产能不足跨下界", lo, at(dec14, 17, 0), 10 * hourUs, dec15, lo - 2*hourUs},
		{"非零下界产能不足", at(dec14, 10, 0), at(dec14, 12, 0), 3 * hourUs, dec15, at(dec14, 9, 0)},
		{"截止等于下界", lo, lo, 2 * hourUs, dec15, lo - 2*hourUs},
		{"截止早于下界", lo, lo - hourUs, 2 * hourUs, dec15, lo - 3*hourUs},
		{"截止越过视界", lo, dayStart(dec16) + hourUs, 2 * hourUs, dec15, dayStart(dec16) - hourUs},
		{"截止恰在视界末日零点", lo, dayStart(dec16), 2 * hourUs, dec15, at(dec15, 15, 0)},
		{"午休零工时", lo, at(dec14, 12, 30), 0, dec15, at(dec14, 12, 0) - 1},
		{"开班点零工时", lo, at(dec14, 13, 0), 0, dec15, at(dec14, 13, 0)},
		{"首班前零工时无班段", lo, at(dec14, 7, 0), 0, dec15, lo},
		{"午休零工时早于下界", at(dec14, 12, 30), at(dec14, 12, 45), 0, dec15, at(dec14, 12, 30)},
	}
	for _, tc := range cases {
		if got := c.BackwardLatestStartDeficit(global, false, tc.lower, tc.by, tc.w, tc.maxDay); got != tc.want {
			t.Errorf("%s：got %s，want %s", tc.name, clock(got), clock(tc.want))
		}
	}

	// 跨夜班视界右端零工时：22:00-06:00 合并为连续段，dec15 00:00 是段内时刻，maxDay=dec14 时 horizonEnd=dec15 00:00 不含右端点，应落 dec14 23:59:59.999999；
	// 同班段设 75% 效率，区间 [dec14 22:00:00.000001, dec15 00:00) 产能不足 2h，赤字 (0.5h*10000+7500) 经 CeilDiv64 向上取整为 0.5h+1µs（与向下取整差 1µs）。
	fn := newFixture(dec13, dec16)
	fn.global(dec14, workday(fn.set(period(22, 0, 6, 0))).withEff(7500))
	cn := admitEval(t, fn)
	if got, want := cn.BackwardLatestStartDeficit(global, false, lo, dayStart(dec15), 0, dec14), dayStart(dec15)-1; got != want {
		t.Errorf("跨夜班视界右端零工时：got %s，want %s", clock(got), clock(want))
	}
	nightLo := at(dec14, 22, 0) + 1
	if got, want := cn.BackwardLatestStartDeficit(global, false, nightLo, dayStart(dec15), 2*hourUs, dec14), nightLo-(hourUs/2+1); got != want {
		t.Errorf("非满效率赤字向上取整：got %s，want %s", clock(got), clock(want))
	}
}
