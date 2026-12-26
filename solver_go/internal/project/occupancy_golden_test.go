package project

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// occCellText 以分钟写出单元格的非零测度与计数，便于手算核对。
func occCellText(c wire.OccCellRow) string {
	cols := []struct {
		name string
		us   int64
	}{
		{"span", c.SpanOccupiedUs}, {"summed", c.SpanSummedUs}, {"cap", c.CapUs}, {"occ", c.OccupiedUs}, {"load", c.LoadUs},
		{"span_excess", c.SpanExcessUs}, {"cover", c.ConflictOverlapSpanUs}, {"avail_excess", c.AvailExcessUs},
		{"cavailover", c.ConflictAvailOverlapUs}, {"known", c.KnownSpanUs}, {"act", c.ActualUs},
		{"actout", c.ActualOutsideUs}, {"actunk", c.ActualUnknownUs}, {"zt", c.ZeroCapTrueUs}, {"zu", c.ZeroCapUnknownUs},
	}
	var parts []string
	for _, col := range cols {
		if col.us != 0 {
			parts = append(parts, fmt.Sprintf("%s=%d", col.name, col.us/occTestMinute))
		}
	}
	parts = append(parts, fmt.Sprintf("tasks=%d ops=%d", c.TaskCount, c.OperationCount))
	if c.DetailCount != 0 || c.SpanCount != 0 {
		parts = append(parts, fmt.Sprintf("details=%d spans=%d", c.DetailCount, c.SpanCount))
	}
	return strings.Join(parts, " ")
}

// occGoldenFrame 是一台在用机台在 day0 全天窗口上的占用帧；行由用例登记。
func occGoldenFrame(cross bool) *occTestFrame {
	f := newOccTestFrame(wire.BitPlanOccupancy, []wire.CalResourceState{wire.CalResourceActive}, nil)
	f.req.OccSources = []wire.OccSourceInputRow{{WindowIdx: f.window(occAt(0, 0), occAt(1, 0)), CrossWindow: cross}}
	f.req.OccSubjects = []wire.OccSubjectInputRow{{NeedSegments: true, NeedConflictSegments: true}}
	f.req.OccQueries = []wire.OccQueryInputRow{{LowUs: occAt(0, 0), HighUs: occAt(1, 0), Whole: true}}
	return f
}

func (f *occTestFrame) occRow(lo, hi int64, op uint32, actual bool) {
	a := f.arrangement(lo, hi, op, 0, rcNone)
	f.req.OccRows = append(f.req.OccRows, wire.OccRowInputRow{ArrangementIdx: a, IsActual: actual, RowRank: uint32(len(f.req.OccRows))})
}

func (f *occTestFrame) mustRun(t *testing.T) wire.ProjectResponse {
	t.Helper()
	resp, verdict := f.run()
	if verdict != "ok" {
		t.Fatalf("被拒绝 %s", verdict)
	}
	return resp
}

func occCheckText(t *testing.T, what, got, want string) {
	t.Helper()
	if got != want {
		t.Errorf("%s:\n  得到 %s\n  期望 %s", what, got, want)
	}
}

// TestOccupancyGoldenPlannedOverlap 两道计划工序在班段内部分重叠：没有多道实绩工序时 c' = c，
// 午休外的部分不计容量。
func TestOccupancyGoldenPlannedOverlap(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 540), occAt(0, 660), 0, false)
	f.occRow(occAt(0, 600), occAt(0, 750), 1, false)
	resp := f.mustRun(t)
	occCheckText(t, "整窗单元格", occCellText(resp.OccCells[0]),
		"span=210 summed=270 cap=480 occ=180 load=240 span_excess=60 cover=60 avail_excess=60 cavailover=60 known=210 tasks=2 ops=2")
	occCheckText(t, "扫描段", fmt.Sprint(resp.OccSegments), fmt.Sprint([]wire.OccSegmentRow{
		{StartUs: occAt(0, 540), EndUs: occAt(0, 600), Layers: 1},
		{StartUs: occAt(0, 600), EndUs: occAt(0, 660), Layers: 2},
		{StartUs: occAt(0, 660), EndUs: occAt(0, 750), Layers: 1},
	}))
	occCheckText(t, "冲突段", fmt.Sprint(resp.OccConflictSegments, resp.OccConflictSegmentOps),
		fmt.Sprint([]wire.OccConflictSegmentRow{{StartUs: occAt(0, 600), EndUs: occAt(0, 660), Layers: 2, OpCount: 2}},
			[]wire.OccOpRow{{OpIdx: 0}, {OpIdx: 1}}))
}

// TestOccupancyGoldenActualEnvelope 多道工序有实绩时 q 只计涉计划超容，“实绩减本工序计划”不彼此冲突：
// 同一时刻两道工序都只剩实绩时不产超容，于是 span_excess 小于 summed - span。
func TestOccupancyGoldenActualEnvelope(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 480), occAt(0, 600), 0, true)  // op0 实绩 08:00-10:00
	f.occRow(occAt(0, 540), occAt(0, 660), 0, false) // op0 计划 09:00-11:00
	f.occRow(occAt(0, 510), occAt(0, 630), 1, true)  // op1 实绩 08:30-10:30
	f.occRow(occAt(0, 540), occAt(0, 570), 2, false) // op2 计划 09:00-09:30
	resp := f.mustRun(t)
	occCheckText(t, "整窗单元格", occCellText(resp.OccCells[0]),
		"span=180 summed=330 cap=480 occ=180 load=330 span_excess=120 cover=90 avail_excess=120 cavailover=90 known=180 act=150 tasks=4 ops=3")
	occCheckText(t, "冲突段", fmt.Sprint(resp.OccConflictSegments, resp.OccConflictSegmentOps),
		fmt.Sprint([]wire.OccConflictSegmentRow{
			{StartUs: occAt(0, 540), EndUs: occAt(0, 570), Layers: 3, OpCount: 3},
			{StartUs: occAt(0, 570), EndUs: occAt(0, 630), Layers: 2, OpCount: 2},
		}, []wire.OccOpRow{{OpIdx: 0}, {OpIdx: 1}, {OpIdx: 2}, {OpIdx: 0}, {OpIdx: 1}}))
}

// TestOccupancyGoldenShiftBuckets 班次粒度只回桶边界：许可班段按策略日分组，跨夜班段跨零点仍是一个桶；已知而无许可班段的日
// 休息占位。查询只出 BucketCount 行桶、不出单元格，宿主再按桶发窗口粒度查询。
func TestOccupancyGoldenShiftBuckets(t *testing.T) {
	f := newOccTestFrame(wire.BitPlanOccupancy, []wire.CalResourceState{wire.CalResourceActive}, nil)
	f.req.CalGlobalDays = []wire.CalGlobalDayRow{
		{Day: occTestDay0, Holiday: true, EffBp: 10000, PeriodSet: 0},                            // 有时段但两类许可都关
		{Day: occTestDay0 + 1, AllowNormal: true, AllowUrgent: true, EffBp: 10000, PeriodSet: 1}, // 22:00-次日 06:00
	}
	f.req.OccSources = []wire.OccSourceInputRow{{WindowIdx: f.window(occAt(0, 0), occAt(2, 720))}}
	f.req.OccSubjects = []wire.OccSubjectInputRow{{}}
	f.occRow(occAt(1, 1380), occAt(2, 60), 0, false)
	f.req.OccQueries = []wire.OccQueryInputRow{{Grain: wire.OccGrainShift, LowUs: occAt(0, 0), HighUs: occAt(2, 720)}}
	resp := f.mustRun(t)
	occCheckText(t, "桶", fmt.Sprint(resp.OccBuckets), fmt.Sprint([]wire.OccBucketRow{
		{StartUs: occAt(0, 0), EndUs: occAt(1, 0), GroupDay: occTestDay0, Placeholder: wire.OccPeriodRest},
		{StartUs: occAt(1, 1320), EndUs: occAt(2, 360), GroupDay: occTestDay0 + 1},
		{StartUs: occAt(2, 480), EndUs: occAt(2, 720), GroupDay: occTestDay0 + 2},
	}))
	occCheckText(t, "桶计数与单元格数", fmt.Sprint(resp.OccQueryFacts, len(resp.OccCells)), fmt.Sprint([]wire.OccQueryRow{{BucketCount: 3}}, 0))
}
