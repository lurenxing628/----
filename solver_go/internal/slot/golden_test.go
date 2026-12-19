package slot

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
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
