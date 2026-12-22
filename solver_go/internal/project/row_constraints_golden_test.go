package project

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

var rcIssueNames = [...]string{
	wire.RcIssueCalendarUnavailable: "calendar_unavailable",
	wire.RcIssueMachineDowntime:     "machine_downtime",
	wire.RcIssueNotAuthorized:       "not_authorized",
	wire.RcIssueNotQualified:        "not_qualified",
	wire.RcIssueOutsideCalendar:     "outside_calendar",
	wire.RcIssueResourceInactive:    "resource_inactive",
	wire.RcIssueResourceMissing:     "resource_missing",
	wire.RcIssueWorkTypeMismatch:    "work_type_mismatch",
	wire.RcIssueWorkTypeUnknown:     "work_type_unknown",
}

func rcIssueText(rows []wire.RcIssueCountRow) string {
	var parts []string
	for _, r := range rows {
		parts = append(parts, fmt.Sprintf("%s=%d", rcIssueNames[r.Code], r.OperationCount))
	}
	return strings.Join(parts, " ")
}

// 行约束的基准帧。机台：m0 在用有能力（停机 occTestDay0 09:00-10:00）、m1 停用有能力、m2 在用无能力。
// 人员：o0 在用、技能已登记（w0、w1）；o1 停用；o2 班次绑定失效（全部日 Invalid）；o3 在用，occTestDay0 个人行只许急件。
// 工种：w0 可自制、w1 不可自制、w2 可自制但不在任何机台能力里。能力：(m0,w0) (m0,w1) (m1,w0)。
// 授权：o0-m0、o0-m1、o1-m0、o2-m0、o3-m0。窗口 [occTestDay0 00:00, occTestDay0+2 00:00)。
const (
	rcM0, rcM1, rcM2 = 0, 1, 2
	rcO0, rcO1, rcO2 = 0, 1, 2
	rcO3             = 3
	rcW0, rcW1, rcW2 = 0, 1, 2
	rcNone           = -1
)

func rcFrame() *occTestFrame {
	f := newOccTestFrame(wire.BitRowConstraints,
		[]wire.CalResourceState{wire.CalResourceActive, wire.CalResourceInactive, wire.CalResourceActive},
		[]wire.CalOperatorRow{
			occActiveOperator(),
			{State: wire.CalResourceInactive, MaxMachines: 1},
			{State: wire.CalResourceActive, Shift: wire.CalShiftInvalid, MaxMachines: 1},
			occActiveOperator(),
		})
	f.req.CalPersonalDays = []wire.CalPersonalDayRow{
		{OperatorIdx: rcO3, Day: occTestDay0, AllowUrgent: true, EffBp: 10000, PeriodSet: 0},
	}
	f.req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: rcM0, StartUs: occAt(0, 540), EndUs: occAt(0, 600), RowID: 1}}
	f.req.RcWindowIdx = f.window(occAt(0, 0), occAt(2, 0))
	f.req.RcWorkTypes = []wire.RcWorkTypeInputRow{{InternalAllowed: true}, {}, {InternalAllowed: true}}
	f.req.RcMachines = []wire.RcMachineInputRow{{HasCapability: true}, {HasCapability: true}, {}}
	f.req.RcMachineTypes = []wire.RcMachineTypeInputRow{{MachineIdx: rcM0, WorkTypeIdx: rcW0}, {MachineIdx: rcM0, WorkTypeIdx: rcW1}, {MachineIdx: rcM1, WorkTypeIdx: rcW0}}
	f.req.RcAuthorizations = []wire.RcAuthorizationInputRow{{OperatorIdx: rcO0, MachineIdx: rcM0}, {OperatorIdx: rcO0, MachineIdx: rcM1}, {OperatorIdx: rcO1, MachineIdx: rcM0}, {OperatorIdx: rcO2, MachineIdx: rcM0}, {OperatorIdx: rcO3, MachineIdx: rcM0}}
	f.req.RcOperators = []wire.RcOperatorInputRow{{SkillsDeclared: true}, {}, {}, {}}
	f.req.RcSkills = []wire.RcSkillInputRow{{OperatorIdx: rcO0, WorkTypeIdx: rcW0}, {OperatorIdx: rcO0, WorkTypeIdx: rcW1}}
	return f
}

// rcCase 是一条计划行：区间、资源（rcNone 表示没有）、工种（rcNone 表示没有）与两个标志。
type rcCase struct {
	name              string
	lo, hi            int64
	machine, operator int
	workType          int
	urgent, wip       bool
	want              string
}

func (f *occTestFrame) rcRow(c rcCase, op uint32) {
	a := f.arrangement(c.lo, c.hi, op, c.machine, c.operator)
	row := wire.RcRowInputRow{ArrangementIdx: a, PriorityUrgent: c.urgent, WipContinuation: c.wip}
	if c.workType >= 0 {
		row.HasWorkType, row.WorkTypeIdx = true, uint32(c.workType)
	}
	f.req.RcRows = append(f.req.RcRows, row)
}

// TestRowConstraintsGolden 逐条规则各用一行核对，成对给出边界两侧。
func TestRowConstraintsGolden(t *testing.T) {
	cases := []rcCase{
		{name: "合格正时长、与停机首尾相接", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "终点恰在班尾", lo: occAt(0, 700), hi: occAt(0, 720), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "与停机严格相交", lo: occAt(0, 480), hi: occAt(0, 541), machine: rcM0, operator: rcO0, workType: rcW0, want: "machine_downtime=1"},
		{name: "起点在班外", lo: occAt(0, 479), hi: occAt(0, 500), machine: rcM0, operator: rcO0, workType: rcW0, want: "outside_calendar=1"},
		{name: "人员停用", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO1, workType: rcW0, want: "outside_calendar=1 resource_inactive=1"},
		{name: "无机台", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcNone, operator: rcO0, workType: rcW0, want: "resource_missing=1 work_type_unknown=1"},
		{name: "续作尾段仍核资源与停机", lo: occAt(0, 500), hi: occAt(0, 550), machine: rcM0, operator: rcO1, workType: rcNone, wip: true, want: "machine_downtime=1 resource_inactive=1"},
	}
	for _, c := range cases {
		f := rcFrame()
		f.rcRow(c, 0)
		resp, verdict := f.run()
		if verdict != "ok" {
			t.Fatalf("%s: 被拒绝 %s", c.name, verdict)
		}
		if got := rcIssueText(resp.RcIssueCounts); got != c.want {
			t.Errorf("%s: 得到 %q，期望 %q", c.name, got, c.want)
		}
	}
}

// TestRowConstraintsUnreadCalendar 日历未读时每行只记日历不可用，不看资源、工种与班表。
func TestRowConstraintsUnreadCalendar(t *testing.T) {
	f := occUnreadFrame(wire.BitRowConstraints, 2, 1)
	f.req.RcWindowIdx = f.window(occAt(0, 0), occAt(1, 0))
	f.rcRow(rcCase{lo: occAt(0, 100), hi: occAt(0, 200), machine: rcNone, operator: rcNone, workType: rcNone}, 0)
	f.rcRow(rcCase{lo: occAt(0, 300), hi: occAt(0, 300), machine: 1, operator: 0, workType: rcNone, wip: true}, 1)
	f.rcRow(rcCase{lo: occAt(0, 300), hi: occAt(0, 400), machine: 0, operator: 0, workType: rcNone}, 1)
	resp, verdict := f.run()
	if verdict != "ok" {
		t.Fatalf("被拒绝 %s", verdict)
	}
	if got, want := rcIssueText(resp.RcIssueCounts), "calendar_unavailable=2"; got != want {
		t.Fatalf("得到 %q，期望 %q", got, want)
	}
}

// TestRowConstraintsNoRows 没有计划行时不出任何计数行。
func TestRowConstraintsNoRows(t *testing.T) {
	resp, verdict := rcFrame().run()
	if verdict != "ok" || len(resp.RcIssueCounts) != 0 {
		t.Fatalf("得到 %s %v", verdict, resp.RcIssueCounts)
	}
}
