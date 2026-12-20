package calendar

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// layout 排好桶并把人员落到桶上，只登记各桶的日策略来源：全局、失效、各班次档，再逐个有个人行的人员以其班次绑定为底、
// 带上本人的个人行各占一桶；没有个人行的人员直接用其班次绑定对应的底桶。班段留到首次查询时展开。
func layout(t Tables, profiles int) ([]bucket, []operatorRef) {
	buckets := make([]bucket, firstShiftBucket+profiles)
	buckets[invalidBucket].shift = wire.CalShiftInvalid
	for i := range profiles {
		buckets[firstShiftBucket+i] = bucket{shift: wire.CalShiftProfile, profile: uint32(i)}
	}
	operators := make([]operatorRef, len(t.Operators))
	for i, o := range t.Operators {
		var b int
		switch o.Shift {
		case wire.CalShiftNone:
			b = globalBucket
		case wire.CalShiftProfile:
			b = firstShiftBucket + int(o.ShiftProfileIdx)
		case wire.CalShiftInvalid:
			b = invalidBucket
		}
		operators[i] = operatorRef{state: o.State, maxMachines: o.MaxMachines, bucket: b}
	}
	rows := t.PersonalDays
	for lo := 0; lo < len(rows); {
		op := rows[lo].OperatorIdx
		hi := lo + 1
		for hi < len(rows) && rows[hi].OperatorIdx == op {
			hi++
		}
		o := t.Operators[op]
		buckets = append(buckets, bucket{shift: o.Shift, profile: o.ShiftProfileIdx, personal: rows[lo:hi]})
		operators[op].bucket = len(buckets) - 1
		lo = hi
	}
	return buckets, operators
}

// piecesOf 是桶 b 的班段，首次取用时连同失效日位集一起展开并标记，没有班段的桶也只展开一次。
func (c *Calendar) piecesOf(b *bucket) []Piece {
	if !b.built {
		b.pieces, b.invalid = c.overlay(b)
		b.built = true
	}
	return b.pieces
}

// rec 是随机查询（Day）的日策略：二分取桶 b 在策略日 day 的个人行与全局行，按 personalRec 或 baseRec 合成。
// 连续展开（overlay）用单调游标取同样的行，再走同一套合成。
func (c *Calendar) rec(b *bucket, day int32) dayRec {
	if i, ok := slices.BinarySearchFunc(b.personal, day, personalDayCmp); ok {
		return c.personalRec(b.personal[i])
	}
	var global *wire.CalGlobalDayRow
	if i, ok := slices.BinarySearchFunc(c.globalDays, day, globalDayCmp); ok {
		global = &c.globalDays[i]
	}
	return c.baseRec(b, global, day)
}

func personalDayCmp(p wire.CalPersonalDayRow, day int32) int { return cmp.Compare(p.Day, day) }

func globalDayCmp(g wire.CalGlobalDayRow, day int32) int { return cmp.Compare(g.Day, day) }

// personalRec 是个人行所在日的日策略：整日替换，不读班次也不读全局。
func (c *Calendar) personalRec(p wire.CalPersonalDayRow) dayRec {
	return c.rowRec(p.Holiday, p.AllowNormal, p.AllowUrgent, p.EffBp, p.PeriodSet, wire.CalProvPersonal)
}

// baseRec 是没有个人行的日按桶的底合成的日策略，global 是该日的全局行（没有为 nil）：
// 全局：有全局行用行，否则领域默认（周一至周五用默认时段集、10000bp、两类许可都开；周末 0 分钟、两类许可都关）。
// 班次档：在全局日上换成轮换日的时段集，分钟取两者较小者，保留全局的日类型、效率与许可。
// 失效：只有 Invalid 状态。
func (c *Calendar) baseRec(b *bucket, global *wire.CalGlobalDayRow, day int32) dayRec {
	var rec dayRec
	switch b.shift {
	case wire.CalShiftNone:
		rec = c.globalBase(global, day)
	case wire.CalShiftProfile:
		rec = c.shiftRec(c.globalBase(global, day), c.profiles[b.profile], day)
	case wire.CalShiftInvalid:
		rec.policy.State = wire.CalStateInvalid
	}
	return rec
}

func (c *Calendar) globalBase(g *wire.CalGlobalDayRow, day int32) dayRec {
	if g != nil {
		return c.rowRec(g.Holiday, g.AllowNormal, g.AllowUrgent, g.EffBp, g.PeriodSet, wire.CalProvWorkCalendar)
	}
	return c.defaultRec(day)
}

func dayState(minutes uint32, allowNormal, allowUrgent bool) wire.CalDayState {
	if minutes > 0 && (allowNormal || allowUrgent) {
		return wire.CalStateWorking
	}
	return wire.CalStateRest
}

func (c *Calendar) defaultRec(day int32) dayRec {
	if weekday(day) >= 5 {
		return dayRec{
			policy:     DayPolicy{State: wire.CalStateRest, DayType: wire.CalTypeWeekend, EffBp: FullEffBp},
			provenance: wire.CalProvDomainDefault,
		}
	}
	minutes := c.sets[c.defaultSet].minutes
	return dayRec{policy: DayPolicy{
		State: dayState(minutes, true, true), DayType: wire.CalTypeWorkday, WorkMinutes: minutes, EffBp: FullEffBp,
		AllowNormal: true, AllowUrgent: true, HasPeriodSet: true, PeriodSet: c.defaultSet,
	}, provenance: wire.CalProvDomainDefault}
}

func (c *Calendar) rowRec(holiday, allowNormal, allowUrgent bool, effBp uint16, set uint32, provenance wire.CalProvenance) dayRec {
	dayType := wire.CalTypeWorkday
	if holiday {
		dayType = wire.CalTypeHoliday
	}
	minutes := c.sets[set].minutes
	return dayRec{policy: DayPolicy{
		State: dayState(minutes, allowNormal, allowUrgent), DayType: dayType, WorkMinutes: minutes, EffBp: effBp,
		AllowNormal: allowNormal, AllowUrgent: allowUrgent, HasPeriodSet: true, PeriodSet: set,
	}, provenance: provenance}
}

// shiftRec 按非负模取轮换日（锚点之前的日也落在 0..cycle-1）。
func (c *Calendar) shiftRec(base dayRec, p shiftProfile, day int32) dayRec {
	offset := ((int64(day)-int64(p.anchor))%p.cycle + p.cycle) % p.cycle
	set := c.shiftDays[p.first+int(offset)].PeriodSet
	policy := base.policy
	policy.WorkMinutes = min(policy.WorkMinutes, c.sets[set].minutes)
	policy.State = dayState(policy.WorkMinutes, policy.AllowNormal, policy.AllowUrgent)
	policy.HasPeriodSet = true
	policy.PeriodSet = set
	provenance := wire.CalProvDomainDefaultShift
	if base.provenance == wire.CalProvWorkCalendar {
		provenance = wire.CalProvWorkCalendarShift
	}
	return dayRec{policy: policy, provenance: provenance}
}

// windows 把策略日的时段集按 WorkMinutes 从前往后截断成绝对班次窗；分钟用完后的时段不再产出窗口。
func (c *Calendar) windows(policy DayPolicy, day int32) []Span {
	set := c.sets[policy.PeriodSet]
	base := dayStart(day)
	remaining := int64(policy.WorkMinutes)
	var out []Span
	for _, p := range c.periods[set.first : set.first+set.count] {
		lo := int64(p.LowMin)
		hi := min(int64(p.HighMin), lo+remaining)
		out = appendSpan(out, base+lo*minuteUs, base+hi*minuteUs)
		remaining -= hi - lo
	}
	return out
}

// overlay 按策略日升序叠出桶 b 在整个视界上的班段与失效日位集：策略日 d 的窗口只延伸到自然日 d+1，在那里被策略日 d+1 的
// 窗口覆盖（后一日胜出）。Invalid 日没有窗口，既不覆盖前一日跨入的尾段，也不向次日延伸；视界最后一日跨出视界的尾段丢弃。
// 准入保证个人行与全局行按日严格升序且都在视界内，于是逐日推进时两个游标的行首要么就是当日、要么在当日之后：
// 当日有行就取出并前移，个人行覆盖当日时全局游标照样前移，整个视界一遍走完。
func (c *Calendar) overlay(b *bucket) ([]Piece, []uint64) {
	var pieces, pending, today []Piece
	var invalid []uint64
	personal, globals := b.personal, c.globalDays
	for day := c.firstDay; day <= c.lastDay; day++ {
		var global *wire.CalGlobalDayRow
		if len(globals) > 0 && globals[0].Day == day {
			global, globals = &globals[0], globals[1:]
		}
		var rec dayRec
		if len(personal) > 0 && personal[0].Day == day {
			rec, personal = c.personalRec(personal[0]), personal[1:]
		} else {
			rec = c.baseRec(b, global, day)
		}
		off := day - c.firstDay
		if off&63 == 0 {
			invalid = append(invalid, 0)
		}
		if rec.policy.State == wire.CalStateInvalid {
			invalid[off>>6] |= 1 << (off & 63)
		}
		midnight := dayStart(day + 1)
		windows := c.windows(rec.policy, day)
		today = today[:0]
		for _, q := range pending {
			cursor := q.StartUs
			for _, w := range windows {
				today = appendPiece(today, q, cursor, min(q.EndUs, w.StartUs))
				cursor = max(cursor, w.EndUs)
			}
			today = appendPiece(today, q, cursor, q.EndUs)
		}
		pending = pending[:0]
		own := Piece{PolicyDay: day, EffBp: rec.policy.EffBp, AllowNormal: rec.policy.AllowNormal,
			AllowUrgent: rec.policy.AllowUrgent, Provenance: rec.provenance}
		for _, w := range windows {
			today = appendPiece(today, own, w.StartUs, min(w.EndUs, midnight))
			pending = appendPiece(pending, own, max(w.StartUs, midnight), w.EndUs)
		}
		slices.SortFunc(today, func(a, b Piece) int { return pieceStart(a, b.StartUs) })
		for _, p := range today {
			if n := len(pieces); n > 0 && pieces[n-1].EndUs == p.StartUs && pieces[n-1].PolicyDay == p.PolicyDay {
				pieces[n-1].EndUs = p.EndUs
			} else {
				pieces = append(pieces, p)
			}
		}
	}
	return pieces, invalid
}
