// Package project 计算 aps-solver 的投影，全部用整数微秒、半开区间 [StartUs, EndUs)，按输出位分派：
//
// 停机重叠（BitDowntimeOverlap）：模式 0（报表）按机台汇总统计窗口内的停机时长、与计划任务的重叠时长和相交对数；
// 模式 1（值班台）逐条任务数出与同机停机严格相交的条数，明细模式再给出并集重叠时长与命中明细。
//
// 甘特关键链（BitGanttGraph，模式 2）：从结束最晚的任务沿工艺、设备、人员前驱逆序回溯出控制链，见 gantt.go。
//
// 以上两位各自单独成帧。其余五位可任意按位或组合成一帧：日历日（caldays.go）、
// 计划行约束（row_constraints.go）、计划占用（occupancy*.go）、换型（changeovers*.go）、
// 交期判定（delivery*.go）。组合帧先一次准入共享的日历上下文、窗口表与安排表，再按位准入各自的表，全部通过后才计算。
package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 组合帧的输出位，以及读共享日历上下文、窗口表、安排表的位。
const (
	combinedBits = wire.BitCalendarDays | wire.BitRowConstraints | wire.BitPlanOccupancy |
		wire.BitChangeovers | wire.BitDeliveryVerdict | wire.BitDelayDiagnosis
	calendarBits          = wire.BitCalendarDays | wire.BitRowConstraints | wire.BitPlanOccupancy | wire.BitDelayDiagnosis
	operatorDirectoryBits = calendarBits | wire.BitGanttGraph
	windowBits            = wire.BitCalendarDays | wire.BitRowConstraints | wire.BitPlanOccupancy | wire.BitChangeovers
	arrangementBits       = wire.BitRowConstraints | wire.BitPlanOccupancy | wire.BitDelayDiagnosis
)

// Run 按输出位分派，先做表级准入再计算。准入不过时第三个返回值为 false，拒绝码与出错行下标在第二个返回值里。
func Run(req wire.ProjectRequest) (wire.ProjectResponse, wire.AdmissionRejection, bool) {
	m := req.OutputMask
	single := m == wire.BitDowntimeOverlap || m == wire.BitGanttGraph
	combined := m != 0 && m&^combinedBits == 0 && (m&wire.BitDelayDiagnosis == 0 || m&wire.BitDeliveryVerdict != 0)
	if !single && !combined {
		return wire.ProjectResponse{}, wire.AdmissionRejection{Code: wire.RejectInvalidOutputMask}, false
	}
	switch m {
	case wire.BitDowntimeOverlap:
		return runDowntime(req)
	case wire.BitGanttGraph:
		return runGantt(req)
	}
	return runCombined(&req)
}

// unclaimedInputsEmpty 核对每个输入字段：它所属的输出位一个都没置时必须是零值，于是每个请求只有一种规范编码，
// 各位的准入与计算只读自己名下的字段。三条路径都在核对完各自的模式之后调用它，违反时报 RejectMalformedBody。
func unclaimedInputsEmpty(req *wire.ProjectRequest) bool {
	m := req.OutputMask
	claimed := func(bits uint16) bool { return m&bits != 0 }
	return (claimed(wire.BitDowntimeOverlap|wire.BitGanttGraph) || req.Mode == 0) &&
		(claimed(wire.BitDowntimeOverlap) || (!req.NeedHitDetails && req.MaxIntersections == 0 &&
			req.WindowStartUs == 0 && req.WindowEndExclUs == 0 && len(req.Tasks) == 0)) &&
		(claimed(wire.BitDowntimeOverlap|calendarBits) || len(req.Downtimes) == 0) &&
		(claimed(wire.BitDowntimeOverlap|wire.BitGanttGraph|calendarBits|wire.BitChangeovers) || req.MachineCount == 0) &&
		(claimed(operatorDirectoryBits) || req.OperatorCount == 0 && len(req.CalOperators) == 0) &&
		(claimed(wire.BitGanttGraph) ||
			len(req.GanttTasks) == 0 && len(req.GanttPredecessors) == 0 && len(req.GanttSegments) == 0) &&
		(claimed(calendarBits) || !req.CalUnread && req.CalFirstDay == 0 && req.CalLastDay == 0 &&
			req.CalDefaultPeriodSet == 0 && len(req.CalPeriodSets) == 0 && len(req.CalPeriods) == 0 &&
			len(req.CalGlobalDays) == 0 && len(req.CalPersonalDays) == 0 && len(req.CalShiftProfiles) == 0 &&
			len(req.CalShiftDays) == 0 && len(req.CalMachines) == 0) &&
		(claimed(windowBits) || len(req.Windows) == 0) &&
		(claimed(arrangementBits) || len(req.Arrangements) == 0) &&
		(claimed(wire.BitCalendarDays) || !req.CalDayNeedPieces && !req.CalDayNeedOwned &&
			len(req.CalDayPolicyQueries) == 0 && len(req.CalDayProjectionQueries) == 0) &&
		(claimed(wire.BitRowConstraints) || req.RcWindowIdx == 0 && !req.RcEndIncludesPoint && len(req.RcRows) == 0 &&
			len(req.RcWorkTypes) == 0 && len(req.RcMachines) == 0 && len(req.RcMachineTypes) == 0 &&
			len(req.RcAuthorizations) == 0 && len(req.RcOperators) == 0 && len(req.RcSkills) == 0) &&
		(claimed(wire.BitPlanOccupancy) || len(req.OccSources) == 0 && len(req.OccRows) == 0 &&
			len(req.OccSubjects) == 0 && len(req.OccQueries) == 0) &&
		(claimed(wire.BitChangeovers) || req.ChgOperationCount == 0 && len(req.ChgSources) == 0 &&
			len(req.ChgArrangements) == 0 && len(req.ChgScans) == 0 && len(req.ChgScopeOperations) == 0) &&
		(claimed(wire.BitDeliveryVerdict) || req.DlvAsOfUs == 0 && len(req.DlvBatches) == 0 &&
			len(req.DlvOperations) == 0 && len(req.DlvSummaryGroups) == 0 && len(req.DlvSummaryMembers) == 0 &&
			len(req.DlvPairs) == 0 && len(req.DlvOverdueMembers) == 0) &&
		(claimed(wire.BitDelayDiagnosis) || len(req.DelaySources) == 0 && len(req.DelaySourceMembers) == 0 &&
			len(req.DelayTargets) == 0 && len(req.DelayNodes) == 0 && len(req.DelayNodeSegments) == 0 &&
			len(req.DelayPredecessors) == 0 && len(req.DelayGates) == 0)
}

// runCombined 是组合帧：先核不属任何已置位的字段为空；日历位再准入日历上下文；窗口一律不倒置，日历已读时还须落在日历视界内；行约束与占用共用的
// 安排表准入一次；再逐位准入。全部通过后按位计算，日历日、行约束与占用共用一份按（主体，窗口）缓存的投影。
func runCombined(req *wire.ProjectRequest) (wire.ProjectResponse, wire.AdmissionRejection, bool) {
	if !unclaimedInputsEmpty(req) {
		return wire.ProjectResponse{}, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	m := req.OutputMask
	var cal calendar.Calendar
	if m&calendarBits != 0 {
		admitted, rejection, ok := calendar.Admit(calendarTables(req))
		if !ok {
			return wire.ProjectResponse{}, rejection, false
		}
		cal = admitted
	}
	for i, w := range req.Windows {
		if w.EndExclUs < w.StartUs || (m&calendarBits != 0 && !cal.Unread() && !cal.Covers(w.StartUs, w.EndExclUs)) {
			return wire.ProjectResponse{}, wire.AdmissionRejection{Code: wire.RejectInvalidWindow, SubjectIdx: uint32(i)}, false
		}
	}
	if m&arrangementBits != 0 {
		if rejection, ok := admitArrangements(req); !ok {
			return wire.ProjectResponse{}, rejection, false
		}
	}
	if m&wire.BitCalendarDays != 0 {
		if rejection, ok := admitCalendarDays(req, cal); !ok {
			return wire.ProjectResponse{}, rejection, false
		}
	}
	var rc rcInput
	if m&wire.BitRowConstraints != 0 {
		admitted, rejection, ok := admitRowConstraints(req, cal)
		if !ok {
			return wire.ProjectResponse{}, rejection, false
		}
		rc = admitted
	}
	var occ occInput
	if m&wire.BitPlanOccupancy != 0 {
		admitted, rejection, ok := admitOccupancy(req)
		if !ok {
			return wire.ProjectResponse{}, rejection, false
		}
		occ = admitted
	}
	if m&wire.BitChangeovers != 0 {
		if rejection, ok := admitChangeovers(req); !ok {
			return wire.ProjectResponse{}, rejection, false
		}
	}
	if m&wire.BitDeliveryVerdict != 0 {
		if rejection, ok := admitDelivery(req); !ok {
			return wire.ProjectResponse{}, rejection, false
		}
	}
	var delay delayInput
	if m&wire.BitDelayDiagnosis != 0 {
		admitted, rejection, ok := admitDelayDiagnosis(req)
		if !ok {
			return wire.ProjectResponse{}, rejection, false
		}
		delay = admitted
	}
	var resp wire.ProjectResponse
	projections := newFrameProjections(cal, req.Windows)
	if m&wire.BitCalendarDays != 0 {
		calendarDays(req, cal, &projections, &resp)
	}
	if m&wire.BitRowConstraints != 0 {
		resp.RcIssueCounts = rowConstraints(rc, cal, &projections)
	}
	if m&wire.BitPlanOccupancy != 0 {
		runOccupancy(occ, cal, &projections, &resp)
	}
	if m&wire.BitChangeovers != 0 {
		projectChangeovers(req, &resp)
	}
	if m&wire.BitDeliveryVerdict != 0 {
		projectDelivery(req, &resp)
	}
	if m&wire.BitDelayDiagnosis != 0 {
		projectDelayDiagnosis(req, delay, cal, &resp)
	}
	return resp, wire.AdmissionRejection{}, true
}

// frameProjections 是一帧共用的日历投影：同一主体在同一窗口上只投影一次。cache[w] 是窗口 w 上按主体缓存的投影。
type frameProjections struct {
	cal     calendar.Calendar
	windows []wire.WindowInputRow
	cache   []map[calendar.Subject]calendar.Projection
}

func newFrameProjections(cal calendar.Calendar, windows []wire.WindowInputRow) frameProjections {
	cache := make([]map[calendar.Subject]calendar.Projection, len(windows))
	for i := range cache {
		cache[i] = map[calendar.Subject]calendar.Projection{}
	}
	return frameProjections{cal: cal, windows: windows, cache: cache}
}

func (f *frameProjections) get(s calendar.Subject, window uint32) calendar.Projection {
	byWindow := f.cache[window]
	if p, ok := byWindow[s]; ok {
		return p
	}
	w := f.windows[window]
	p := f.cal.Project(s, w.StartUs, w.EndExclUs)
	byWindow[s] = p
	return p
}

// calendarTables 把请求里的日历上下文交给 calendar.Admit；设备停机在组合帧里只属日历上下文。
func calendarTables(req *wire.ProjectRequest) calendar.Tables {
	return calendar.Tables{
		Unread:           req.CalUnread,
		FirstDay:         req.CalFirstDay,
		LastDay:          req.CalLastDay,
		DefaultPeriodSet: req.CalDefaultPeriodSet,
		MachineCount:     req.MachineCount,
		OperatorCount:    req.OperatorCount,
		PeriodSets:       req.CalPeriodSets,
		Periods:          req.CalPeriods,
		GlobalDays:       req.CalGlobalDays,
		PersonalDays:     req.CalPersonalDays,
		ShiftProfiles:    req.CalShiftProfiles,
		ShiftDays:        req.CalShiftDays,
		Machines:         req.CalMachines,
		Operators:        req.CalOperators,
		Downtimes:        req.Downtimes,
	}
}

func runDowntime(req wire.ProjectRequest) (wire.ProjectResponse, wire.AdmissionRejection, bool) {
	summary := req.Mode == wire.ProjectModeMachineWindowSummary
	if rejection, ok := admit(req, summary); !ok {
		return wire.ProjectResponse{}, rejection, false
	}
	if summary {
		return summarizeWindow(req), wire.AdmissionRejection{}, true
	}
	return scanTasks(req), wire.AdmissionRejection{}, true
}

// admit 一次核对停机投影的整张请求表：模式、不属本位的字段为空、窗口与各行。通过后下游直接按机台下标索引，停机都是正时长，报表的停机都与窗口严格相交，不再重复校验。
func admit(req wire.ProjectRequest, summary bool) (wire.AdmissionRejection, bool) {
	switch {
	case !summary && req.Mode != wire.ProjectModeTaskIntersectionScan:
		return wire.AdmissionRejection{Code: wire.RejectInvalidMode}, false
	case !unclaimedInputsEmpty(&req):
		return wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	case summary && req.WindowEndExclUs <= req.WindowStartUs:
		return wire.AdmissionRejection{Code: wire.RejectInvalidWindow}, false
	}
	for i, d := range req.Downtimes {
		bad := d.MachineIdx >= req.MachineCount || d.EndUs <= d.StartUs
		if summary {
			// 报表只收与统计窗口严格相交的停机，于是合并段裁到窗口后每段都有长度。
			bad = bad || d.EndUs <= req.WindowStartUs || d.StartUs >= req.WindowEndExclUs
		}
		if bad {
			return wire.AdmissionRejection{Code: wire.RejectInvalidDowntimeRow, SubjectIdx: uint32(i)}, false
		}
	}
	for i, t := range req.Tasks {
		// 报表只收有机台的正时长工序；值班台另收无机台任务与点事件，两者都不与任何停机相交。
		bad := t.HasMachine && t.MachineIdx >= req.MachineCount
		if summary {
			bad = bad || !t.HasMachine || t.EndUs <= t.StartUs
		} else {
			bad = bad || t.EndUs < t.StartUs
		}
		if bad {
			return wire.AdmissionRejection{Code: wire.RejectInvalidTaskRow, SubjectIdx: uint32(i)}, false
		}
	}
	return wire.AdmissionRejection{}, true
}

// rowsByMachine 按机台分组停机下标，组内按起点升序。起点相同的停机谁先谁后不影响任何输出：
// 合并取终点最大值，区间树按端点值归位，命中明细最后按 RowID 排。
func rowsByMachine(dts []wire.DowntimeInputRow, machineCount uint32) [][]uint32 {
	byMachine := make([][]uint32, machineCount)
	for i, d := range dts {
		byMachine[d.MachineIdx] = append(byMachine[d.MachineIdx], uint32(i))
	}
	for _, rows := range byMachine {
		slices.SortFunc(rows, func(a, b uint32) int { return cmp.Compare(dts[a].StartUs, dts[b].StartUs) })
	}
	return byMachine
}
