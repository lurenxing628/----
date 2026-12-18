package project

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// occAdmitFrame 是占用准入基准：两台机一个人，窗口 day0 全天；一个来源、一条行（m0、o0）、机台与人员两个主体，
// 一条整窗查询与一条班次查询。
func occAdmitFrame() *occTestFrame {
	f := newOccTestFrame(wire.BitPlanOccupancy,
		[]wire.CalResourceState{wire.CalResourceActive, wire.CalResourceActive}, []wire.CalOperatorRow{occActiveOperator()})
	w := f.window(occAt(0, 0), occAt(1, 0))
	f.req.OccSources = []wire.OccSourceInputRow{{WindowIdx: w}}
	a := f.arrangement(occAt(0, 480), occAt(0, 600), 0, 0, 0)
	f.req.OccRows = []wire.OccRowInputRow{{ArrangementIdx: a}}
	f.req.OccSubjects = []wire.OccSubjectInputRow{{ResourceIdx: 0}, {IsOperator: true, ResourceIdx: 0}}
	f.req.OccQueries = []wire.OccQueryInputRow{
		{SubjectIdx: 0, LowUs: occAt(0, 0), HighUs: occAt(1, 0), Whole: true},
		{SubjectIdx: 1, Grain: wire.OccGrainShift, LowUs: occAt(0, 0), HighUs: occAt(1, 0)},
	}
	return f
}

// TestOccupancyAdmissionBoundaries 占用准入的成对边界。
func TestOccupancyAdmissionBoundaries(t *testing.T) {
	runOccAdmitCases(t, occAdmitFrame, []occAdmitCase{
		{"来源窗口越界", func(f *occTestFrame) { f.req.OccSources[0].WindowIdx = 1 }, "invalid_occ_source@0"},
		{"行的安排越界", func(f *occTestFrame) { f.req.OccRows[0].ArrangementIdx = 1 }, "invalid_occ_row@0"},
		{"行的来源越界", func(f *occTestFrame) { f.req.OccRows[0].SourceIdx = 1 }, "invalid_occ_row@0"},
		{"行秩等于行数", func(f *occTestFrame) { f.req.OccRows[0].RowRank = 1 }, "invalid_occ_row@0"},
		{"行秩为行数减一", func(f *occTestFrame) {
			f.req.OccRows = append(f.req.OccRows, wire.OccRowInputRow{RowRank: 1})
			f.req.OccRows[0].RowRank = 1
		}, "ok"},
		{"行是点事件", func(f *occTestFrame) { f.req.Arrangements[0].EndUs = occAt(0, 480) }, "invalid_occ_row@0"},
		{"行与窗口首相接", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(-1, 600), occAt(0, 0)
		}, "invalid_occ_row@0"},
		{"行进窗口一微秒", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(-1, 600), occAt(0, 0)+1
		}, "ok"},
		{"行与窗口尾相接", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(1, 0), occAt(1, 60)
		}, "invalid_occ_row@0"},
		{"行起于窗口尾前一微秒", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(1, 0)-1, occAt(1, 60)
		}, "ok"},
		{"点窗口：行起于该点", func(f *occTestFrame) {
			f.req.Windows[0] = wire.WindowInputRow{StartUs: occAt(0, 480), EndExclUs: occAt(0, 480)}
			f.req.OccQueries = f.req.OccQueries[:0]
		}, "invalid_occ_row@0"},
		{"点窗口：行严格包住该点", func(f *occTestFrame) {
			f.req.Windows[0] = wire.WindowInputRow{StartUs: occAt(0, 500), EndExclUs: occAt(0, 500)}
			f.req.OccQueries = f.req.OccQueries[:0]
		}, "ok"},
		{"主体来源越界", func(f *occTestFrame) { f.req.OccSubjects[1].SourceIdx = 1 }, "invalid_occ_subject@1"},
		{"机台主体下标等于机台数", func(f *occTestFrame) { f.req.OccSubjects[0].ResourceIdx = 2 }, "invalid_occ_subject@0"},
		{"机台主体下标为末位", func(f *occTestFrame) { f.req.OccSubjects[0].ResourceIdx = 1 }, "ok"},
		{"人员主体下标等于人员数", func(f *occTestFrame) { f.req.OccSubjects[1].ResourceIdx = 1 }, "invalid_occ_subject@1"},
		{"只要并发段而不要段", func(f *occTestFrame) { f.req.OccSubjects[0].SegmentsMultiOnly = true }, "invalid_occ_subject@0"},
		{"只要并发段且要段", func(f *occTestFrame) {
			f.req.OccSubjects[0].SegmentsMultiOnly, f.req.OccSubjects[0].NeedSegments = true, true
		}, "ok"},
		{"主体重复", func(f *occTestFrame) { f.req.OccSubjects[1] = f.req.OccSubjects[0] }, "invalid_occ_subject@1"},
		{"人员排在机台前", func(f *occTestFrame) {
			f.req.OccSubjects[0], f.req.OccSubjects[1] = f.req.OccSubjects[1], f.req.OccSubjects[0]
		}, "invalid_occ_subject@1"},
		{"同类资源降序", func(f *occTestFrame) {
			f.req.OccSubjects = []wire.OccSubjectInputRow{{ResourceIdx: 1}, {ResourceIdx: 0}}
		}, "invalid_occ_subject@1"},
		{"查询主体越界", func(f *occTestFrame) { f.req.OccQueries[1].SubjectIdx = 2 }, "invalid_occ_query@1"},
		{"查询倒置", func(f *occTestFrame) { f.req.OccQueries[1].LowUs = occAt(1, 0) + 1 }, "invalid_occ_query@1"},
		{"查询为点", func(f *occTestFrame) { f.req.OccQueries[1].LowUs = occAt(1, 0) }, "ok"},
		{"粒度越界", func(f *occTestFrame) { f.req.OccQueries[1].Grain = wire.OccGrainShift + 1 }, "invalid_occ_query@1"},
		{"查询起点在窗口前", func(f *occTestFrame) { f.req.OccQueries[1].LowUs = occAt(0, 0) - 1 }, "invalid_occ_query@1"},
		{"查询终点在窗口后", func(f *occTestFrame) { f.req.OccQueries[1].HighUs = occAt(1, 0) + 1 }, "invalid_occ_query@1"},
		{"整窗查询区间不是窗口", func(f *occTestFrame) { f.req.OccQueries[0].LowUs = occAt(0, 1) }, "invalid_occ_query@0"},
		{"整窗查询终点不是窗口", func(f *occTestFrame) { f.req.OccQueries[0].HighUs = occAt(0, 1439) }, "invalid_occ_query@0"},
		{"窗口粒度非整窗的子区间", func(f *occTestFrame) {
			f.req.OccQueries[0].Whole, f.req.OccQueries[0].LowUs = false, occAt(0, 1)
		}, "ok"},
		{"窗口粒度带详情", func(f *occTestFrame) { f.req.OccQueries[0].NeedDetails = true }, "ok"},
		{"班次粒度整窗", func(f *occTestFrame) { f.req.OccQueries[1].Whole = true }, "invalid_occ_query@1"},
		{"班次粒度带详情", func(f *occTestFrame) { f.req.OccQueries[1].NeedDetails = true }, "invalid_occ_query@1"},
	})
}
