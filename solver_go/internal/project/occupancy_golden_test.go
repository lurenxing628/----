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
		{"csum", c.ConflictSummedUs}, {"cocc", c.ConflictOccupiedUs}, {"cover", c.ConflictOverlapSpanUs}, {"cload", c.ConflictLoadUs},
		{"cavail", c.ConflictAvailOccupiedUs}, {"cavailover", c.ConflictAvailOverlapUs}, {"known", c.KnownSpanUs}, {"act", c.ActualUs},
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
	f.req.OccSubjects = []wire.OccSubjectInputRow{{NeedSegments: true, SegmentsMultiOnly: true, NeedConflictSegments: true}}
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
		"span=210 summed=270 cap=480 occ=180 load=240 csum=270 cocc=210 cover=60 cload=240 cavail=180 cavailover=60 known=210 tasks=2 ops=2")
	occCheckText(t, "扫描段", fmt.Sprint(resp.OccSegments, resp.OccSubjectFacts[0].SegmentsTruncated),
		fmt.Sprint([]wire.OccSegmentRow{{StartUs: occAt(0, 600), EndUs: occAt(0, 660), Layers: 2}}, true))
	occCheckText(t, "冲突段", fmt.Sprint(resp.OccConflictSegments, resp.OccConflictSegmentOps),
		fmt.Sprint([]wire.OccConflictSegmentRow{{StartUs: occAt(0, 600), EndUs: occAt(0, 660), Layers: 2, OpCount: 2}},
			[]wire.OccOpRow{{OpIdx: 0}, {OpIdx: 1}}))
}

// TestOccupancyGoldenActualEnvelope 多道工序有实绩时 c' 只让计划并集各自成层，“实绩减本工序计划”合成一层实占包络：
// 同一时刻两道工序都只剩实绩时只算一层，于是 csum 小于 summed。
func TestOccupancyGoldenActualEnvelope(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 480), occAt(0, 600), 0, true)  // op0 实绩 08:00-10:00
	f.occRow(occAt(0, 540), occAt(0, 660), 0, false) // op0 计划 09:00-11:00
	f.occRow(occAt(0, 510), occAt(0, 630), 1, true)  // op1 实绩 08:30-10:30
	f.occRow(occAt(0, 540), occAt(0, 570), 2, false) // op2 计划 09:00-09:30
	resp := f.mustRun(t)
	occCheckText(t, "整窗单元格", occCellText(resp.OccCells[0]),
		"span=180 summed=330 cap=480 occ=180 load=330 csum=300 cocc=180 cover=90 cload=300 cavail=180 cavailover=90 known=180 act=150 tasks=4 ops=3")
	occCheckText(t, "冲突段", fmt.Sprint(resp.OccConflictSegments, resp.OccConflictSegmentOps),
		fmt.Sprint([]wire.OccConflictSegmentRow{
			{StartUs: occAt(0, 540), EndUs: occAt(0, 570), Layers: 3, OpCount: 3},
			{StartUs: occAt(0, 570), EndUs: occAt(0, 630), Layers: 2, OpCount: 2},
		}, []wire.OccOpRow{{OpIdx: 0}, {OpIdx: 1}, {OpIdx: 2}, {OpIdx: 0}, {OpIdx: 1}}))
}

// TestOccupancyGoldenActualOnly 没有计划行时多道实绩工序只合成一层，不成冲突。
func TestOccupancyGoldenActualOnly(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 480), occAt(0, 600), 0, true)
	f.occRow(occAt(0, 540), occAt(0, 660), 1, true)
	f.req.OccQueries[0].NeedDetails = true
	resp := f.mustRun(t)
	occCheckText(t, "整窗单元格", occCellText(resp.OccCells[0]),
		"span=180 summed=240 cap=480 occ=180 load=240 csum=180 cocc=180 cload=180 cavail=180 known=180 act=180 tasks=2 ops=2 details=2 spans=0")
	if len(resp.OccConflictSegments) != 0 {
		t.Errorf("只有实绩时不应有冲突段：%v", resp.OccConflictSegments)
	}
}

// TestOccupancyGoldenZeroCapacity 零容量预约：午休内的计划行确认；伸出窗口的行跨窗时外扩到次日凌晨（已知、无班段）确认，
// 不跨窗时未知；与班段有交集的行不算。实绩行不参与。
func TestOccupancyGoldenZeroCapacity(t *testing.T) {
	for _, c := range []struct {
		cross bool
		want  string
	}{
		{true, "span=450 summed=510 cap=480 occ=30 load=30 csum=510 cocc=450 cover=60 cload=30 cavail=30 known=450 act=60 actout=60 zt=420 tasks=4 ops=4"},
		{false, "span=450 summed=510 cap=480 occ=30 load=30 csum=510 cocc=450 cover=60 cload=30 cavail=30 known=450 act=60 actout=60 zt=60 zu=360 tasks=4 ops=4"},
	} {
		f := occGoldenFrame(c.cross)
		f.occRow(occAt(0, 720), occAt(0, 780), 0, false)  // 午休 12:00-13:00
		f.occRow(occAt(0, 1080), occAt(1, 60), 1, false)  // 18:00 到次日 01:00
		f.occRow(occAt(0, 690), occAt(0, 720), 2, false)  // 11:30-12:00 在班段内
		f.occRow(occAt(0, 1200), occAt(0, 1260), 3, true) // 实绩 20:00-21:00
		resp := f.mustRun(t)
		occCheckText(t, fmt.Sprintf("跨窗=%v", c.cross), occCellText(resp.OccCells[0]), c.want)
	}
}

// TestOccupancyGoldenZeroCapacityBeyondHorizon 伸出窗口的一侧越出日历视界时不外扩，即便来源允许跨窗也判未知。
func TestOccupancyGoldenZeroCapacityBeyondHorizon(t *testing.T) {
	f := occGoldenFrame(true)
	f.occRow(occAt(-1, 1380), occAt(0, 60), 0, false) // 前一日 23:00 起，视界可查询自然日从 day0 开始
	resp := f.mustRun(t)
	occCheckText(t, "整窗单元格", occCellText(resp.OccCells[0]), "span=60 summed=60 cap=480 csum=60 cocc=60 known=60 zu=60 tasks=1 ops=1")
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

// TestOccupancyGoldenUnreadShiftBuckets 日历未读时，只有班次查询的主体仍按来源窗口逐自然日给出未证占位，不出单元格。
func TestOccupancyGoldenUnreadShiftBuckets(t *testing.T) {
	f := occUnreadFrame(wire.BitPlanOccupancy, 1, 0)
	f.req.OccSources = []wire.OccSourceInputRow{{WindowIdx: f.window(occAt(0, 720), occAt(2, 0))}}
	f.req.OccSubjects = []wire.OccSubjectInputRow{{}}
	f.req.OccQueries = []wire.OccQueryInputRow{{Grain: wire.OccGrainShift, LowUs: occAt(0, 720), HighUs: occAt(2, 0)}}
	resp := f.mustRun(t)
	occCheckText(t, "桶", fmt.Sprint(resp.OccBuckets, resp.OccQueryFacts, len(resp.OccCells)), fmt.Sprint([]wire.OccBucketRow{
		{StartUs: occAt(0, 720), EndUs: occAt(1, 0), GroupDay: occTestDay0, Placeholder: wire.OccPeriodUnknown},
		{StartUs: occAt(1, 0), EndUs: occAt(2, 0), GroupDay: occTestDay0 + 1, Placeholder: wire.OccPeriodUnknown},
	}, []wire.OccQueryRow{{BucketCount: 2}}, 0))
}

// TestOccupancyGoldenInvalidDayTail 人员班次绑定失效（全部日 Invalid），只有 day0 的个人行排夜班 22:00-次日 06:00，于是 day1 是
// Invalid 日，只有前一日跨入的 00:00-06:00 尾段在可证覆盖里。尾段许可时照常入班次桶、计容量；两类许可都关时记休息、容量为 0
// 但已证（零容量预约确认、实绩在班外）；尾段之外只有未证余段记未知，于是没有两个桶起止相同。点片段落在可证覆盖里记休息，
// 否则记零长未知。单元格的可证覆盖标志区分“已证容量为 0”与“完全未知”。
func TestOccupancyGoldenInvalidDayTail(t *testing.T) {
	uncovered := "span=120 summed=120 csum=120 cocc=120 act=60 actunk=60 zu=60 tasks=2 ops=2 coverage=false"
	for _, c := range []struct {
		name    string
		allow   bool
		buckets []wire.OccBucketRow
		tail    string
	}{
		{"许可尾段", true, []wire.OccBucketRow{
			{StartUs: occAt(0, 1320), EndUs: occAt(1, 360), GroupDay: occTestDay0},
			{StartUs: occAt(1, 360), EndUs: occAt(2, 0), GroupDay: occTestDay0 + 1, Placeholder: wire.OccPeriodUnknown},
		}, "span=120 summed=120 cap=360 occ=120 load=120 csum=120 cocc=120 cload=120 cavail=120 known=120 act=60 tasks=2 ops=2 coverage=true"},
		{"双禁尾段", false, []wire.OccBucketRow{
			{StartUs: occAt(0, 0), EndUs: occAt(1, 0), GroupDay: occTestDay0, Placeholder: wire.OccPeriodRest},
			{StartUs: occAt(1, 0), EndUs: occAt(1, 360), GroupDay: occTestDay0 + 1, Placeholder: wire.OccPeriodRest},
			{StartUs: occAt(1, 360), EndUs: occAt(2, 0), GroupDay: occTestDay0 + 1, Placeholder: wire.OccPeriodUnknown},
		}, "span=120 summed=120 csum=120 cocc=120 known=120 act=60 actout=60 zt=60 tasks=2 ops=2 coverage=true"},
	} {
		f := newOccTestFrame(wire.BitPlanOccupancy, nil, []wire.CalOperatorRow{{State: wire.CalResourceActive, Shift: wire.CalShiftInvalid}})
		f.req.CalPersonalDays = []wire.CalPersonalDayRow{
			{OperatorIdx: 0, Day: occTestDay0, AllowNormal: c.allow, AllowUrgent: c.allow, EffBp: 10000, PeriodSet: 1},
		}
		f.req.OccSources = []wire.OccSourceInputRow{{WindowIdx: f.window(occAt(0, 0), occAt(2, 0))}}
		f.req.OccSubjects = []wire.OccSubjectInputRow{{IsOperator: true}}
		for i, r := range []struct {
			lo, hi int64
			actual bool
		}{{occAt(1, 300), occAt(1, 420), true}, {occAt(1, 60), occAt(1, 120), false}, {occAt(1, 480), occAt(1, 540), false}} {
			a := f.arrangement(r.lo, r.hi, uint32(i), rcNone, 0)
			f.req.OccRows = append(f.req.OccRows, wire.OccRowInputRow{ArrangementIdx: a, IsActual: r.actual, RowRank: uint32(i)})
		}
		f.req.OccQueries = []wire.OccQueryInputRow{
			{SubjectIdx: 0, Grain: wire.OccGrainShift, LowUs: occAt(0, 0), HighUs: occAt(2, 0)},
			{SubjectIdx: 0, Grain: wire.OccGrainShift, LowUs: occAt(1, 180), HighUs: occAt(1, 180)},
			{SubjectIdx: 0, Grain: wire.OccGrainShift, LowUs: occAt(1, 600), HighUs: occAt(1, 600)},
			{SubjectIdx: 0, LowUs: occAt(1, 0), HighUs: occAt(1, 360)},
			{SubjectIdx: 0, LowUs: occAt(1, 360), HighUs: occAt(2, 0)},
		}
		resp := f.mustRun(t)
		points := []wire.OccBucketRow{
			{StartUs: occAt(1, 180), EndUs: occAt(1, 180), GroupDay: occTestDay0 + 1, Placeholder: wire.OccPeriodRest},
			{StartUs: occAt(1, 600), EndUs: occAt(1, 600), GroupDay: occTestDay0 + 1, Placeholder: wire.OccPeriodUnknown},
		}
		occCheckText(t, c.name+"：桶", fmt.Sprint(resp.OccBuckets), fmt.Sprint(append(c.buckets, points...)))
		occCheckText(t, c.name+"：桶计数", fmt.Sprint(resp.OccQueryFacts),
			fmt.Sprint([]wire.OccQueryRow{{BucketCount: uint32(len(c.buckets))}, {BucketCount: 1}, {BucketCount: 1}, {}, {}}))
		var cells []string
		for _, cell := range resp.OccCells {
			cells = append(cells, fmt.Sprintf("%s coverage=%v", occCellText(cell), cell.HasKnownCoverage))
		}
		occCheckText(t, c.name+"：尾段与余段单元格", strings.Join(cells, " | "), c.tail+" | "+uncovered)
	}
}

// TestOccupancyGoldenDetails 详情按行序给出裁剪跨度与班段内时长；冲突段分班段口径（午休不算）与预约口径。
func TestOccupancyGoldenDetails(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 540), occAt(0, 660), 0, false) // op0 09:00-11:00
	f.occRow(occAt(0, 600), occAt(0, 810), 1, false) // op1 10:00-13:30，跨午休
	f.occRow(occAt(0, 690), occAt(0, 800), 2, true)  // op2 实绩 11:30-13:20
	f.req.OccQueries = []wire.OccQueryInputRow{{LowUs: occAt(0, 480), HighUs: occAt(0, 840), NeedDetails: true}}
	resp := f.mustRun(t)
	occCheckText(t, "单元格", occCellText(resp.OccCells[0]),
		"span=270 summed=440 cap=300 occ=210 load=320 csum=440 cocc=270 cover=170 cload=320 cavail=210 cavailover=110 known=270 act=110 actout=60 tasks=3 ops=3 details=3 spans=5")
	occCheckText(t, "详情", fmt.Sprint(resp.OccDetails), fmt.Sprint([]wire.OccDetailRow{
		{OccRowIdx: 0, SpanStartUs: occAt(0, 540), SpanEndUs: occAt(0, 660), InsideUs: 120 * occTestMinute},
		{OccRowIdx: 1, SpanStartUs: occAt(0, 600), SpanEndUs: occAt(0, 810), InsideUs: 150 * occTestMinute},
		{OccRowIdx: 2, SpanStartUs: occAt(0, 690), SpanEndUs: occAt(0, 800), InsideUs: 50 * occTestMinute},
	}))
	occCheckText(t, "冲突段", fmt.Sprint(resp.OccSpans), fmt.Sprint([]wire.OccSpanRow{
		{Kind: wire.OccSpanCalendar, StartUs: occAt(0, 600), EndUs: occAt(0, 660), OpCount: 2, RowCount: 2},
		{Kind: wire.OccSpanCalendar, StartUs: occAt(0, 690), EndUs: occAt(0, 720), OpCount: 2, RowCount: 2},
		{Kind: wire.OccSpanCalendar, StartUs: occAt(0, 780), EndUs: occAt(0, 800), OpCount: 2, RowCount: 2},
		{Kind: wire.OccSpanReservation, StartUs: occAt(0, 600), EndUs: occAt(0, 660), OpCount: 2, RowCount: 2},
		{Kind: wire.OccSpanReservation, StartUs: occAt(0, 690), EndUs: occAt(0, 800), OpCount: 2, RowCount: 2},
	}))
	occCheckText(t, "冲突段工序与行秩", fmt.Sprint(resp.OccSpanOps, resp.OccSpanRowRanks), fmt.Sprint(
		occOps(0, 1, 1, 2, 1, 2, 0, 1, 1, 2),
		occRanks(0, 1, 1, 2, 1, 2, 0, 1, 1, 2)))
}

func occOps(ops ...uint32) []wire.OccOpRow {
	out := make([]wire.OccOpRow, len(ops))
	for i, op := range ops {
		out[i] = wire.OccOpRow{OpIdx: op}
	}
	return out
}

func occRanks(ranks ...uint32) []wire.OccRowRankRow {
	out := make([]wire.OccRowRankRow, len(ranks))
	for i, r := range ranks {
		out[i] = wire.OccRowRankRow{RowRank: r}
	}
	return out
}

// TestOccupancyGoldenTouchingOperation 同一工序首尾相接的两行合成一段并集：冲突段不在相接处切开，计数仍是一道工序。
func TestOccupancyGoldenTouchingOperation(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 540), occAt(0, 600), 0, false)
	f.occRow(occAt(0, 600), occAt(0, 660), 0, false)
	f.occRow(occAt(0, 540), occAt(0, 660), 1, false)
	f.req.OccQueries = append(f.req.OccQueries, wire.OccQueryInputRow{LowUs: occAt(0, 570), HighUs: occAt(0, 630)})
	resp := f.mustRun(t)
	occCheckText(t, "冲突段", fmt.Sprint(resp.OccConflictSegments, resp.OccConflictSegmentOps),
		fmt.Sprint([]wire.OccConflictSegmentRow{{StartUs: occAt(0, 540), EndUs: occAt(0, 660), Layers: 2, OpCount: 2}}, occOps(0, 1)))
	occCheckText(t, "跨相接处的子区间", occCellText(resp.OccCells[1]),
		"span=60 summed=120 cap=60 occ=60 load=120 csum=120 cocc=60 cover=60 cload=120 cavail=60 cavailover=60 known=60 tasks=3 ops=2")
}

// TestOccupancyGoldenDetailBoundary 详情只收与查询区间交集为正长的行：恰在查询起点结束、恰在查询终点开始的行都不收。
func TestOccupancyGoldenDetailBoundary(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 540), occAt(0, 600), 0, false) // 恰在查询起点 10:00 结束
	f.occRow(occAt(0, 600), occAt(0, 660), 1, false)
	f.occRow(occAt(0, 600), occAt(0, 630), 2, false)
	f.occRow(occAt(0, 660), occAt(0, 700), 3, false) // 恰在查询终点 11:00 开始
	f.req.OccQueries = []wire.OccQueryInputRow{{LowUs: occAt(0, 600), HighUs: occAt(0, 660), NeedDetails: true}}
	resp := f.mustRun(t)
	occCheckText(t, "详情", fmt.Sprint(resp.OccDetails), fmt.Sprint([]wire.OccDetailRow{
		{OccRowIdx: 2, SpanStartUs: occAt(0, 600), SpanEndUs: occAt(0, 630), InsideUs: 30 * occTestMinute},
		{OccRowIdx: 1, SpanStartUs: occAt(0, 600), SpanEndUs: occAt(0, 660), InsideUs: 60 * occTestMinute},
	}))
	occCheckText(t, "计数", fmt.Sprint(resp.OccCells[0].TaskCount, resp.OccCells[0].OperationCount), "2 2")
}

// TestOccupancyGoldenGapAtQueryEnd 工序数扣掉的是两侧工序段都与查询区间严格相交的同工序空隙：空隙恰止于查询终点时后一段不相交，
// 不扣；终点再晚 1µs 后一段相交，扣一次，工序仍按一道计。
func TestOccupancyGoldenGapAtQueryEnd(t *testing.T) {
	f := occGoldenFrame(false)
	f.occRow(occAt(0, 540), occAt(0, 600), 0, false) // op0 09:00-10:00
	f.occRow(occAt(0, 660), occAt(0, 690), 0, false) // op0 11:00-11:30，与前段隔着 10:00-11:00 的空隙
	f.occRow(occAt(0, 570), occAt(0, 630), 1, false) // op1 09:30-10:30
	f.req.OccQueries = []wire.OccQueryInputRow{{LowUs: occAt(0, 570), HighUs: occAt(0, 660)}, {LowUs: occAt(0, 570), HighUs: occAt(0, 660) + 1}}
	resp := f.mustRun(t)
	occCheckText(t, "行数与工序数", fmt.Sprint(resp.OccCells[0].TaskCount, resp.OccCells[0].OperationCount,
		resp.OccCells[1].TaskCount, resp.OccCells[1].OperationCount), "2 2 3 2")
}
