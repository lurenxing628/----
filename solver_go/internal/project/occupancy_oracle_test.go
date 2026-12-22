package project

import (
	"cmp"
	"fmt"
	"math/rand"
	"slices"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 占用的暴力对照：随机帧的全部时刻、行、班段、停机都落在分钟网格上，于是逐分钟求 c、c'、A、K、实绩与零容量再求和
// 就是精确测度。日历只取 CAL 的投影作事实（班段与可证覆盖），占用的代数、计数、覆盖标志、桶、详情、冲突段与扫描段
// 全部按定义逐分钟重算。随机帧偶尔整帧日历未读。

// occOracleCases 是随机帧必须命中的情形，对照前由 newCoverage 预登记为 0，对照结束时每项都须非零。
var occOracleCases = []string{
	"多道实绩工序且有计划", "多道实绩工序且无计划", "零容量确认", "零容量未知", "跨窗外扩", "外扩越出视界", "不跨窗的伸出行",
	"班段冲突", "预约冲突", "冲突段", "扫描段截断", "休息占位", "未知占位", "同工序空隙", "实绩班外", "实绩未知日",
	"点窗口", "停用主体", "缺失主体", "日历未读", "日历未读带静态人员目录", "日历未读缺失人员",
	"多人机位合法并行", "多人机位超容冲突", "缺失人员有并发但不报冲突",
	"未知日的许可尾段", "未知日的休息尾段", "未知日的未证余段", "点片段占位",
	"碰到可证覆盖的单元格", "没碰到可证覆盖的单元格",
}

// details 给出详情行与两类冲突段；冲突段逐分钟求活跃行，相邻分钟的工序表与行秩表都相同时合并。
func (o *occOracleSubject) details(lo, hi int64, want *wire.ProjectResponse, hits *coverage) (uint32, uint32) {
	var hitRows []occOracleRow
	for _, r := range o.rows {
		if lo < hi && r.lo < hi && r.hi > lo {
			inside := int64(0)
			for t := max(r.lo, lo); t < min(r.hi, hi); t += occTestMinute {
				inside += occFlagOf(o.allowed[occMinutes(o.ws, t)]) * occTestMinute
			}
			want.OccDetails = append(want.OccDetails, wire.OccDetailRow{OccRowIdx: r.idx, SpanStartUs: max(r.lo, lo), SpanEndUs: min(r.hi, hi), InsideUs: inside})
			hitRows = append(hitRows, r)
		}
	}
	if o.cap == 0 {
		return uint32(len(hitRows)), 0
	}
	spans := uint32(0)
	for _, kind := range []wire.OccSpanKind{wire.OccSpanCalendar, wire.OccSpanReservation} {
		type minuteSpan struct {
			lo, hi     int64
			ops, ranks []uint32
		}
		var out []minuteSpan
		for t := lo; t < hi; t += occTestMinute {
			if kind == wire.OccSpanCalendar && !o.allowed[occMinutes(o.ws, t)] {
				continue
			}
			var ops, ranks []uint32
			planned := false
			for _, r := range hitRows {
				if r.lo <= t && t < r.hi {
					planned = planned || !r.actual
					ops, ranks = append(ops, r.op), append(ranks, r.rank)
				}
			}
			slices.Sort(ops)
			slices.Sort(ranks)
			ops, ranks = slices.Compact(ops), slices.Compact(ranks)
			if !planned || len(ops) <= int(o.cap) {
				continue
			}
			if last := len(out) - 1; last >= 0 && out[last].hi == t && slices.Equal(out[last].ops, ops) && slices.Equal(out[last].ranks, ranks) {
				out[last].hi = t + occTestMinute
				continue
			}
			out = append(out, minuteSpan{t, t + occTestMinute, ops, ranks})
		}
		for _, s := range out {
			want.OccSpans = append(want.OccSpans, wire.OccSpanRow{Kind: kind, StartUs: s.lo, EndUs: s.hi, OpCount: uint32(len(s.ops)), RowCount: uint32(len(s.ranks))})
			for _, op := range s.ops {
				want.OccSpanOps = append(want.OccSpanOps, wire.OccOpRow{OpIdx: op})
			}
			for _, rank := range s.ranks {
				want.OccSpanRowRanks = append(want.OccSpanRowRanks, wire.OccRowRankRow{RowRank: rank})
			}
			if kind == wire.OccSpanCalendar {
				hits.add("班段冲突", true)
			} else {
				hits.add("预约冲突", true)
			}
		}
		spans += uint32(len(out))
	}
	return uint32(len(hitRows)), spans
}

// days 是与 [lo, hi) 相交的自然日片段；点区间取它碰到的日。
func (o *occOracleSubject) days(lo, hi int64) []calendar.NaturalDay {
	var out []calendar.NaturalDay
	for _, d := range o.proj.Days {
		if lo < hi && d.StartUs < hi && d.EndUs > lo || lo == hi && d.StartUs <= lo && lo <= d.EndUs {
			d.StartUs, d.EndUs = max(d.StartUs, lo), min(d.EndUs, hi)
			out = append(out, d)
		}
	}
	return out
}

// buckets 逐分钟把许可分钟按策略日连成段；再逐日逐分钟给占位：未证覆盖的分钟记未知，日片段里没有许可分钟时已证的分钟记休息，
// 同日同类相邻分钟连成一段；点片段按该时刻是否已证记休息或未知。
func (o *occOracleSubject) buckets(lo, hi int64, hits *coverage) []wire.OccBucketRow {
	var out []wire.OccBucketRow
	for _, d := range o.days(lo, hi) {
		if d.StartUs == d.EndUs {
			kind := wire.OccPeriodUnknown
			if occKnownAt(o.proj.Known, d.StartUs) {
				kind = wire.OccPeriodRest
			}
			out = append(out, wire.OccBucketRow{StartUs: d.StartUs, EndUs: d.EndUs, GroupDay: d.Day, Placeholder: kind})
			hits.add("点片段占位", true)
			continue
		}
		has := false
		for t := d.StartUs; t < d.EndUs; t += occTestMinute {
			has = has || o.allowed[occMinutes(o.ws, t)]
		}
		if has && !d.Known {
			hits.add("未知日的许可尾段", true)
		}
		for t := d.StartUs; t < d.EndUs; t += occTestMinute {
			i := occMinutes(o.ws, t)
			kind := wire.OccPeriodUnknown
			switch {
			case !o.known[i]:
				hits.add("未知占位", true)
				if o.proj.Known != nil && !d.Known {
					hits.add("未知日的未证余段", true)
				}
			case !has:
				kind = wire.OccPeriodRest
				hits.add("休息占位", true)
				if !d.Known {
					hits.add("未知日的休息尾段", true)
				}
			default:
				continue
			}
			if last := len(out) - 1; last >= 0 && out[last].EndUs == t && out[last].Placeholder == kind && out[last].GroupDay == d.Day {
				out[last].EndUs = t + occTestMinute
				continue
			}
			out = append(out, wire.OccBucketRow{StartUs: t, EndUs: t + occTestMinute, GroupDay: d.Day, Placeholder: kind})
		}
	}
	for t := lo; t < hi; t += occTestMinute {
		i := occMinutes(o.ws, t)
		if !o.allowed[i] {
			continue
		}
		if last := len(out) - 1; last >= 0 && out[last].EndUs == t && out[last].Placeholder == wire.OccPeriodWork && out[last].GroupDay == o.group[i] {
			out[last].EndUs = t + occTestMinute
			continue
		}
		out = append(out, wire.OccBucketRow{StartUs: t, EndUs: t + occTestMinute, GroupDay: o.group[i]})
	}
	slices.SortStableFunc(out, func(a, b wire.OccBucketRow) int {
		return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.EndUs, b.EndUs))
	})
	return out
}

func (o *occOracleSubject) segments(multiOnly bool, want *wire.ProjectResponse, hits *coverage) (uint32, bool) {
	var runs []wire.OccSegmentRow
	for i, c := range o.layers {
		t := o.ws + int64(i)*occTestMinute
		if c == 0 {
			continue
		}
		if last := len(runs) - 1; last >= 0 && runs[last].EndUs == t && runs[last].Layers == uint32(c) {
			runs[last].EndUs = t + occTestMinute
			continue
		}
		runs = append(runs, wire.OccSegmentRow{StartUs: t, EndUs: t + occTestMinute, Layers: uint32(c)})
	}
	count, truncated := uint32(0), false
	for _, r := range runs {
		if multiOnly && r.Layers == 1 {
			truncated = true
			continue
		}
		want.OccSegments = append(want.OccSegments, r)
		count++
	}
	if truncated {
		hits.add("扫描段截断", true)
	}
	return count, truncated
}

// conflictSegments 逐分钟取 q > 0 且许可的分钟；超容层数变化、许可变化或落在工序并集端点上时另起一段，层数为 q + cap。
func (o *occOracleSubject) conflictSegments(want *wire.ProjectResponse, hits *coverage) uint32 {
	count := uint32(0)
	open := false
	for i, q := range o.excess {
		t := o.ws + int64(i)*occTestMinute
		in := q > 0 && o.allowed[i]
		if !in {
			open = false
			continue
		}
		cut := !open || o.excess[i-1] != q || o.endpoint(t)
		if cut {
			want.OccConflictSegments = append(want.OccConflictSegments, wire.OccConflictSegmentRow{
				StartUs: t, EndUs: t + occTestMinute, Layers: uint32(q) + uint32(o.cap), OpCount: uint32(len(o.opsAt[i])),
			})
			for _, op := range o.opsAt[i] {
				want.OccConflictSegmentOps = append(want.OccConflictSegmentOps, wire.OccOpRow{OpIdx: op})
			}
			count++
			hits.add("冲突段", true)
		} else {
			want.OccConflictSegments[len(want.OccConflictSegments)-1].EndUs = t + occTestMinute
		}
		open = true
	}
	return count
}

// occOracle 按定义重算整帧的占用输出。
func occOracle(f *occTestFrame, hits *coverage) wire.ProjectResponse {
	cal := f.admittedCalendar()
	subjects := make([]occOracleSubject, len(f.req.OccSubjects))
	for s, subject := range f.req.OccSubjects {
		subjects[s] = newOccOracleSubject(f, cal, subject, hits)
	}
	var want wire.ProjectResponse
	cell := func(o *occOracleSubject, lo, hi int64, whole, details bool) {
		tasks, ops := o.counts(lo, hi, whole, hits)
		row := occOracleCell(o.measure(lo, hi), tasks, ops, o.knownCoverage(lo, hi, hits))
		if row.ActualOutsideUs > 0 {
			hits.add("实绩班外", true)
		}
		if row.ActualUnknownUs > 0 {
			hits.add("实绩未知日", true)
		}
		if details {
			row.DetailCount, row.SpanCount = o.details(lo, hi, &want, hits)
		}
		want.OccCells = append(want.OccCells, row)
	}
	for _, q := range f.req.OccQueries {
		o := &subjects[q.SubjectIdx]
		if q.Grain == wire.OccGrainWindow {
			want.OccQueryFacts = append(want.OccQueryFacts, wire.OccQueryRow{})
			cell(o, q.LowUs, q.HighUs, q.Whole, q.NeedDetails)
			continue
		}
		buckets := o.buckets(q.LowUs, q.HighUs, hits)
		want.OccBuckets = append(want.OccBuckets, buckets...)
		want.OccQueryFacts = append(want.OccQueryFacts, wire.OccQueryRow{BucketCount: uint32(len(buckets))})
	}
	for s, subject := range f.req.OccSubjects {
		o := &subjects[s]
		var fact wire.OccSubjectRow
		if subject.NeedSegments {
			fact.SegmentCount, fact.SegmentsTruncated = o.segments(subject.SegmentsMultiOnly, &want, hits)
		}
		if subject.NeedConflictSegments {
			fact.ConflictSegmentCount = o.conflictSegments(&want, hits)
		}
		want.OccSubjectFacts = append(want.OccSubjectFacts, fact)
	}
	for s, subject := range f.req.OccSubjects {
		if !subject.NeedDayCells {
			continue
		}
		o := &subjects[s]
		for _, d := range o.proj.Days {
			tasks, ops := o.counts(d.StartUs, d.EndUs, false, hits)
			c := occOracleCell(o.measure(d.StartUs, d.EndUs), tasks, ops, o.knownCoverage(d.StartUs, d.EndUs, hits))
			want.OccDayCells = append(want.OccDayCells, wire.OccDayCellRow{
				SpanOccupiedUs: c.SpanOccupiedUs, SpanSummedUs: c.SpanSummedUs, CapUs: c.CapUs, OccupiedUs: c.OccupiedUs, LoadUs: c.LoadUs,
				SpanExcessUs: c.SpanExcessUs, ConflictOverlapSpanUs: c.ConflictOverlapSpanUs,
				AvailExcessUs: c.AvailExcessUs, ConflictAvailOverlapUs: c.ConflictAvailOverlapUs,
				KnownSpanUs: c.KnownSpanUs, ActualUs: c.ActualUs, ActualOutsideUs: c.ActualOutsideUs, ActualUnknownUs: c.ActualUnknownUs,
				ZeroCapTrueUs: c.ZeroCapTrueUs, ZeroCapUnknownUs: c.ZeroCapUnknownUs, TaskCount: tasks, OperationCount: ops,
				HasKnownCoverage: c.HasKnownCoverage,
			})
			want.OccSubjectFacts[s].DayCellCount++
		}
	}
	return want
}

// occOutputDiff 逐张输出表比较占用结果，返回第一张不一致的表。
func occOutputDiff(got, want wire.ProjectResponse) string {
	pairs := [][3]string{
		{"OccSubjectFacts", fmt.Sprint(got.OccSubjectFacts), fmt.Sprint(want.OccSubjectFacts)},
		{"OccQueryFacts", fmt.Sprint(got.OccQueryFacts), fmt.Sprint(want.OccQueryFacts)},
		{"OccBuckets", fmt.Sprint(got.OccBuckets), fmt.Sprint(want.OccBuckets)},
		{"OccCells", fmt.Sprint(got.OccCells), fmt.Sprint(want.OccCells)},
		{"OccDayCells", fmt.Sprint(got.OccDayCells), fmt.Sprint(want.OccDayCells)},
		{"OccDetails", fmt.Sprint(got.OccDetails), fmt.Sprint(want.OccDetails)},
		{"OccSpans", fmt.Sprint(got.OccSpans), fmt.Sprint(want.OccSpans)},
		{"OccSpanOps", fmt.Sprint(got.OccSpanOps), fmt.Sprint(want.OccSpanOps)},
		{"OccSpanRowRanks", fmt.Sprint(got.OccSpanRowRanks), fmt.Sprint(want.OccSpanRowRanks)},
		{"OccSegments", fmt.Sprint(got.OccSegments), fmt.Sprint(want.OccSegments)},
		{"OccConflictSegments", fmt.Sprint(got.OccConflictSegments), fmt.Sprint(want.OccConflictSegments)},
		{"OccConflictSegmentOps", fmt.Sprint(got.OccConflictSegmentOps), fmt.Sprint(want.OccConflictSegmentOps)},
	}
	for _, p := range pairs {
		if p[1] != p[2] {
			return fmt.Sprintf("%s\n  得到 %s\n  期望 %s", p[0], p[1], p[2])
		}
	}
	return ""
}

func occCheckOracle(t *testing.T, seed int64, hits *coverage) {
	t.Helper()
	f := occRandomFrame(rand.New(rand.NewSource(seed)))
	got, verdict := f.run()
	if verdict != "ok" {
		t.Fatalf("种子 %d：随机帧被拒绝 %s", seed, verdict)
	}
	if diff := occOutputDiff(got, occOracle(f, hits)); diff != "" {
		t.Fatalf("种子 %d：%s", seed, diff)
	}
	if !occBucketsDisjoint(got) {
		t.Fatalf("种子 %d：班次查询的正长桶相交：%v", seed, got.OccBuckets)
	}
}

// occBucketsDisjoint 核对每条班次查询的正长桶两两不相交，于是没有两个正长桶起止相同：许可班段按策略日分组后互不重叠，休息只出在
// 当日没有许可班段的已证覆盖上，未知只出在可证覆盖之外。桶已按 (起, 止) 排序，相邻正长桶首尾不交即可。
func occBucketsDisjoint(resp wire.ProjectResponse) bool {
	next := 0
	for _, q := range resp.OccQueryFacts {
		var prev *wire.OccBucketRow
		for i := next; i < next+int(q.BucketCount); i++ {
			b := &resp.OccBuckets[i]
			if b.StartUs == b.EndUs {
				continue
			}
			if prev != nil && b.StartUs < prev.EndUs {
				return false
			}
			prev = b
		}
		next += int(q.BucketCount)
	}
	return true
}

// TestOccupancyOracle 随机帧与逐分钟暴力重算逐表一致，且每类情形都被命中。
func TestOccupancyOracle(t *testing.T) {
	hits := newCoverage(occOracleCases...)
	n := int64(600)
	if testing.Short() {
		n = 120
	}
	for seed := int64(1); seed <= n; seed++ {
		occCheckOracle(t, seed, hits)
	}
	if !testing.Short() {
		hits.requireAll(t)
	}
}

// FuzzOccupancyOracle 是暴力对照的模糊入口。
func FuzzOccupancyOracle(f *testing.F) {
	for seed := int64(1); seed <= 8; seed++ {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, seed int64) {
		occCheckOracle(t, seed, newCoverage(occOracleCases...))
	})
}
