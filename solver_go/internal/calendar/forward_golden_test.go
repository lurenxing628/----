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
		{
			name: "3 跨夜覆盖：前一日夜班尾段按其效率推到被次日窗口覆盖处，再按次日效率推进；恰好吃完尾段止于覆盖点",
			run: func(t *testing.T) string {
				f := newFixture(dec12, dec16)
				f.global(dec14, workday(f.set(period(20, 0, 6, 0))).withEff(8000))
				f.global(dec15, workday(f.set(period(5, 0, 13, 0))))
				return runForward(t, f, func(s *forwardScript) {
					s.forward("G", global, false, at(dec14, 22, 0), 7*hourUs)
					s.forward("G", global, false, at(dec15, 4, 0), hourUs)
					s.forward("G", global, false, at(dec14, 20, 0), 432*minuteUs)
					s.forward("G", global, false, at(dec14, 21, 0), us)
				})
			},
			want: `
G normal @12-14 22:00 work=7h = 12-14 22:00..12-15 06:24
G normal @12-15 04:00 work=1h = 12-15 04:00..12-15 05:12
G normal @12-14 20:00 work=7h12m = 12-14 20:00..12-15 05:00
G normal @12-14 21:00 work=0.000001s = 12-14 21:00..12-14 21:00:00.000002`,
		},
		{
			name: "4 非整除效率向上取整到微秒：7000bp 下 1µs 占 2µs、7µs 恰好 10µs；3000bp 下 1s 占 3.333334s；跨段时余量按终段效率取整",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec15)
				f.global(dec14, workday(0).withEff(7000))
				f.global(dec15, workday(0).withEff(3000))
				return runForward(t, f, func(s *forwardScript) {
					s.forward("G", global, false, at(dec14, 8, 30), us)
					s.forward("G", global, false, at(dec14, 8, 30), 7*us)
					s.forward("G", global, false, at(dec15, 8, 30), 1_000_000*us)
					s.forward("G", global, false, at(dec14, 17, 30)-us, us)
					s.forward("G", global, false, at(dec14, 17, 30)-us, 2*us)
				})
			},
			want: `
G normal @12-14 08:30 work=0.000001s = 12-14 08:30..12-14 08:30:00.000002
G normal @12-14 08:30 work=0.000007s = 12-14 08:30..12-14 08:30:00.000010
G normal @12-15 08:30 work=1s = 12-15 08:30..12-15 08:30:03.333334
G normal @12-14 17:29:59.999999 work=0.000001s = 12-14 17:29:59.999999..12-15 08:30:00.000001
G normal @12-14 17:29:59.999999 work=0.000002s = 12-14 17:29:59.999999..12-15 08:30:00.000005`,
		},
		{
			name: "5 加急与普通按段许可各推各的：普通专用日急件跳过，急件专用日普通跳过",
			run: func(t *testing.T) string {
				f := newFixture(dec13, dec16)
				f.global(dec14, workday(0).normalOnly())
				f.global(dec15, rowSpec{urgent: true, eff: FullEffBp, set: 0})
				return runForward(t, f, func(s *forwardScript) {
					s.forward("G", global, false, at(dec14, 9, 0), hourUs)
					s.forward("G", global, true, at(dec14, 9, 0), hourUs)
					s.forward("G", global, true, at(dec14, 9, 0), 0)
					s.forward("G", global, false, at(dec15, 9, 0), 0)
					s.forward("G", global, true, at(dec15, 9, 0), 0)
				})
			},
			want: `
G normal @12-14 09:00 work=1h = 12-14 09:00..12-14 10:00
G urgent @12-14 09:00 work=1h = 12-15 08:30..12-15 09:30
G urgent @12-14 09:00 work=0 = 12-15 08:30..12-15 08:30
G normal @12-15 09:00 work=0 = 12-16 08:30..12-16 08:30
G urgent @12-15 09:00 work=0 = 12-15 09:00..12-15 09:00`,
		},
		{
			name: "6 主体按桶取班段，不看资源状态：停用人员照常按班次推；失效班次只在个人日历覆盖日放出，个人夜班跨进 Invalid 日的尾段照样可推；缺失人员按其班次绑定（未绑落全局）",
			run: func(t *testing.T) string {
				f := newFixture(dec12, dec16)
				inactive := f.operator(wire.CalResourceInactive, wire.CalShiftProfile, f.profile(dec14, f.set(period(22, 0, 2, 0))))
				invalid := f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
				missing := f.operator(wire.CalResourceMissing, wire.CalShiftNone, 0)
				f.personal(invalid.Idx, dec13, workday(f.set(period(22, 0, 6, 0))))
				f.personal(invalid.Idx, dec15, workday(f.set(period(8, 0, 12, 0))))
				return runForward(t, f, func(s *forwardScript) {
					s.forward("I", inactive, false, at(dec14, 23, 0), 2*hourUs)
					s.forward("V", invalid, false, dayStart(dec14), hourUs)
					s.forward("V", invalid, false, at(dec14, 5, 0), 2*hourUs)
					s.forward("V", invalid, false, at(dec14, 7, 0), 0)
					s.forward("V", invalid, false, at(dec15, 11, 30), hourUs)
					s.forward("M", missing, false, at(dec14, 9, 0), hourUs)
				})
			},
			want: `
I normal @12-14 23:00 work=2h = 12-14 23:00..12-15 01:00
V normal @12-14 00:00 work=1h = 12-14 00:00..12-14 01:00
V normal @12-14 05:00 work=2h = 12-14 05:00..12-15 09:00
V normal @12-14 07:00 work=0 = 12-15 08:00..12-15 08:00
V normal @12-15 11:30 work=1h = none
M normal @12-14 09:00 work=1h = 12-14 09:00..12-14 10:00`,
		},
		{
			name: "7 3660 日视界：搜索到起点所在自然日起第 3660 个自然日的零点为止；跨出视界的夜班只用到零点，恰好用完可推、多 1µs 推不出，起点晚一日就够",
			run: func(t *testing.T) string {
				start := dec10 + 1
				edge := start + maxCalendarDates - 1
				f := quietFixture(dec10, edge+3, edge, period(23, 0, 1, 0))
				return runForward(t, f, func(s *forwardScript) {
					s.forward("G", global, false, dayStart(start), hourUs)
					s.forward("G", global, false, dayStart(start), hourUs+us)
					s.forward("G", global, false, dayStart(start+1)-us, hourUs+us)
					s.forward("G", global, false, dayStart(start+1), hourUs+us)
				})
			},
			want: `
G normal @12-11 00:00 work=1h = 2036-12-17 23:00..2036-12-18 00:00
G normal @12-11 00:00 work=1h0.000001s = none
G normal @12-11 23:59:59.999999 work=1h0.000001s = none
G normal @12-12 00:00 work=1h0.000001s = 2036-12-17 23:00..2036-12-18 00:00:00.000001`,
		},
		{
			name: "8 3660 日视界与点事件：恰在视界零点起的班段不可达，起点晚一日可达；同日更晚的起点不延长视界",
			run: func(t *testing.T) string {
				start := dec10 + 1
				edge := start + maxCalendarDates
				f := quietFixture(dec10, edge+2, edge, period(0, 0, 1, 0))
				return runForward(t, f, func(s *forwardScript) {
					s.forward("G", global, false, dayStart(start), 0)
					s.forward("G", global, false, dayStart(start), us)
					s.forward("G", global, false, dayStart(start+1)-us, 0)
					s.forward("G", global, false, dayStart(start+1), 0)
					s.forward("G", global, false, dayStart(start+1), hourUs)
				})
			},
			want: `
G normal @12-11 00:00 work=0 = none
G normal @12-11 00:00 work=0.000001s = none
G normal @12-11 23:59:59.999999 work=0 = none
G normal @12-12 00:00 work=0 = 2036-12-18 00:00..2036-12-18 00:00
G normal @12-12 00:00 work=1h = 2036-12-18 00:00..2036-12-18 01:00`,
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
