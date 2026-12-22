package calendar

import (
	"fmt"
	"strings"
	"testing"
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
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			expectText(t, tc.name, tc.run(t), tc.want)
		})
	}
}
