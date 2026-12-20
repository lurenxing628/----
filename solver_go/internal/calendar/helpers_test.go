package calendar

import (
	"cmp"
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 2026-12 的纪元日：10 日周四 … 16 日周三。
const (
	dec10 int32 = 20797 + iota
	dec11
	dec12
	dec13
	dec14
	dec15
	dec16
	dec17
)

const hourUs = 60 * minuteUs

// fixture 按业务语义拼一份日历上下文：时段集 0 是内置默认时段 08:30-11:50、13:30-17:30。行可以乱序登记，admit 前排好。
type fixture struct{ t Tables }

func newFixture(first, last int32) *fixture {
	f := &fixture{t: Tables{FirstDay: first, LastDay: last}}
	f.t.DefaultPeriodSet = f.set(period(8, 30, 11, 50), period(13, 30, 17, 30))
	return f
}

// period 按钟点写一段时段；止点不晚于起点视为跨到次日（与 periods_json 的 end <= start 规则一致）。
func period(h1, m1, h2, m2 int) wire.CalPeriodRow {
	lo, hi := h1*60+m1, h2*60+m2
	if hi <= lo {
		hi += dayMinutes
	}
	return wire.CalPeriodRow{LowMin: uint16(lo), HighMin: uint16(hi)}
}

// later 把一段时段整体挪到次日（periods_json 的 day_offset=1）。
func later(p wire.CalPeriodRow) wire.CalPeriodRow {
	return wire.CalPeriodRow{LowMin: p.LowMin + dayMinutes, HighMin: p.HighMin + dayMinutes}
}

func (f *fixture) set(periods ...wire.CalPeriodRow) uint32 {
	f.t.PeriodSets = append(f.t.PeriodSets, wire.CalPeriodSetRow{Count: uint32(len(periods))})
	f.t.Periods = append(f.t.Periods, periods...)
	return uint32(len(f.t.PeriodSets) - 1)
}

type rowSpec struct {
	holiday, normal, urgent bool
	eff                     uint16
	set                     uint32
}

func workday(set uint32) rowSpec {
	return rowSpec{normal: true, urgent: true, eff: FullEffBp, set: set}
}

func (r rowSpec) withEff(eff uint16) rowSpec { r.eff = eff; return r }
func (r rowSpec) asHoliday() rowSpec         { r.holiday = true; return r }
func (r rowSpec) normalOnly() rowSpec        { r.urgent = false; return r }

func (f *fixture) global(day int32, r rowSpec) {
	f.t.GlobalDays = append(f.t.GlobalDays, wire.CalGlobalDayRow{
		Day: day, Holiday: r.holiday, AllowNormal: r.normal, AllowUrgent: r.urgent, EffBp: r.eff, PeriodSet: r.set,
	})
}

func (f *fixture) personal(op uint32, day int32, r rowSpec) {
	f.t.PersonalDays = append(f.t.PersonalDays, wire.CalPersonalDayRow{
		OperatorIdx: op, Day: day, Holiday: r.holiday, AllowNormal: r.normal, AllowUrgent: r.urgent, EffBp: r.eff, PeriodSet: r.set,
	})
}

func (f *fixture) profile(anchor int32, sets ...uint32) uint32 {
	f.t.ShiftProfiles = append(f.t.ShiftProfiles, wire.CalShiftProfileRow{AnchorDay: anchor, CycleDays: uint32(len(sets))})
	for _, s := range sets {
		f.t.ShiftDays = append(f.t.ShiftDays, wire.CalShiftDayRow{PeriodSet: s})
	}
	return uint32(len(f.t.ShiftProfiles) - 1)
}

func (f *fixture) machine(state wire.CalResourceState) Subject {
	f.t.Machines = append(f.t.Machines, wire.CalMachineRow{State: state})
	f.t.MachineCount++
	return Subject{Kind: wire.CalSubjectMachine, Idx: f.t.MachineCount - 1}
}

func (f *fixture) operator(state wire.CalResourceState, shift wire.CalShiftBinding, profile uint32) Subject {
	var maxMachines uint8
	if state != wire.CalResourceMissing {
		maxMachines = 1
	}
	f.t.Operators = append(f.t.Operators, wire.CalOperatorRow{State: state, Shift: shift, ShiftProfileIdx: profile, MaxMachines: maxMachines})
	f.t.OperatorCount++
	return Subject{Kind: wire.CalSubjectOperator, Idx: f.t.OperatorCount - 1}
}

func (f *fixture) downtime(m Subject, startUs, endUs int64) {
	f.t.Downtimes = append(f.t.Downtimes, wire.DowntimeInputRow{MachineIdx: m.Idx, StartUs: startUs, EndUs: endUs})
}

// tables 交出排好序的上下文：全局行按日、个人行按（人员，日）。
func (f *fixture) tables() Tables {
	t := f.t
	t.GlobalDays = slices.Clone(t.GlobalDays)
	slices.SortFunc(t.GlobalDays, func(a, b wire.CalGlobalDayRow) int { return cmp.Compare(a.Day, b.Day) })
	t.PersonalDays = slices.Clone(t.PersonalDays)
	slices.SortFunc(t.PersonalDays, func(a, b wire.CalPersonalDayRow) int {
		return cmp.Or(cmp.Compare(a.OperatorIdx, b.OperatorIdx), cmp.Compare(a.Day, b.Day))
	})
	return t
}

func (f *fixture) admit(t *testing.T) Calendar {
	t.Helper()
	c, rejection, ok := Admit(f.tables())
	if !ok {
		t.Fatalf("准入被拒：%s", renderRejection(rejection))
	}
	return c
}

var global = Subject{Kind: wire.CalSubjectGlobal}

// at 是纪元日 day 的 h:m（h 可以 >= 24 表示次日）。
func at(day int32, h, m int) int64 { return dayStart(day) + int64(h*60+m)*minuteUs }

// ownerAllows 是排产口径的时刻许可：at 有主人班段且该段许可此优先级。
func ownerAllows(c Calendar, s Subject, urgent bool, at int64) bool {
	p, ok := c.Owner(s, at)
	return ok && p.Permits(urgent)
}

// ---- 渲染 ----

var rejectNames = map[wire.RejectCode]string{
	wire.RejectMalformedBody:           "malformed_body",
	wire.RejectInvalidDowntimeRow:      "invalid_downtime_row",
	wire.RejectInvalidCalendarHorizon:  "invalid_calendar_horizon",
	wire.RejectInvalidPeriodSet:        "invalid_period_set",
	wire.RejectInvalidCalendarDay:      "invalid_calendar_day",
	wire.RejectInvalidPersonalDay:      "invalid_personal_day",
	wire.RejectInvalidShiftProfile:     "invalid_shift_profile",
	wire.RejectInvalidShiftDay:         "invalid_shift_day",
	wire.RejectInvalidCalendarMachine:  "invalid_calendar_machine",
	wire.RejectInvalidCalendarOperator: "invalid_calendar_operator",
}

func renderRejection(r wire.AdmissionRejection) string {
	name, ok := rejectNames[r.Code]
	if !ok {
		name = fmt.Sprintf("code_%d", r.Code)
	}
	return fmt.Sprintf("reject %s %d", name, r.SubjectIdx)
}

// civil 把纪元日换成公历年月日（Howard Hinnant 算法，整数运算）。
func civil(day int32) (int64, int64, int64) {
	z := int64(day) + 719468
	era := z / 146097
	if z < 0 && z%146097 != 0 {
		era--
	}
	doe := z - era*146097
	yoe := (doe - doe/1460 + doe/36524 - doe/146096) / 365
	doy := doe - (365*yoe + yoe/4 - yoe/100)
	mp := (5*doy + 2) / 153
	d := doy - (153*mp+2)/5 + 1
	m := mp + 3
	if mp >= 10 {
		m = mp - 9
	}
	y := yoe + era*400
	if m <= 2 {
		y++
	}
	return y, m, d
}

func dateText(day int32) string {
	y, m, d := civil(day)
	if y == 2026 {
		return fmt.Sprintf("%02d-%02d", m, d)
	}
	return fmt.Sprintf("%04d-%02d-%02d", y, m, d)
}

// clock 写成“月-日 时:分”，秒与微秒非零时补上。
func clock(us int64) string {
	day := DayOf(us)
	rest := us - dayStart(day)
	text := fmt.Sprintf("%s %02d:%02d", dateText(day), rest/hourUs, rest%hourUs/minuteUs)
	if sub := rest % minuteUs; sub != 0 {
		text += fmt.Sprintf(":%02d.%06d", sub/1_000_000, sub%1_000_000)
	}
	return text
}

// duration 写成 h/m/s 组合，例如 3h20m、1.333334s、0。
func duration(us int64) string {
	if us == 0 {
		return "0"
	}
	var b strings.Builder
	if us < 0 {
		b.WriteString("-")
		us = -us
	}
	if h := us / hourUs; h > 0 {
		fmt.Fprintf(&b, "%dh", h)
	}
	if m := us % hourUs / minuteUs; m > 0 {
		fmt.Fprintf(&b, "%dm", m)
	}
	if s := us % minuteUs; s > 0 {
		if s%1_000_000 == 0 {
			fmt.Fprintf(&b, "%ds", s/1_000_000)
		} else {
			fmt.Fprintf(&b, "%d.%06ds", s/1_000_000, s%1_000_000)
		}
	}
	return b.String()
}

// effective 把 µs·万分比 写成有效时长；除不尽时把余数原样写出。
func effective(scaled int64) string {
	text := duration(scaled / FullEffBp)
	if r := scaled % FullEffBp; r != 0 {
		text += fmt.Sprintf("+%d/10000µs", r)
	}
	return text
}

var stateNames = map[wire.CalDayState]string{
	wire.CalStateWorking: "working", wire.CalStateRest: "rest", wire.CalStateInvalid: "invalid",
}
var typeNames = map[wire.CalDayType]string{
	wire.CalTypeWorkday: "workday", wire.CalTypeHoliday: "holiday", wire.CalTypeWeekend: "weekend",
}
var provenanceNames = map[wire.CalProvenance]string{
	wire.CalProvWorkCalendar:       "work_calendar",
	wire.CalProvDomainDefault:      "domain_default",
	wire.CalProvWorkCalendarShift:  "work_calendar_operator_shift",
	wire.CalProvDomainDefaultShift: "domain_default_operator_shift",
	wire.CalProvPersonal:           "personal_calendar",
}

func allowText(normal, urgent bool) string {
	switch {
	case normal && urgent:
		return "normal+urgent"
	case normal:
		return "normal"
	case urgent:
		return "urgent"
	}
	return "none"
}

func spansText(spans []Span) string {
	parts := make([]string, len(spans))
	for i, s := range spans {
		parts[i] = clock(s.StartUs) + ".." + clock(s.EndUs)
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

func renderDay(day int32, p DayPolicy) string {
	if p.State == wire.CalStateInvalid {
		return fmt.Sprintf("day %s invalid", dateText(day))
	}
	set := "-"
	if p.HasPeriodSet {
		set = fmt.Sprint(p.PeriodSet)
	}
	return fmt.Sprintf("day %s %s %s %dm eff=%d %s set=%s windows=%s", dateText(day), stateNames[p.State],
		typeNames[p.DayType], p.WorkMinutes, p.EffBp, allowText(p.AllowNormal, p.AllowUrgent), set, spansText(p.Windows))
}

func renderCapacity(c Capacity) string {
	return fmt.Sprintf("avail=%s/%s normal=%s/%s urgent=%s/%s",
		duration(c.AvailableUs), effective(c.EffectiveScaled),
		duration(c.NormalAvailableUs), effective(c.NormalEffectiveScaled),
		duration(c.UrgentAvailableUs), effective(c.UrgentEffectiveScaled))
}

func renderPiece(p Piece) string {
	return fmt.Sprintf("  %s..%s pd=%s eff=%d %s %s", clock(p.StartUs), clock(p.EndUs), dateText(p.PolicyDay), p.EffBp,
		allowText(p.AllowNormal, p.AllowUrgent), provenanceNames[p.Provenance])
}

// renderProjection 逐自然日写出投影，末行写可证覆盖；顺带核对 Pieces/Downtimes 恰被各日计数铺满、未知日没有整日量。
func renderProjection(t *testing.T, p Projection) string {
	t.Helper()
	var lines []string
	pieces, downtimes := p.Pieces, p.Downtimes
	for _, d := range p.Days {
		head := fmt.Sprintf("%s %s..%s", dateText(d.Day), clock(d.StartUs), clock(d.EndUs))
		if d.Known {
			lines = append(lines, fmt.Sprintf("%s known %s downtime=%s/%s", head, renderCapacity(d.Capacity),
				duration(d.DowntimeScopeUs), duration(d.DowntimeAvailableUs)))
		} else {
			if d.Capacity != (Capacity{}) || d.DowntimeScopeUs != 0 || d.DowntimeAvailableUs != 0 {
				t.Fatalf("未知日带了整日量：%+v", d)
			}
			lines = append(lines, head+" unknown")
		}
		for _, q := range pieces[:d.PieceCount] {
			lines = append(lines, renderPiece(q))
		}
		for _, s := range downtimes[:d.DowntimeCount] {
			lines = append(lines, fmt.Sprintf("  downtime %s..%s", clock(s.StartUs), clock(s.EndUs)))
		}
		pieces, downtimes = pieces[d.PieceCount:], downtimes[d.DowntimeCount:]
	}
	if len(pieces) != 0 || len(downtimes) != 0 {
		t.Fatalf("投影明细多出 %d 段班段、%d 段停机", len(pieces), len(downtimes))
	}
	return strings.Join(append(lines, "cover "+spansText(p.Known)), "\n")
}

func yesNo(b bool) string {
	if b {
		return "yes"
	}
	return "no"
}

// expectText 比对多行文本；期望写成以换行开头的原始字符串。
func expectText(t *testing.T, name, got, want string) {
	t.Helper()
	want = strings.TrimPrefix(want, "\n")
	if got != want {
		t.Errorf("%s\n--- got ---\n%s\n--- want ---\n%s", name, got, want)
	}
}
