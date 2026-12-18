package calendar

import (
	"slices"

	"aps/solver_go/internal/wire"
)

// refModel 是参照实现：日策略逐日线性查表，班次窗逐分钟截断，班段与容量按“基本区间涂色”求：
// 收集全部边界点，相邻两点之间的每个基本区间取覆盖它的最晚有效策略日为主人（策略日 d 的窗口只延伸到自然日 d+1）。
// 它不复用被测实现的任何函数，只共用 wire 枚举与 dayStart 这种纯换算。
type refModel struct {
	t    Tables
	days map[Subject][]refDay // 逐主体视界内逐日的参照日策略，按需填充
}

func newRefModel(t Tables) refModel { return refModel{t: t, days: map[Subject][]refDay{}} }

type refDay struct {
	invalid    bool
	dayType    wire.CalDayType
	minutes    int64
	eff        uint16
	normal     bool
	urgent     bool
	hasSet     bool
	set        uint32
	provenance wire.CalProvenance
	windows    []Span
	truncated  bool // 分钟用完时还剩时段（命中计数用）
}

func (m refModel) setPeriods(set uint32) []wire.CalPeriodRow {
	start := 0
	for _, s := range m.t.PeriodSets[:set] {
		start += int(s.Count)
	}
	return m.t.Periods[start : start+int(m.t.PeriodSets[set].Count)]
}

func (m refModel) setMinutes(set uint32) int64 {
	var total int64
	for _, p := range m.setPeriods(set) {
		total += int64(p.HighMin) - int64(p.LowMin)
	}
	return total
}

// refWeekend 以纪元日 0（1970-01-01 周四）为参照：周六、周日是 0 日之后的第 2、3 天（模 7）。
func refWeekend(day int32) bool {
	r := day % 7
	if r < 0 {
		r += 7
	}
	return r == 2 || r == 3
}

func (m refModel) fromRow(day int32, holiday, normal, urgent bool, eff uint16, set uint32, provenance wire.CalProvenance) refDay {
	d := refDay{dayType: wire.CalTypeWorkday, minutes: m.setMinutes(set), eff: eff, normal: normal, urgent: urgent,
		hasSet: true, set: set, provenance: provenance}
	if holiday {
		d.dayType = wire.CalTypeHoliday
	}
	return m.withWindows(d, day)
}

func (m refModel) globalDay(day int32) refDay {
	for _, g := range m.t.GlobalDays {
		if g.Day == day {
			return m.fromRow(day, g.Holiday, g.AllowNormal, g.AllowUrgent, g.EffBp, g.PeriodSet, wire.CalProvWorkCalendar)
		}
	}
	if refWeekend(day) {
		return refDay{dayType: wire.CalTypeWeekend, eff: FullEffBp, provenance: wire.CalProvDomainDefault}
	}
	set := m.t.DefaultPeriodSet
	return m.withWindows(refDay{dayType: wire.CalTypeWorkday, minutes: m.setMinutes(set), eff: FullEffBp, normal: true,
		urgent: true, hasSet: true, set: set, provenance: wire.CalProvDomainDefault}, day)
}

func (m refModel) shiftDay(base refDay, profile uint32, day int32) refDay {
	first := 0
	for _, p := range m.t.ShiftProfiles[:profile] {
		first += int(p.CycleDays)
	}
	p := m.t.ShiftProfiles[profile]
	offset := int(day-p.AnchorDay) % int(p.CycleDays)
	if offset < 0 {
		offset += int(p.CycleDays)
	}
	set := m.t.ShiftDays[first+offset].PeriodSet
	d := base
	d.set, d.hasSet = set, true
	if shift := m.setMinutes(set); shift < d.minutes {
		d.minutes = shift
	}
	d.provenance = wire.CalProvDomainDefaultShift
	if base.provenance == wire.CalProvWorkCalendar {
		d.provenance = wire.CalProvWorkCalendarShift
	}
	return m.withWindows(d, day)
}

func (m refModel) policy(s Subject, day int32) refDay {
	days, ok := m.days[s]
	if !ok {
		for d := m.t.FirstDay; d <= m.t.LastDay; d++ {
			days = append(days, m.resolve(s, d))
		}
		m.days[s] = days
	}
	return days[day-m.t.FirstDay]
}

func (m refModel) resolve(s Subject, day int32) refDay {
	if s.Kind != wire.CalSubjectOperator {
		return m.globalDay(day)
	}
	for _, p := range m.t.PersonalDays {
		if p.OperatorIdx == s.Idx && p.Day == day {
			return m.fromRow(day, p.Holiday, p.AllowNormal, p.AllowUrgent, p.EffBp, p.PeriodSet, wire.CalProvPersonal)
		}
	}
	o := m.t.Operators[s.Idx]
	switch o.Shift {
	case wire.CalShiftInvalid:
		return refDay{invalid: true}
	case wire.CalShiftProfile:
		return m.shiftDay(m.globalDay(day), o.ShiftProfileIdx, day)
	}
	return m.globalDay(day)
}

// withWindows 逐分钟发放分钟额度：每段时段取能发到的前缀分钟，额度用完后不再出窗口。
func (m refModel) withWindows(d refDay, day int32) refDay {
	budget := d.minutes
	d.windows = nil
	if !d.hasSet {
		return d
	}
	for _, p := range m.setPeriods(d.set) {
		taken := int64(0)
		for minute := int64(p.LowMin); minute < int64(p.HighMin) && budget > 0; minute++ {
			taken++
			budget--
		}
		if taken > 0 {
			lo := dayStart(day) + int64(p.LowMin)*minuteUs
			d.windows = append(d.windows, Span{StartUs: lo, EndUs: lo + taken*minuteUs})
		} else if d.minutes > 0 {
			d.truncated = true
		}
	}
	return d
}

func (d refDay) state() wire.CalDayState {
	switch {
	case d.invalid:
		return wire.CalStateInvalid
	case d.minutes > 0 && (d.normal || d.urgent):
		return wire.CalStateWorking
	}
	return wire.CalStateRest
}

func (m refModel) dayPolicy(s Subject, day int32) DayPolicy {
	d := m.policy(s, day)
	if d.invalid {
		return DayPolicy{State: wire.CalStateInvalid}
	}
	return DayPolicy{State: d.state(), DayType: d.dayType, WorkMinutes: uint32(d.minutes), EffBp: d.eff, AllowNormal: d.normal,
		AllowUrgent: d.urgent, HasPeriodSet: d.hasSet, PeriodSet: d.set, Windows: d.windows}
}

// refFloorDay 是任意时刻所在的自然日（负时刻向下取整）。
func refFloorDay(us int64) int32 {
	day := us / dayUs
	if us < 0 && us%dayUs != 0 {
		day--
	}
	return int32(day)
}

// refDayOf 是视界内时刻所在的自然日。
func (m refModel) refDayOf(us int64) int32 {
	return m.t.FirstDay + int32((us-dayStart(m.t.FirstDay))/dayUs)
}

// owner 是时刻 at 的主人：所在自然日的策略日优先，其次前一日；Invalid 日没有窗口。
func (m refModel) owner(s Subject, at int64) (refDay, int32, bool) {
	d0 := m.refDayOf(at)
	for _, day := range []int32{d0, d0 - 1} {
		if day < m.t.FirstDay {
			continue
		}
		p := m.policy(s, day)
		for _, w := range p.windows {
			if w.StartUs <= at && at < w.EndUs {
				return p, day, true
			}
		}
	}
	return refDay{}, 0, false
}

func (m refModel) state(s Subject) wire.CalResourceState {
	switch s.Kind {
	case wire.CalSubjectMachine:
		return m.t.Machines[s.Idx].State
	case wire.CalSubjectOperator:
		return m.t.Operators[s.Idx].State
	}
	return wire.CalResourceActive
}

func (m refModel) inDowntime(s Subject, at int64) bool {
	if s.Kind != wire.CalSubjectMachine {
		return false
	}
	for _, d := range m.t.Downtimes {
		if d.MachineIdx == s.Idx && d.StartUs <= at && at < d.EndUs {
			return true
		}
	}
	return false
}

func refPermits(d refDay, urgent bool) bool {
	if urgent {
		return d.urgent
	}
	return d.normal
}

// cuts 是 [lo, hi) 内主体全部可能的边界点：两端、零点、相关策略日的窗口端点与停机端点。
func (m refModel) cuts(s Subject, lo, hi int64) []int64 {
	points := []int64{lo, hi}
	for day := m.refDayOf(lo) - 1; day <= m.refDayOf(max(lo, hi-1)) && day <= m.t.LastDay; day++ {
		if day < m.t.FirstDay {
			continue
		}
		points = append(points, dayStart(day), dayStart(day+1))
		for _, w := range m.policy(s, day).windows {
			points = append(points, w.StartUs, w.EndUs)
		}
	}
	for _, d := range m.t.Downtimes {
		if s.Kind == wire.CalSubjectMachine && d.MachineIdx == s.Idx {
			points = append(points, d.StartUs, d.EndUs)
		}
	}
	var out []int64
	for _, p := range points {
		if lo <= p && p <= hi {
			out = append(out, p)
		}
	}
	slices.Sort(out)
	return slices.Compact(out)
}

func refAppend(pieces []Piece, p Piece) []Piece {
	if n := len(pieces); n > 0 && pieces[n-1].EndUs == p.StartUs && pieces[n-1].PolicyDay == p.PolicyDay {
		pieces[n-1].EndUs = p.EndUs
		return pieces
	}
	return append(pieces, p)
}

func refSpanAppend(spans []Span, s Span) []Span {
	if n := len(spans); n > 0 && spans[n-1].EndUs == s.StartUs {
		spans[n-1].EndUs = s.EndUs
		return spans
	}
	return append(spans, s)
}

func refAdd(c *Capacity, p Piece) {
	dur := p.EndUs - p.StartUs
	if p.AllowNormal || p.AllowUrgent {
		c.AvailableUs += dur
		c.EffectiveScaled += dur * int64(p.EffBp)
	}
	if p.AllowNormal {
		c.NormalAvailableUs += dur
		c.NormalEffectiveScaled += dur * int64(p.EffBp)
	}
	if p.AllowUrgent {
		c.UrgentAvailableUs += dur
		c.UrgentEffectiveScaled += dur * int64(p.EffBp)
	}
}

// project 按基本区间涂色给出一个窗口的逐自然日投影。主体在场时每个有主人的基本区间都是班段（Invalid 日里是前一日跨入的尾段）；
// 已知日整段进可证覆盖，未知日只有有主人的基本区间进；六项容量只算已知日。
func (m refModel) project(s Subject, lo, hi int64) Projection {
	var out Projection
	state := m.state(s)
	cur := lo
	for {
		day := refFloorDay(cur)
		next := min(hi, dayStart(day+1))
		nd := NaturalDay{Day: day, StartUs: cur, EndUs: next}
		if state != wire.CalResourceMissing {
			nd.Known = cur == next || !m.policy(s, day).invalid
			if nd.Known {
				out.Known = refKnownAppend(out.Known, Span{StartUs: cur, EndUs: next})
			}
			var pieces []Piece
			var downtimes []Span
			var base Capacity
			cuts := m.cuts(s, cur, next)
			for i := 0; i+1 < len(cuts); i++ {
				a, b := cuts[i], cuts[i+1]
				down := m.inDowntime(s, a)
				if down {
					downtimes = refSpanAppend(downtimes, Span{StartUs: a, EndUs: b})
					nd.DowntimeScopeUs += b - a
				}
				p, pd, owned := m.owner(s, a)
				if !owned {
					continue
				}
				if !nd.Known {
					out.Known = refKnownAppend(out.Known, Span{StartUs: a, EndUs: b})
				}
				piece := Piece{StartUs: a, EndUs: b, PolicyDay: pd, EffBp: p.eff, AllowNormal: p.normal, AllowUrgent: p.urgent,
					Provenance: p.provenance}
				refAdd(&base, piece)
				if !down {
					pieces = refAppend(pieces, piece)
				}
			}
			var kept Capacity
			for _, p := range pieces {
				refAdd(&kept, p)
			}
			nd.DowntimeAvailableUs = base.AvailableUs - kept.AvailableUs
			nd.DowntimeCount = uint32(len(downtimes))
			out.Downtimes = append(out.Downtimes, downtimes...)
			if state == wire.CalResourceActive {
				nd.PieceCount = uint32(len(pieces))
				out.Pieces = append(out.Pieces, pieces...)
				if nd.Known {
					nd.Capacity = kept
				}
			}
		}
		out.Days = append(out.Days, nd)
		if next == hi {
			return out
		}
		cur = next
	}
}

// refKnownAppend 把一段接到可证覆盖末尾，与末段首尾相接就合并；零长段（点窗口的已知日）单独成段。
func refKnownAppend(spans []Span, s Span) []Span {
	if n := len(spans); n > 0 && spans[n-1].EndUs == s.StartUs && s.StartUs < s.EndUs {
		spans[n-1].EndUs = s.EndUs
		return spans
	}
	return append(spans, s)
}

// refKnownCovers 逐段扫描：[lo, hi) 的每个时刻都落在某段里。
func refKnownCovers(known []Span, lo, hi int64) bool {
	cursor := lo
	for _, k := range known {
		if k.StartUs <= cursor && cursor < k.EndUs {
			cursor = k.EndUs
		}
	}
	return cursor >= hi
}

// refKnownMeets 逐段扫描：正长区间与某段有正长交集；点区间落在某段 [StartUs, EndUs) 里，或恰是某个零长段。
func refKnownMeets(known []Span, lo, hi int64) bool {
	for _, k := range known {
		if lo < hi && max(lo, k.StartUs) < min(hi, k.EndUs) || lo == hi && (k.StartUs <= lo && lo < k.EndUs || k == Span{StartUs: lo, EndUs: lo}) {
			return true
		}
	}
	return false
}

// owned 是 [day 零点, day+2 零点) 里主人恰为策略日 day 的基本区间总长。
func (m refModel) owned(s Subject, day int32) int64 {
	cuts := m.cuts(s, dayStart(day), dayStart(day+2))
	var total int64
	for i := 0; i+1 < len(cuts); i++ {
		if _, pd, ok := m.owner(s, cuts[i]); ok && pd == day {
			total += cuts[i+1] - cuts[i]
		}
	}
	return total
}

func (m refModel) allows(s Subject, urgent bool, at int64) bool {
	p, _, ok := m.owner(s, at)
	return ok && refPermits(p, urgent)
}

// projectionAllows 是投影口径：窗口内、资源启用、不在停机内、主人许可（主人可以是跨入 Invalid 日的尾段）。
func (m refModel) projectionAllows(s Subject, lo, hi int64, urgent bool, at int64) bool {
	if at < lo || at >= hi || m.state(s) != wire.CalResourceActive || m.inDowntime(s, at) {
		return false
	}
	return m.allows(s, urgent, at)
}
