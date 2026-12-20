package calendar

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// shiftProfile 是准入后的班次档：轮换日在 ShiftDays[first : first+cycle]。
type shiftProfile struct {
	anchor int32
	cycle  int64
	first  int
}

func reject(code wire.RejectCode, idx int) (wire.AdmissionRejection, bool) {
	return wire.AdmissionRejection{Code: code, SubjectIdx: uint32(idx)}, false
}

// Admit 是 CMD_PROJECT 的日历准入：原料未读时动态日历表全空、静态机台与人员目录与计数等长，已读时视界至多 maxHorizonDays 日。
func Admit(t Tables) (Calendar, wire.AdmissionRejection, bool) {
	if t.Unread {
		return admitUnread(t)
	}
	return admitWithHorizon(t, maxHorizonDays)
}

// AdmitEval 是 CMD_EVALUATE 的日历准入：日历恒已读（不看 Unread），与 Admit 同一套规则，视界至多 maxEvalCalendarDays 日。
func AdmitEval(t Tables) (Calendar, wire.AdmissionRejection, bool) {
	return admitWithHorizon(t, maxEvalCalendarDays)
}

// AdmitSolve 是 CMD_SOLVE 的日历准入：日历恒已读（不看 Unread），与 Admit 同一套规则，视界至多 maxSolveCalendarDays 日。通过后
// 一次展开全部桶的班段与普通、急件两条工作轴，交出的日历（及其按值副本）此后的查询只读不写，可由多个 goroutine 并发查询。
func AdmitSolve(t Tables) (Calendar, wire.AdmissionRejection, bool) {
	c, rejection, ok := admitWithHorizon(t, maxSolveCalendarDays)
	if ok {
		for b := range c.buckets {
			c.axis(&c.buckets[b], false)
			c.axis(&c.buckets[b], true)
		}
	}
	return c, rejection, ok
}

// admitWithHorizon 一次核对整份已读日历上下文，视界日数 LastDay-FirstDay+1 不超过 maxDays；通过后只登记各桶的日策略来源，
// 不逐日展开（班段在首次查询该桶时展开）。各查询直接按下标索引，不再重复校验；结构性错误（计数不符、空表约定被破坏）报
// RejectMalformedBody，行级错误报对应拒绝码与行下标。
func admitWithHorizon(t Tables, maxDays int32) (Calendar, wire.AdmissionRejection, bool) {
	if t.LastDay < t.FirstDay || t.FirstDay < minDay || t.LastDay > maxDay || t.LastDay-t.FirstDay >= maxDays {
		rejection, ok := reject(wire.RejectInvalidCalendarHorizon, 0)
		return Calendar{}, rejection, ok
	}
	sets, rejection, ok := admitPeriodSets(t)
	if !ok {
		return Calendar{}, rejection, false
	}
	nSets := uint32(len(sets))
	if rejection, ok := admitDayRows(t, nSets); !ok {
		return Calendar{}, rejection, false
	}
	profiles, rejection, ok := admitShiftProfiles(t, nSets)
	if !ok {
		return Calendar{}, rejection, false
	}
	machines, rejection, ok := admitResources(t, uint32(len(profiles)))
	if !ok {
		return Calendar{}, rejection, false
	}
	downtimes, rejection, ok := admitDowntimes(t)
	if !ok {
		return Calendar{}, rejection, false
	}
	buckets, operators := layout(t, len(profiles))
	return Calendar{
		firstDay: t.FirstDay, lastDay: t.LastDay, defaultSet: t.DefaultPeriodSet, periods: t.Periods, sets: sets,
		globalDays: t.GlobalDays, profiles: profiles, shiftDays: t.ShiftDays, buckets: buckets,
		machines: machines, operators: operators, downtimes: downtimes,
	}, wire.AdmissionRejection{}, true
}

// admitUnread：日历原料未读时动态日历字段须全空，静态机台与人员目录须与各自计数等长（计数为 0 时切片为空）；
// 静态机台按 admitMachines 核对状态，静态人员按 AdmitOperators 核对状态、MaxMachines 与零班次绑定。
func admitUnread(t Tables) (Calendar, wire.AdmissionRejection, bool) {
	if t.FirstDay != 0 || t.LastDay != 0 || t.DefaultPeriodSet != 0 || len(t.PeriodSets) != 0 || len(t.Periods) != 0 ||
		len(t.GlobalDays) != 0 || len(t.PersonalDays) != 0 || len(t.ShiftProfiles) != 0 || len(t.ShiftDays) != 0 ||
		len(t.Downtimes) != 0 {
		rejection, ok := reject(wire.RejectMalformedBody, 0)
		return Calendar{}, rejection, ok
	}
	machines, rejection, ok := admitMachines(t.Machines, t.MachineCount)
	if !ok {
		return Calendar{}, rejection, false
	}
	caps, rejection, ok := AdmitOperators(t.Operators, t.OperatorCount)
	if !ok {
		return Calendar{}, rejection, false
	}
	operators := make([]operatorRef, len(caps))
	for i, o := range t.Operators {
		operators[i] = operatorRef{state: o.State, maxMachines: caps[i]}
	}
	return Calendar{
		unread:    true,
		machines:  machines,
		operators: operators,
	}, wire.AdmissionRejection{}, true
}

// admitPeriodSets 核对时段集：每集至多 8 段，分钟偏移 [Low, High) 首段起点在当日、段间不重叠（首尾相接可以）、
// 总跨度不超过 24 小时；各集按顺序首尾相接铺满 Periods，默认时段集下标在范围内。
func admitPeriodSets(t Tables) ([]periodSet, wire.AdmissionRejection, bool) {
	total := 0
	for i, s := range t.PeriodSets {
		if s.Count > maxPeriods {
			rejection, ok := reject(wire.RejectInvalidPeriodSet, i)
			return nil, rejection, ok
		}
		total += int(s.Count)
	}
	if total != len(t.Periods) || t.DefaultPeriodSet >= uint32(len(t.PeriodSets)) {
		rejection, ok := reject(wire.RejectMalformedBody, 0)
		return nil, rejection, ok
	}
	sets := make([]periodSet, len(t.PeriodSets))
	first := 0
	for i, s := range t.PeriodSets {
		count := int(s.Count)
		minutes, ok := periodMinutes(t.Periods[first : first+count])
		if !ok {
			rejection, ok := reject(wire.RejectInvalidPeriodSet, i)
			return nil, rejection, ok
		}
		sets[i] = periodSet{first: first, count: count, minutes: minutes}
		first += count
	}
	return sets, wire.AdmissionRejection{}, true
}

func periodMinutes(periods []wire.CalPeriodRow) (uint32, bool) {
	var minutes uint32
	for j, p := range periods {
		if p.LowMin >= p.HighMin || j == 0 && p.LowMin >= dayMinutes || j > 0 && p.LowMin < periods[j-1].HighMin {
			return 0, false
		}
		minutes += uint32(p.HighMin - p.LowMin)
	}
	return minutes, len(periods) == 0 || int(periods[len(periods)-1].HighMin)-int(periods[0].LowMin) <= dayMinutes
}

// admitDayRows 核对全局行（按日严格升序）与个人行（按人员、日严格升序）：日在视界内、效率 1..20000、时段集下标在范围内。
func admitDayRows(t Tables, nSets uint32) (wire.AdmissionRejection, bool) {
	for i, g := range t.GlobalDays {
		if i > 0 && g.Day <= t.GlobalDays[i-1].Day || outsideHorizon(t, g.Day) || invalidEff(g.EffBp) || g.PeriodSet >= nSets {
			return reject(wire.RejectInvalidCalendarDay, i)
		}
	}
	for i, p := range t.PersonalDays {
		if p.OperatorIdx >= t.OperatorCount || i > 0 && !personalAfter(t.PersonalDays[i-1], p) ||
			outsideHorizon(t, p.Day) || invalidEff(p.EffBp) || p.PeriodSet >= nSets {
			return reject(wire.RejectInvalidPersonalDay, i)
		}
	}
	return wire.AdmissionRejection{}, true
}

func outsideHorizon(t Tables, day int32) bool { return day < t.FirstDay || day > t.LastDay }

func invalidEff(bp uint16) bool { return bp < minEffBp || bp > maxEffBp }

func personalAfter(prev, cur wire.CalPersonalDayRow) bool {
	return prev.OperatorIdx < cur.OperatorIdx || prev.OperatorIdx == cur.OperatorIdx && prev.Day < cur.Day
}

// admitShiftProfiles 核对班次档（轮换天数至少 1，各档轮换日按顺序首尾相接铺满 ShiftDays）与轮换日的时段集下标。
func admitShiftProfiles(t Tables, nSets uint32) ([]shiftProfile, wire.AdmissionRejection, bool) {
	profiles := make([]shiftProfile, len(t.ShiftProfiles))
	total := 0
	for i, p := range t.ShiftProfiles {
		if p.CycleDays == 0 {
			rejection, ok := reject(wire.RejectInvalidShiftProfile, i)
			return nil, rejection, ok
		}
		profiles[i] = shiftProfile{anchor: p.AnchorDay, cycle: int64(p.CycleDays), first: total}
		total += int(p.CycleDays)
	}
	if total != len(t.ShiftDays) {
		rejection, ok := reject(wire.RejectMalformedBody, 0)
		return nil, rejection, ok
	}
	for i, d := range t.ShiftDays {
		if d.PeriodSet >= nSets {
			rejection, ok := reject(wire.RejectInvalidShiftDay, i)
			return nil, rejection, ok
		}
	}
	return profiles, wire.AdmissionRejection{}, true
}

// AdmitOperators 核对静态人员目录：恰好 count 行，状态在枚举内，在岗/停用人员 MaxMachines ∈ [1, 16]，Missing 人员 MaxMachines == 0，
// 且均不绑班次（Shift == CalShiftNone && ShiftProfileIdx == 0）。通过后交出各人员的 MaxMachines。
func AdmitOperators(rows []wire.CalOperatorRow, count uint32) ([]uint8, wire.AdmissionRejection, bool) {
	if len(rows) != int(count) {
		rejection, ok := reject(wire.RejectMalformedBody, 0)
		return nil, rejection, ok
	}
	caps := make([]uint8, len(rows))
	for i, o := range rows {
		if !operatorRowValid(o, 0, true) {
			rejection, ok := reject(wire.RejectInvalidCalendarOperator, i)
			return nil, rejection, ok
		}
		caps[i] = o.MaxMachines
	}
	return caps, wire.AdmissionRejection{}, true
}

func operatorRowValid(o wire.CalOperatorRow, nProfiles uint32, static bool) bool {
	if o.State > wire.CalResourceInactive {
		return false
	}
	if o.State == wire.CalResourceMissing {
		if o.MaxMachines != 0 {
			return false
		}
	} else if o.MaxMachines < 1 || o.MaxMachines > MaxOperatorMachines {
		return false
	}
	if static {
		return o.Shift == wire.CalShiftNone && o.ShiftProfileIdx == 0
	}
	if o.Shift > wire.CalShiftInvalid {
		return false
	}
	if o.Shift == wire.CalShiftProfile {
		return o.ShiftProfileIdx < nProfiles
	}
	return o.ShiftProfileIdx == 0
}

func admitMachines(rows []wire.CalMachineRow, count uint32) ([]wire.CalResourceState, wire.AdmissionRejection, bool) {
	if len(rows) != int(count) {
		rejection, ok := reject(wire.RejectMalformedBody, 0)
		return nil, rejection, ok
	}
	machines := make([]wire.CalResourceState, len(rows))
	for i, m := range rows {
		if m.State > wire.CalResourceInactive {
			rejection, ok := reject(wire.RejectInvalidCalendarMachine, i)
			return nil, rejection, ok
		}
		machines[i] = m.State
	}
	return machines, wire.AdmissionRejection{}, true
}

// admitResources 核对机台与人员各恰好一行：状态在枚举内；在岗/停用人员 MaxMachines ∈ [1, 16]、Missing 为 0；人员绑定班次档时下标
// 在范围内，否则下标为 0。
func admitResources(t Tables, nProfiles uint32) ([]wire.CalResourceState, wire.AdmissionRejection, bool) {
	if len(t.Operators) != int(t.OperatorCount) {
		rejection, ok := reject(wire.RejectMalformedBody, 0)
		return nil, rejection, ok
	}
	machines, rejection, ok := admitMachines(t.Machines, t.MachineCount)
	if !ok {
		return nil, rejection, false
	}
	for i, o := range t.Operators {
		if !operatorRowValid(o, nProfiles, false) {
			rejection, ok := reject(wire.RejectInvalidCalendarOperator, i)
			return nil, rejection, ok
		}
	}
	return machines, wire.AdmissionRejection{}, true
}

// admitDowntimes 核对停机行（机台下标在范围内、正时长），并按机台合并成并集（相交与首尾相接都合并）。
func admitDowntimes(t Tables) ([][]Span, wire.AdmissionRejection, bool) {
	byMachine := make([][]Span, t.MachineCount)
	for i, d := range t.Downtimes {
		if d.MachineIdx >= t.MachineCount || d.EndUs <= d.StartUs {
			rejection, ok := reject(wire.RejectInvalidDowntimeRow, i)
			return nil, rejection, ok
		}
		byMachine[d.MachineIdx] = append(byMachine[d.MachineIdx], Span{StartUs: d.StartUs, EndUs: d.EndUs})
	}
	for m, spans := range byMachine {
		byMachine[m] = union(spans)
	}
	return byMachine, wire.AdmissionRejection{}, true
}

// Downtimes 是机台 machine（< MachineCount）准入时合并好的停机并集：按起点升序，段间既不相交也不首尾相接。
// 返回共享引用，调用方只读。
func (c Calendar) Downtimes(machine uint32) []Span { return c.downtimes[machine] }

func union(spans []Span) []Span {
	slices.SortFunc(spans, func(a, b Span) int { return cmp.Compare(a.StartUs, b.StartUs) })
	var out []Span
	for _, s := range spans {
		if n := len(out); n > 0 && s.StartUs <= out[n-1].EndUs {
			out[n-1].EndUs = max(out[n-1].EndUs, s.EndUs)
		} else {
			out = append(out, s)
		}
	}
	return out
}
