package project

import (
	"cmp"
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// occMeasureCount 是每个单元格的测度列数，列序同 wire.OccCellRow 的前 15 列。
const occMeasureCount = 15

// occRow 是一条裁到来源窗口的占用行。
type occRow struct {
	idx       uint32 // OccRows 下标
	lo, hi    int64  // 裁到来源窗口后的区间（点窗口时两端相等）
	fullLo    int64  // 完整未裁剪区间，零容量判定用
	fullHi    int64
	op        uint32
	actual    bool
	rank, seg uint32
}

// occOpPiece 是一道工序在本主体上的并集中的一段。
type occOpPiece struct {
	op     uint32
	lo, hi int64
}

// occModel 是一个主体的全部可查询结构，建一次供它的全部单元格、桶、详情与段读取。
type occModel struct {
	ws, we    int64
	cap       uint8               // 主体容量：机台恒 1；人员取 cal.OperatorCapacity（1..16，Missing 为 0）
	proj      calendar.Projection // 主体在来源窗口上的日历投影；日历未读且不要日格与班次桶时不取，为空
	dayFirst  []int               // proj.Days[i] 的班段在 proj.Pieces 中从 dayFirst[i] 起，共 PieceCount 段
	allowed   []calendar.Span     // A：任一许可的班段并集
	allowedLo []int64             // allowed 各段起点，升序
	allowedHi []int64             // allowed 各段终点，升序
	rows      []occRow            // 按 (lo, hi, rank, seg) 升序
	starts    []int64             // rows 的 lo（已升序）
	ends      []int64             // rows 的 hi 升序
	maxEnd    []int64             // rows 区间上 hi 最大值的线段树（根为 1），首次 overlapping 时建
	opPieces  []occOpPiece        // 各工序并集，按 (op, lo) 升序
	pieceLo   []int64             // opPieces 的起点升序
	pieceHi   []int64             // opPieces 的终点升序
	gaps      []calendar.Span     // 同工序相邻两段之间的空隙 (前段终点, 后段起点)
	opCount   uint32              // 主体上的不同工序数
	runs      []occRun            // c 的分段常数表示
	excess    []occRun            // q = min(P, max(c-cap, 0))（cap==0 时恒 0）的分段常数表示
	cuts      []int64             // 基本划分的断点（升序、可重复），首个为 ws
	prefix    []int64             // 每个断点处 15 列累计测度
	density   []int64             // 每个基本区间 15 列测度的密度
}

func buildOccModel(in occInput, cal calendar.Calendar, projections *frameProjections, subject wire.OccSubjectInputRow,
	members []uint32, needDays bool) occModel {
	source := in.sources[subject.SourceIdx]
	w := in.windows[source.WindowIdx]
	kind := wire.CalSubjectMachine
	cap := uint8(1)
	if subject.IsOperator {
		kind = wire.CalSubjectOperator
		cap = cal.OperatorCapacity(subject.ResourceIdx)
	}
	calSubject := calendar.Subject{Kind: kind, Idx: subject.ResourceIdx}
	m := occModel{ws: w.StartUs, we: w.EndExclUs, cap: cap}
	if !cal.Unread() || needDays {
		m.proj = projections.get(calSubject, source.WindowIdx)
	}
	m.dayFirst = make([]int, len(m.proj.Days))
	next := 0
	for i, d := range m.proj.Days {
		m.dayFirst[i] = next
		next += int(d.PieceCount)
	}
	m.allowed = allowedSpans(m.proj)
	for _, a := range m.allowed {
		m.allowedLo, m.allowedHi = append(m.allowedLo, a.StartUs), append(m.allowedHi, a.EndUs)
	}
	for _, r := range members {
		row := in.rows[r]
		a := in.arrangements[row.ArrangementIdx]
		m.rows = append(m.rows, occRow{
			idx: r, lo: max(m.ws, a.StartUs), hi: min(m.we, a.EndUs), fullLo: a.StartUs, fullHi: a.EndUs,
			op: a.OpIdx, actual: row.IsActual, rank: row.RowRank, seg: row.SegmentOrder,
		})
	}
	slices.SortStableFunc(m.rows, func(a, b occRow) int {
		return cmp.Or(cmp.Compare(a.lo, b.lo), cmp.Compare(a.hi, b.hi), cmp.Compare(a.rank, b.rank), cmp.Compare(a.seg, b.seg))
	})
	for _, r := range m.rows {
		m.starts = append(m.starts, r.lo)
		m.ends = append(m.ends, r.hi)
	}
	slices.Sort(m.ends)
	m.buildOperations()
	m.runs, m.excess = m.layerRuns()
	var actual []calendar.Span
	for _, r := range m.rows {
		if r.actual {
			actual = append(actual, calendar.Span{StartUs: r.lo, EndUs: r.hi})
		}
	}
	zeroTrue, zeroUnknown := m.zeroCapacity(cal, calSubject, source.CrossWindow)
	m.buildPartition(m.proj.Known, occUnion(actual), zeroTrue, zeroUnknown)
	return m
}

// allowedSpans 是投影里任一许可的班段并集（相接也合并）。
func allowedSpans(p calendar.Projection) []calendar.Span {
	var spans []calendar.Span
	for _, piece := range p.Pieces {
		if piece.AllowNormal || piece.AllowUrgent {
			spans = append(spans, calendar.Span{StartUs: piece.StartUs, EndUs: piece.EndUs})
		}
	}
	return occUnion(spans)
}

// occUnion 把区间按起点排序后合并成两两不相接的段（相接也合并）；点窗口里的零长段原样保留，不占时间。
func occUnion(spans []calendar.Span) []calendar.Span {
	slices.SortFunc(spans, func(a, b calendar.Span) int { return cmp.Compare(a.StartUs, b.StartUs) })
	return occUnionOrdered(spans)
}

// occUnionOrdered 把已按 StartUs 升序排好的区间合并成两两不相接的段（相接也合并）；点窗口里的零长段原样保留，不占时间。
func occUnionOrdered(spans []calendar.Span) []calendar.Span {
	var out []calendar.Span
	for _, s := range spans {
		if last := len(out) - 1; last >= 0 && s.StartUs <= out[last].EndUs {
			out[last].EndUs = max(out[last].EndUs, s.EndUs)
			continue
		}
		out = append(out, s)
	}
	return out
}

// overlapping 按行序给出与 [lo, hi) 交集为正长的行下标（点查询没有）：只有起点早于 hi 的前缀行可能相交，在这段前缀上沿 hi 最大值
// 线段树从左到右下降，整棵子树的 hi 都不晚于 lo 时跳过。
func (m *occModel) overlapping(lo, hi int64) []int {
	limit := countBelow(m.starts, hi)
	if lo == hi || limit == 0 {
		return nil
	}
	if m.maxEnd == nil {
		m.maxEnd = make([]int64, 4*len(m.rows))
		m.buildMaxEnd(1, 0, len(m.rows))
	}
	return m.collectOverlapping(1, 0, len(m.rows), limit, lo, nil)
}

func (m *occModel) buildMaxEnd(node, l, r int) {
	if r-l == 1 {
		m.maxEnd[node] = m.rows[l].hi
		return
	}
	mid := (l + r) / 2
	m.buildMaxEnd(2*node, l, mid)
	m.buildMaxEnd(2*node+1, mid, r)
	m.maxEnd[node] = max(m.maxEnd[2*node], m.maxEnd[2*node+1])
}

// collectOverlapping 收集节点 node（覆盖行 [l, r)）里下标小于 limit、hi 晚于 lo 的行。
func (m *occModel) collectOverlapping(node, l, r, limit int, lo int64, out []int) []int {
	if l >= limit || m.maxEnd[node] <= lo {
		return out
	}
	if r-l == 1 {
		return append(out, l)
	}
	mid := (l + r) / 2
	out = m.collectOverlapping(2*node, l, mid, limit, lo, out)
	return m.collectOverlapping(2*node+1, mid, r, limit, lo, out)
}

// buildOperations 求各工序在本主体上的并集（计划段与实绩段一起，相接也合并），以及计数用的段端点与同工序空隙；
// 点窗口里的行裁成零长，只计工序数。
func (m *occModel) buildOperations() {
	byOp := make([]occOpPiece, 0, len(m.rows))
	for _, r := range m.rows {
		byOp = append(byOp, occOpPiece{op: r.op, lo: r.lo, hi: r.hi})
	}
	slices.SortFunc(byOp, func(a, b occOpPiece) int { return cmp.Or(cmp.Compare(a.op, b.op), cmp.Compare(a.lo, b.lo)) })
	for i, p := range byOp {
		if i == 0 || p.op != byOp[i-1].op {
			m.opCount++
		}
		if last := len(m.opPieces) - 1; last >= 0 && m.opPieces[last].op == p.op && p.lo <= m.opPieces[last].hi {
			m.opPieces[last].hi = max(m.opPieces[last].hi, p.hi)
			continue
		}
		if last := len(m.opPieces) - 1; last >= 0 && m.opPieces[last].op == p.op {
			m.gaps = append(m.gaps, calendar.Span{StartUs: m.opPieces[last].hi, EndUs: p.lo})
		}
		m.opPieces = append(m.opPieces, p)
	}
	for _, p := range m.opPieces {
		m.pieceLo = append(m.pieceLo, p.lo)
		m.pieceHi = append(m.pieceHi, p.hi)
	}
	slices.Sort(m.pieceLo)
	slices.Sort(m.pieceHi)
}

// occRun 是层数的一段；layerRuns 给出的段从 ws 起首尾相接，相邻两段层数不同（可含 0 层段）。
type occRun struct {
	lo, hi int64
	layers uint32
}

// layerRuns 一次扫描出 c（活跃不同工序数）与 q（cap>=1 时 min(P, max(c-cap, 0))，cap==0 时恒 0）的分段常数表示。
func (m *occModel) layerRuns() ([]occRun, []occRun) {
	ops := make([]uint32, len(m.rows))
	for i, r := range m.rows {
		ops[i] = r.op
	}
	slices.Sort(ops)
	ops = slices.Compact(ops)
	type event struct {
		at     int64
		op     int
		actual bool
		delta  int32
	}
	events := make([]event, 0, 2*len(m.rows))
	for _, r := range m.rows {
		op, _ := slices.BinarySearch(ops, r.op)
		events = append(events, event{r.lo, op, r.actual, 1}, event{r.hi, op, r.actual, -1})
	}
	slices.SortFunc(events, func(a, b event) int { return cmp.Compare(a.at, b.at) })
	planned, actual := make([]int32, len(ops)), make([]int32, len(ops))
	state := func(op int) (int64, int64) {
		return occFlag(planned[op]+actual[op] > 0), occFlag(planned[op] > 0)
	}
	var activeOps, plannedOps int64
	runs, excess := []occRun{{lo: m.ws, hi: m.ws}}, []occRun{{lo: m.ws, hi: m.ws}}
	for k := 0; k < len(events); {
		at := events[k].at
		runs = extendRun(runs, at, activeOps)
		var q int64
		if m.cap > 0 {
			q = min(plannedOps, max(activeOps-int64(m.cap), 0))
		}
		excess = extendRun(excess, at, q)
		for ; k < len(events) && events[k].at == at; k++ {
			e := events[k]
			a0, p0 := state(e.op)
			if e.actual {
				actual[e.op] += e.delta
			} else {
				planned[e.op] += e.delta
			}
			a1, p1 := state(e.op)
			activeOps, plannedOps = activeOps+a1-a0, plannedOps+p1-p0
		}
	}
	return runs, excess
}

// extendRun 把 [末段终点, at) 以 layers 层接到段序列末尾：层数与末段相同就延长末段。
func extendRun(runs []occRun, at, layers int64) []occRun {
	last := &runs[len(runs)-1]
	if int64(last.layers) == layers {
		last.hi = at
		return runs
	}
	return append(runs, occRun{lo: last.hi, hi: at, layers: uint32(layers)})
}

// allowedIn 是与 (lo, hi) 严格相交的许可段。
func (m *occModel) allowedIn(lo, hi int64) []calendar.Span {
	return m.allowed[countAtMost(m.allowedHi, lo):countBelow(m.allowedLo, hi)]
}

// zeroCapacity 判定零容量计划预约（信号 B），返回裁到窗口后的确认集与未知集。完整区间与窗口内班段有交集的计划行不算；
// 其余行在（来源允许跨窗时外扩后的）班段与可证覆盖上重判：仍无班段交集时，可证覆盖包住整段为确认，否则为未知。
// 外扩只看这些行伸出窗口的两侧与日历可查视界的交集。
func (m *occModel) zeroCapacity(cal calendar.Calendar, s calendar.Subject, cross bool) ([]calendar.Span, []calendar.Span) {
	window := spanSegments(m.allowed)
	var candidates []calendar.Span
	leftMin, rightMax := m.ws, m.we
	for _, r := range m.rows {
		if r.actual {
			continue
		}
		if hit, _ := window.overlap(r.fullLo, r.fullHi); hit > 0 {
			continue
		}
		candidates = append(candidates, calendar.Span{StartUs: r.fullLo, EndUs: r.fullHi})
		leftMin, rightMax = min(leftMin, r.fullLo), max(rightMax, r.fullHi)
	}
	if len(candidates) == 0 {
		return nil, nil
	}
	work, cover := window, spanSegments(m.proj.Known)
	if cross {
		work, cover = m.extend(cal, s, leftMin, rightMax)
	}
	var confirmed, unknown []calendar.Span
	for _, full := range candidates {
		if hit, _ := work.overlap(full.StartUs, full.EndUs); hit > 0 {
			continue
		}
		if covered, _ := cover.overlap(full.StartUs, full.EndUs); covered == full.EndUs-full.StartUs {
			confirmed = append(confirmed, m.clip(full))
		} else {
			unknown = append(unknown, m.clip(full))
		}
	}
	return occUnion(confirmed), occUnion(unknown)
}

// extend 把窗口两侧 [leftMin, ws)、[we, rightMax) 与日历可查视界的交集按时间先后接到窗口的班段与可证覆盖两端
// （仅投影正长交集），三段各自有序，拼接后仍有序。
func (m *occModel) extend(cal calendar.Calendar, s calendar.Subject, leftMin, rightMax int64) (segments, segments) {
	hLo, hHi := cal.Horizon()
	var sides [2]calendar.Projection
	for i, side := range [2]calendar.Span{{StartUs: leftMin, EndUs: m.ws}, {StartUs: m.we, EndUs: rightMax}} {
		lo, hi := max(side.StartUs, hLo), min(side.EndUs, hHi)
		if lo < hi {
			sides[i] = cal.Project(s, lo, hi)
		}
	}
	allowed := slices.Concat(allowedSpans(sides[0]), m.allowed, allowedSpans(sides[1]))
	known := slices.Concat(sides[0].Known, m.proj.Known, sides[1].Known)
	return spanSegments(allowed), spanSegments(known)
}

func (m *occModel) clip(s calendar.Span) calendar.Span {
	return calendar.Span{StartUs: max(s.StartUs, m.ws), EndUs: min(s.EndUs, m.we)}
}

// spanSegments 把升序、互不重叠（可相接）的段交给 segments 求区间重叠时长。
func spanSegments(spans []calendar.Span) segments {
	starts, ends := make([]int64, len(spans)), make([]int64, len(spans))
	for i, s := range spans {
		starts[i], ends[i] = s.StartUs, s.EndUs
	}
	return newSegments(starts, ends)
}

// 基本划分的指示列：c 与 q 是层数/超额数，其余是 0/1。
const (
	occColLayers = iota
	occColExcess
	occColAllowed
	occColKnown
	occColActual
	occColZeroTrue
	occColZeroUnknown
	occColCount
)

type occEvent struct {
	at    int64
	col   int
	delta int64
}

// buildPartition 在全部断点上把主体窗口切成基本区间，区间内各指示列为常数，记下 15 列测度的密度与前缀和。
// 每个事件前记一个断点，同一时刻的多个事件之间是零长区间；末个事件之后各列都归零，累计测度不再增长。
func (m *occModel) buildPartition(known, actual, zeroTrue, zeroUnknown []calendar.Span) {
	var events []occEvent
	add := func(spans []calendar.Span, col int) {
		for _, s := range spans {
			events = append(events, occEvent{s.StartUs, col, 1}, occEvent{s.EndUs, col, -1})
		}
	}
	for col, runs := range [][]occRun{occColLayers: m.runs, occColExcess: m.excess} {
		for _, r := range runs {
			events = append(events, occEvent{r.lo, col, int64(r.layers)}, occEvent{r.hi, col, -int64(r.layers)})
		}
	}
	add(m.allowed, occColAllowed)
	add(known, occColKnown)
	add(actual, occColActual)
	add(zeroTrue, occColZeroTrue)
	add(zeroUnknown, occColZeroUnknown)
	slices.SortFunc(events, func(a, b occEvent) int { return cmp.Compare(a.at, b.at) })
	var v [occColCount]int64
	m.cuts = []int64{m.ws}
	m.prefix = make([]int64, occMeasureCount)
	for _, e := range events {
		last := m.cuts[len(m.cuts)-1]
		d := occDensity(v, m.cap)
		base := len(m.prefix) - occMeasureCount
		for c := 0; c < occMeasureCount; c++ {
			m.prefix = append(m.prefix, m.prefix[base+c]+d[c]*(e.at-last))
		}
		m.density = append(m.density, d[:]...)
		m.cuts = append(m.cuts, e.at)
		v[e.col] += e.delta
	}
}

func occDensity(v [occColCount]int64, cap uint8) [occMeasureCount]int64 {
	c, q := v[occColLayers], v[occColExcess]
	capEff := int64(cap)
	u := min(c, max(capEff, 1))
	a, k, act := v[occColAllowed], v[occColKnown], v[occColActual]
	hasConflict := occFlag(q > 0)
	return [occMeasureCount]int64{
		u, c, capEff * a, u * a, c * a,
		q, hasConflict, q * a, hasConflict * a,
		u * k, act, act * k * (1 - a), act * (1 - k),
		v[occColZeroTrue], v[occColZeroUnknown],
	}
}

func occFlag(b bool) int64 {
	if b {
		return 1
	}
	return 0
}

// measure 是 [lo, hi) 上的 15 列测度：两端的累计值相减，端点落在基本区间内时按密度线性插值。
func (m *occModel) measure(lo, hi int64) [occMeasureCount]int64 {
	var out [occMeasureCount]int64
	a, b := m.cumulative(lo), m.cumulative(hi)
	for c := range out {
		out[c] = b[c] - a[c]
	}
	return out
}

func (m *occModel) cumulative(t int64) [occMeasureCount]int64 {
	i := sort.Search(len(m.cuts), func(j int) bool { return m.cuts[j] > t }) - 1
	var out [occMeasureCount]int64
	for c := range out {
		out[c] = m.prefix[i*occMeasureCount+c]
		if i < len(m.cuts)-1 {
			out[c] += m.density[i*occMeasureCount+c] * (t - m.cuts[i])
		}
	}
	return out
}
