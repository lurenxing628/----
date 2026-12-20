package slot

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

var weekdayNames = [...]string{"周一", "周二", "周三", "周四", "周五", "周六", "周日"}

func clockText(us int64) string {
	day := calendar.DayOf(us)
	rest := us - int64(day)*dayUs
	return fmt.Sprintf("%s %02d:%02d", weekdayNames[day-monday], rest/hourUs, rest%hourUs/minuteUs)
}

func durationText(us int64) string {
	if us%hourUs == 0 {
		return fmt.Sprintf("%dh", us/hourUs)
	}
	return fmt.Sprintf("%dm", us/minuteUs)
}

var outcomeNames = [...]string{Placed: "放下", DeadlineExceeded: "越截止", CalendarExhausted: "日历耗尽"}

// goldenCase 是一行放置：人员、设备、放行与工时，可选截止、早停界、急件与两侧时间线上的占用。
type goldenCase struct {
	operator, machine       model.ResourceID
	release, work           int64
	finishBy, bound         int64 // 0 表示没有
	urgent                  bool
	machineOcc, operatorOcc []calendar.Span
}

func (c goldenCase) line(env *model.CardEnv) string {
	p := Probe{Machine: c.machine, Operator: c.operator, Urgent: c.urgent, WorkUs: c.work, ReleaseUs: c.release}
	head := fmt.Sprintf("人%d 机%d @%s 工时%s", c.operator-o0, c.machine, clockText(c.release), durationText(c.work))
	if c.finishBy != 0 {
		p.HasFinishBy, p.FinishByUs = true, c.finishBy
		head += " 截止" + clockText(c.finishBy)
	}
	var bound Bound
	if c.bound != 0 {
		bound = Bound{Active: true, EndUs: c.bound}
		head += " 早停界" + clockText(c.bound)
	}
	if c.urgent {
		head += " 急件"
	}
	for _, g := range c.machineOcc {
		head += " 机占" + clockText(g.StartUs) + "~" + clockText(g.EndUs)
	}
	for _, g := range c.operatorOcc {
		head += " 人占" + clockText(g.StartUs) + "~" + clockText(g.EndUs)
	}
	machine, operator := timelineOf(c.machineOcc), timelineOf(c.operatorOcc)
	s, aborted, _ := Place(env, p, bound, p.ReleaseUs, &machine, &operator)
	if aborted {
		return head + " = 放弃"
	}
	result := outcomeNames[s.Outcome]
	if s.EndProven {
		result += fmt.Sprintf(" %s..%s", clockText(s.StartUs), clockText(s.EndUs))
	}
	return head + " = " + result
}

func span(startUs, endUs int64) calendar.Span { return calendar.Span{StartUs: startUs, EndUs: endUs} }

// TestGoldenPlace：可读黄金表。人员 0 是默认 08:00–16:00；人员 1 周二按 08–12、13–17 两段且效率 50%，周三只许急件；人员 2 上
// 夜班 20:00–次日 04:00。机台 0 停机周一 10–11、周二 14:00 到周三 09:30（两行首尾相接，按并集避让）；机台 1 停机周一 22:00
// 到周二 01:00。
func TestGoldenPlace(t *testing.T) {
	env := slotEnv(t)
	half := 30 * minuteUs
	cases := []goldenCase{
		{operator: o0, machine: m1, release: at(monday, 8), work: 2 * hourUs},
		// 首尾相接不冲突；冲突时避让到停机终点。
		{operator: o0, machine: m0, release: at(monday, 8), work: 2 * hourUs},
		{operator: o0, machine: m0, release: at(monday, 8), work: 3 * hourUs},
		// 零工时是点事件，落在停机与占用里也不避让。
		{operator: o0, machine: m0, release: at(monday, 10) + half, work: 0, machineOcc: []calendar.Span{span(at(monday, 10), at(monday, 12))}},
		// 两侧时间线：占用在尝试开工前结束、在尝试完工时开始都不冲突；重叠的占用避让到最晚终点。
		{operator: o0, machine: m1, release: at(monday, 10), work: hourUs,
			machineOcc: []calendar.Span{span(at(monday, 9), at(monday, 10)), span(at(monday, 11), at(monday, 12))}},
		{operator: o0, machine: m1, release: at(monday, 8), work: 2 * hourUs,
			machineOcc: []calendar.Span{span(at(monday, 9), at(monday, 10))}, operatorOcc: []calendar.Span{span(at(monday, 8), at(monday, 13))}},
		// 停机并集：避让到周三 09:30，而不是第一行停机的终点 09:00。
		{operator: o0, machine: m0, release: at(monday+1, 12), work: 3 * hourUs},
		// 截止：视界内推得出且无冲突是已证越截止；尝试与停机冲突时是未证；推不完是未证；完工恰在闭截止上不越截止。
		{operator: o0, machine: m1, release: at(monday+1, 8), work: 10 * hourUs, finishBy: at(monday+1, 16)},
		{operator: o0, machine: m1, release: at(monday, 8), work: 10 * hourUs, finishBy: at(monday, 16)},
		{operator: o0, machine: m0, release: at(monday, 9), work: 2 * hourUs, finishBy: at(monday, 10) + half},
		{operator: o0, machine: m1, release: at(monday+4, 8), work: 20 * hourUs, finishBy: at(monday+4, 12)},
		{operator: o0, machine: m1, release: at(monday+4, 8), work: 20 * hourUs},
		{operator: o0, machine: m1, release: at(monday, 8), work: 8 * hourUs, finishBy: at(monday, 16)},
		// 早停界：避让后的尝试开工恰在界上不放弃，晚于它即放弃。
		{operator: o0, machine: m0, release: at(monday, 8), work: 3 * hourUs, bound: at(monday, 11)},
		{operator: o0, machine: m0, release: at(monday, 8), work: 3 * hourUs, bound: at(monday, 10)},
		// 效率 50% 与分段时段；周三只许急件。
		{operator: o1, machine: m1, release: at(monday+1, 8), work: 3 * hourUs},
		{operator: o1, machine: m1, release: at(monday+2, 8), work: hourUs},
		{operator: o1, machine: m1, release: at(monday+2, 8), work: hourUs, urgent: true},
		// 夜班跨零点：停机前首尾相接放下；冲突时避让到周二 01:00，落在周一夜班的跨夜段里。
		{operator: o2, machine: m1, release: at(monday, 8), work: 2 * hourUs},
		{operator: o2, machine: m1, release: at(monday, 8), work: 3 * hourUs},
	}
	var lines []string
	for _, c := range cases {
		lines = append(lines, c.line(&env))
	}
	got := strings.Join(lines, "\n")
	want := strings.TrimSpace(`
人0 机1 @周一 08:00 工时2h = 放下 周一 08:00..周一 10:00
人0 机0 @周一 08:00 工时2h = 放下 周一 08:00..周一 10:00
人0 机0 @周一 08:00 工时3h = 放下 周一 11:00..周一 14:00
人0 机0 @周一 10:30 工时0h 机占周一 10:00~周一 12:00 = 放下 周一 10:30..周一 10:30
人0 机1 @周一 10:00 工时1h 机占周一 09:00~周一 10:00 机占周一 11:00~周一 12:00 = 放下 周一 10:00..周一 11:00
人0 机1 @周一 08:00 工时2h 机占周一 09:00~周一 10:00 人占周一 08:00~周一 13:00 = 放下 周一 13:00..周一 15:00
人0 机0 @周二 12:00 工时3h = 放下 周三 09:30..周三 12:30
人0 机1 @周二 08:00 工时10h 截止周二 16:00 = 越截止 周二 08:00..周三 10:00
人0 机1 @周一 08:00 工时10h 截止周一 16:00 = 越截止
人0 机0 @周一 09:00 工时2h 截止周一 10:30 = 越截止
人0 机1 @周五 08:00 工时20h 截止周五 12:00 = 越截止
人0 机1 @周五 08:00 工时20h = 日历耗尽
人0 机1 @周一 08:00 工时8h 截止周一 16:00 = 放下 周一 08:00..周一 16:00
人0 机0 @周一 08:00 工时3h 早停界周一 11:00 = 放下 周一 11:00..周一 14:00
人0 机0 @周一 08:00 工时3h 早停界周一 10:00 = 放弃
人1 机1 @周二 08:00 工时3h = 放下 周二 08:00..周二 15:00
人1 机1 @周三 08:00 工时1h = 放下 周四 08:00..周四 09:00
人1 机1 @周三 08:00 工时1h 急件 = 放下 周三 08:00..周三 09:00
人2 机1 @周一 08:00 工时2h = 放下 周一 20:00..周一 22:00
人2 机1 @周一 08:00 工时3h = 放下 周二 01:00..周二 04:00
`)
	if got != want {
		t.Fatalf("黄金表不符：\n%s\n应为：\n%s", got, want)
	}
}

func TestLastBlockers(t *testing.T) {
	env := slotEnv(t)
	var m, p Timeline
	m.Init(1)
	p.Init(1)
	atHour := func(h int64) int64 { return at(monday, h) }
	m.Occupy(atHour(8), atHour(9), 0)
	p.Occupy(atHour(9), atHour(10), 1)
	oneBlocker := func(op int32) BlockerSet {
		if op < 0 {
			return BlockerSet{}
		}
		var s BlockerSet
		s.Ops[0], s.N = op, 1
		return s
	}
	check := func(machine model.ResourceID, work, start int64, wantM, wantP int32) {
		t.Helper()
		probe := Probe{Machine: machine, Operator: o0, ReleaseUs: atHour(8), WorkUs: work}
		s, bm, bp := PlaceWithBlockers(&env, probe, &m, &p)
		if s.Outcome != Placed || s.StartUs != atHour(start) || bm != wantM || bp != oneBlocker(wantP) {
			t.Fatalf("期望 %d 时开工、阻塞 (%d,%+v)，实际 %+v (%d,%+v)", start, wantM, oneBlocker(wantP), s, bm, bp)
		}
	}
	check(m1, 0, 8, -1, -1)
	check(m1, hourUs, 10, -1, 1)
	check(m0, hourUs, 11, -1, -1)
	m.Occupy(atHour(9), atHour(10), 2)
	check(m1, hourUs, 10, 2, 1)

	checkHop := func(name string, probe Probe, mSegs, pSegs []struct {
		s, e  int64
		owner int32
	}, wantOutcome Outcome, wantStart int64, wantM, wantP int32) {
		t.Helper()
		var mt, pt Timeline
		mt.Init(1)
		pt.Init(1)
		for _, g := range mSegs {
			mt.Occupy(g.s, g.e, g.owner)
		}
		for _, g := range pSegs {
			pt.Occupy(g.s, g.e, g.owner)
		}
		s, bm, bp := PlaceWithBlockers(&env, probe, &mt, &pt)
		if s.Outcome != wantOutcome || (wantOutcome == Placed && s.StartUs != wantStart) || bm != wantM || bp != oneBlocker(wantP) {
			t.Fatalf("%s：期望结局 %v 开工 %d 阻塞 (%d,%+v)，实际 %+v (%d,%+v)", name, wantOutcome, wantStart, wantM, oneBlocker(wantP), s, bm, bp)
		}
	}
	type seg = struct {
		s, e  int64
		owner int32
	}
	// 同跳双命中：oTo > mTo，阻塞仅归属人员。
	checkHop("same_hop_o_gt_m",
		Probe{Machine: m1, Operator: o0, ReleaseUs: atHour(8), WorkUs: 2 * hourUs},
		[]seg{{atHour(8), atHour(9), 10}},
		[]seg{{atHour(9), atHour(10), 20}},
		Placed, atHour(10), -1, 20)
	// 同跳双命中：mTo > oTo，阻塞仅归属设备。
	checkHop("same_hop_m_gt_o",
		Probe{Machine: m1, Operator: o0, ReleaseUs: atHour(8), WorkUs: 2 * hourUs},
		[]seg{{atHour(9), atHour(10), 11}},
		[]seg{{atHour(8), atHour(9), 21}},
		Placed, atHour(10), 11, -1)
	// 同跳三命中：停机终点晚于设备与人员占用，归为 (-1,-1)。
	checkHop("same_hop_dt_gt_both",
		Probe{Machine: m0, Operator: o0, ReleaseUs: atHour(8), WorkUs: 3 * hourUs},
		[]seg{{atHour(8), atHour(9), 12}},
		[]seg{{atHour(9), atHour(10), 22}},
		Placed, atHour(11), -1, -1)
	// 同跳人员占用与停机同终点：挪走人员工序仍被停机卡住，归为 (-1,-1)。
	checkHop("same_hop_dt_eq_o",
		Probe{Machine: m0, Operator: o0, ReleaseUs: atHour(9), WorkUs: 2 * hourUs},
		nil,
		[]seg{{atHour(9), atHour(11), 23}},
		Placed, atHour(11), -1, -1)
	// 先避让再越截止或日历耗尽时，非 Placed 统一返回 (-1,-1)。
	checkHop("non_placed_deadline_after_hop",
		Probe{Machine: m1, Operator: o0, ReleaseUs: atHour(8), WorkUs: 2 * hourUs, HasFinishBy: true, FinishByUs: atHour(10)},
		[]seg{{atHour(8), atHour(9), 14}},
		nil,
		DeadlineExceeded, 0, -1, -1)
	fri := monday + 4
	checkHop("non_placed_exhausted_after_hop",
		Probe{Machine: m1, Operator: o0, ReleaseUs: at(fri, 8), WorkUs: 8 * hourUs},
		[]seg{{at(fri, 8), at(fri, 9), 15}},
		nil,
		CalendarExhausted, 0, -1, -1)
}

// 同一避让跨纪元平移后，归属不变，开工同量平移（覆盖正/负时间戳下的设备、人员与停机避让）。
func TestBlockerTimeTranslation(t *testing.T) {
	base := slotEnv(t)
	req := *base.Request()
	req.CalFirstDay -= 7
	req.WindowStartUs -= 7 * dayUs
	req.Downtimes = append(append([]wire.DowntimeInputRow(nil), req.Downtimes...),
		wire.DowntimeInputRow{MachineIdx: 0, StartUs: at(monday-7, 10), EndUs: at(monday-7, 11), RowID: 100})
	frame, rejection, ok := model.AdmitFrame(&req)
	if !ok {
		t.Fatalf("跨纪元日历被拒：%+v", rejection)
	}
	env := frame.Card(model.CardSpec{})
	r := splitMix{state: 38}
	for range 32 {
		wait := 1 + r.below(4*hourUs)
		extra := 1 + r.below(hourUs)
		for _, day := range []int32{monday, monday - 7} {
			start := at(day, 8)
			if (day == monday-7) != (start < 0) {
				t.Fatalf("期望跨纪元测试日 %d 使用负时间戳，实际 %d", day, start)
			}
			// 仅设备占用。
			var mOnly, pEmpty Timeline
			mOnly.Init(1)
			pEmpty.Init(1)
			mOnly.Occupy(start, start+wait, 0)
			probe := Probe{Machine: m1, Operator: o0, ReleaseUs: start, WorkUs: hourUs}
			s, bm, bp := PlaceWithBlockers(&env, probe, &mOnly, &pEmpty)
			if s.Outcome != Placed || s.StartUs != start+wait || bm != 0 || bp != (BlockerSet{}) {
				t.Fatalf("设备避让 放行 %d 等待 %d，实际 %+v，归属 (%d,%+v)", start, wait, s, bm, bp)
			}
			// 仅人员占用（覆盖负时间戳下 oTo >= cur）。
			var mEmpty, pOnly Timeline
			mEmpty.Init(1)
			pOnly.Init(1)
			pOnly.Occupy(start, start+wait, 1)
			s, bm, bp = PlaceWithBlockers(&env, probe, &mEmpty, &pOnly)
			var want1 BlockerSet
			want1.Ops[0], want1.N = 1, 1
			if s.Outcome != Placed || s.StartUs != start+wait || bm != -1 || bp != want1 {
				t.Fatalf("人员避让 放行 %d 等待 %d，实际 %+v，归属 (%d,%+v)", start, wait, s, bm, bp)
			}
			// 仅设备停机（覆盖负时间戳下 dtTo >= cur）。
			dtProbe := Probe{Machine: m0, Operator: o0, ReleaseUs: start, WorkUs: 3 * hourUs}
			dtEnd := at(day, 11)
			s, bm, bp = PlaceWithBlockers(&env, dtProbe, &mEmpty, &pEmpty)
			if s.Outcome != Placed || s.StartUs != dtEnd || bm != -1 || bp != (BlockerSet{}) {
				t.Fatalf("停机避让 放行 %d，实际 %+v，归属 (%d,%+v)", start, s, bm, bp)
			}
			// 人员占用与设备停机同终点（覆盖负时间戳下 dtTo == oTo）。
			var pEq Timeline
			pEq.Init(1)
			pEq.Occupy(at(day, 9), dtEnd, 2)
			s, bm, bp = PlaceWithBlockers(&env, dtProbe, &mEmpty, &pEq)
			if s.Outcome != Placed || s.StartUs != dtEnd || bm != -1 || bp != (BlockerSet{}) {
				t.Fatalf("人员与停机同终点 放行 %d，实际 %+v，归属 (%d,%+v)", start, s, bm, bp)
			}
			// 人员占用终点晚于设备停机终点（覆盖负时间戳下 oTo > dtTo）。
			var pAfter Timeline
			pAfter.Init(1)
			pAfter.Occupy(at(day, 9), dtEnd+extra, 3)
			s, bm, bp = PlaceWithBlockers(&env, dtProbe, &mEmpty, &pAfter)
			var want3 BlockerSet
			want3.Ops[0], want3.N = 3, 1
			if s.Outcome != Placed || s.StartUs != dtEnd+extra || bm != -1 || bp != want3 {
				t.Fatalf("人员晚于停机 放行 %d extra=%d，实际 %+v，归属 (%d,%+v)", start, extra, s, bm, bp)
			}
		}
	}
}
