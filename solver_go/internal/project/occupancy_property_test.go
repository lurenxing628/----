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

// occMeasures 取出单元格的 15 列测度。
func occMeasures(c wire.OccCellRow) [15]int64 {
	return [15]int64{
		c.SpanOccupiedUs, c.SpanSummedUs, c.CapUs, c.OccupiedUs, c.LoadUs,
		c.SpanExcessUs, c.ConflictOverlapSpanUs, c.AvailExcessUs, c.ConflictAvailOverlapUs,
		c.KnownSpanUs, c.ActualUs, c.ActualOutsideUs, c.ActualUnknownUs, c.ZeroCapTrueUs, c.ZeroCapUnknownUs,
	}
}

// TestOccupancyMeasureAdditive 测度对区间可加：任意微秒处切开，两段之和等于整段；各列非负、0/1 列不超过区间长度，
// 且“占用 ≤ 跨度”“冲突跨度 ≤ 已占跨度”“占用 ≤ 已证跨度”（许可班段 ⊆ 可证覆盖）等包含关系成立；实绩恰好三分为
// 班内、已证班外与未证三段，班内一段由日历投影的许可班段与实绩行直接求交得出。切点不在分钟网格上，覆盖基本区间内部的线性插值。
func TestOccupancyMeasureAdditive(t *testing.T) {
	rng := rand.New(rand.NewSource(7))
	partitioned := 0
	for iter := 0; iter < 300; iter++ {
		f := occRandomFrame(rng)
		cal := f.admittedCalendar()
		f.req.OccQueries = f.req.OccQueries[:0]
		type triple struct{ lo, mid, hi int64 }
		var cuts []triple
		for s, subject := range f.req.OccSubjects {
			w := f.req.Windows[f.req.OccSources[subject.SourceIdx].WindowIdx]
			pick := func() int64 { return w.StartUs + rng.Int63n(w.EndExclUs-w.StartUs+1) }
			a, b, c := pick(), pick(), pick()
			lo, hi := min(a, b, c), max(a, b, c)
			mid := a + b + c - lo - hi
			cuts = append(cuts, triple{lo, mid, hi})
			for _, q := range [][2]int64{{lo, mid}, {mid, hi}, {lo, hi}} {
				f.req.OccQueries = append(f.req.OccQueries, wire.OccQueryInputRow{SubjectIdx: uint32(s), LowUs: q[0], HighUs: q[1]})
			}
		}
		resp, verdict := f.run()
		if verdict != "ok" {
			t.Fatalf("第 %d 帧被拒绝 %s", iter, verdict)
		}
		for s, c := range cuts {
			left, right, whole := occMeasures(resp.OccCells[3*s]), occMeasures(resp.OccCells[3*s+1]), occMeasures(resp.OccCells[3*s+2])
			for col := range whole {
				if left[col]+right[col] != whole[col] || whole[col] < 0 {
					t.Fatalf("第 %d 帧主体 %d 第 %d 列：%d + %d != %d", iter, s, col, left[col], right[col], whole[col])
				}
			}
			length := c.hi - c.lo
			subject := f.req.OccSubjects[s]
			cap := int64(1)
			if subject.IsOperator {
				cap = int64(cal.OperatorCapacity(subject.ResourceIdx))
			}
			uCap := max(cap, 1)
			for _, col := range []int{6, 8, 10, 11, 12, 13, 14} {
				if whole[col] > length {
					t.Fatalf("第 %d 帧主体 %d 第 %d 列 %d 超过区间长度 %d", iter, s, col, whole[col], length)
				}
			}
			if whole[0] > uCap*length || whole[2] > cap*length || whole[3] > cap*length || whole[9] > cap*length {
				t.Fatalf("第 %d 帧主体 %d 容量缩放列越界 cap=%d len=%d whole=%v", iter, s, cap, length, whole)
			}
			if cap == 0 && (whole[2] != 0 || whole[5] != 0 || whole[6] != 0 || whole[7] != 0 || whole[8] != 0) {
				t.Fatalf("第 %d 帧主体 %d 缺失人员(cap=0)应退化为零容量与零冲突 whole=%v", iter, s, whole)
			}
			for _, pair := range [][2]int{
				{3, 0}, {3, 2}, {0, 1}, {4, 1}, {3, 4},
				{6, 0}, {6, 5}, {5, 1}, {7, 5}, {7, 4}, {8, 6}, {8, 7}, {8, 3},
				{9, 0}, {3, 9}, {11, 10}, {12, 10},
			} {
				if whole[pair[0]] > whole[pair[1]] {
					t.Fatalf("第 %d 帧主体 %d：第 %d 列 %d 大于第 %d 列 %d", iter, s, pair[0], whole[pair[0]], pair[1], whole[pair[1]])
				}
			}
			if whole[5] > whole[1]-whole[0] || whole[7] > whole[4]-whole[3] {
				t.Fatalf("第 %d 帧主体 %d：超容列超过总重叠余量 whole=%v", iter, s, whole)
			}
			inside := occActualInside(f, cal, f.req.OccSubjects[s], c.lo, c.hi)
			if whole[10] != inside+whole[11]+whole[12] {
				t.Fatalf("第 %d 帧主体 %d：实绩 %d 不等于班内 %d + 已证班外 %d + 未证 %d", iter, s, whole[10], inside, whole[11], whole[12])
			}
			if inside > 0 && whole[11]+whole[12] > 0 {
				partitioned++
			}
		}
	}
	if partitioned == 0 {
		t.Fatal("没有一个单元格的实绩同时落在班内与班外或未证处，三分恒等式在空跑")
	}
}

// occActualInside 是主体在 [lo, hi) 里实绩并集落在许可班段内的时长：主体的实绩行裁到 [lo, hi) 后按起点合并，再与日历投影里
// 任一许可的班段逐对求交（两边各自互不重叠，交集长度之和就是并集的交集长度）。
func occActualInside(f *occTestFrame, cal calendar.Calendar, subject wire.OccSubjectInputRow, lo, hi int64) int64 {
	w := f.req.Windows[f.req.OccSources[subject.SourceIdx].WindowIdx]
	kind := wire.CalSubjectMachine
	if subject.IsOperator {
		kind = wire.CalSubjectOperator
	}
	proj := cal.Project(calendar.Subject{Kind: kind, Idx: subject.ResourceIdx}, w.StartUs, w.EndExclUs)
	var actual []calendar.Span
	for _, row := range f.req.OccRows {
		a := f.req.Arrangements[row.ArrangementIdx]
		mine := row.SourceIdx == subject.SourceIdx &&
			(!subject.IsOperator && a.HasMachine && a.MachineIdx == subject.ResourceIdx ||
				subject.IsOperator && a.HasOperator && a.OperatorIdx == subject.ResourceIdx)
		if mine && row.IsActual && max(a.StartUs, lo) < min(a.EndUs, hi) {
			actual = append(actual, calendar.Span{StartUs: max(a.StartUs, lo), EndUs: min(a.EndUs, hi)})
		}
	}
	slices.SortFunc(actual, func(a, b calendar.Span) int { return cmp.Compare(a.StartUs, b.StartUs) })
	var merged []calendar.Span
	for _, s := range actual {
		if n := len(merged); n > 0 && s.StartUs <= merged[n-1].EndUs {
			merged[n-1].EndUs = max(merged[n-1].EndUs, s.EndUs)
			continue
		}
		merged = append(merged, s)
	}
	var inside int64
	for _, s := range merged {
		for _, p := range proj.Pieces {
			if p.AllowNormal || p.AllowUrgent {
				inside += max(0, min(s.EndUs, p.EndUs)-max(s.StartUs, p.StartUs))
			}
		}
	}
	return inside
}

// TestOccupancyRowOrderInvariant 打乱安排表与占用行的提交顺序（行秩、段序随行走），输出除详情里的行下标随之改名外完全不变：
// 随机行的 (行秩, 段序) 两两不同，详情按 (起, 止, 行秩, 段序) 的行序唯一确定，于是逐表严格相等。
func TestOccupancyRowOrderInvariant(t *testing.T) {
	rng := rand.New(rand.NewSource(11))
	for iter := 0; iter < 200; iter++ {
		f := occRandomFrame(rng)
		base, verdict := f.run()
		if verdict != "ok" {
			t.Fatalf("第 %d 帧被拒绝 %s", iter, verdict)
		}
		g := &occTestFrame{req: f.req}
		arrangements := rng.Perm(len(f.req.Arrangements))
		g.req.Arrangements = make([]wire.ArrangementInputRow, len(arrangements))
		for from, to := range arrangements {
			g.req.Arrangements[to] = f.req.Arrangements[from]
		}
		rows := rng.Perm(len(f.req.OccRows))
		g.req.OccRows = make([]wire.OccRowInputRow, len(rows))
		for from, to := range rows {
			r := f.req.OccRows[from]
			r.ArrangementIdx = uint32(arrangements[r.ArrangementIdx])
			g.req.OccRows[to] = r
		}
		shuffled, verdict := g.run()
		if verdict != "ok" {
			t.Fatalf("第 %d 帧打乱后被拒绝 %s", iter, verdict)
		}
		for i := range base.OccDetails {
			base.OccDetails[i].OccRowIdx = uint32(rows[base.OccDetails[i].OccRowIdx])
		}
		if diff := occOutputDiff(shuffled, base); diff != "" {
			t.Fatalf("第 %d 帧：%s", iter, diff)
		}
	}
}

// TestOccupancyEmptySubjects 没有行的主体只有日历测度；没有主体与查询时各表为空。
func TestOccupancyEmptySubjects(t *testing.T) {
	f := occGoldenFrame(false)
	f.req.OccSubjects[0].NeedDayCells = true
	resp := f.mustRun(t)
	occCheckText(t, "空主体", fmt.Sprint(occCellText(resp.OccCells[0]), resp.OccSubjectFacts, len(resp.OccDayCells), resp.OccSegments),
		fmt.Sprint("cap=480 tasks=0 ops=0", []wire.OccSubjectRow{{DayCellCount: 1}}, 1, []wire.OccSegmentRow(nil)))
}
