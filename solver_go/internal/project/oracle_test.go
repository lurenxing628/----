package project

import (
	"cmp"
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 本文件是测试共用的请求构造、可读渲染与按定义暴力计算的对拍器。对拍器只用“基本小格”和逐对比较，
// 不复用被测实现的合并、前缀和、二分或区间树。

const (
	minuteUs = int64(60_000_000)
	hourUs   = 60 * minuteUs
	dayBase  = int64(1_788_912_000_000_000) // 2026-09-09 00:00 本地时间的微秒
)

// hm 是 dayBase 当天 h 点 m 分；h 可以为负（前一天）或超过 24（后一天）。
func hm(h, m int64) int64 { return dayBase + h*hourUs + m*minuteUs }

func downtime(machine uint32, start, end, rowID int64) wire.DowntimeInputRow {
	return wire.DowntimeInputRow{MachineIdx: machine, StartUs: start, EndUs: end, RowID: rowID}
}

func task(machine uint32, start, end int64) wire.TaskInputRow {
	return wire.TaskInputRow{HasMachine: true, MachineIdx: machine, StartUs: start, EndUs: end}
}

func freeTask(start, end int64) wire.TaskInputRow {
	return wire.TaskInputRow{StartUs: start, EndUs: end}
}

func summaryRequest(machines uint32, ws, we int64, dts []wire.DowntimeInputRow, tasks []wire.TaskInputRow) wire.ProjectRequest {
	return wire.ProjectRequest{
		OutputMask: wire.BitDowntimeOverlap, Mode: wire.ProjectModeMachineWindowSummary, MachineCount: machines,
		WindowStartUs: ws, WindowEndExclUs: we, Downtimes: dts, Tasks: tasks,
	}
}

func scanRequest(machines uint32, details bool, limit uint32, dts []wire.DowntimeInputRow, tasks []wire.TaskInputRow) wire.ProjectRequest {
	return wire.ProjectRequest{
		OutputMask: wire.BitDowntimeOverlap, Mode: wire.ProjectModeTaskIntersectionScan, NeedHitDetails: details,
		MaxIntersections: limit, MachineCount: machines, Downtimes: dts, Tasks: tasks,
	}
}

var rejectNames = [...]string{
	wire.RejectMalformedBody:      "malformed_body",
	wire.RejectInvalidOutputMask:  "invalid_output_mask",
	wire.RejectInvalidMode:        "invalid_mode",
	wire.RejectInvalidWindow:      "invalid_window",
	wire.RejectInvalidDowntimeRow: "invalid_downtime_row",
	wire.RejectInvalidTaskRow:     "invalid_task_row",

	wire.RejectInvalidGanttTask:        "invalid_gantt_task",
	wire.RejectInvalidGanttPredecessor: "invalid_gantt_predecessor",
	wire.RejectInvalidGanttSegment:     "invalid_gantt_segment",
	wire.RejectCyclicGanttDependencies: "cyclic_gantt_dependencies",

	wire.RejectInvalidCalendarHorizon:       "invalid_calendar_horizon",
	wire.RejectInvalidPeriodSet:             "invalid_period_set",
	wire.RejectInvalidCalendarDay:           "invalid_calendar_day",
	wire.RejectInvalidPersonalDay:           "invalid_personal_day",
	wire.RejectInvalidShiftProfile:          "invalid_shift_profile",
	wire.RejectInvalidShiftDay:              "invalid_shift_day",
	wire.RejectInvalidCalendarMachine:       "invalid_calendar_machine",
	wire.RejectInvalidCalendarOperator:      "invalid_calendar_operator",
	wire.RejectInvalidCalDayPolicyQuery:     "invalid_cal_day_policy_query",
	wire.RejectInvalidCalDayProjectionQuery: "invalid_cal_day_projection_query",
	wire.RejectInvalidUtilResource:          "invalid_util_resource",
	wire.RejectInvalidUtilTask:              "invalid_util_task",
	wire.RejectInvalidArrangement:           "invalid_arrangement",
	wire.RejectInvalidRcWindow:              "invalid_rc_window",
	wire.RejectInvalidRcRow:                 "invalid_rc_row",
	wire.RejectInvalidRcMachineType:         "invalid_rc_machine_type",
	wire.RejectInvalidRcAuthorization:       "invalid_rc_authorization",
	wire.RejectInvalidRcSkill:               "invalid_rc_skill",
	wire.RejectInvalidOccSource:             "invalid_occ_source",
	wire.RejectInvalidOccRow:                "invalid_occ_row",
	wire.RejectInvalidOccSubject:            "invalid_occ_subject",
	wire.RejectInvalidOccQuery:              "invalid_occ_query",
	wire.RejectInvalidChgArrangement:        "invalid_chg_arrangement",
	wire.RejectInvalidChgScan:               "invalid_chg_scan",
	wire.RejectInvalidChgScopeOperation:     "invalid_chg_scope_operation",
	wire.RejectInvalidDeliveryBatch:         "invalid_delivery_batch",
	wire.RejectInvalidDeliveryOperation:     "invalid_delivery_operation",
	wire.RejectInvalidDeliveryMember:        "invalid_delivery_member",
	wire.RejectInvalidDeliveryPair:          "invalid_delivery_pair",
	wire.RejectInvalidOverdueMember:         "invalid_overdue_member",
}

// dur 把微秒时长写成 1h30m 的样子，不足一分钟的余数写成 +Nus。
func dur(us int64) string {
	if us == 0 {
		return "0"
	}
	var b strings.Builder
	if us < 0 {
		b.WriteString("-")
		us = -us
	}
	if h := us / hourUs; h > 0 {
		fmt.Fprintf(&b, "%dh", h)
	}
	if m := us % hourUs / minuteUs; m > 0 {
		fmt.Fprintf(&b, "%dm", m)
	}
	if rest := us % minuteUs; rest > 0 {
		fmt.Fprintf(&b, "+%dus", rest)
	}
	return b.String()
}

// clock 把时刻写成相对 dayBase 当天的 HH:MM，跨天时带 d±N 前缀。
func clock(us int64) string {
	rel := us - dayBase
	day := rel / (24 * hourUs)
	if rel < 0 && rel%(24*hourUs) != 0 {
		day--
	}
	rel -= day * 24 * hourUs
	text := fmt.Sprintf("%02d:%02d", rel/hourUs, rel%hourUs/minuteUs)
	if rest := rel % minuteUs; rest > 0 {
		text += fmt.Sprintf("+%dus", rest)
	}
	if day != 0 {
		return fmt.Sprintf("d%+d %s", day, text)
	}
	return text
}

// render 把响应写成逐行可读文本；明细模式下每条任务后面紧跟它在 TaskHits 里的那一段命中。
func render(resp wire.ProjectResponse) string {
	var b strings.Builder
	if resp.LimitExceeded {
		b.WriteString("limit_exceeded\n")
	}
	fmt.Fprintf(&b, "overlapped=%d tables=%d/%d/%d\n", resp.OverlappedTaskCount, len(resp.MachineImpacts), len(resp.TaskOverlaps), len(resp.TaskHits))
	for _, m := range resp.MachineImpacts {
		fmt.Fprintf(&b, "machine %d raw=%d merged=%s overlap=%s pairs=%d\n", m.MachineIdx, m.RawCount, dur(m.MergedWindowUs), dur(m.OverlapUs), m.OverlapPairCount)
	}
	for i, o := range resp.TaskOverlaps {
		fmt.Fprintf(&b, "task %d union=%s hits=%d+%d\n", i, dur(o.UnionOverlapUs), o.HitOffset, o.HitCount)
		end := min(int(o.HitOffset)+int(o.HitCount), len(resp.TaskHits))
		for _, h := range resp.TaskHits[min(int(o.HitOffset), end):end] {
			fmt.Fprintf(&b, "  downtime %d %s-%s\n", h.DowntimeIdx, clock(h.OverlapStartUs), clock(h.OverlapEndUs))
		}
	}
	if len(resp.GanttCriticalTasks)+len(resp.GanttCriticalEdges) != 0 {
		b.WriteString("unexpected gantt tables\n")
	}
	return b.String()
}

// outcome 是 Run 的可读结果：拒绝时写拒绝码与出错行下标。
func outcome(req wire.ProjectRequest) string {
	resp, rejection, ok := Run(req)
	if !ok {
		return fmt.Sprintf("reject %s subject=%d\n", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	return render(resp)
}

// sameResponse 逐字段比较两份完整响应，停机投影与甘特关键链的表都在内。
func sameResponse(a, b wire.ProjectResponse) bool {
	return a.LimitExceeded == b.LimitExceeded && a.OverlappedTaskCount == b.OverlappedTaskCount &&
		slices.Equal(a.MachineImpacts, b.MachineImpacts) && slices.Equal(a.TaskOverlaps, b.TaskOverlaps) &&
		slices.Equal(a.TaskHits, b.TaskHits) &&
		slices.Equal(a.GanttCriticalTasks, b.GanttCriticalTasks) && slices.Equal(a.GanttCriticalEdges, b.GanttCriticalEdges)
}

// requireOracle 运行请求并与对拍器结果逐表比对。
func requireOracle(t *testing.T, label string, req wire.ProjectRequest, want wire.ProjectResponse) wire.ProjectResponse {
	t.Helper()
	got, rejection, ok := Run(req)
	if !ok {
		t.Fatalf("%s: 合法请求被拒绝 %s subject=%d", label, rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	if !sameResponse(got, want) {
		t.Fatalf("%s: 与暴力对拍不一致\n得到:\n%s期望:\n%s", label, render(got), render(want))
	}
	return got
}

type span struct{ start, end int64 }

// distinctPoints 返回一组区间全部端点去重后的升序表；相邻两点构成一个基本小格。
func distinctPoints(spans []span) []int64 {
	var pts []int64
	for _, s := range spans {
		pts = append(pts, s.start, s.end)
	}
	slices.Sort(pts)
	return slices.Compact(pts)
}

func covers(spans []span, a, b int64) bool {
	return slices.ContainsFunc(spans, func(s span) bool { return s.start <= a && b <= s.end })
}

func strictlyInside(spans []span, p int64) bool {
	return slices.ContainsFunc(spans, func(s span) bool { return s.start < p && p < s.end })
}

// strictComponents 按定义求严格合并段：被覆盖的基本小格连成一段；相邻两格之间的分界点
// 只有落在某条停机内部（s < p < e）才算连着，否则首尾相接也断开。
func strictComponents(spans []span) []span {
	pts := distinctPoints(spans)
	var comps []span
	for j := 0; j+1 < len(pts); j++ {
		a, b := pts[j], pts[j+1]
		if !covers(spans, a, b) {
			continue
		}
		if n := len(comps); n > 0 && comps[n-1].end == a && strictlyInside(spans, a) {
			comps[n-1].end = b
			continue
		}
		comps = append(comps, span{a, b})
	}
	return comps
}

// unionLength 逐个基本小格累加被任一区间覆盖的长度。
func unionLength(spans []span) int64 {
	pts := distinctPoints(spans)
	var total int64
	for j := 0; j+1 < len(pts); j++ {
		if covers(spans, pts[j], pts[j+1]) {
			total += pts[j+1] - pts[j]
		}
	}
	return total
}

func machineSpans(dts []wire.DowntimeInputRow, machine uint32) []span {
	var out []span
	for _, d := range dts {
		if d.MachineIdx == machine {
			out = append(out, span{d.StartUs, d.EndUs})
		}
	}
	return out
}

// clippedComponents 是严格合并段与统计窗口的交，只留有长度的。
func clippedComponents(dts []wire.DowntimeInputRow, machine uint32, ws, we int64) []span {
	var out []span
	for _, c := range strictComponents(machineSpans(dts, machine)) {
		if cs, ce := max(c.start, ws), min(c.end, we); cs < ce {
			out = append(out, span{cs, ce})
		}
	}
	return out
}

// firstOutsideWindow 返回第一条与统计窗口没有正长交集的停机下标；模式 0 准入应以它拒绝。
func firstOutsideWindow(req wire.ProjectRequest) (uint32, bool) {
	for i, d := range req.Downtimes {
		if max(d.StartUs, req.WindowStartUs) >= min(d.EndUs, req.WindowEndExclUs) {
			return uint32(i), true
		}
	}
	return 0, false
}

// expectSummary 是模式 0 的对拍器：逐台机、逐对（裁后合并段, 任务）求正长交集。
func expectSummary(req wire.ProjectRequest) wire.ProjectResponse {
	var resp wire.ProjectResponse
	for m := uint32(0); m < req.MachineCount; m++ {
		raw := uint32(len(machineSpans(req.Downtimes, m)))
		if raw == 0 {
			continue
		}
		row := wire.MachineDowntimeImpactRow{MachineIdx: m, RawCount: raw}
		comps := clippedComponents(req.Downtimes, m, req.WindowStartUs, req.WindowEndExclUs)
		for _, c := range comps {
			row.MergedWindowUs += c.end - c.start
		}
		for _, t := range req.Tasks {
			if t.MachineIdx != m {
				continue
			}
			for _, c := range comps {
				if ov := min(c.end, t.EndUs) - max(c.start, t.StartUs); ov > 0 {
					row.OverlapUs += ov
					row.OverlapPairCount++
				}
			}
		}
		resp.MachineImpacts = append(resp.MachineImpacts, row)
	}
	return resp
}

// taskHitRows 逐条停机判断与任务是否有正长交集；点事件与无机台任务不命中。结果按 RowID 升序。
func taskHitRows(req wire.ProjectRequest, t wire.TaskInputRow) []wire.TaskDowntimeHitRow {
	var hits []wire.TaskDowntimeHitRow
	if !t.HasMachine || t.StartUs == t.EndUs {
		return nil
	}
	for i, d := range req.Downtimes {
		if d.MachineIdx == t.MachineIdx && max(d.StartUs, t.StartUs) < min(d.EndUs, t.EndUs) {
			hits = append(hits, wire.TaskDowntimeHitRow{DowntimeIdx: uint32(i), OverlapStartUs: max(d.StartUs, t.StartUs), OverlapEndUs: min(d.EndUs, t.EndUs)})
		}
	}
	slices.SortFunc(hits, func(a, b wire.TaskDowntimeHitRow) int {
		return cmp.Compare(req.Downtimes[a.DowntimeIdx].RowID, req.Downtimes[b.DowntimeIdx].RowID)
	})
	return hits
}

// expectScan 是模式 1 的对拍器。
func expectScan(req wire.ProjectRequest) wire.ProjectResponse {
	var resp wire.ProjectResponse
	total := 0
	for _, t := range req.Tasks {
		hits := taskHitRows(req, t)
		row := wire.TaskDowntimeOverlapRow{HitOffset: uint32(total), HitCount: uint32(len(hits))}
		total += len(hits)
		if total > int(req.MaxIntersections) {
			return wire.ProjectResponse{LimitExceeded: true}
		}
		if len(hits) > 0 {
			resp.OverlappedTaskCount++
			var parts []span
			for _, h := range hits {
				parts = append(parts, span{h.OverlapStartUs, h.OverlapEndUs})
			}
			row.UnionOverlapUs = unionLength(parts)
		}
		if req.NeedHitDetails {
			resp.TaskOverlaps = append(resp.TaskOverlaps, row)
			resp.TaskHits = append(resp.TaskHits, hits...)
		}
	}
	return resp
}
