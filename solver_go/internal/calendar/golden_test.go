package calendar

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 黄金表按设计 S2 的业务类别锁定日策略、跨夜覆盖、三套时间口径与停机差集的典型口径。期望写成逐行文本。

type script struct {
	t     *testing.T
	c     Calendar
	lines []string
}

func (s *script) day(label string, subject Subject, day int32) {
	s.lines = append(s.lines, label+" "+renderDay(day, s.c.Day(subject, day)))
}

func (s *script) owned(label string, subject Subject, day int32) {
	s.lines = append(s.lines, fmt.Sprintf("%s owned %s = %s", label, dateText(day), duration(s.c.Owned(subject, day))))
}

func (s *script) project(label string, subject Subject, startUs, endUs int64) Projection {
	p := s.c.Project(subject, startUs, endUs)
	for _, line := range strings.Split(renderProjection(s.t, p), "\n") {
		s.lines = append(s.lines, label+" "+line)
	}
	return p
}

func (s *script) allows(label string, subject Subject, urgent bool, atUs int64) {
	priority := "normal"
	if urgent {
		priority = "urgent"
	}
	s.lines = append(s.lines, fmt.Sprintf("%s allows %s @%s = %s", label, priority, clock(atUs), yesNo(ownerAllows(s.c, subject, urgent, atUs))))
}

func (s *script) owner(label string, subject Subject, atUs int64) {
	text := "none"
	if p, ok := s.c.Owner(subject, atUs); ok {
		text = fmt.Sprintf("pd=%s %s", dateText(p.PolicyDay), allowText(p.AllowNormal, p.AllowUrgent))
	}
	s.lines = append(s.lines, fmt.Sprintf("%s owner @%s = %s", label, clock(atUs), text))
}

func (s *script) cover(label string, p Projection, lo, hi int64) {
	s.lines = append(s.lines, fmt.Sprintf("%s covers %s..%s = %s meets = %s", label, clock(lo), clock(hi),
		yesNo(p.KnownCovers(lo, hi)), yesNo(p.KnownMeets(lo, hi))))
}

func (s *script) meets(label string, p Projection, atUs int64) {
	s.lines = append(s.lines, fmt.Sprintf("%s meets @%s = %s", label, clock(atUs), yesNo(p.KnownMeets(atUs, atUs))))
}

func runScript(t *testing.T, f *fixture, body func(s *script)) string {
	t.Helper()
	s := &script{t: t, c: f.admit(t)}
	body(s)
	return strings.Join(s.lines, "\n")
}

type goldenCase struct {
	name string
	run  func(t *testing.T) string
	want string
}

func TestGoldenCalendar(t *testing.T) {
	cases := []goldenCase{
		{
			name: "1 领域默认：周末 Rest、0 分钟、10000bp、两类许可都关；工作日用默认时段集",
			run: func(t *testing.T) string {
				f := newFixture(dec11, dec15)
				return runScript(t, f, func(s *script) {
					s.day("G", global, dec11)
					s.day("G", global, dec12)
					s.day("G", global, dec13)
					s.day("G", global, dec14)
					s.project("G", global, dayStart(dec12), dayStart(dec15))
					s.allows("G", global, false, at(dec12, 10, 0))
					s.allows("G", global, false, at(dec14, 8, 30)-1)
					s.allows("G", global, false, at(dec14, 8, 30))
					s.allows("G", global, true, at(dec14, 11, 50)-1)
					s.allows("G", global, true, at(dec14, 11, 50))
					s.owned("G", global, dec14)
				})
			},
			want: `
G day 12-11 working workday 440m eff=10000 normal+urgent set=0 windows=[12-11 08:30..12-11 11:50, 12-11 13:30..12-11 17:30]
G day 12-12 rest weekend 0m eff=10000 none set=- windows=[]
G day 12-13 rest weekend 0m eff=10000 none set=- windows=[]
G day 12-14 working workday 440m eff=10000 normal+urgent set=0 windows=[12-14 08:30..12-14 11:50, 12-14 13:30..12-14 17:30]
G 12-12 12-12 00:00..12-13 00:00 known avail=0/0 normal=0/0 urgent=0/0 downtime=0/0
G 12-13 12-13 00:00..12-14 00:00 known avail=0/0 normal=0/0 urgent=0/0 downtime=0/0
G 12-14 12-14 00:00..12-15 00:00 known avail=7h20m/7h20m normal=7h20m/7h20m urgent=7h20m/7h20m downtime=0/0
G   12-14 08:30..12-14 11:50 pd=12-14 eff=10000 normal+urgent domain_default
G   12-14 13:30..12-14 17:30 pd=12-14 eff=10000 normal+urgent domain_default
G cover [12-12 00:00..12-15 00:00]
G allows normal @12-12 10:00 = no
G allows normal @12-14 08:29:59.999999 = no
G allows normal @12-14 08:30 = yes
G allows urgent @12-14 11:49:59.999999 = yes
G allows urgent @12-14 11:50 = no
G owned 12-14 = 7h20m`,
		},
		{
			name: "1 领域默认：1970 年以前的自然日照样向下取整、照样按周一为 0 判周末",
			run: func(t *testing.T) string {
				f := newFixture(-6, 1)
				return runScript(t, f, func(s *script) {
					s.day("G", global, -5)
					s.day("G", global, -1)
					s.project("G", global, at(-1, 17, 0), at(0, 9, 0))
				})
			},
			want: `
G day 1969-12-27 rest weekend 0m eff=10000 none set=- windows=[]
G day 1969-12-31 working workday 440m eff=10000 normal+urgent set=0 windows=[1969-12-31 08:30..1969-12-31 11:50, 1969-12-31 13:30..1969-12-31 17:30]
G 1969-12-31 1969-12-31 17:00..1970-01-01 00:00 known avail=30m/30m normal=30m/30m urgent=30m/30m downtime=0/0
G   1969-12-31 17:00..1969-12-31 17:30 pd=1969-12-31 eff=10000 normal+urgent domain_default
G 1970-01-01 1970-01-01 00:00..1970-01-01 09:00 known avail=30m/30m normal=30m/30m urgent=30m/30m downtime=0/0
G   1970-01-01 08:30..1970-01-01 09:00 pd=1970-01-01 eff=10000 normal+urgent domain_default
G cover [1969-12-31 17:00..1970-01-01 09:00]`,
		},
		{
			name: "2 个人行整日替换：不读班次也不读全局，前一日班次的跨夜尾段照常保留",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec16)
				night := f.set(period(20, 0, 8, 0))
				morning := f.set(period(10, 0, 12, 0))
				op := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec14, night))
				f.personal(op.Idx, dec15, workday(morning).withEff(9000).normalOnly())
				return runScript(t, f, func(s *script) {
					s.day("O", op, dec14)
					s.day("O", op, dec15)
					s.project("O", op, dayStart(dec15), dayStart(dec16))
					s.owned("O", op, dec14)
					s.owned("O", op, dec15)
				})
			},
			want: `
O day 12-14 working workday 440m eff=10000 normal+urgent set=1 windows=[12-14 20:00..12-15 03:20]
O day 12-15 working workday 120m eff=9000 normal set=2 windows=[12-15 10:00..12-15 12:00]
O 12-15 12-15 00:00..12-16 00:00 known avail=5h20m/5h8m normal=5h20m/5h8m urgent=3h20m/3h20m downtime=0/0
O   12-15 00:00..12-15 03:20 pd=12-14 eff=10000 normal+urgent domain_default_operator_shift
O   12-15 10:00..12-15 12:00 pd=12-15 eff=9000 normal personal_calendar
O cover [12-15 00:00..12-16 00:00]
O owned 12-14 = 7h20m
O owned 12-15 = 2h`,
		},
		{
			name: "3 跨夜覆盖：后一日窗口胜出；前一日有效夜班的尾段跨进 Invalid 日照样可排、进投影班段与可证覆盖，但该日整日未知",
			run: func(t *testing.T) string {
				f := newFixture(dec12, dec16)
				f.global(dec14, workday(f.set(period(20, 0, 6, 0))).withEff(8000))
				f.global(dec15, workday(f.set(period(5, 0, 13, 0))))
				op := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
				f.personal(op.Idx, dec13, workday(f.set(period(22, 0, 6, 0))))
				return runScript(t, f, func(s *script) {
					s.project("G", global, dayStart(dec15), dayStart(dec16))
					s.owned("G", global, dec14)
					s.owned("G", global, dec15)
					s.day("O", op, dec14)
					s.project("O", op, dayStart(dec13), dayStart(dec15))
					s.project("O", op, dayStart(dec14), dayStart(dec14))
					s.allows("O", op, false, at(dec14, 6, 0)-1)
					s.allows("O", op, false, at(dec14, 6, 0))
					s.owned("O", op, dec13)
				})
			},
			want: `
G 12-15 12-15 00:00..12-16 00:00 known avail=13h/12h normal=13h/12h urgent=13h/12h downtime=0/0
G   12-15 00:00..12-15 05:00 pd=12-14 eff=8000 normal+urgent work_calendar
G   12-15 05:00..12-15 13:00 pd=12-15 eff=10000 normal+urgent work_calendar
G cover [12-15 00:00..12-16 00:00]
G owned 12-14 = 9h
G owned 12-15 = 8h
O day 12-14 invalid
O 12-13 12-13 00:00..12-14 00:00 known avail=2h/2h normal=2h/2h urgent=2h/2h downtime=0/0
O   12-13 22:00..12-14 00:00 pd=12-13 eff=10000 normal+urgent personal_calendar
O 12-14 12-14 00:00..12-15 00:00 unknown
O   12-14 00:00..12-14 06:00 pd=12-13 eff=10000 normal+urgent personal_calendar
O cover [12-13 00:00..12-14 06:00]
O 12-14 12-14 00:00..12-14 00:00 known avail=0/0 normal=0/0 urgent=0/0 downtime=0/0
O cover [12-14 00:00..12-14 00:00]
O allows normal @12-14 05:59:59.999999 = yes
O allows normal @12-14 06:00 = no
O owned 12-13 = 8h`,
		},
		{
			name: "4 前一日 Invalid 不连坐：当日个人行照常已知，没有个人行的下一日才未知",
			run: func(t *testing.T) string {
				f := newFixture(dec12, dec16)
				op := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
				f.personal(op.Idx, dec13, workday(f.set(period(22, 0, 6, 0))))
				f.personal(op.Idx, dec15, workday(f.set(period(8, 0, 12, 0))))
				return runScript(t, f, func(s *script) {
					s.project("O", op, dayStart(dec14), dayStart(dec17))
				})
			},
			want: `
O 12-14 12-14 00:00..12-15 00:00 unknown
O   12-14 00:00..12-14 06:00 pd=12-13 eff=10000 normal+urgent personal_calendar
O 12-15 12-15 00:00..12-16 00:00 known avail=4h/4h normal=4h/4h urgent=4h/4h downtime=0/0
O   12-15 08:00..12-15 12:00 pd=12-15 eff=10000 normal+urgent personal_calendar
O 12-16 12-16 00:00..12-17 00:00 unknown
O cover [12-14 00:00..12-14 06:00, 12-15 00:00..12-16 00:00]`,
		},
		{
			name: "5 非负模轮班：锚点之前的日也落在 0..cycle-1；周末全局 0 分钟压住班次",
			run: func(t *testing.T) string {
				f := newFixture(dec10, dec16)
				morning := f.set(period(8, 0, 12, 0))
				rest := f.set()
				two := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec14, morning, rest))
				three := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec14, morning, rest, rest))
				return runScript(t, f, func(s *script) {
					s.day("T2", two, dec10)
					s.day("T2", two, dec11)
					s.day("T2", two, dec12)
					s.day("T2", two, dec15)
					s.day("T3", three, dec10)
					s.day("T3", three, dec11)
					s.day("T3", three, dec14)
					s.project("T2", two, dayStart(dec11)-1, dayStart(dec11))
				})
			},
			want: `
T2 day 12-10 working workday 240m eff=10000 normal+urgent set=1 windows=[12-10 08:00..12-10 12:00]
T2 day 12-11 rest workday 0m eff=10000 normal+urgent set=2 windows=[]
T2 day 12-12 rest weekend 0m eff=10000 none set=1 windows=[]
T2 day 12-15 rest workday 0m eff=10000 normal+urgent set=2 windows=[]
T3 day 12-10 rest workday 0m eff=10000 normal+urgent set=2 windows=[]
T3 day 12-11 working workday 240m eff=10000 normal+urgent set=1 windows=[12-11 08:00..12-11 12:00]
T3 day 12-14 working workday 240m eff=10000 normal+urgent set=1 windows=[12-14 08:00..12-14 12:00]
T2 12-10 12-10 23:59:59.999999..12-11 00:00 known avail=0/0 normal=0/0 urgent=0/0 downtime=0/0
T2 cover [12-10 23:59:59.999999..12-11 00:00]`,
		},
		{
			name: "6 全局分钟上限截断：班次时段按全局分钟从前往后截断，分钟恰好用完时后面的时段不出窗口",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec16)
				night := f.set(period(20, 0, 8, 0))
				split := f.set(period(20, 0, 0, 0), later(period(0, 0, 4, 0)))
				f.global(dec15, workday(f.set(period(8, 0, 12, 0))).asHoliday().withEff(8000))
				long := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec14, night))
				halves := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec15, split))
				return runScript(t, f, func(s *script) {
					s.day("L", long, dec14)
					s.day("H", halves, dec14)
					s.day("H", halves, dec15)
					s.project("H", halves, dayStart(dec15), dayStart(dec16))
					s.owned("H", halves, dec14)
				})
			},
			want: `
L day 12-14 working workday 440m eff=10000 normal+urgent set=1 windows=[12-14 20:00..12-15 03:20]
H day 12-14 working workday 440m eff=10000 normal+urgent set=2 windows=[12-14 20:00..12-15 00:00, 12-15 00:00..12-15 03:20]
H day 12-15 working holiday 240m eff=8000 normal+urgent set=2 windows=[12-15 20:00..12-16 00:00]
H 12-15 12-15 00:00..12-16 00:00 known avail=7h20m/6h32m normal=7h20m/6h32m urgent=7h20m/6h32m downtime=0/0
H   12-15 00:00..12-15 03:20 pd=12-14 eff=10000 normal+urgent domain_default_operator_shift
H   12-15 20:00..12-16 00:00 pd=12-15 eff=8000 normal+urgent work_calendar_operator_shift
H cover [12-15 00:00..12-16 00:00]
H owned 12-14 = 7h20m`,
		},
		{
			name: "7 整数精确：1.2s × 9000bp 的有效量是整 1.08s，1µs × 1bp 的余数原样保留",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec15)
				f.global(dec14, workday(0).withEff(9000))
				f.global(dec15, workday(0).withEff(1))
				return runScript(t, f, func(s *script) {
					s.project("G", global, at(dec14, 8, 30), at(dec14, 8, 30)+1_200_000)
					s.project("G", global, at(dec15, 8, 30), at(dec15, 8, 30)+1)
				})
			},
			want: `
G 12-14 12-14 08:30..12-14 08:30:01.200000 known avail=1.200000s/1.080000s normal=1.200000s/1.080000s urgent=1.200000s/1.080000s downtime=0/0
G   12-14 08:30..12-14 08:30:01.200000 pd=12-14 eff=9000 normal+urgent work_calendar
G cover [12-14 08:30..12-14 08:30:01.200000]
G 12-15 12-15 08:30..12-15 08:30:00.000001 known avail=0.000001s/0+1/10000µs normal=0.000001s/0+1/10000µs urgent=0.000001s/0+1/10000µs downtime=0/0
G   12-15 08:30..12-15 08:30:00.000001 pd=12-15 eff=1 normal+urgent work_calendar
G cover [12-15 08:30..12-15 08:30:00.000001]`,
		},
		{
			name: "8 极值：3661 日视界每日 24h × 20000bp 合计不溢出；1bp 的全天有效量是 8.64s",
			run: func(t *testing.T) string {
				const first int32 = 18000
				f := newFixture(first, first+maxHorizonDays-1)
				allDay := f.set(period(0, 0, 0, 0))
				for d := first; d < first+maxHorizonDays; d++ {
					f.global(d, workday(allDay).asHoliday().withEff(maxEffBp))
				}
				c := f.admit(t)
				p := c.Project(global, dayStart(first+1), dayStart(first+maxHorizonDays))
				var total Capacity
				full := 0
				for _, d := range p.Days {
					if d.Known && d.PieceCount == 1 && d.Capacity.AvailableUs == dayUs {
						full++
					}
					total.AvailableUs += d.Capacity.AvailableUs
					total.EffectiveScaled += d.Capacity.EffectiveScaled
				}
				small := newFixture(dec13, dec15)
				small.global(dec14, workday(small.set(period(0, 0, 0, 0))).withEff(minEffBp))
				lines := []string{fmt.Sprintf("days=%d full=%d avail=%d scaled=%d", len(p.Days), full, total.AvailableUs, total.EffectiveScaled)}
				return strings.Join(lines, "\n") + "\n" + runScript(t, small, func(s *script) {
					s.project("G", global, dayStart(dec14), dayStart(dec15))
				})
			},
			want: `
days=3660 full=3660 avail=316224000000000 scaled=6324480000000000000
G 12-14 12-14 00:00..12-15 00:00 known avail=24h/8.640000s normal=24h/8.640000s urgent=24h/8.640000s downtime=0/0
G   12-14 00:00..12-15 00:00 pd=12-14 eff=1 normal+urgent work_calendar
G cover [12-14 00:00..12-15 00:00]`,
		},
		{
			name: "13 Invalid 日的尾段：急件专用与两类都关的尾段照样有主人、进班段与覆盖；停用资源的尾段只进覆盖；覆盖只到尾段终点",
			run: func(t *testing.T) string {
				f := newFixture(dec12, dec16)
				night := f.set(period(22, 0, 6, 0))
				urgent := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
				closed := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
				inactive := f.operator(wire.CalResourceInactive, wire.CalShiftInvalid, 0)
				f.personal(urgent.Idx, dec13, rowSpec{urgent: true, eff: FullEffBp, set: night})
				f.personal(closed.Idx, dec13, rowSpec{holiday: true, eff: FullEffBp, set: night})
				f.personal(inactive.Idx, dec13, workday(night))
				return runScript(t, f, func(s *script) {
					u := s.project("U", urgent, dayStart(dec14), dayStart(dec15))
					s.owner("U", urgent, at(dec14, 3, 0))
					s.allows("U", urgent, false, at(dec14, 3, 0))
					s.allows("U", urgent, true, at(dec14, 3, 0))
					s.owner("U", urgent, at(dec14, 6, 0))
					s.cover("U", u, at(dec14, 1, 0), at(dec14, 6, 0))
					s.cover("U", u, at(dec14, 5, 0), at(dec14, 6, 0)+1)
					s.cover("U", u, at(dec14, 6, 0), at(dec14, 7, 0))
					s.meets("U", u, at(dec14, 6, 0)-1)
					s.meets("U", u, at(dec14, 6, 0))
					s.project("X", closed, dayStart(dec14), dayStart(dec15))
					s.owner("X", closed, at(dec14, 3, 0))
					s.project("I", inactive, dayStart(dec14), dayStart(dec15))
					s.owner("I", inactive, at(dec14, 3, 0))
				})
			},
			want: `
U 12-14 12-14 00:00..12-15 00:00 unknown
U   12-14 00:00..12-14 06:00 pd=12-13 eff=10000 urgent personal_calendar
U cover [12-14 00:00..12-14 06:00]
U owner @12-14 03:00 = pd=12-13 urgent
U allows normal @12-14 03:00 = no
U allows urgent @12-14 03:00 = yes
U owner @12-14 06:00 = none
U covers 12-14 01:00..12-14 06:00 = yes meets = yes
U covers 12-14 05:00..12-14 06:00:00.000001 = no meets = yes
U covers 12-14 06:00..12-14 07:00 = no meets = no
U meets @12-14 05:59:59.999999 = yes
U meets @12-14 06:00 = no
X 12-14 12-14 00:00..12-15 00:00 unknown
X   12-14 00:00..12-14 06:00 pd=12-13 eff=10000 none personal_calendar
X cover [12-14 00:00..12-14 06:00]
X owner @12-14 03:00 = pd=12-13 none
I 12-14 12-14 00:00..12-15 00:00 unknown
I cover [12-14 00:00..12-14 06:00]
I owner @12-14 03:00 = pd=12-13 normal+urgent`,
		},
		{
			name: "10 视界边界：可查询自然日是 FirstDay+1..LastDay，点窗口不能落在末日之后的零点",
			run: func(t *testing.T) string {
				c := newFixture(dec13, dec15).admit(t)
				var lines []string
				for _, w := range []struct {
					label      string
					start, end int64
				}{
					{"首个可查询零点的点窗口", dayStart(dec14), dayStart(dec14)},
					{"早 1µs", dayStart(dec14) - 1, dayStart(dec14)},
					{"整段可查询日", dayStart(dec14), dayStart(dec16)},
					{"晚 1µs", dayStart(dec14), dayStart(dec16) + 1},
					{"末日之后零点的点窗口", dayStart(dec16), dayStart(dec16)},
					{"末日最后 1µs", dayStart(dec16) - 1, dayStart(dec16)},
				} {
					lines = append(lines, fmt.Sprintf("covers %s = %s", w.label, yesNo(c.Covers(w.start, w.end))))
				}
				return strings.Join(lines, "\n")
			},
			want: `
covers 首个可查询零点的点窗口 = yes
covers 早 1µs = no
covers 整段可查询日 = yes
covers 晚 1µs = no
covers 末日之后零点的点窗口 = no
covers 末日最后 1µs = yes`,
		},
		{
			name: "11 停机只影响机台投影：首尾相接的停机合并，停用机台保留停机两项，缺失机台未知，日策略与排产许可不变",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec15)
				m0 := f.machine(wire.CalResourceActive)
				m1 := f.machine(wire.CalResourceInactive)
				m2 := f.machine(wire.CalResourceMissing)
				for _, m := range []Subject{m0, m1} {
					f.downtime(m, at(dec14, 9, 0), at(dec14, 10, 0))
					f.downtime(m, at(dec14, 10, 0), at(dec14, 10, 30))
					f.downtime(m, at(dec14, 17, 0), at(dec14, 19, 0))
				}
				return runScript(t, f, func(s *script) {
					s.project("M0", m0, dayStart(dec14), dayStart(dec15))
					s.project("M1", m1, dayStart(dec14), dayStart(dec15))
					s.project("M2", m2, dayStart(dec14), dayStart(dec15))
					s.allows("M0", m0, false, at(dec14, 9, 30))
					s.day("M0", m0, dec14)
					s.owned("M0", m0, dec14)
				})
			},
			want: `
M0 12-14 12-14 00:00..12-15 00:00 known avail=5h20m/5h20m normal=5h20m/5h20m urgent=5h20m/5h20m downtime=3h30m/2h
M0   12-14 08:30..12-14 09:00 pd=12-14 eff=10000 normal+urgent domain_default
M0   12-14 10:30..12-14 11:50 pd=12-14 eff=10000 normal+urgent domain_default
M0   12-14 13:30..12-14 17:00 pd=12-14 eff=10000 normal+urgent domain_default
M0   downtime 12-14 09:00..12-14 10:30
M0   downtime 12-14 17:00..12-14 19:00
M0 cover [12-14 00:00..12-15 00:00]
M1 12-14 12-14 00:00..12-15 00:00 known avail=0/0 normal=0/0 urgent=0/0 downtime=3h30m/2h
M1   downtime 12-14 09:00..12-14 10:30
M1   downtime 12-14 17:00..12-14 19:00
M1 cover [12-14 00:00..12-15 00:00]
M2 12-14 12-14 00:00..12-15 00:00 unknown
M2 cover []
M0 allows normal @12-14 09:30 = yes
M0 day 12-14 working workday 440m eff=10000 normal+urgent set=0 windows=[12-14 08:30..12-14 11:50, 12-14 13:30..12-14 17:30]
M0 owned 12-14 = 7h20m`,
		},
		{
			name: "11 停机并集读出：乱序、包含、相交与首尾相接的停机行合并成升序互不相接的段，没有停机行的机台为空",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec15)
				m0 := f.machine(wire.CalResourceActive)
				m1 := f.machine(wire.CalResourceInactive)
				f.downtime(m0, at(dec14, 17, 0), at(dec14, 19, 0))
				f.downtime(m0, at(dec14, 9, 0), at(dec14, 10, 0))
				f.downtime(m0, at(dec14, 21, 0), at(dec14, 21, 30))
				f.downtime(m0, at(dec14, 9, 30), at(dec14, 9, 45))
				f.downtime(m0, at(dec14, 10, 0), at(dec14, 10, 30))
				f.downtime(m0, at(dec14, 18, 0), at(dec14, 20, 0))
				f.downtime(m0, at(dec14, 20, 0)+1, at(dec14, 20, 30))
				c := f.admit(t)
				return fmt.Sprintf("M0 downtimes %s\nM1 downtimes %s", spansText(c.Downtimes(m0.Idx)), spansText(c.Downtimes(m1.Idx)))
			},
			want: `
M0 downtimes [12-14 09:00..12-14 10:30, 12-14 17:00..12-14 20:00, 12-14 20:00:00.000001..12-14 20:30, 12-14 21:00..12-14 21:30]
M1 downtimes []`,
		},
		{
			name: "12 三套口径：单日配置 8h、按策略日归属 6h（次日夺走 2h）、自然日裁剪 2h 与 12h",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec16)
				f.global(dec14, workday(f.set(period(22, 0, 6, 0))))
				f.global(dec15, workday(f.set(period(4, 0, 12, 0))))
				return runScript(t, f, func(s *script) {
					s.day("G", global, dec14)
					s.owned("G", global, dec14)
					s.owned("G", global, dec15)
					s.project("G", global, dayStart(dec14), dayStart(dec16))
				})
			},
			want: `
G day 12-14 working workday 480m eff=10000 normal+urgent set=1 windows=[12-14 22:00..12-15 06:00]
G owned 12-14 = 6h
G owned 12-15 = 8h
G 12-14 12-14 00:00..12-15 00:00 known avail=2h/2h normal=2h/2h urgent=2h/2h downtime=0/0
G   12-14 22:00..12-15 00:00 pd=12-14 eff=10000 normal+urgent work_calendar
G 12-15 12-15 00:00..12-16 00:00 known avail=12h/12h normal=12h/12h urgent=12h/12h downtime=0/0
G   12-15 00:00..12-15 04:00 pd=12-14 eff=10000 normal+urgent work_calendar
G   12-15 04:00..12-15 12:00 pd=12-15 eff=10000 normal+urgent work_calendar
G cover [12-14 00:00..12-16 00:00]`,
		},
		{
			name: "日历未读：全部主体日未知但照算术切自然日；目录计数照旧，机台与人员状态 Missing、全局恒在场",
			run: func(t *testing.T) string {
				c, rejection, ok := Admit(Tables{
					Unread:        true,
					MachineCount:  2,
					OperatorCount: 1,
					Machines:      []wire.CalMachineRow{{State: wire.CalResourceMissing}, {State: wire.CalResourceMissing}},
					Operators:     []wire.CalOperatorRow{{State: wire.CalResourceMissing, MaxMachines: 0}},
				})
				if !ok {
					t.Fatalf("未读上下文被拒：%s", renderRejection(rejection))
				}
				s := &script{t: t, c: c}
				s.project("G", global, at(dec14, 20, 0), dayStart(dec16))
				s.project("O", Subject{Kind: wire.CalSubjectOperator}, dayStart(dec14), dayStart(dec14))
				s.lines = append(s.lines,
					fmt.Sprintf("unread=%s machine1=%s machine2=%s", yesNo(c.Unread()),
						yesNo(c.ValidSubject(wire.CalSubjectMachine, 1)), yesNo(c.ValidSubject(wire.CalSubjectMachine, 2))),
					fmt.Sprintf("state machine0=%d operator0=%d global=%d", c.State(Subject{Kind: wire.CalSubjectMachine}),
						c.State(Subject{Kind: wire.CalSubjectOperator}), c.State(global)))
				return strings.Join(s.lines, "\n")
			},
			want: `
G 12-14 12-14 20:00..12-15 00:00 unknown
G 12-15 12-15 00:00..12-16 00:00 unknown
G cover []
O 12-14 12-14 00:00..12-14 00:00 unknown
O cover []
unread=yes machine1=yes machine2=no
state machine0=0 operator0=0 global=1`,
		},
		{
			name: "主体目录与状态：全局下标只能是 0；机台、人员下标在计数内；越界的主体种类不合法",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec15)
				f.machine(wire.CalResourceActive)
				f.machine(wire.CalResourceInactive)
				f.operator(wire.CalResourceInactive, wire.CalShiftNone, 0)
				c := f.admit(t)
				var lines []string
				for _, q := range []struct {
					kind wire.CalSubjectKind
					idx  uint32
				}{
					{wire.CalSubjectGlobal, 0}, {wire.CalSubjectGlobal, 1}, {wire.CalSubjectMachine, 1}, {wire.CalSubjectMachine, 2},
					{wire.CalSubjectOperator, 0}, {wire.CalSubjectOperator, 1}, {wire.CalSubjectOperator + 1, 0},
				} {
					line := fmt.Sprintf("subject kind=%d idx=%d valid=%s", q.kind, q.idx, yesNo(c.ValidSubject(q.kind, q.idx)))
					if c.ValidSubject(q.kind, q.idx) {
						line += fmt.Sprintf(" state=%d", c.State(Subject{Kind: q.kind, Idx: q.idx}))
					}
					lines = append(lines, line)
				}
				return strings.Join(lines, "\n")
			},
			want: `
subject kind=0 idx=0 valid=yes state=1
subject kind=0 idx=1 valid=no
subject kind=1 idx=1 valid=yes state=2
subject kind=1 idx=2 valid=no
subject kind=2 idx=0 valid=yes state=2
subject kind=2 idx=1 valid=no
subject kind=3 idx=0 valid=no`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			expectText(t, tc.name, tc.run(t), tc.want)
		})
	}
}
