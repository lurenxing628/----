package project

import (
	"math/rand"

	"aps/solver_go/internal/wire"
)

// 占用对照、属性测试共用的随机帧：全部时刻、行、班段、停机都落在分钟网格上，偶尔整帧日历未读。

// occRandomFrame 生成一帧随机占用请求。
func occRandomFrame(rng *rand.Rand) *occTestFrame {
	states := []wire.CalResourceState{wire.CalResourceActive, wire.CalResourceActive, wire.CalResourceInactive, wire.CalResourceMissing}
	machines := make([]wire.CalResourceState, 1+rng.Intn(3))
	for i := range machines {
		machines[i] = states[rng.Intn(len(states))]
	}
	operators := make([]wire.CalOperatorRow, 1+rng.Intn(2))
	maxK := 1
	for i := range operators {
		operators[i].State = states[rng.Intn(len(states))]
		if operators[i].State != wire.CalResourceMissing {
			switch rng.Intn(8) {
			case 0, 1:
				operators[i].MaxMachines = 1
			case 2, 3:
				operators[i].MaxMachines = 2
			case 4, 5:
				operators[i].MaxMachines = 3
			case 6:
				operators[i].MaxMachines = 4
			default:
				operators[i].MaxMachines = uint8(5 + rng.Intn(12))
			}
			maxK = max(maxK, int(operators[i].MaxMachines))
		}
		if rng.Intn(4) == 0 {
			operators[i].Shift = wire.CalShiftInvalid
		}
	}
	f := newOccTestFrame(wire.BitPlanOccupancy, machines, operators)
	for d := occTestDay0 - 1; d <= occTestDay0+5; d++ {
		if rng.Intn(2) == 0 {
			f.req.CalGlobalDays = append(f.req.CalGlobalDays, wire.CalGlobalDayRow{
				Day: d, Holiday: rng.Intn(4) == 0, AllowNormal: rng.Intn(3) > 0, AllowUrgent: rng.Intn(2) == 0,
				EffBp: 10000, PeriodSet: uint32(rng.Intn(3)),
			})
		}
	}
	for o := range operators {
		for d := occTestDay0 - 1; d <= occTestDay0+5; d++ {
			if rng.Intn(4) == 0 {
				f.req.CalPersonalDays = append(f.req.CalPersonalDays, wire.CalPersonalDayRow{
					OperatorIdx: uint32(o), Day: d, AllowNormal: rng.Intn(2) == 0, AllowUrgent: rng.Intn(2) == 0,
					EffBp: 10000, PeriodSet: uint32(rng.Intn(3)),
				})
			}
		}
	}
	for m := range machines {
		for k := rng.Intn(3); k > 0; k-- {
			lo := occAt(-1, int64(rng.Intn(7*1440)))
			f.req.Downtimes = append(f.req.Downtimes, wire.DowntimeInputRow{
				MachineIdx: uint32(m), StartUs: lo, EndUs: lo + int64(30+rng.Intn(600))*occTestMinute,
			})
		}
	}
	for k := 1 + rng.Intn(2); k > 0; k-- {
		lo := occAt(0, int64(rng.Intn(4*1440)))
		length := int64(1 + rng.Intn(2*1440))
		if rng.Intn(10) == 0 {
			length = 0
		}
		hi := min(lo+length*occTestMinute, occAt(6, 0))
		f.req.OccSources = append(f.req.OccSources, wire.OccSourceInputRow{WindowIdx: f.window(lo, hi), CrossWindow: rng.Intn(2) == 0})
	}
	nRows := 1 + rng.Intn(14)
	if maxK > 4 {
		nRows = max(nRows, maxK+2)
	}
	nOps := min(max(6, maxK+2), nRows)
	// 每两行同一行秩、段序各为 0 与 1，于是 (行秩, 段序) 两两不同，同行秩的两段仍可在同一主体上并列。
	for r := 0; r < nRows; r++ {
		source := uint32(rng.Intn(len(f.req.OccSources)))
		w := f.req.Windows[f.req.OccSources[source].WindowIdx]
		minute := func(lo, hi int64) int64 { return lo + int64(rng.Intn(int((hi-lo)/occTestMinute)+1))*occTestMinute }
		var lo, hi int64
		if w.StartUs == w.EndExclUs {
			lo, hi = minute(w.StartUs-600*occTestMinute, w.StartUs-occTestMinute), minute(w.StartUs+occTestMinute, w.StartUs+600*occTestMinute)
		} else {
			lo = minute(w.StartUs-600*occTestMinute, w.EndExclUs-occTestMinute)
			hi = minute(max(lo, w.StartUs)+occTestMinute, w.EndExclUs+600*occTestMinute)
		}
		machine, operator := rng.Intn(len(machines)+1)-1, rng.Intn(len(operators)+1)-1
		a := f.arrangement(lo, hi, uint32(rng.Intn(nOps)), machine, operator)
		f.req.OccRows = append(f.req.OccRows, wire.OccRowInputRow{
			ArrangementIdx: a, SourceIdx: source, IsActual: rng.Intn(3) == 0, RowRank: uint32(r / 2), SegmentOrder: uint32(r % 2),
		})
	}
	for s := range f.req.OccSources {
		for _, operator := range []bool{false, true} {
			count := len(machines)
			if operator {
				count = len(operators)
			}
			for idx := 0; idx < count; idx++ {
				if rng.Intn(4) == 0 {
					continue
				}
				segments := rng.Intn(2) == 0
				f.req.OccSubjects = append(f.req.OccSubjects, wire.OccSubjectInputRow{
					SourceIdx: uint32(s), IsOperator: operator, ResourceIdx: uint32(idx), NeedSegments: segments,
					SegmentsMultiOnly: segments && rng.Intn(2) == 0, NeedConflictSegments: rng.Intn(2) == 0, NeedDayCells: rng.Intn(2) == 0,
				})
			}
		}
	}
	for s, subject := range f.req.OccSubjects {
		w := f.req.Windows[f.req.OccSources[subject.SourceIdx].WindowIdx]
		span := func() (int64, int64) {
			n := int((w.EndExclUs - w.StartUs) / occTestMinute)
			a, b := rng.Intn(n+1), rng.Intn(n+1)
			return w.StartUs + int64(min(a, b))*occTestMinute, w.StartUs + int64(max(a, b))*occTestMinute
		}
		f.req.OccQueries = append(f.req.OccQueries, wire.OccQueryInputRow{
			SubjectIdx: uint32(s), LowUs: w.StartUs, HighUs: w.EndExclUs, Whole: true, NeedDetails: rng.Intn(2) == 0,
		})
		lo, hi := span()
		f.req.OccQueries = append(f.req.OccQueries, wire.OccQueryInputRow{SubjectIdx: uint32(s), LowUs: lo, HighUs: hi, NeedDetails: true})
		lo, hi = span()
		f.req.OccQueries = append(f.req.OccQueries, wire.OccQueryInputRow{SubjectIdx: uint32(s), Grain: wire.OccGrainShift, LowUs: lo, HighUs: hi})
	}
	if rng.Intn(8) == 0 {
		f.unread()
	}
	return f
}

// unread 把帧的日历上下文换成未读：动态日历表与停机清空，保留与计数等长的静态机台与人员目录（清班次）。
func (f *occTestFrame) unread() {
	r := &f.req
	r.CalUnread = true
	r.CalFirstDay, r.CalLastDay, r.CalDefaultPeriodSet = 0, 0, 0
	r.CalPeriodSets, r.CalPeriods, r.CalGlobalDays, r.CalPersonalDays = nil, nil, nil, nil
	r.CalShiftProfiles, r.CalShiftDays, r.Downtimes = nil, nil, nil
	for i := range r.CalOperators {
		r.CalOperators[i].Shift = wire.CalShiftNone
		r.CalOperators[i].ShiftProfileIdx = 0
	}
}
