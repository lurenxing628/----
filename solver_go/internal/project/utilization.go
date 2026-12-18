package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 报表利用率（BitReportUtilization）：每个利用率资源引用一个日历日投影查询，该查询的窗口就是统计窗，TaskCount 段计划任务按顺序铺满
// UtilTasks。任务先裁到统计窗；同一工序（OpRank 相同）的多段先取并集，不同工序叠在一起的时刻按叠放层数计负荷。输出三项：
// 占用并集与许可班段（普通件或急件任一许可，已扣停机、已按资源状态门控）的交集长度、该交集按层数加权的负荷、占用并集的总长。

// admitUtilization 核对利用率资源与任务：日历已读，资源引用的投影查询存在且主体是机台或人员，单个资源的任务数不超过
// MaxUtilResourceTasks（于是负荷 ≤ 任务数 × 视界长度，不溢出 int64），计数之和等于任务表长；每个任务裁到统计窗后仍有正长。
// 投影查询与窗口已由日历日准入核过。
func admitUtilization(req *wire.ProjectRequest) (wire.AdmissionRejection, bool) {
	var total uint64
	for i, r := range req.UtilResources {
		if req.CalUnread || r.ProjectionIdx >= uint32(len(req.CalDayProjectionQueries)) ||
			req.CalDayProjectionQueries[r.ProjectionIdx].Kind == wire.CalSubjectGlobal || r.TaskCount > wire.MaxUtilResourceTasks {
			return wire.AdmissionRejection{Code: wire.RejectInvalidUtilResource, SubjectIdx: uint32(i)}, false
		}
		total += uint64(r.TaskCount)
	}
	if total != uint64(len(req.UtilTasks)) {
		return wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	next := 0
	for _, r := range req.UtilResources {
		w := req.Windows[req.CalDayProjectionQueries[r.ProjectionIdx].WindowIdx]
		for k := next; k < next+int(r.TaskCount); k++ {
			t := req.UtilTasks[k]
			if min(t.EndUs, w.EndExclUs) <= max(t.StartUs, w.StartUs) {
				return wire.AdmissionRejection{Code: wire.RejectInvalidUtilTask, SubjectIdx: uint32(k)}, false
			}
		}
		next += int(r.TaskCount)
	}
	return wire.AdmissionRejection{}, true
}

// reportUtilization 逐资源写 UtilResults；投影与日历日对同一投影查询给出的是帧级缓存里的同一份。
func reportUtilization(req *wire.ProjectRequest, projections *frameProjections, resp *wire.ProjectResponse) {
	resp.UtilResults = make([]wire.UtilResultRow, len(req.UtilResources))
	next := 0
	for i, r := range req.UtilResources {
		q := req.CalDayProjectionQueries[r.ProjectionIdx]
		w := req.Windows[q.WindowIdx]
		tasks := req.UtilTasks[next : next+int(r.TaskCount)]
		next += int(r.TaskCount)
		p := projections.get(calendar.Subject{Kind: q.Kind, Idx: q.Idx}, q.WindowIdx)
		occupied, load, span := occupancy(operationPieces(tasks, w.StartUs, w.EndExclUs), allowedSegments(p))
		resp.UtilResults[i] = wire.UtilResultRow{OccupiedUs: occupied, LoadUs: load, SpanUs: span}
	}
}

// allowedSegments 是投影里普通件或急件任一许可的班段。投影班段按时间升序、互不重叠，筛选后仍是。
func allowedSegments(p calendar.Projection) segments {
	var starts, ends []int64
	for _, piece := range p.Pieces {
		if piece.AllowNormal || piece.AllowUrgent {
			starts = append(starts, piece.StartUs)
			ends = append(ends, piece.EndUs)
		}
	}
	return newSegments(starts, ends)
}

// operationPieces 把任务裁到 [lo, hi) 后按工序拆成互不重叠的片：同一工序的段按起点排序，每段只保留越过该工序已覆盖终点的部分
// （完全被覆盖的段留下零长片），于是同一工序的片两两不重叠、总长等于它的并集长度，不同工序的片照常叠放。
func operationPieces(tasks []wire.UtilTaskRow, lo, hi int64) []calendar.Span {
	clipped := make([]wire.UtilTaskRow, len(tasks))
	for i, t := range tasks {
		clipped[i] = wire.UtilTaskRow{OpRank: t.OpRank, StartUs: max(t.StartUs, lo), EndUs: min(t.EndUs, hi)}
	}
	slices.SortFunc(clipped, func(a, b wire.UtilTaskRow) int {
		return cmp.Or(cmp.Compare(a.OpRank, b.OpRank), cmp.Compare(a.StartUs, b.StartUs))
	})
	pieces := make([]calendar.Span, len(clipped))
	var covered int64
	for i, t := range clipped {
		if i == 0 || clipped[i-1].OpRank != t.OpRank {
			covered = t.StartUs
		}
		pieces[i] = calendar.Span{StartUs: max(t.StartUs, covered), EndUs: max(t.EndUs, covered)}
		covered = max(covered, t.EndUs)
	}
	return pieces
}

// occupancy 对片做扫描线：从上一个端点到当前端点这一段若叠放层数为正，就计入占用并集；它与许可班段的交集计入占用，
// 交集乘层数计入负荷。
func occupancy(pieces []calendar.Span, allowed segments) (occupied, load, span int64) {
	type edge struct{ at, delta int64 }
	edges := make([]edge, 0, 2*len(pieces))
	for _, p := range pieces {
		edges = append(edges, edge{p.StartUs, 1}, edge{p.EndUs, -1})
	}
	slices.SortFunc(edges, func(a, b edge) int { return cmp.Compare(a.at, b.at) })
	var layers, prev int64
	for _, e := range edges {
		if layers > 0 {
			inside, _ := allowed.overlap(prev, e.at)
			span += e.at - prev
			occupied += inside
			load += inside * layers
		}
		layers += e.delta
		prev = e.at
	}
	return occupied, load, span
}
