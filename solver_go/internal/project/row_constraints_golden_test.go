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
		{name: "与停机严格相交", lo: occAt(0, 480), hi: occAt(0, 541), machine: rcM0, operator: rcO0, workType: rcW0, want: "machine_downtime=1"},
		{name: "起点在班外", lo: occAt(0, 479), hi: occAt(0, 500), machine: rcM0, operator: rcO0, workType: rcW0, want: "outside_calendar=1"},
		{name: "起点恰在班首", lo: occAt(0, 480), hi: occAt(0, 500), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "终点恰在班尾", lo: occAt(0, 700), hi: occAt(0, 720), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "终点越过班尾", lo: occAt(0, 700), hi: occAt(0, 721), machine: rcM0, operator: rcO0, workType: rcW0, want: "outside_calendar=1"},
		{name: "中段跨午休只看两端", lo: occAt(0, 700), hi: occAt(0, 800), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "起点裁到窗口不核", lo: occAt(-1, 100), hi: occAt(0, 500), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "终点裁到窗口不核", lo: occAt(1, 1000), hi: occAt(2, 100), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "终点恰在窗口末仍核", lo: occAt(1, 1000), hi: occAt(2, 0), machine: rcM0, operator: rcO0, workType: rcW0, want: "outside_calendar=1"},
		{name: "点事件在班内且落在停机里", lo: occAt(0, 560), hi: occAt(0, 560), machine: rcM0, operator: rcO0, workType: rcW0, want: ""},
		{name: "点事件在班外", lo: occAt(0, 750), hi: occAt(0, 750), machine: rcM0, operator: rcO0, workType: rcW0, want: "outside_calendar=1"},
		{name: "点事件在班尾时刻", lo: occAt(0, 720), hi: occAt(0, 720), machine: rcM0, operator: rcO0, workType: rcW0, want: "outside_calendar=1"},
		{name: "点事件当日失效", lo: occAt(0, 600), hi: occAt(0, 600), machine: rcM0, operator: rcO2, workType: rcW0, want: "calendar_unavailable=1"},
		{name: "点事件无人员按全局", lo: occAt(0, 600), hi: occAt(0, 600), machine: rcM0, operator: rcNone, workType: rcW0, want: "resource_missing=1"},
		{name: "点事件无人员按全局班外", lo: occAt(0, 750), hi: occAt(0, 750), machine: rcM0, operator: rcNone, workType: rcW0, want: "outside_calendar=1 resource_missing=1"},
		{name: "点事件只许急件日普通件", lo: occAt(0, 600), hi: occAt(0, 600), machine: rcM0, operator: rcO3, workType: rcW0, want: "outside_calendar=1"},
		{name: "点事件只许急件日急件", lo: occAt(0, 600), hi: occAt(0, 600), machine: rcM0, operator: rcO3, workType: rcW0, urgent: true, want: ""},
		{name: "只许急件日普通件", lo: occAt(0, 600), hi: occAt(0, 660), machine: rcM0, operator: rcO3, workType: rcW0, want: "outside_calendar=1"},
		{name: "只许急件日急件", lo: occAt(0, 600), hi: occAt(0, 660), machine: rcM0, operator: rcO3, workType: rcW0, urgent: true, want: ""},
		{name: "人员窗口有失效日", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO2, workType: rcW0, want: "calendar_unavailable=1"},
		{name: "人员停用", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO1, workType: rcW0, want: "outside_calendar=1 resource_inactive=1"},
		{name: "机台停用", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM1, operator: rcO0, workType: rcW0, want: "resource_inactive=1"},
		{name: "无机台", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcNone, operator: rcO0, workType: rcW0, want: "resource_missing=1 work_type_unknown=1"},
		{name: "无人员", lo: occAt(0, 480), hi: occAt(0, 541), machine: rcM0, operator: rcNone, workType: rcW0, want: "machine_downtime=1 resource_missing=1"},
		{name: "无工种且技能已登记", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO0, workType: rcNone, want: "not_qualified=1 work_type_unknown=1"},
		{name: "机台无能力且未授权", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM2, operator: rcO0, workType: rcW0, want: "not_authorized=1 work_type_unknown=1"},
		{name: "工种不可自制", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO0, workType: rcW1, want: "work_type_mismatch=1"},
		{name: "工种不在机台能力里且无技能", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO0, workType: rcW2, want: "not_qualified=1 work_type_mismatch=1"},
		{name: "技能未登记不查", lo: occAt(1, 480), hi: occAt(1, 540), machine: rcM0, operator: rcO3, workType: rcW2, want: "work_type_mismatch=1"},
		{name: "未授权不再查技能", lo: occAt(1, 480), hi: occAt(1, 540), machine: rcM1, operator: rcO3, workType: rcW2, want: "not_authorized=1 resource_inactive=1 work_type_mismatch=1"},
		{name: "无机台视为已授权", lo: occAt(0, 480), hi: occAt(0, 540), machine: rcNone, operator: rcO0, workType: rcW2, want: "not_qualified=1 resource_missing=1 work_type_unknown=1"},
		{name: "续作尾段免核班表与工种", lo: occAt(0, 1100), hi: occAt(0, 1200), machine: rcM2, operator: rcO2, workType: rcNone, wip: true, want: ""},
		{name: "续作尾段仍核资源与停机", lo: occAt(0, 500), hi: occAt(0, 550), machine: rcM0, operator: rcO1, workType: rcNone, wip: true, want: "machine_downtime=1 resource_inactive=1"},
		{name: "续作点事件不核班表", lo: occAt(0, 750), hi: occAt(0, 750), machine: rcM0, operator: rcO2, workType: rcNone, wip: true, want: ""},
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

// rcTailFrame 是跨夜尾段的行约束帧：人员 o0 班次绑定失效（全部日 Invalid），只有 occTestDay0 的个人行排夜班 22:00-次日 06:00，
// 两类许可由用例给出；于是 occTestDay0+1 是 Invalid 日，只有前一日跨入的 00:00-06:00 尾段已证。机台 m0 在用、有能力且已授权，
// 工种 w0 可自制。窗口 [occTestDay0 00:00, occTestDay0+2 00:00) 包含这个 Invalid 日。
func rcTailFrame(normal, urgent bool) *occTestFrame {
	f := newOccTestFrame(wire.BitRowConstraints, []wire.CalResourceState{wire.CalResourceActive},
		[]wire.CalOperatorRow{{State: wire.CalResourceActive, Shift: wire.CalShiftInvalid, MaxMachines: 1}})
	f.req.CalPersonalDays = []wire.CalPersonalDayRow{
		{OperatorIdx: 0, Day: occTestDay0, AllowNormal: normal, AllowUrgent: urgent, EffBp: 10000, PeriodSet: 1},
	}
	f.req.RcWindowIdx = f.window(occAt(0, 0), occAt(2, 0))
	f.req.RcWorkTypes = []wire.RcWorkTypeInputRow{{InternalAllowed: true}}
	f.req.RcMachines = []wire.RcMachineInputRow{{HasCapability: true}}
	f.req.RcMachineTypes = []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 0}}
	f.req.RcAuthorizations = []wire.RcAuthorizationInputRow{{OperatorIdx: 0, MachineIdx: 0}}
	f.req.RcOperators = []wire.RcOperatorInputRow{{}}
	return f
}

// TestRowConstraintsGoldenTailIntoInvalidDay 跨入 Invalid 日的夜班尾段：正时长人员行被可证覆盖单段完整包住才算已证（已知日与
// 尾段在零点相接合并），越出尾段记日历不可用；已证后再看真实两端的许可，急件专用或两类许可都关的尾段上记班外；
// 点事件以排产口径的主人班段判定，有主人就不是日历不可用。窗口里有 Invalid 日不连坐其他日的行。
func TestRowConstraintsGoldenTailIntoInvalidDay(t *testing.T) {
	type tailCase struct {
		normal, urgent bool // 尾段的两类许可
		row            rcCase
	}
	cases := []tailCase{
		{true, true, rcCase{name: "尾段内的正时长行", lo: occAt(1, 60), hi: occAt(1, 300), want: ""}},
		{true, true, rcCase{name: "跨零点接入尾段", lo: occAt(0, 1380), hi: occAt(1, 60), want: ""}},
		{true, true, rcCase{name: "恰止于尾段终点", lo: occAt(1, 300), hi: occAt(1, 360), want: ""}},
		{true, true, rcCase{name: "越出尾段终点一微秒", lo: occAt(1, 300), hi: occAt(1, 360) + 1, want: "calendar_unavailable=1"}},
		{true, true, rcCase{name: "起于尾段之外", lo: occAt(1, 420), hi: occAt(1, 480), want: "calendar_unavailable=1"}},
		{true, true, rcCase{name: "已知日的行不受窗口内 Invalid 日连坐", lo: occAt(0, 1350), hi: occAt(0, 1410), want: ""}},
		{true, true, rcCase{name: "点事件落在尾段内", lo: occAt(1, 180), hi: occAt(1, 180), want: ""}},
		{true, true, rcCase{name: "点事件恰在尾段终点", lo: occAt(1, 360), hi: occAt(1, 360), want: "calendar_unavailable=1"}},
		{true, true, rcCase{name: "点事件在已知日班外", lo: occAt(0, 720), hi: occAt(0, 720), want: "outside_calendar=1"}},
		{false, true, rcCase{name: "急件专用尾段上普通件", lo: occAt(1, 60), hi: occAt(1, 120), want: "outside_calendar=1"}},
		{false, true, rcCase{name: "急件专用尾段上急件", lo: occAt(1, 60), hi: occAt(1, 120), urgent: true, want: ""}},
		{false, true, rcCase{name: "急件专用尾段上普通件点事件", lo: occAt(1, 180), hi: occAt(1, 180), want: "outside_calendar=1"}},
		{false, true, rcCase{name: "急件专用尾段上急件点事件", lo: occAt(1, 180), hi: occAt(1, 180), urgent: true, want: ""}},
		{false, false, rcCase{name: "双禁尾段上的正时长行", lo: occAt(1, 60), hi: occAt(1, 120), urgent: true, want: "outside_calendar=1"}},
		{false, false, rcCase{name: "双禁尾段上的点事件", lo: occAt(1, 180), hi: occAt(1, 180), urgent: true, want: "outside_calendar=1"}},
	}
	for _, c := range cases {
		f := rcTailFrame(c.normal, c.urgent)
		f.rcRow(c.row, 0)
		resp, verdict := f.run()
		if verdict != "ok" {
			t.Fatalf("%s: 被拒绝 %s", c.row.name, verdict)
		}
		if got := rcIssueText(resp.RcIssueCounts); got != c.row.want {
			t.Errorf("%s: 得到 %q，期望 %q", c.row.name, got, c.row.want)
		}
	}
}

// TestRowConstraintsGoldenEndIncludesPoint 窗口末端含点（完整计划止于点事件）时，恰在窗口终点的点事件照常按排产口径判定：
// 午夜末端点落在前一日夜班里通过；末端点所在日与前一日都失效时记日历不可用；无人员按全局日历，落在班外记班外。
func TestRowConstraintsGoldenEndIncludesPoint(t *testing.T) {
	cases := []struct {
		window [2]int64
		row    rcCase
	}{
		{[2]int64{occAt(0, 0), occAt(1, 0)}, rcCase{name: "午夜末端点在夜班内", lo: occAt(1, 0), hi: occAt(1, 0), want: ""}},
		{[2]int64{occAt(1, 0), occAt(2, 0)}, rcCase{name: "午夜末端点所在日与前一日都失效", lo: occAt(2, 0), hi: occAt(2, 0), want: "calendar_unavailable=1"}},
		{[2]int64{occAt(0, 0), occAt(1, 0)}, rcCase{name: "无人员的午夜末端点按全局班外", lo: occAt(1, 0), hi: occAt(1, 0), operator: rcNone,
			want: "outside_calendar=1 resource_missing=1"}},
	}
	for _, c := range cases {
		f := rcTailFrame(true, true)
		f.req.Windows[f.req.RcWindowIdx] = wire.WindowInputRow{StartUs: c.window[0], EndExclUs: c.window[1]}
		f.req.RcEndIncludesPoint = true
		f.rcRow(c.row, 0)
		resp, verdict := f.run()
		if verdict != "ok" {
			t.Fatalf("%s: 被拒绝 %s", c.row.name, verdict)
		}
		if got := rcIssueText(resp.RcIssueCounts); got != c.row.want {
			t.Errorf("%s: 得到 %q，期望 %q", c.row.name, got, c.row.want)
		}
	}
}

// TestRowConstraintsBeforeEpoch 1970-01-01 之前的点事件按向下取整的自然日查当日策略。视界 [-3, -1]，窗口
// [-2 日 00:00, 1970-01-01 00:00)；人员班次绑定失效（-2 日 Invalid），-1 日个人行是两类许可都关的节假日。
func TestRowConstraintsBeforeEpoch(t *testing.T) {
	failed, rest := -2*occTestDay+600*occTestMinute, -1*occTestDay+600*occTestMinute
	cases := []rcCase{
		{name: "失效日的点事件", lo: failed, hi: failed, want: "calendar_unavailable=1"},
		{name: "休息日的点事件", lo: rest, hi: rest, want: "outside_calendar=1"},
	}
	for _, c := range cases {
		f := newOccTestFrame(wire.BitRowConstraints, []wire.CalResourceState{wire.CalResourceActive},
			[]wire.CalOperatorRow{{State: wire.CalResourceActive, Shift: wire.CalShiftInvalid, MaxMachines: 1}})
		f.req.CalFirstDay, f.req.CalLastDay = -3, -1
		f.req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 0, Day: -1, Holiday: true, EffBp: 10000, PeriodSet: 0}}
		f.req.RcWindowIdx = f.window(-2*occTestDay, 0)
		f.req.RcWorkTypes = []wire.RcWorkTypeInputRow{{InternalAllowed: true}}
		f.req.RcMachines = []wire.RcMachineInputRow{{HasCapability: true}}
		f.req.RcMachineTypes = []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 0}}
		f.req.RcAuthorizations = []wire.RcAuthorizationInputRow{{OperatorIdx: 0, MachineIdx: 0}}
		f.req.RcOperators = []wire.RcOperatorInputRow{{}}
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

// TestRowConstraintsDedupeByOperation 同一工序的多行同类问题只计一次，不同工序分别计数，码按编号升序。
func TestRowConstraintsDedupeByOperation(t *testing.T) {
	f := rcFrame()
	f.rcRow(rcCase{lo: occAt(0, 470), hi: occAt(0, 500), machine: rcM0, operator: rcO0, workType: rcW0}, 0)
	f.rcRow(rcCase{lo: occAt(1, 470), hi: occAt(1, 500), machine: rcM0, operator: rcO0, workType: rcW0}, 0)
	f.rcRow(rcCase{lo: occAt(0, 750), hi: occAt(0, 750), machine: rcM0, operator: rcO0, workType: rcW1}, 1)
	f.rcRow(rcCase{lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO0, workType: rcW1}, 2)
	resp, verdict := f.run()
	if verdict != "ok" {
		t.Fatalf("被拒绝 %s", verdict)
	}
	if got, want := rcIssueText(resp.RcIssueCounts), "outside_calendar=2 work_type_mismatch=2"; got != want {
		t.Fatalf("得到 %q，期望 %q", got, want)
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
