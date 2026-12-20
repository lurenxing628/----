package project

import (
	"cmp"
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// occCellSpec 是一个待输出的单元格：主体、区间、是否整窗计数、是否带详情，以及算好的行数与工序数。
type occCellSpec struct {
	subject    uint32
	lo, hi     int64
	whole      bool
	details    bool
	tasks, ops uint32
}

// countCells 给每个单元格填行数与工序数。整窗取主体全部行与不同工序；点区间为 0；其余是与 (lo, hi) 严格相交的行数，
// 以及“相交的工序并集段数 − 同工序相邻两段都相交的空隙数”。空隙计数按查询终点离线扫描，树状数组按空隙起点计数。
func countCells(models []occModel, specs []occCellSpec) {
	bySubject := make([][]int, len(models))
	for i, c := range specs {
		bySubject[c.subject] = append(bySubject[c.subject], i)
	}
	for s, idxs := range bySubject {
		models[s].count(specs, idxs)
	}
}

func (m *occModel) count(specs []occCellSpec, idxs []int) {
	var open []int
	for _, i := range idxs {
		c := &specs[i]
		switch {
		case c.whole:
			c.tasks, c.ops = uint32(len(m.rows)), m.opCount
		case c.lo < c.hi:
			c.tasks = uint32(countBelow(m.starts, c.hi) - countAtMost(m.ends, c.lo))
			c.ops = uint32(countBelow(m.pieceLo, c.hi) - countAtMost(m.pieceHi, c.lo))
			open = append(open, i)
		}
	}
	if len(m.gaps) == 0 {
		return
	}
	slices.SortFunc(open, func(a, b int) int { return cmp.Compare(specs[a].hi, specs[b].hi) })
	gaps := slices.Clone(m.gaps)
	slices.SortFunc(gaps, func(a, b calendar.Span) int { return cmp.Compare(a.EndUs, b.EndUs) })
	keys := make([]int64, len(gaps))
	for i, g := range gaps {
		keys[i] = g.StartUs
	}
	slices.Sort(keys)
	tree := make([]uint32, len(keys)+1)
	inserted, j := uint32(0), 0
	for _, i := range open {
		c := &specs[i]
		for ; j < len(gaps) && gaps[j].EndUs < c.hi; j++ {
			for k := countBelow(keys, gaps[j].StartUs) + 1; k < len(tree); k += k & -k {
				tree[k]++
			}
			inserted++
		}
		var atMost uint32
		for k := countAtMost(keys, c.lo); k > 0; k -= k & -k {
			atMost += tree[k]
		}
		c.ops -= inserted - atMost
	}
}

func (m *occModel) cellRow(c occCellSpec, resp *wire.ProjectResponse) wire.OccCellRow {
	v := m.measure(c.lo, c.hi)
	row := wire.OccCellRow{
		SpanOccupiedUs: v[0], SpanSummedUs: v[1], CapUs: v[2], OccupiedUs: v[3], LoadUs: v[4],
		SpanExcessUs: v[5], ConflictOverlapSpanUs: v[6], AvailExcessUs: v[7], ConflictAvailOverlapUs: v[8],
		KnownSpanUs: v[9], ActualUs: v[10], ActualOutsideUs: v[11], ActualUnknownUs: v[12],
		ZeroCapTrueUs: v[13], ZeroCapUnknownUs: v[14],
		TaskCount: c.tasks, OperationCount: c.ops, HasKnownCoverage: m.proj.KnownMeets(c.lo, c.hi),
	}
	if c.details {
		row.DetailCount, row.SpanCount = m.appendDetails(c.lo, c.hi, resp)
	}
	return row
}

func (m *occModel) dayCellRow(c occCellSpec) wire.OccDayCellRow {
	v := m.measure(c.lo, c.hi)
	return wire.OccDayCellRow{
		SpanOccupiedUs: v[0], SpanSummedUs: v[1], CapUs: v[2], OccupiedUs: v[3], LoadUs: v[4],
		SpanExcessUs: v[5], ConflictOverlapSpanUs: v[6], AvailExcessUs: v[7], ConflictAvailOverlapUs: v[8],
		KnownSpanUs: v[9], ActualUs: v[10], ActualOutsideUs: v[11], ActualUnknownUs: v[12],
		ZeroCapTrueUs: v[13], ZeroCapUnknownUs: v[14],
		TaskCount: c.tasks, OperationCount: c.ops, HasKnownCoverage: m.proj.KnownMeets(c.lo, c.hi),
	}
}

// occDay 是来源窗口第 idx 个自然日裁到查询区间后的片段。
type occDay struct {
	lo, hi int64
	idx    int
}

// daysIn 给出与 [lo, hi] 相交的自然日并裁到它；点查询保留它碰到的日（零点上碰到前后两日）。
func (m *occModel) daysIn(lo, hi int64) []occDay {
	point := lo == hi
	days := m.proj.Days
	first := sort.Search(len(days), func(i int) bool { return days[i].EndUs > lo || point && days[i].EndUs == lo })
	var out []occDay
	for i := first; i < len(days) && (days[i].StartUs < hi || point && days[i].StartUs == hi); i++ {
		out = append(out, occDay{lo: max(lo, days[i].StartUs), hi: min(hi, days[i].EndUs), idx: i})
	}
	return out
}

// occBucket 是一个班次粒度的桶：班段按策略日分组的并集，或休息、未证覆盖的占位。
type occBucket struct {
	lo, hi      int64
	group       int32
	placeholder wire.OccPlaceholder
}

// shiftBuckets 把 [lo, hi] 里各自然日的许可班段裁到当日片段后按策略日分组求并；片段里不在可证覆盖里的每个最大连续段记未知，
// 片段里没有许可班段时其中落在可证覆盖里的各段记休息（已知日即整段；Invalid 日是两类许可都关或资源停用的跨夜尾段）。
// 点片段按该时刻是否落在可证覆盖里记一个零长的休息或未知。占位以所在自然日分组，全部桶按 (起, 止) 稳定排序。
func (m *occModel) shiftBuckets(lo, hi int64) []occBucket {
	var buckets, shifts []occBucket
	known := m.proj.Known
	for _, d := range m.daysIn(lo, hi) {
		day := m.proj.Days[d.idx]
		has := false
		for _, p := range m.proj.Pieces[m.dayFirst[d.idx] : m.dayFirst[d.idx]+int(day.PieceCount)] {
			if first, last := max(d.lo, p.StartUs), min(d.hi, p.EndUs); first < last && (p.AllowNormal || p.AllowUrgent) {
				shifts = append(shifts, occBucket{lo: first, hi: last, group: p.PolicyDay})
				has = true
			}
		}
		if d.lo == d.hi {
			kind := wire.OccPeriodUnknown
			if m.proj.KnownMeets(d.lo, d.hi) {
				kind = wire.OccPeriodRest
			}
			buckets = append(buckets, occBucket{lo: d.lo, hi: d.hi, group: day.Day, placeholder: kind})
			continue
		}
		cursor := d.lo
		for i := sort.Search(len(known), func(i int) bool { return known[i].EndUs > d.lo }); i < len(known) && known[i].StartUs < d.hi; i++ {
			first, last := max(known[i].StartUs, d.lo), min(known[i].EndUs, d.hi)
			if cursor < first {
				buckets = append(buckets, occBucket{lo: cursor, hi: first, group: day.Day, placeholder: wire.OccPeriodUnknown})
			}
			if !has {
				buckets = append(buckets, occBucket{lo: first, hi: last, group: day.Day, placeholder: wire.OccPeriodRest})
			}
			cursor = last
		}
		if cursor < d.hi {
			buckets = append(buckets, occBucket{lo: cursor, hi: d.hi, group: day.Day, placeholder: wire.OccPeriodUnknown})
		}
	}
	slices.SortStableFunc(shifts, func(a, b occBucket) int { return cmp.Or(cmp.Compare(a.group, b.group), cmp.Compare(a.lo, b.lo)) })
	for i, s := range shifts {
		if last := len(buckets) - 1; i > 0 && shifts[i-1].group == s.group && s.lo <= buckets[last].hi {
			buckets[last].hi = max(buckets[last].hi, s.hi)
			continue
		}
		buckets = append(buckets, s)
	}
	slices.SortStableFunc(buckets, func(a, b occBucket) int { return cmp.Or(cmp.Compare(a.lo, b.lo), cmp.Compare(a.hi, b.hi)) })
	return buckets
}

// occSweepEntry 是冲突扫描的一项：一条行（或它落在班段内的一片）及其工序、行秩与是否实绩。
type occSweepEntry struct {
	lo, hi int64
	op     uint32
	rank   uint32
	actual bool
}

type occConflictSpan struct {
	lo, hi int64
	ops    []uint32
	ranks  []uint32
}

// appendDetails 给出与 (lo, hi) 严格相交的行（按行序）：裁到区间的跨度与其中落在许可班段内的时长；再给出两类冲突段——
// 按班段裁剪的片段扫描，与按预约跨度扫描。返回详情行数与冲突段数。
func (m *occModel) appendDetails(lo, hi int64, resp *wire.ProjectResponse) (uint32, uint32) {
	hits := m.overlapping(lo, hi)
	var inside, reserved []occSweepEntry
	for _, i := range hits {
		r := m.rows[i]
		first, last := max(r.lo, lo), min(r.hi, hi)
		var total int64
		for _, s := range m.allowedIn(first, last) {
			a, b := max(first, s.StartUs), min(last, s.EndUs)
			total += b - a
			inside = append(inside, occSweepEntry{lo: a, hi: b, op: r.op, rank: r.rank, actual: r.actual})
		}
		resp.OccDetails = append(resp.OccDetails, wire.OccDetailRow{OccRowIdx: r.idx, SpanStartUs: first, SpanEndUs: last, InsideUs: total})
		reserved = append(reserved, occSweepEntry{lo: r.lo, hi: r.hi, op: r.op, rank: r.rank, actual: r.actual})
	}
	spans := appendSpans(wire.OccSpanCalendar, occSweep(inside, lo, hi, m.cap), resp) +
		appendSpans(wire.OccSpanReservation, occSweep(reserved, lo, hi, m.cap), resp)
	return uint32(len(hits)), spans
}

func appendSpans(kind wire.OccSpanKind, spans []occConflictSpan, resp *wire.ProjectResponse) uint32 {
	for _, s := range spans {
		resp.OccSpans = append(resp.OccSpans, wire.OccSpanRow{
			Kind: kind, StartUs: s.lo, EndUs: s.hi, OpCount: uint32(len(s.ops)), RowCount: uint32(len(s.ranks)),
		})
		for _, op := range s.ops {
			resp.OccSpanOps = append(resp.OccSpanOps, wire.OccOpRow{OpIdx: op})
		}
		for _, rank := range s.ranks {
			resp.OccSpanRowRanks = append(resp.OccSpanRowRanks, wire.OccRowRankRow{RowRank: rank})
		}
	}
	return uint32(len(spans))
}

// occSweep 扫描各项在 [lo, hi] 内的并发：cap > 0 且某段时间里有计划项活跃、活跃项分属不同工序数超过 cap 时成一段冲突，
// 工序与行秩各自升序去重；首尾相接且两张表都相同的段合并。cap == 0（缺失人员）不生成未证冲突。
func occSweep(entries []occSweepEntry, lo, hi int64, cap uint8) []occConflictSpan {
	if cap == 0 {
		return nil
	}
	type event struct {
		at  int64
		idx int
		add bool
	}
	events := make([]event, 0, 2*len(entries))
	for i, e := range entries {
		events = append(events, event{max(lo, e.lo), i, true}, event{min(hi, e.hi), i, false})
	}
	slices.SortFunc(events, func(a, b event) int { return cmp.Compare(a.at, b.at) })
	var out []occConflictSpan
	var active []int
	var prev int64
	plannedActive := 0
	for k := 0; k < len(events); {
		at := events[k].at
		if plannedActive > 0 {
			ops, ranks := make([]uint32, 0, len(active)), make([]uint32, 0, len(active))
			for _, i := range active {
				ops, ranks = append(ops, entries[i].op), append(ranks, entries[i].rank)
			}
			slices.Sort(ops)
			slices.Sort(ranks)
			ops, ranks = slices.Compact(ops), slices.Compact(ranks)
			if len(ops) > int(cap) {
				if last := len(out) - 1; last >= 0 && out[last].hi == prev && slices.Equal(out[last].ops, ops) &&
					slices.Equal(out[last].ranks, ranks) {
					out[last].hi = at
				} else {
					out = append(out, occConflictSpan{lo: prev, hi: at, ops: ops, ranks: ranks})
				}
			}
		}
		for ; k < len(events) && events[k].at == at; k++ {
			e := events[k]
			if !entries[e.idx].actual {
				if e.add {
					plannedActive++
				} else {
					plannedActive--
				}
			}
			if e.add {
				active = append(active, e.idx)
			} else {
				j := slices.Index(active, e.idx)
				active[j] = active[len(active)-1]
				active = active[:len(active)-1]
			}
		}
		prev = at
	}
	return out
}

// appendSegments 输出 c 的扫描段（层数大于 0 的段）；只要并发段时丢弃单层段，返回是否丢弃过。
func (m *occModel) appendSegments(multiOnly bool, resp *wire.ProjectResponse) bool {
	truncated := false
	for _, r := range m.runs {
		switch {
		case r.layers == 0:
		case multiOnly && r.layers == 1:
			truncated = true
		default:
			resp.OccSegments = append(resp.OccSegments, wire.OccSegmentRow{StartUs: r.lo, EndUs: r.hi, Layers: r.layers})
		}
	}
	return truncated
}

// appendConflictSegments 输出超容（q > 0）且落在许可班段内的块，每块在严格落在块内的工序并集端点处再切分；
// 子段的层数取所在块的真实冲突层数（q + cap），工序取并集与子段相交的工序（工序秩升序）。
func (m *occModel) appendConflictSegments(resp *wire.ProjectResponse) {
	var blocks []occRun
	for _, r := range m.excess {
		if r.layers == 0 {
			continue
		}
		for _, a := range m.allowedIn(r.lo, r.hi) {
			blocks = append(blocks, occRun{lo: max(r.lo, a.StartUs), hi: min(r.hi, a.EndUs), layers: r.layers + uint32(m.cap)})
		}
	}
	byStart := slices.Clone(m.opPieces)
	slices.SortFunc(byStart, func(a, b occOpPiece) int { return cmp.Compare(a.lo, b.lo) })
	var points []int64
	for _, p := range m.opPieces {
		points = append(points, p.lo, p.hi)
	}
	slices.Sort(points)
	points = slices.Compact(points)
	var active []occOpPiece
	next := 0
	for _, b := range blocks {
		cuts := append(append([]int64{b.lo}, points[countAtMost(points, b.lo):countBelow(points, b.hi)]...), b.hi)
		for c := 0; c+1 < len(cuts); c++ {
			x := cuts[c]
			for ; next < len(byStart) && byStart[next].lo <= x; next++ {
				active = append(active, byStart[next])
			}
			active = slices.DeleteFunc(active, func(p occOpPiece) bool { return p.hi <= x })
			ops := make([]uint32, len(active))
			for i, p := range active {
				ops[i] = p.op
			}
			slices.Sort(ops)
			resp.OccConflictSegments = append(resp.OccConflictSegments, wire.OccConflictSegmentRow{
				StartUs: x, EndUs: cuts[c+1], Layers: b.layers, OpCount: uint32(len(ops)),
			})
			for _, op := range ops {
				resp.OccConflictSegmentOps = append(resp.OccConflictSegmentOps, wire.OccOpRow{OpIdx: op})
			}
		}
	}
}
