package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 占用暴力对照的逐分钟主体模型：主体的行、各分钟的层数 c 与 c'、许可班段 A、可证覆盖 K、实绩与零容量，以及区间上的
// 17 列测度、计数与覆盖标志。输出表（详情、桶、段）由 occupancy_oracle_test.go 在这份模型上按定义重算。

// occOracleRow 是一条裁到窗口的行，按分钟下标记区间。
type occOracleRow struct {
	idx            uint32
	lo, hi         int64
	fullLo, fullHi int64
	op             uint32
	actual         bool
	rank, seg      uint32
}

// occOracleSubject 是逐分钟展开的主体：第 i 分钟是 [ws+i·分, ws+(i+1)·分)。
type occOracleSubject struct {
	ws, we               int64
	proj                 calendar.Projection
	rows                 []occOracleRow
	allowed, known       []bool
	group                []int32
	layers, conflict     []int64
	actual, zeroT, zeroU []bool
	opsAt                [][]uint32
	pieces               []occOraclePiece
}

// occOraclePiece 是一道工序逐分钟连成的一段占用。
type occOraclePiece struct {
	op     uint32
	lo, hi int64
}

func occMinutes(lo, hi int64) int { return int((hi - lo) / occTestMinute) }

func occFlagOf(b bool) int64 {
	if b {
		return 1
	}
	return 0
}

func newOccOracleSubject(f *occTestFrame, cal calendar.Calendar, subject wire.OccSubjectInputRow, hits *coverage) occOracleSubject {
	source := f.req.OccSources[subject.SourceIdx]
	w := f.req.Windows[source.WindowIdx]
	kind := wire.CalSubjectMachine
	if subject.IsOperator {
		kind = wire.CalSubjectOperator
	}
	cs := calendar.Subject{Kind: kind, Idx: subject.ResourceIdx}
	switch cal.State(cs) {
	case wire.CalResourceInactive:
		hits.add("停用主体", true)
	case wire.CalResourceMissing:
		hits.add("缺失主体", true)
	}
	if w.StartUs == w.EndExclUs {
		hits.add("点窗口", true)
	}
	if cal.Unread() {
		hits.add("日历未读", true)
	}
	o := occOracleSubject{ws: w.StartUs, we: w.EndExclUs, proj: cal.Project(cs, w.StartUs, w.EndExclUs)}
	for r, row := range f.req.OccRows {
		a := f.req.Arrangements[row.ArrangementIdx]
		mine := row.SourceIdx == subject.SourceIdx &&
			(!subject.IsOperator && a.HasMachine && a.MachineIdx == subject.ResourceIdx ||
				subject.IsOperator && a.HasOperator && a.OperatorIdx == subject.ResourceIdx)
		if mine {
			o.rows = append(o.rows, occOracleRow{
				idx: uint32(r), lo: max(a.StartUs, o.ws), hi: min(a.EndUs, o.we), fullLo: a.StartUs, fullHi: a.EndUs,
				op: a.OpIdx, actual: row.IsActual, rank: row.RowRank, seg: row.SegmentOrder,
			})
		}
	}
	slices.SortStableFunc(o.rows, func(a, b occOracleRow) int {
		return cmp.Or(cmp.Compare(a.lo, b.lo), cmp.Compare(a.hi, b.hi), cmp.Compare(a.rank, b.rank), cmp.Compare(a.seg, b.seg))
	})
	n := occMinutes(o.ws, o.we)
	o.allowed, o.known, o.group = occCalendarMinutes(o.proj, o.ws, n)
	o.layers, o.conflict = make([]int64, n), make([]int64, n)
	o.actual, o.zeroT, o.zeroU = make([]bool, n), make([]bool, n), make([]bool, n)
	o.opsAt = make([][]uint32, n)
	actualOps, plannedOps := map[uint32]bool{}, false
	for _, r := range o.rows {
		if r.actual {
			actualOps[r.op] = true
		} else {
			plannedOps = true
		}
	}
	if len(actualOps) > 1 && plannedOps {
		hits.add("多道实绩工序且有计划", true)
	}
	if len(actualOps) > 1 && !plannedOps {
		hits.add("多道实绩工序且无计划", true)
	}
	for i := 0; i < n; i++ {
		t := o.ws + int64(i)*occTestMinute
		var ops, plannedAt []uint32
		actualOnly := map[uint32]bool{}
		for _, r := range o.rows {
			if r.lo <= t && t < r.hi {
				ops = append(ops, r.op)
				if r.actual {
					o.actual[i] = true
					actualOnly[r.op] = true
				} else {
					plannedAt = append(plannedAt, r.op)
				}
			}
		}
		slices.Sort(ops)
		ops = slices.Compact(ops)
		o.opsAt[i] = ops
		o.layers[i] = int64(len(ops))
		switch {
		case len(actualOps) <= 1:
			o.conflict[i] = o.layers[i]
		case !plannedOps:
			o.conflict[i] = occFlagOf(o.actual[i])
		default:
			slices.Sort(plannedAt)
			plannedAt = slices.Compact(plannedAt)
			envelope := false
			for op := range actualOnly {
				envelope = envelope || !slices.Contains(plannedAt, op)
			}
			o.conflict[i] = int64(len(plannedAt)) + occFlagOf(envelope)
		}
	}
	o.zeroCapacity(cal, cs, source.CrossWindow, hits)
	for op := uint32(0); op < 4; op++ {
		inside := false
		for i := 0; i <= n; i++ {
			now := i < n && slices.Contains(o.opsAt[i], op)
			t := o.ws + int64(i)*occTestMinute
			if now && !inside {
				o.pieces = append(o.pieces, occOraclePiece{op: op, lo: t})
			}
			if !now && inside {
				o.pieces[len(o.pieces)-1].hi = t
			}
			inside = now
		}
	}
	return o
}

// occKnownAt 逐段扫描可证覆盖：时刻 t 落在某段 [StartUs, EndUs) 里，或恰是点窗口的零长段。
func occKnownAt(known []calendar.Span, t int64) bool {
	for _, k := range known {
		if k.StartUs <= t && t < k.EndUs || k.StartUs == t && k.EndUs == t {
			return true
		}
	}
	return false
}

// occCalendarMinutes 从投影逐分钟读出 A、K 与 A 所属的策略日。
func occCalendarMinutes(p calendar.Projection, start int64, n int) ([]bool, []bool, []int32) {
	allowed, known, group := make([]bool, n), make([]bool, n), make([]int32, n)
	for i := 0; i < n; i++ {
		t := start + int64(i)*occTestMinute
		known[i] = occKnownAt(p.Known, t)
		for _, piece := range p.Pieces {
			if piece.StartUs <= t && t < piece.EndUs && (piece.AllowNormal || piece.AllowUrgent) {
				allowed[i], group[i] = true, piece.PolicyDay
			}
		}
	}
	return allowed, known, group
}

// zeroCapacity 按定义逐分钟判定零容量计划行：先只看窗口内，伸出窗口的行再在外扩后的分钟上重判。
func (o *occOracleSubject) zeroCapacity(cal calendar.Calendar, s calendar.Subject, cross bool, hits *coverage) {
	type judged struct {
		row     occOracleRow
		confirm bool
	}
	var results, pending []judged
	leftMin, rightMax := o.ws, o.we
	inWindow := func(t int64) (int, bool) {
		i := occMinutes(o.ws, t)
		return i, t >= o.ws && t < o.we
	}
	for _, r := range o.rows {
		if r.actual {
			continue
		}
		hit, covered := 0, 0
		for t := r.fullLo; t < r.fullHi; t += occTestMinute {
			if i, ok := inWindow(t); ok {
				hit += int(occFlagOf(o.allowed[i]))
				covered += int(occFlagOf(o.known[i]))
			}
		}
		switch {
		case hit > 0:
		case covered == occMinutes(r.fullLo, r.fullHi):
			results = append(results, judged{r, true})
		case r.fullLo < o.ws || r.fullHi > o.we:
			pending = append(pending, judged{r, false})
			leftMin, rightMax = min(leftMin, r.fullLo), max(rightMax, r.fullHi)
		default:
			results = append(results, judged{r, false})
		}
	}
	var leftA, leftK, rightA, rightK []bool
	if len(pending) > 0 && !cross {
		hits.add("不跨窗的伸出行", true)
	}
	if len(pending) > 0 && cross {
		if leftMin < o.ws && cal.Covers(leftMin, o.ws) {
			leftA, leftK, _ = occCalendarMinutes(cal.Project(s, leftMin, o.ws), leftMin, occMinutes(leftMin, o.ws))
			hits.add("跨窗外扩", true)
		} else if leftMin < o.ws {
			hits.add("外扩越出视界", true)
		}
		if rightMax > o.we && cal.Covers(o.we, rightMax) {
			rightA, rightK, _ = occCalendarMinutes(cal.Project(s, o.we, rightMax), o.we, occMinutes(o.we, rightMax))
			hits.add("跨窗外扩", true)
		} else if rightMax > o.we {
			hits.add("外扩越出视界", true)
		}
	}
	for _, p := range pending {
		hit, covered := 0, 0
		for t := p.row.fullLo; t < p.row.fullHi; t += occTestMinute {
			var a, k bool
			switch i, ok := inWindow(t); {
			case ok:
				a, k = o.allowed[i], o.known[i]
			case t < o.ws && leftA != nil:
				j := occMinutes(leftMin, t)
				a, k = leftA[j], leftK[j]
			case t >= o.we && rightA != nil:
				j := occMinutes(o.we, t)
				a, k = rightA[j], rightK[j]
			}
			hit += int(occFlagOf(a))
			covered += int(occFlagOf(k))
		}
		if hit == 0 {
			results = append(results, judged{p.row, covered == occMinutes(p.row.fullLo, p.row.fullHi)})
		}
	}
	for _, j := range results {
		if j.confirm {
			hits.add("零容量确认", true)
		} else {
			hits.add("零容量未知", true)
		}
		for t := max(j.row.fullLo, o.ws); t < min(j.row.fullHi, o.we); t += occTestMinute {
			i, _ := inWindow(t)
			if j.confirm {
				o.zeroT[i] = true
			} else {
				o.zeroU[i] = true
			}
		}
	}
}

// measure 是 [lo, hi) 上 17 列测度的逐分钟和。
func (o *occOracleSubject) measure(lo, hi int64) [17]int64 {
	var v [17]int64
	for t := lo; t < hi; t += occTestMinute {
		i := occMinutes(o.ws, t)
		c, cp := o.layers[i], o.conflict[i]
		a, k, act := o.allowed[i], o.known[i], o.actual[i]
		col := [17]int64{
			occFlagOf(c > 0), c, occFlagOf(a), occFlagOf(c > 0 && a), c * occFlagOf(a),
			cp, occFlagOf(cp > 0), occFlagOf(cp > 1), cp * occFlagOf(a), occFlagOf(cp > 0 && a), occFlagOf(cp > 1 && a),
			occFlagOf(c > 0 && k), occFlagOf(act), occFlagOf(act && k && !a), occFlagOf(act && !k),
			occFlagOf(o.zeroT[i]), occFlagOf(o.zeroU[i]),
		}
		for c := range v {
			v[c] += col[c] * occTestMinute
		}
	}
	return v
}

// counts 是与 [lo, hi) 严格相交的行数与不同工序数；整窗取主体全部行。
func (o *occOracleSubject) counts(lo, hi int64, whole bool, hits *coverage) (uint32, uint32) {
	var tasks uint32
	var ops []uint32
	for _, r := range o.rows {
		if whole || lo < hi && r.lo < hi && r.hi > lo {
			tasks++
			ops = append(ops, r.op)
		}
	}
	slices.Sort(ops)
	if !whole {
		for op := uint32(0); op < 4; op++ {
			pieces := 0
			for _, p := range o.pieces {
				if p.op == op && p.lo < hi && p.hi > lo {
					pieces++
				}
			}
			if pieces > 1 {
				hits.add("同工序空隙", true)
			}
		}
	}
	return tasks, uint32(len(slices.Compact(ops)))
}

// endpoint 判断时刻是否是某道工序占用段的端点。
func (o *occOracleSubject) endpoint(t int64) bool {
	return slices.ContainsFunc(o.pieces, func(p occOraclePiece) bool { return p.lo == t || p.hi == t })
}

// knownCoverage 是 [lo, hi) 是否碰到可证覆盖：正长区间里有一分钟已证；点区间看该时刻。
func (o *occOracleSubject) knownCoverage(lo, hi int64, hits *coverage) bool {
	covered := lo == hi && occKnownAt(o.proj.Known, lo)
	for t := lo; t < hi; t += occTestMinute {
		covered = covered || o.known[occMinutes(o.ws, t)]
	}
	if covered {
		hits.add("碰到可证覆盖的单元格", true)
	} else {
		hits.add("没碰到可证覆盖的单元格", true)
	}
	return covered
}

func occOracleCell(v [17]int64, tasks, ops uint32, covered bool) wire.OccCellRow {
	return wire.OccCellRow{
		SpanOccupiedUs: v[0], SpanSummedUs: v[1], CapUs: v[2], OccupiedUs: v[3], LoadUs: v[4],
		ConflictSummedUs: v[5], ConflictOccupiedUs: v[6], ConflictOverlapSpanUs: v[7], ConflictLoadUs: v[8],
		ConflictAvailOccupiedUs: v[9], ConflictAvailOverlapUs: v[10], KnownSpanUs: v[11], ActualUs: v[12],
		ActualOutsideUs: v[13], ActualUnknownUs: v[14], ZeroCapTrueUs: v[15], ZeroCapUnknownUs: v[16],
		TaskCount: tasks, OperationCount: ops, HasKnownCoverage: covered,
	}
}
