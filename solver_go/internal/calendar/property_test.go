package calendar

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 随机属性测试：用 scenario_test.go 的生成器按固定种子造小日历，逐项与参照实现差分；每个关键分支都有命中计数器，
// 全部非零才算有效。Fuzz 入口用字节流驱动同一个生成器与检查函数。

// hitKind 是随机用例必须命中的分支；全部在 hitNames 里预登记，check 要求每一项都非零。
type hitKind int

const (
	hitPreEpoch hitKind = iota
	hitWeekendDefault
	hitInvalidDay
	hitPersonalAfterInvalid
	hitTruncatedToZero
	hitNegativeOffset
	hitTailIntoInvalid
	hitTodayOverTail
	hitMergedAcrossMidnight
	hitAllowEnter
	hitAllowLeave
	hitOwnedTaken
	hitDowntimeCutsWork
	hitDowntimeOutsideWork
	hitDowntimeTouchesWindow
	hitInactiveKnown
	hitMissingSubject
	hitZeroLengthDay
	hitWindowEndsAtMidnight
	hitNoAllowPiece
	hitProjectionAllows
	hitTailPieceOnUnknownDay
	hitUnknownDayPartlyCovered
	hitInactiveTailCovered
	hitCoverEndsAtSpanEnd
	hitCoverCrossesSpanEnd
	hitPointCover
	hitKinds
)

var hitNames = [hitKinds]string{
	hitPreEpoch: "1970 年以前", hitWeekendDefault: "周末领域默认", hitInvalidDay: "Invalid 日",
	hitPersonalAfterInvalid: "Invalid 后一日的个人行", hitTruncatedToZero: "分钟恰好用完", hitNegativeOffset: "锚点之前的班次日",
	hitTailIntoInvalid: "尾段跨入 Invalid 日", hitTodayOverTail: "当日窗口覆盖前日尾段", hitMergedAcrossMidnight: "班段跨零点合并",
	hitAllowEnter: "许可在段起点打开", hitAllowLeave: "许可在段终点关闭", hitOwnedTaken: "归属工时被次日夺走",
	hitDowntimeCutsWork: "停机扣掉工作时间", hitDowntimeOutsideWork: "停机落在工作时间外",
	hitDowntimeTouchesWindow: "停机端点恰在班次窗端点", hitInactiveKnown: "停用资源的已知日", hitMissingSubject: "缺失资源",
	hitZeroLengthDay: "零长自然日", hitWindowEndsAtMidnight: "窗口止于零点", hitNoAllowPiece: "两类许可都关的段",
	hitProjectionAllows: "投影口径许可为真", hitTailPieceOnUnknownDay: "Invalid 日的投影班段里有跨夜尾段",
	hitUnknownDayPartlyCovered: "Invalid 日只有尾段进可证覆盖", hitInactiveTailCovered: "停用资源跨入 Invalid 日的尾段进可证覆盖",
	hitCoverEndsAtSpanEnd: "整段覆盖恰止于覆盖段终点", hitCoverCrossesSpanEnd: "越过覆盖段终点不算整段覆盖",
	hitPointCover: "点窗口的零长覆盖",
}

type hits [hitKinds]int

func (h *hits) check(t *testing.T) {
	t.Helper()
	for k, n := range h {
		if hitNames[k] == "" {
			t.Errorf("命中项 %d 没有登记名字", k)
		}
		if n == 0 {
			t.Errorf("命中计数器“%s”为 0：随机用例没有覆盖这个分支", hitNames[k])
		}
	}
}

func (h *hits) String() string {
	parts := make([]string, len(h))
	for k, n := range h {
		parts[k] = fmt.Sprintf("%s=%d", hitNames[k], n)
	}
	return strings.Join(parts, " ")
}

func equalDay(a, b DayPolicy) bool {
	return a.State == b.State && a.DayType == b.DayType && a.WorkMinutes == b.WorkMinutes && a.EffBp == b.EffBp &&
		a.AllowNormal == b.AllowNormal && a.AllowUrgent == b.AllowUrgent && a.HasPeriodSet == b.HasPeriodSet &&
		a.PeriodSet == b.PeriodSet && slices.Equal(a.Windows, b.Windows)
}

func equalProjection(a, b Projection) bool {
	return slices.Equal(a.Days, b.Days) && slices.Equal(a.Pieces, b.Pieces) && slices.Equal(a.Downtimes, b.Downtimes) &&
		slices.Equal(a.Known, b.Known)
}

// probes 是可查询范围内全部边界点及其 ±1µs。
func probes(sc scenario, m refModel) []int64 {
	first, last := sc.t.FirstDay, sc.t.LastDay
	var points []int64
	for d := first; d <= last; d++ {
		points = append(points, dayStart(d))
		for _, s := range sc.subjects {
			for _, w := range m.policy(s, d).windows {
				points = append(points, w.StartUs, w.EndUs)
			}
		}
	}
	for _, d := range sc.t.Downtimes {
		points = append(points, d.StartUs, d.EndUs)
	}
	for _, w := range sc.windows {
		points = append(points, w.StartUs, w.EndUs)
	}
	var out []int64
	for _, p := range points {
		for _, q := range []int64{p - 1, p, p + 1} {
			if dayStart(first+1) <= q && q < dayStart(last+1) {
				out = append(out, q)
			}
		}
	}
	slices.Sort(out)
	return slices.Compact(out)
}

func checkScenario(t *testing.T, name string, sc scenario, h *hits) {
	t.Helper()
	c, rejection, ok := Admit(sc.t)
	if !ok {
		t.Fatalf("%s：生成的上下文被拒 %s", name, renderRejection(rejection))
	}
	m := newRefModel(sc.t)
	first, last := sc.t.FirstDay, sc.t.LastDay
	if first < 0 {
		h[hitPreEpoch]++
	}
	points := probes(sc, m)
	for _, s := range sc.subjects {
		for d := first; d <= last; d++ {
			got, want := c.Day(s, d), m.dayPolicy(s, d)
			if !equalDay(got, want) {
				t.Fatalf("%s：主体 %+v 策略日 %s\ngot  %+v\nwant %+v", name, s, dateText(d), got, want)
			}
			ref := m.policy(s, d)
			switch {
			case ref.invalid:
				h[hitInvalidDay]++
			case ref.dayType == wire.CalTypeWeekend && !ref.hasSet:
				h[hitWeekendDefault]++
			}
			if ref.truncated {
				h[hitTruncatedToZero]++
			}
			if ref.provenance == wire.CalProvPersonal && d > first && m.policy(s, d-1).invalid {
				h[hitPersonalAfterInvalid]++
			}
			if s.Kind == wire.CalSubjectOperator && !ref.invalid && (ref.provenance == wire.CalProvDomainDefaultShift ||
				ref.provenance == wire.CalProvWorkCalendarShift) && d < sc.t.ShiftProfiles[sc.t.Operators[s.Idx].ShiftProfileIdx].AnchorDay {
				h[hitNegativeOffset]++
			}
			if d < last {
				gotOwned, wantOwned := c.Owned(s, d), m.owned(s, d)
				if gotOwned != wantOwned {
					t.Fatalf("%s：主体 %+v 归属 %s got %d want %d", name, s, dateText(d), gotOwned, wantOwned)
				}
				var configured int64
				for _, w := range ref.windows {
					configured += w.EndUs - w.StartUs
				}
				if 0 < wantOwned && wantOwned < configured {
					h[hitOwnedTaken]++
				}
			}
		}
		for _, at := range points {
			owner, owned := c.Owner(s, at)
			_, wantDay, wantOwned := m.owner(s, at)
			if owned != wantOwned || owned && owner.PolicyDay != wantDay {
				t.Fatalf("%s：主体 %+v 时刻 %s 主人 got %v/%s want %v/%s", name, s, clock(at), owned, dateText(owner.PolicyDay),
					wantOwned, dateText(wantDay))
			}
			for _, urgent := range []bool{false, true} {
				got, want := ownerAllows(c, s, urgent, at), m.allows(s, urgent, at)
				if got != want {
					t.Fatalf("%s：主体 %+v 时刻 %s 紧急=%v 许可 got %v want %v", name, s, clock(at), urgent, got, want)
				}
				if at-1 >= dayStart(first+1) && got != ownerAllows(c, s, urgent, at-1) {
					if got {
						h[hitAllowEnter]++
					} else {
						h[hitAllowLeave]++
					}
				}
			}
			countOwnerBranches(m, s, at, h)
		}
		for _, w := range sc.windows {
			got, want := c.Project(s, w.StartUs, w.EndUs), m.project(s, w.StartUs, w.EndUs)
			if !equalProjection(got, want) {
				t.Fatalf("%s：主体 %+v 窗口 %s..%s\ngot  %+v\nwant %+v", name, s, clock(w.StartUs), clock(w.EndUs), got, want)
			}
			countProjection(m, s, w, got, h)
			checkTailsOnInvalidDays(t, name, m, s, w, got, points, h)
			checkKnownQueries(t, name, s, w, got, points, h)
			for _, at := range points {
				for _, urgent := range []bool{false, true} {
					if got.Allows(urgent, at) != m.projectionAllows(s, w.StartUs, w.EndUs, urgent, at) {
						t.Fatalf("%s：主体 %+v 窗口 %s..%s 时刻 %s 投影许可不一致", name, s, clock(w.StartUs), clock(w.EndUs), clock(at))
					}
				}
			}
		}
	}
	if c.Covers(dayStart(first), dayStart(first+1)) || !c.Covers(dayStart(first+1), dayStart(last+1)) {
		t.Fatalf("%s：Covers 未在 FirstDay+1 处截断可查询视界 [%d, %d]", name, first+1, last)
	}
	for _, d := range sc.t.Downtimes {
		for day := first; day <= last; day++ {
			for _, w := range m.policy(global, day).windows {
				if d.StartUs == w.StartUs || d.StartUs == w.EndUs || d.EndUs == w.StartUs || d.EndUs == w.EndUs {
					h[hitDowntimeTouchesWindow]++
				}
			}
		}
	}
}

func countOwnerBranches(m refModel, s Subject, at int64, h *hits) {
	p, pd, ok := m.owner(s, at)
	if !ok {
		return
	}
	d0 := m.refDayOf(at)
	if pd == d0-1 && m.policy(s, d0).invalid {
		h[hitTailIntoInvalid]++
	}
	if pd == d0 && d0 > m.t.FirstDay {
		for _, w := range m.policy(s, d0-1).windows {
			if w.StartUs <= at && at < w.EndUs {
				h[hitTodayOverTail]++
			}
		}
	}
	if at == dayStart(d0) && pd == d0-1 {
		if prev, prevDay, ok := m.owner(s, at-1); ok && prevDay == pd && prev.eff == p.eff {
			h[hitMergedAcrossMidnight]++
		}
	}
}

func countProjection(m refModel, s Subject, w Span, p Projection, h *hits) {
	state := m.state(s)
	if state == wire.CalResourceMissing {
		h[hitMissingSubject]++
	}
	if w.EndUs > w.StartUs && w.EndUs == dayStart(DayOf(w.EndUs)) && DayOf(w.EndUs-1) > DayOf(w.StartUs) {
		h[hitWindowEndsAtMidnight]++
	}
	dts := p.Downtimes
	for _, d := range p.Days {
		dayDts := dts[:d.DowntimeCount]
		dts = dts[d.DowntimeCount:]
		if d.StartUs == d.EndUs {
			h[hitZeroLengthDay]++
		}
		if !d.Known && d.StartUs < d.EndUs && refKnownMeets(p.Known, d.StartUs, d.EndUs) {
			h[hitUnknownDayPartlyCovered]++
			if state == wire.CalResourceInactive {
				h[hitInactiveTailCovered]++
			}
		}
		if d.Known && d.StartUs < d.EndUs && state == wire.CalResourceInactive {
			h[hitInactiveKnown]++
		}
		if d.DowntimeScopeUs > 0 {
			cutsWork, outsideWork := false, false
			for _, dt := range dayDts {
				cuts := m.cuts(s, dt.StartUs, dt.EndUs)
				for i := 0; i+1 < len(cuts); i++ {
					if owner, _, owned := m.owner(s, cuts[i]); owned && (owner.normal || owner.urgent) {
						cutsWork = true
					} else {
						outsideWork = true
					}
				}
			}
			if cutsWork {
				h[hitDowntimeCutsWork]++
			}
			if outsideWork {
				h[hitDowntimeOutsideWork]++
			}
		}
	}
	for _, q := range p.Pieces {
		if !q.AllowNormal && !q.AllowUrgent {
			h[hitNoAllowPiece]++
		}
		if q.AllowNormal && p.Allows(false, q.StartUs) {
			h[hitProjectionAllows]++
		}
	}
}

// checkTailsOnInvalidDays 直接按参照规则核对跨入 Invalid 日的尾段：探测点落在窗口内、排产口径的主人是前一日跨入 Invalid 日的
// 夜班尾段时，主体在场（资源不缺失）则该时刻在可证覆盖里；资源在用且不在停机内时它还落在投影班段里。
func checkTailsOnInvalidDays(t *testing.T, name string, m refModel, s Subject, w Span, p Projection, points []int64, h *hits) {
	t.Helper()
	state := m.state(s)
	for _, at := range points {
		d0 := m.refDayOf(at)
		_, pd, owned := m.owner(s, at)
		if !owned || pd != d0-1 || !m.policy(s, d0).invalid || at < w.StartUs || at >= w.EndUs || state == wire.CalResourceMissing {
			continue
		}
		if !refKnownMeets(p.Known, at, at) {
			t.Fatalf("%s：主体 %+v 窗口 %s..%s 跨入 Invalid 日的尾段时刻 %s 不在可证覆盖 %s 里", name, s, clock(w.StartUs),
				clock(w.EndUs), clock(at), spansText(p.Known))
		}
		if state != wire.CalResourceActive || m.inDowntime(s, at) {
			continue
		}
		if !slices.ContainsFunc(p.Pieces, func(q Piece) bool { return q.StartUs <= at && at < q.EndUs }) {
			t.Fatalf("%s：主体 %+v 窗口 %s..%s 跨入 Invalid 日的尾段时刻 %s 不在投影班段里", name, s, clock(w.StartUs),
				clock(w.EndUs), clock(at))
		}
		h[hitTailPieceOnUnknownDay]++
	}
}

// checkKnownQueries 用逐段扫描核对可证覆盖的两种查询：任一班段都整段落在覆盖里（许可段 ⊆ 班段 ⊆ K），
// 正长窗口上探测点与覆盖段端点两两组成的区间上 KnownCovers、KnownMeets 与扫描一致，点区间上 KnownMeets 与扫描一致
// （点窗口的投影只接点查询）。
func checkKnownQueries(t *testing.T, name string, s Subject, w Span, p Projection, points []int64, h *hits) {
	t.Helper()
	for _, q := range p.Pieces {
		if !refKnownCovers(p.Known, q.StartUs, q.EndUs) {
			t.Fatalf("%s：主体 %+v 窗口 %s..%s 班段 %s 不在可证覆盖 %s 里", name, s, clock(w.StartUs), clock(w.EndUs),
				renderPiece(q), spansText(p.Known))
		}
	}
	candidates := slices.Clone(points)
	for _, k := range p.Known {
		candidates = append(candidates, k.StartUs, k.EndUs, k.EndUs+1)
	}
	slices.Sort(candidates)
	candidates = slices.Compact(candidates)
	for i, a := range candidates {
		if got, want := p.KnownMeets(a, a), refKnownMeets(p.Known, a, a); got != want {
			t.Fatalf("%s：主体 %+v 覆盖 %s 点 %s KnownMeets got %v want %v", name, s, spansText(p.Known), clock(a), got, want)
		}
		if w.StartUs == w.EndUs && p.KnownMeets(a, a) && len(p.Known) == 1 && p.Known[0].StartUs == p.Known[0].EndUs {
			h[hitPointCover]++
		}
		if w.StartUs == w.EndUs {
			continue
		}
		for _, b := range candidates[i+1 : min(i+5, len(candidates))] {
			covers, meets := p.KnownCovers(a, b), p.KnownMeets(a, b)
			if covers != refKnownCovers(p.Known, a, b) || meets != refKnownMeets(p.Known, a, b) {
				t.Fatalf("%s：主体 %+v 覆盖 %s 区间 %s..%s KnownCovers=%v KnownMeets=%v 与扫描不一致", name, s,
					spansText(p.Known), clock(a), clock(b), covers, meets)
			}
			for _, k := range p.Known {
				if k.StartUs <= a && a < k.EndUs && b == k.EndUs && covers {
					h[hitCoverEndsAtSpanEnd]++
				}
				if k.StartUs <= a && a < k.EndUs && b == k.EndUs+1 && !covers {
					h[hitCoverCrossesSpanEnd]++
				}
			}
		}
	}
}

func TestPropertyAgainstReference(t *testing.T) {
	var h hits
	r := &source{state: 20261214}
	n := 1500
	if testing.Short() {
		n = 300
	}
	for i := 0; i < n; i++ {
		checkScenario(t, fmt.Sprintf("随机用例 %d", i), genScenario(r), &h)
	}
	t.Logf("%s", h.String())
	h.check(t)
}

func FuzzCalendar(f *testing.F) {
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
		var h hits
		checkScenario(t, "模糊用例", genScenario(&source{data: data, fuzz: true}), &h)
	})
}
