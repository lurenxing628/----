package project

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 报表利用率的计算与准入直接驱动 admitUtilization / reportUtilization：投影由用例手写（许可班段已按日历内核的形状给出，
// 互不重叠、按时间升序），于是本文件只核利用率自身的裁剪、同工序并集、叠放层数与许可交集，不依赖日历内核的实现。

// utilResource 是一个利用率资源：统计窗、投影班段与任务。
type utilResource struct {
	ws, we int64
	pieces []calendar.Piece
	tasks  []wire.UtilTaskRow
}

func utilAllowed(start, end int64) calendar.Piece {
	return calendar.Piece{StartUs: start, EndUs: end, AllowNormal: true}
}

func utilUrgentOnly(start, end int64) calendar.Piece {
	return calendar.Piece{StartUs: start, EndUs: end, AllowUrgent: true}
}

func utilClosed(start, end int64) calendar.Piece {
	return calendar.Piece{StartUs: start, EndUs: end}
}

func utilOp(rank uint32, start, end int64) wire.UtilTaskRow {
	return wire.UtilTaskRow{OpRank: rank, StartUs: start, EndUs: end}
}

// utilRequest 把资源组装成一帧：每个资源一个窗口、一个机台投影查询、一个利用率资源；手写的投影预先放进帧级缓存，
// 利用率按（机台，窗口）取到的就是它。
func utilRequest(resources []utilResource) (wire.ProjectRequest, *frameProjections) {
	req := wire.ProjectRequest{OutputMask: wire.BitCalendarDays | wire.BitReportUtilization, MachineCount: uint32(len(resources))}
	for i, r := range resources {
		req.Windows = append(req.Windows, wire.WindowInputRow{StartUs: r.ws, EndExclUs: r.we})
		req.CalDayProjectionQueries = append(req.CalDayProjectionQueries,
			wire.CalDayProjectionQueryRow{Kind: wire.CalSubjectMachine, Idx: uint32(i), WindowIdx: uint32(i)})
		req.UtilResources = append(req.UtilResources, wire.UtilResourceRow{ProjectionIdx: uint32(i), TaskCount: uint32(len(r.tasks))})
		req.UtilTasks = append(req.UtilTasks, r.tasks...)
	}
	projections := newFrameProjections(calendar.Calendar{}, req.Windows)
	for i, r := range resources {
		projections.cache[i][calendar.Subject{Kind: wire.CalSubjectMachine, Idx: uint32(i)}] = calendar.Projection{Pieces: r.pieces}
	}
	return req, &projections
}

func utilOutcome(resources []utilResource) string {
	req, projections := utilRequest(resources)
	if rejection, ok := admitUtilization(&req); !ok {
		return fmt.Sprintf("reject %s subject=%d", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	var resp wire.ProjectResponse
	reportUtilization(&req, projections, &resp)
	var b strings.Builder
	for i, r := range resp.UtilResults {
		if i > 0 {
			b.WriteString(" | ")
		}
		fmt.Fprintf(&b, "occupied=%s load=%s span=%s", dur(r.OccupiedUs), dur(r.LoadUs), dur(r.SpanUs))
	}
	return b.String()
}

func TestUtilizationGolden(t *testing.T) {
	day := []calendar.Piece{utilAllowed(hm(8, 0), hm(12, 0)), utilAllowed(hm(13, 0), hm(17, 0))}
	cases := []struct {
		name      string
		resources []utilResource
		want      string
	}{
		{"单工序落在班内",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(11, 0))}}},
			"occupied=2h load=2h span=2h"},
		{"同工序两段重叠只算一层",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(11, 0)), utilOp(0, hm(10, 0), hm(11, 30))}}},
			"occupied=2h30m load=2h30m span=2h30m"},
		{"同工序被包住的一段不加长度",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(8, 0), hm(11, 0)), utilOp(0, hm(9, 0), hm(10, 0))}}},
			"occupied=3h load=3h span=3h"},
		{"同工序首尾相接",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(10, 0)), utilOp(0, hm(10, 0), hm(11, 0))}}},
			"occupied=2h load=2h span=2h"},
		{"两工序叠放计两层负荷",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(11, 0)), utilOp(1, hm(10, 0), hm(12, 0))}}},
			"occupied=3h load=4h span=3h"},
		{"低序工序终点晚于高序工序起点",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(1, hm(9, 0), hm(10, 0)), utilOp(0, hm(8, 0), hm(11, 0)), utilOp(1, hm(10, 30), hm(11, 30))}}},
			"occupied=3h30m load=5h span=3h30m"},
		{"跨午休：班表外部分只进跨度",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(11, 0), hm(14, 0))}}},
			"occupied=2h load=2h span=3h"},
		{"两段之间的空隙不计",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(8, 0), hm(9, 0)), utilOp(1, hm(15, 0), hm(16, 0))}}},
			"occupied=2h load=2h span=2h"},
		{"任务裁到统计窗两端",
			[]utilResource{{hm(9, 0), hm(16, 0), day, []wire.UtilTaskRow{utilOp(0, hm(7, 0), hm(10, 0)), utilOp(1, hm(15, 0), hm(18, 0))}}},
			"occupied=2h load=2h span=2h"},
		{"许可两关的班段不算可用",
			[]utilResource{{hm(0, 0), hm(24, 0), []calendar.Piece{utilClosed(hm(8, 0), hm(12, 0)), utilUrgentOnly(hm(13, 0), hm(17, 0))},
				[]wire.UtilTaskRow{utilOp(0, hm(10, 0), hm(14, 0))}}},
			"occupied=1h load=1h span=4h"},
		{"首尾相接的许可班段跨零点连续可用",
			[]utilResource{{hm(0, 0), hm(48, 0), []calendar.Piece{utilAllowed(hm(22, 0), hm(24, 0)), utilAllowed(hm(24, 0), hm(30, 0))},
				[]wire.UtilTaskRow{utilOp(0, hm(23, 0), hm(25, 0)), utilOp(1, hm(23, 30), hm(24, 30))}}},
			"occupied=2h load=3h span=2h"},
		{"零容量：没有班段",
			[]utilResource{{hm(0, 0), hm(24, 0), nil, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(10, 0))}}},
			"occupied=0 load=0 span=1h"},
		{"没有任务的资源",
			[]utilResource{{hm(0, 0), hm(24, 0), day, nil}},
			"occupied=0 load=0 span=0"},
		{"两个资源各算各的",
			[]utilResource{
				{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(10, 0))}},
				{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(10, 0)), utilOp(1, hm(9, 0), hm(10, 0)), utilOp(2, hm(9, 30), hm(13, 30))}},
			},
			"occupied=1h load=1h span=1h | occupied=3h30m load=5h span=4h30m"},
		{"1µs 边界：恰在班段终点外 1µs",
			[]utilResource{{hm(0, 0), hm(24, 0), day, []wire.UtilTaskRow{utilOp(0, hm(12, 0)-1, hm(12, 0)+1)}}},
			"occupied=+1us load=+1us span=+2us"},
	}
	for _, c := range cases {
		if got := utilOutcome(c.resources); got != c.want {
			t.Errorf("%s:\n得到 %s\n期望 %s", c.name, got, c.want)
		}
	}
}

// TestUtilizationAdmission 逐条核对准入：每条规则一组“恰在界上接受 / 越界一步拒绝”。
func TestUtilizationAdmission(t *testing.T) {
	window := utilResource{ws: hm(8, 0), we: hm(17, 0)}
	with := func(tasks ...wire.UtilTaskRow) []utilResource {
		r := window
		r.tasks = tasks
		return []utilResource{r}
	}
	cases := []struct {
		name string
		req  func() wire.ProjectRequest
		want string
	}{
		{"任务恰好从窗起点开始", func() wire.ProjectRequest { req, _ := utilRequest(with(utilOp(0, hm(8, 0), hm(8, 0)+1))); return req }, "ok"},
		{"任务止于窗起点", func() wire.ProjectRequest { req, _ := utilRequest(with(utilOp(0, hm(7, 0), hm(8, 0)))); return req }, "invalid_util_task 0"},
		{"任务止于窗起点后 1µs", func() wire.ProjectRequest { req, _ := utilRequest(with(utilOp(0, hm(7, 0), hm(8, 0)+1))); return req }, "ok"},
		{"任务起于窗终点", func() wire.ProjectRequest { req, _ := utilRequest(with(utilOp(0, hm(17, 0), hm(18, 0)))); return req }, "invalid_util_task 0"},
		{"任务起于窗终点前 1µs", func() wire.ProjectRequest { req, _ := utilRequest(with(utilOp(0, hm(17, 0)-1, hm(18, 0)))); return req }, "ok"},
		{"零长任务", func() wire.ProjectRequest { req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(9, 0)))); return req }, "invalid_util_task 0"},
		{"倒置任务", func() wire.ProjectRequest { req, _ := utilRequest(with(utilOp(0, hm(10, 0), hm(9, 0)))); return req }, "invalid_util_task 0"},
		{"第二个资源的坏任务报全表下标", func() wire.ProjectRequest {
			req, _ := utilRequest([]utilResource{
				{hm(8, 0), hm(17, 0), nil, []wire.UtilTaskRow{utilOp(0, hm(9, 0), hm(10, 0)), utilOp(1, hm(9, 0), hm(10, 0))}},
				{hm(12, 0), hm(13, 0), nil, []wire.UtilTaskRow{utilOp(0, hm(12, 0), hm(12, 30)), utilOp(0, hm(9, 0), hm(10, 0))}},
			})
			return req
		}, "invalid_util_task 3"},
		{"点统计窗不收任何任务", func() wire.ProjectRequest {
			req, _ := utilRequest([]utilResource{{hm(9, 0), hm(9, 0), nil, []wire.UtilTaskRow{utilOp(0, hm(8, 0), hm(10, 0))}}})
			return req
		}, "invalid_util_task 0"},
		{"投影查询下标恰为最后一个", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(10, 0))))
			req.UtilResources[0].ProjectionIdx = uint32(len(req.CalDayProjectionQueries) - 1)
			return req
		}, "ok"},
		{"投影查询下标越界", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(10, 0))))
			req.UtilResources[0].ProjectionIdx = uint32(len(req.CalDayProjectionQueries))
			return req
		}, "invalid_util_resource 0"},
		{"人员主体", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(10, 0))))
			req.CalDayProjectionQueries[0].Kind = wire.CalSubjectOperator
			return req
		}, "ok"},
		{"全局主体", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(10, 0))))
			req.CalDayProjectionQueries[0].Kind = wire.CalSubjectGlobal
			return req
		}, "invalid_util_resource 0"},
		{"日历未读", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(10, 0))))
			req.CalUnread = true
			return req
		}, "invalid_util_resource 0"},
		{"任务数恰为上限", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilManyTasks(int(wire.MaxUtilResourceTasks))...))
			return req
		}, "ok"},
		{"任务数超上限一条", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilManyTasks(int(wire.MaxUtilResourceTasks) + 1)...))
			return req
		}, "invalid_util_resource 0"},
		{"计数之和少于任务表长", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(10, 0)), utilOp(1, hm(9, 0), hm(10, 0))))
			req.UtilResources[0].TaskCount = 1
			return req
		}, "malformed_body 0"},
		{"计数之和多于任务表长", func() wire.ProjectRequest {
			req, _ := utilRequest(with(utilOp(0, hm(9, 0), hm(10, 0))))
			req.UtilResources[0].TaskCount = 2
			return req
		}, "malformed_body 0"},
	}
	for _, c := range cases {
		req := c.req()
		got := "ok"
		if rejection, ok := admitUtilization(&req); !ok {
			got = fmt.Sprintf("%s %d", rejectNames[rejection.Code], rejection.SubjectIdx)
		}
		if got != c.want {
			t.Errorf("%s: 得到 %s，期望 %s", c.name, got, c.want)
		}
	}
}

func utilManyTasks(n int) []wire.UtilTaskRow {
	tasks := make([]wire.UtilTaskRow, n)
	for i := range tasks {
		tasks[i] = utilOp(uint32(i), hm(9, 0), hm(10, 0))
	}
	return tasks
}

// bruteUtilization 按定义在基本小格上计数：小格被几道工序覆盖（同一工序的多段只算一道）、是否落在许可班段内。
func bruteUtilization(r utilResource) wire.UtilResultRow {
	var all []span
	for _, t := range r.tasks {
		all = append(all, span{max(t.StartUs, r.ws), min(t.EndUs, r.we)})
	}
	for _, p := range r.pieces {
		all = append(all, span{p.StartUs, p.EndUs})
	}
	pts := distinctPoints(all)
	var out wire.UtilResultRow
	for i := 0; i+1 < len(pts); i++ {
		a, b := pts[i], pts[i+1]
		ops := map[uint32]bool{}
		for _, t := range r.tasks {
			if max(t.StartUs, r.ws) <= a && b <= min(t.EndUs, r.we) {
				ops[t.OpRank] = true
			}
		}
		inside := false
		for _, p := range r.pieces {
			inside = inside || ((p.AllowNormal || p.AllowUrgent) && p.StartUs <= a && b <= p.EndUs)
		}
		if len(ops) > 0 {
			out.SpanUs += b - a
		}
		if inside {
			out.OccupiedUs += min(int64(len(ops)), 1) * (b - a)
			out.LoadUs += int64(len(ops)) * (b - a)
		}
	}
	return out
}

func randomUtilResource(r *splitMix) utilResource {
	grid := func() int64 { return hm(0, 30*int64(r.intn(20))) + int64(r.intn(3)-1) }
	ws, we := grid(), grid()
	if we <= ws {
		ws, we = we, ws+30*minuteUs
	}
	var res utilResource
	res.ws, res.we = ws, we
	at := hm(0, 30*int64(r.intn(4)))
	for n := r.intn(5); n > 0; n-- {
		start := at + 30*minuteUs*int64(r.intn(3)) + int64(r.intn(2))
		end := start + 30*minuteUs*int64(1+r.intn(4)) + int64(r.intn(3)-1)
		res.pieces = append(res.pieces, calendar.Piece{StartUs: start, EndUs: end, AllowNormal: r.intn(3) != 0, AllowUrgent: r.intn(4) == 0})
		at = end
	}
	// 任务端点取统计窗内外的网格点：起点在窗起点前后一格内，终点在起点之后，保证裁剪后仍有正长。
	for n := r.intn(7); n > 0; n-- {
		s := min(ws+30*minuteUs*int64(r.intn(4)-1)+int64(r.intn(3)-1), we-1)
		e := max(s+30*minuteUs*int64(r.intn(5))+int64(r.intn(3)), ws+1)
		if e == s {
			e++
		}
		res.tasks = append(res.tasks, utilOp(uint32(r.intn(3)), s, e))
	}
	return res
}

func (c *coverage) observeUtilization(res utilResource, got wire.UtilResultRow) {
	sameOpOverlap, sameOpTouch, contained, clippedLo, clippedHi := false, false, false, false, false
	for i, a := range res.tasks {
		clippedLo = clippedLo || a.StartUs < res.ws
		clippedHi = clippedHi || a.EndUs > res.we
		for j, b := range res.tasks {
			if i == j || a.OpRank != b.OpRank {
				continue
			}
			sameOpOverlap = sameOpOverlap || (a.StartUs < b.EndUs && b.StartUs < a.EndUs)
			sameOpTouch = sameOpTouch || a.EndUs == b.StartUs
			contained = contained || (a.StartUs <= b.StartUs && b.EndUs <= a.EndUs)
		}
	}
	closedPiece := false
	for _, p := range res.pieces {
		closedPiece = closedPiece || (!p.AllowNormal && !p.AllowUrgent)
	}
	c.add("同工序重叠", sameOpOverlap)
	c.add("同工序首尾相接", sameOpTouch)
	c.add("同工序被包住", contained)
	c.add("裁到窗起点", clippedLo)
	c.add("裁到窗终点", clippedHi)
	c.add("许可两关班段", closedPiece)
	c.add("叠放负荷", got.LoadUs > got.OccupiedUs)
	c.add("班表外跨度", got.SpanUs > got.OccupiedUs)
	c.add("零容量有任务", len(res.pieces) == 0 && len(res.tasks) > 0)
	c.add("有效占用", got.OccupiedUs > 0)
}

// TestUtilizationMatchesBruteForce 用固定种子造 3,000 组多资源用例，与基本小格计数逐资源比对，并核对不变量。
func TestUtilizationMatchesBruteForce(t *testing.T) {
	r := splitMix{state: 20261214}
	cov := newCoverage("同工序重叠", "同工序首尾相接", "同工序被包住", "裁到窗起点", "裁到窗终点", "许可两关班段", "叠放负荷",
		"班表外跨度", "零容量有任务", "有效占用")
	for i := 0; i < 3000; i++ {
		resources := make([]utilResource, 1+r.intn(3))
		for j := range resources {
			resources[j] = randomUtilResource(&r)
		}
		req, projections := utilRequest(resources)
		if rejection, ok := admitUtilization(&req); !ok {
			t.Fatalf("用例 %d: 合法请求被拒绝 %s subject=%d", i, rejectNames[rejection.Code], rejection.SubjectIdx)
		}
		var resp wire.ProjectResponse
		reportUtilization(&req, projections, &resp)
		for j, res := range resources {
			got, want := resp.UtilResults[j], bruteUtilization(res)
			if got != want {
				t.Fatalf("用例 %d 资源 %d: 得到 %+v，期望 %+v\n%+v", i, j, got, want, res)
			}
			if got.OccupiedUs > got.SpanUs || got.OccupiedUs > got.LoadUs {
				t.Fatalf("用例 %d 资源 %d: 不变量破坏 %+v", i, j, got)
			}
			cov.observeUtilization(res, got)
		}
	}
	cov.requireAll(t)
}
