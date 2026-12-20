package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 计划占用（BitPlanOccupancy）：每个主体是“某来源窗口上的一台机或一个人”，它的安排是宿主交来的正时长占用行
// （整行或报工实绩段），裁到来源窗口后按工序先合并：
//   - c 是各工序并集的活跃层数，P 是有计划行活跃的工序数，主体容量 cap 对机台恒为 1、对人员取 cal.OperatorCapacity（1..16，Missing 为 0）；
//     cap >= 1 时有效占用密度 u = min(c, cap)、涉计划超容密度 q = min(P, max(c-cap, 0))、容量密度 cap·a；
//     cap == 0（缺失人员）时有效占用退化为自然并集 u = min(c, 1)、涉计划超容 q = 0、容量密度 0，不生成未证冲突；
//   - A 是任一许可的有效班段（含跨入 Invalid 日的尾段，已扣停机、停用资源为空），K 是日历投影的可证覆盖，A ⊆ K，act 是实绩并集；
//   - 零容量预约（信号 B）按计划行完整未裁剪区间判定：窗口内工作窗有交集就跳过；可证覆盖包住整段为确认；
//     伸出窗口且来源允许跨窗时在日历视界内把两侧外扩后重判，否则为未知；两类结果裁到窗口后各自取并集。
// 窗口粒度的查询出一个单元格：[Low, High) 上 15 列整数测度、行数与工序数，以及区间是否碰到可证覆盖；整窗单元格的计数取主体全部行。
// 班次粒度只出桶边界（许可班段按策略日分组求并、休息与未证覆盖的占位），宿主再按桶发窗口查询。

// occInput 是通过准入的占用输入。
type occInput struct {
	windows      []wire.WindowInputRow
	arrangements []wire.ArrangementInputRow
	sources      []wire.OccSourceInputRow
	rows         []wire.OccRowInputRow
	subjects     []wire.OccSubjectInputRow
	queries      []wire.OccQueryInputRow
}

func admitOccupancy(req *wire.ProjectRequest) (occInput, wire.AdmissionRejection, bool) {
	in := occInput{
		windows: req.Windows, arrangements: req.Arrangements, sources: req.OccSources,
		rows: req.OccRows, subjects: req.OccSubjects, queries: req.OccQueries,
	}
	for i, s := range in.sources {
		if int(s.WindowIdx) >= len(in.windows) {
			return occInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidOccSource, SubjectIdx: uint32(i)}, false
		}
	}
	for i, r := range in.rows {
		// 占用行只收正时长且与来源窗口严格相交（点窗口时严格包住该点）的安排。
		bad := int(r.ArrangementIdx) >= len(in.arrangements) || int(r.SourceIdx) >= len(in.sources) || int(r.RowRank) >= len(in.rows)
		if !bad {
			a, w := in.arrangements[r.ArrangementIdx], in.sourceWindow(r.SourceIdx)
			bad = a.EndUs <= a.StartUs || a.StartUs >= w.EndExclUs || a.EndUs <= w.StartUs
		}
		if bad {
			return occInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidOccRow, SubjectIdx: uint32(i)}, false
		}
	}
	for i, s := range in.subjects {
		count := req.MachineCount
		if s.IsOperator {
			count = req.OperatorCount
		}
		if int(s.SourceIdx) >= len(in.sources) || s.ResourceIdx >= count || (s.SegmentsMultiOnly && !s.NeedSegments) ||
			(i > 0 && compareSubject(in.subjects[i-1], s) >= 0) {
			return occInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidOccSubject, SubjectIdx: uint32(i)}, false
		}
	}
	for i, q := range in.queries {
		if !in.queryValid(q) {
			return occInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidOccQuery, SubjectIdx: uint32(i)}, false
		}
	}
	return in, wire.AdmissionRejection{}, true
}

func (in occInput) sourceWindow(source uint32) wire.WindowInputRow {
	return in.windows[in.sources[source].WindowIdx]
}

// queryValid：查询区间不倒置且落在来源窗口内；整窗查询的区间就是来源窗口；班次粒度只回桶边界，不是整窗、不带详情。
func (in occInput) queryValid(q wire.OccQueryInputRow) bool {
	if int(q.SubjectIdx) >= len(in.subjects) || q.LowUs > q.HighUs || q.Grain > wire.OccGrainShift {
		return false
	}
	w := in.sourceWindow(in.subjects[q.SubjectIdx].SourceIdx)
	if q.LowUs < w.StartUs || q.HighUs > w.EndExclUs {
		return false
	}
	if q.Grain == wire.OccGrainWindow {
		return !q.Whole || (q.LowUs == w.StartUs && q.HighUs == w.EndExclUs)
	}
	return !q.Whole && !q.NeedDetails
}

// compareSubject 是主体的规范顺序：来源、机台先于人员、资源下标。准入要求主体严格升序，于是行能二分找到主体且无重复。
func compareSubject(a, b wire.OccSubjectInputRow) int {
	return cmp.Or(cmp.Compare(a.SourceIdx, b.SourceIdx), cmp.Compare(boolRank(a.IsOperator), boolRank(b.IsOperator)),
		cmp.Compare(a.ResourceIdx, b.ResourceIdx))
}

func boolRank(b bool) int {
	if b {
		return 1
	}
	return 0
}

func runOccupancy(in occInput, cal calendar.Calendar, projections *frameProjections, resp *wire.ProjectResponse) {
	members := in.subjectRows()
	shift := make([]bool, len(in.subjects))
	for _, q := range in.queries {
		if q.Grain == wire.OccGrainShift {
			shift[q.SubjectIdx] = true
		}
	}
	models := make([]occModel, len(in.subjects))
	for s, subject := range in.subjects {
		models[s] = buildOccModel(in, cal, projections, subject, members[s], subject.NeedDayCells || shift[s])
	}
	var cells, dayCells []occCellSpec
	for s := range in.subjects {
		if in.subjects[s].NeedDayCells {
			for _, d := range models[s].proj.Days {
				dayCells = append(dayCells, occCellSpec{subject: uint32(s), lo: d.StartUs, hi: d.EndUs})
			}
		}
	}
	for _, q := range in.queries {
		if q.Grain == wire.OccGrainWindow {
			resp.OccQueryFacts = append(resp.OccQueryFacts, wire.OccQueryRow{})
			cells = append(cells, occCellSpec{subject: q.SubjectIdx, lo: q.LowUs, hi: q.HighUs, whole: q.Whole, details: q.NeedDetails})
			continue
		}
		buckets := models[q.SubjectIdx].shiftBuckets(q.LowUs, q.HighUs)
		for _, b := range buckets {
			resp.OccBuckets = append(resp.OccBuckets, wire.OccBucketRow{StartUs: b.lo, EndUs: b.hi, GroupDay: b.group, Placeholder: b.placeholder})
		}
		resp.OccQueryFacts = append(resp.OccQueryFacts, wire.OccQueryRow{BucketCount: uint32(len(buckets))})
	}
	countCells(models, cells)
	countCells(models, dayCells)
	for _, c := range cells {
		resp.OccCells = append(resp.OccCells, models[c.subject].cellRow(c, resp))
	}
	for s, subject := range in.subjects {
		m := &models[s]
		fact := wire.OccSubjectRow{}
		if subject.NeedSegments {
			before := len(resp.OccSegments)
			fact.SegmentsTruncated = m.appendSegments(subject.SegmentsMultiOnly, resp)
			fact.SegmentCount = uint32(len(resp.OccSegments) - before)
		}
		if subject.NeedConflictSegments {
			before := len(resp.OccConflictSegments)
			m.appendConflictSegments(resp)
			fact.ConflictSegmentCount = uint32(len(resp.OccConflictSegments) - before)
		}
		resp.OccSubjectFacts = append(resp.OccSubjectFacts, fact)
	}
	for _, c := range dayCells {
		fact := &resp.OccSubjectFacts[c.subject]
		fact.DayCellCount++
		resp.OccDayCells = append(resp.OccDayCells, models[c.subject].dayCellRow(c))
	}
}

// subjectRows 按主体分出占用行：每行至多归入同来源的一台机与一个人。主体已严格升序，于是二分查找。
func (in occInput) subjectRows() [][]uint32 {
	members := make([][]uint32, len(in.subjects))
	for r, row := range in.rows {
		a := in.arrangements[row.ArrangementIdx]
		if a.HasMachine {
			if s, ok := in.findSubject(row.SourceIdx, false, a.MachineIdx); ok {
				members[s] = append(members[s], uint32(r))
			}
		}
		if a.HasOperator {
			if s, ok := in.findSubject(row.SourceIdx, true, a.OperatorIdx); ok {
				members[s] = append(members[s], uint32(r))
			}
		}
	}
	return members
}

func (in occInput) findSubject(source uint32, operator bool, idx uint32) (int, bool) {
	return slices.BinarySearchFunc(in.subjects,
		wire.OccSubjectInputRow{SourceIdx: source, IsOperator: operator, ResourceIdx: idx}, compareSubject)
}
