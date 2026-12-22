package calendar

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// Forward 黄金表：按业务类别锁定推进口径。每行写“主体 优先级 @起点 work=工时 = 开工..完工”，推不出写 none。

func admitEval(t *testing.T, f *fixture) Calendar {
	t.Helper()
	c, rejection, ok := AdmitEval(f.tables())
	if !ok {
		t.Fatalf("评估准入被拒：%s", renderRejection(rejection))
	}
	return c
}

type forwardScript struct {
	c     Calendar
	lines []string
}

func (s *forwardScript) forward(label string, subject Subject, urgent bool, startUs, workUs int64) {
	priority := "normal"
	if urgent {
		priority = "urgent"
	}
	result := "none"
	if slot, end, ok := s.c.Forward(subject, urgent, startUs, workUs); ok {
		result = clock(slot) + ".." + clock(end)
	}
	s.lines = append(s.lines, fmt.Sprintf("%s %s @%s work=%s = %s", label, priority, clock(startUs), duration(workUs), result))
}

func runForward(t *testing.T, f *fixture, body func(s *forwardScript)) string {
	t.Helper()
	s := &forwardScript{c: admitEval(t, f)}
	body(s)
	return strings.Join(s.lines, "\n")
}

// quietFixture 是视界内只有 day 一日有班的日历：默认时段集为空（工作日与周末都没有窗口），day 是按 periods 上班的工作日。
func quietFixture(first, last, day int32, periods ...wire.CalPeriodRow) *fixture {
	f := newFixture(first, last)
	f.t.DefaultPeriodSet = f.set()
	f.global(day, workday(f.set(periods...)))
	return f
}

func TestGoldenForward(t *testing.T) {
	const us = int64(1)
	cases := []goldenCase{
		{
			name: "1 点事件与起点恰在段尾：班内原地不动，班外与段尾吸附到下一段起点；正工时跨午休、恰好止于段尾、多 1µs 进下一段",
			run: func(t *testing.T) string {
				return runForward(t, newFixture(dec13, dec16), func(s *forwardScript) {
					s.forward("G", global, false, at(dec14, 9, 0), 0)
					s.forward("G", global, false, at(dec14, 8, 30), 0)
					s.forward("G", global, false, at(dec14, 11, 50)-us, 0)
					s.forward("G", global, false, at(dec14, 11, 50), 0)
					s.forward("G", global, false, at(dec14, 12, 0), 0)
					s.forward("G", global, false, at(dec14, 17, 30), 0)
					s.forward("G", global, false, at(dec14, 11, 50), hourUs)
					s.forward("G", global, false, at(dec14, 11, 20), hourUs)
					s.forward("G", global, false, at(dec14, 8, 30), 200*minuteUs)
					s.forward("G", global, false, at(dec14, 8, 30), 200*minuteUs+us)
				})
			},
			want: `
G normal @12-14 09:00 work=0 = 12-14 09:00..12-14 09:00
G normal @12-14 08:30 work=0 = 12-14 08:30..12-14 08:30
G normal @12-14 11:49:59.999999 work=0 = 12-14 11:49:59.999999..12-14 11:49:59.999999
G normal @12-14 11:50 work=0 = 12-14 13:30..12-14 13:30
G normal @12-14 12:00 work=0 = 12-14 13:30..12-14 13:30
G normal @12-14 17:30 work=0 = 12-15 08:30..12-15 08:30
G normal @12-14 11:50 work=1h = 12-14 13:30..12-14 14:30
G normal @12-14 11:20 work=1h = 12-14 11:20..12-14 14:00
G normal @12-14 08:30 work=3h20m = 12-14 08:30..12-14 11:50
G normal @12-14 08:30 work=3h20m0.000001s = 12-14 08:30..12-14 13:30:00.000001`,
		},
		{
			name: "2 日历两端：起点早于 FirstDay+1 推不出（哪怕首日夜班跨过来）；首个可查询零点起吃首日夜班的尾段；恰好用完末段可推，多 1µs 推不出",
			run: func(t *testing.T) string {
				f := newFixture(dec14, dec16)
				f.global(dec14, workday(f.set(period(22, 0, 6, 0))))
				return runForward(t, f, func(s *forwardScript) {
					s.forward("G", global, false, at(dec14, 23, 0), 0)
					s.forward("G", global, false, dayStart(dec15)-us, hourUs)
					s.forward("G", global, false, dayStart(dec15), 0)
					s.forward("G", global, false, dayStart(dec15), hourUs)
					s.forward("G", global, false, at(dec15, 5, 30), hourUs)
					s.forward("G", global, false, at(dec16, 17, 0), 30*minuteUs)
					s.forward("G", global, false, at(dec16, 17, 0), 30*minuteUs+us)
					s.forward("G", global, false, at(dec16, 17, 30), 0)
				})
			},
			want: `
G normal @12-14 23:00 work=0 = none
G normal @12-14 23:59:59.999999 work=1h = none
G normal @12-15 00:00 work=0 = 12-15 00:00..12-15 00:00
G normal @12-15 00:00 work=1h = 12-15 00:00..12-15 01:00
G normal @12-15 05:30 work=1h = 12-15 05:30..12-15 09:00
G normal @12-16 17:00 work=30m = 12-16 17:00..12-16 17:30
G normal @12-16 17:00 work=30m0.000001s = none
G normal @12-16 17:30 work=0 = none`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			expectText(t, tc.name, tc.run(t), tc.want)
		})
	}
}

// TestLazyBucketsShareAcrossCopies：桶的班段与工作轴按（桶，优先级）首次查询时只展开一次，存进各副本共享的槽位：展开之前
// 取的副本直接复用，建好后推进 0 堆分配；没有班段的全休桶展开后同样对早先的副本可见。
func TestLazyBucketsShareAcrossCopies(t *testing.T) {
	f := newFixture(dec13, dec16)
	op := f.operator(wire.CalResourceActive, wire.CalShiftNone, 0)
	rest := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
	c := admitEval(t, f)
	early := c
	start := at(dec14, 11, 20)
	if slot, end, ok := c.Forward(op, false, start, hourUs); !ok || slot != start || end != at(dec14, 14, 0) {
		t.Fatalf("推进结果 %v %s..%s，want 12-14 11:20..12-14 14:00", ok, clock(slot), clock(end))
	}
	if n := testing.AllocsPerRun(20, func() {
		copied := early
		copied.Forward(op, false, start, hourUs)
	}); n != 0 {
		t.Errorf("建轴之前取的副本推进时分配 %v 次：工作轴没有在副本间共享", n)
	}
	if p := c.Project(rest, dayStart(dec14), dayStart(dec16)); len(p.Pieces) != 0 || len(p.Known) != 0 {
		t.Fatalf("失效班次人员的投影应没有班段与覆盖：%+v", p)
	}
	if !early.bucketOf(rest).built {
		t.Error("全休桶展开后，展开之前取的副本仍视其未展开：没有班段的桶会被反复展开")
	}
}
