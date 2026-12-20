package eval

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// validate 填 ValidateOnly 的其余结果：资质、工时与停机已由 model 的响应种子带出。占用核对只在帧带了资源未知、占用段或释放
// 核对行时才跑（只有持有者没有核对行报不出问题），采用重叠只在帧带了采用段时才跑；同一帧两族都带时各跑各的。
func validate(env *model.Env, req *wire.EvalRequest, resp *wire.EvalResponse) {
	resp.BoundViolations = boundViolations(req.BoundQueries)
	resp.PredIssues = predIssues(req)
	if req.OccResourceUnknown || len(req.OccIntervals) != 0 || len(req.OccChecks) != 0 {
		resp.OccIssues, resp.OccLimitExceeded = occupancy(env, req)
	}
	if len(req.AdoptSegments) != 0 {
		resp.AdoptOverlap = adoptOverlap(env, req.AdoptSegments)
	}
}

// boundViolations 是开工早于下界的查询下标，升序。
func boundViolations(queries []wire.EvalBoundQueryRow) []wire.EvalIndexRow {
	var out []wire.EvalIndexRow
	for i, q := range queries {
		if q.StartUs < q.BoundUs {
			out = append(out, wire.EvalIndexRow{Idx: uint32(i)})
		}
	}
	return out
}

// predIssues 按试调草稿核对的顺序给出前序问题：先草稿行的直接前序边，再逐个合并外协组比较相邻成员，
// 最后已实际开工的无槽工序的直接前序边。
func predIssues(req *wire.EvalRequest) []wire.EvalPredIssueRow {
	split := int(req.PredRowEdgeCount)
	out := appendEdgeIssues(nil, req.PredEdges[:split], 0)
	first := 0
	for _, g := range req.SplitGroups {
		members := req.SplitMembers[first : first+int(g.Count)]
		for k := 1; k < len(members); k++ {
			if cur, prev := members[k], members[k-1]; cur.StartUs != prev.StartUs || cur.EndUs != prev.EndUs {
				out = append(out, wire.EvalPredIssueRow{Code: wire.ViolationExternalGroupSplit, Idx: uint32(first + k)})
			}
		}
		first += int(g.Count)
	}
	return appendEdgeIssues(out, req.PredEdges[split:], split)
}

// appendEdgeIssues 逐边（下标从 base 起）先报前序已失效或不在草稿里，再报前序对目标组的完工下界晚于目标开工。
func appendEdgeIssues(out []wire.EvalPredIssueRow, edges []wire.EvalPredEdgeRow, base int) []wire.EvalPredIssueRow {
	for k, e := range edges {
		idx := uint32(base + k)
		switch e.Presence {
		case wire.PredPresent:
		case wire.PredInactive:
			out = append(out, wire.EvalPredIssueRow{Code: wire.ViolationPredecessorInactive, Idx: idx})
		case wire.PredMissing:
			out = append(out, wire.EvalPredIssueRow{Code: wire.ViolationPredecessorMissing, Idx: idx})
		}
		if e.HasBound && e.BoundFinishUs > e.TargetStartUs {
			out = append(out, wire.EvalPredIssueRow{Code: wire.ViolationPrecedence, Idx: idx})
		}
	}
	return out
}

// adoptOverlap 是采用段的资源超容判定：采用段落到各自的设备、人员时间轴（同一段两侧各放一份），每条时间轴按资源容量 K
// 做同刻批次事件扫描，存在正长小段满足计划段数 P > 0 且 P + H > K 即返回 true；纯历史重叠与端点相接都合法。
func adoptOverlap(env *model.Env, segs []wire.EvalAdoptSegmentRow) bool {
	lines := make([][]int, env.ResourceCount())
	for i := range segs {
		m, o := env.AdoptSegmentResources(i)
		for _, r := range [...]model.ResourceID{m, o} {
			if r != model.NoResource {
				lines[r] = append(lines[r], i)
			}
		}
	}
	type ev struct {
		at      int64
		delta   int
		history bool
	}
	var events []ev
	for r, line := range lines {
		if len(line) == 0 {
			continue
		}
		cap := int(env.Capacity(model.ResourceID(r)))
		if cap == 0 {
			continue
		}
		events = events[:0]
		for _, k := range line {
			s := segs[k]
			events = append(events, ev{s.StartUs, 1, s.IsHistory}, ev{s.EndUs, -1, s.IsHistory})
		}
		slices.SortFunc(events, func(a, b ev) int { return cmp.Compare(a.at, b.at) })
		planned, history := 0, 0
		for i := 0; i < len(events); {
			t := events[i].at
			for i < len(events) && events[i].at == t {
				if events[i].history {
					history += events[i].delta
				} else {
					planned += events[i].delta
				}
				i++
			}
			if i < len(events) && planned > 0 && planned+history > cap {
				return true
			}
		}
	}
	return false
}
