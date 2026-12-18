package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 计划行约束（BitRowConstraints）：逐条核对宿主交来的计划行（执行种子与外部行由宿主不提交），按工序秩去重计数每类
// assignment_* 问题。日历未读时每行只记日历不可用。否则：
//   - 点事件（非续作尾段）：在排产口径下定位落点的主人班段（无人员取全局，有人员取该人员；含前一日跨夜尾段）。有主人时
//     覆盖已证，主人不许可此优先级记班外；没有主人而当日策略失效记日历不可用，否则记班外；
//   - 设备、人员各自：没有记缺资源，不在用记停用；正时长非续作的人员行再核对班表——裁到窗口后的区间没有整段落在该人员的
//     可证覆盖里记日历不可用，否则真实起点（裁到窗口后仍等于行起点）不在许可段内、或真实终点不在许可段内记班外；
//   - 正时长且有设备：裁到窗口后与设备停机严格相交记停机；
// 宿主只交落在窗口内的行（点事件 ws <= t < we，窗口末端含点时 t == we 也算；正时长行与窗口严格相交），准入核对一次。
//   - 非续作：工种未知（没有工种、没有设备或设备没有任何能力）或工种不匹配（不能自制或不在设备能力里）；有人员时先查
//     人机授权（无设备视为已授权），未授权就不再查技能；技能已登记而不含该工种记不合格。

// rcInput 是通过准入的行约束输入；三张对表已按键严格升序，可直接二分。
type rcInput struct {
	window         wire.WindowInputRow
	windowIdx      uint32
	arrangements   []wire.ArrangementInputRow
	rows           []wire.RcRowInputRow
	workTypes      []wire.RcWorkTypeInputRow
	machines       []wire.RcMachineInputRow
	machineTypes   []wire.RcMachineTypeInputRow
	authorizations []wire.RcAuthorizationInputRow
	operators      []wire.RcOperatorInputRow
	skills         []wire.RcSkillInputRow
}

func admitRowConstraints(req *wire.ProjectRequest, cal calendar.Calendar) (rcInput, wire.AdmissionRejection, bool) {
	if int(req.RcWindowIdx) >= len(req.Windows) {
		return rcInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidRcWindow}, false
	}
	unread := cal.Unread()
	sides := len(req.RcWorkTypes) != 0 || len(req.RcMachines) != 0 || len(req.RcMachineTypes) != 0 ||
		len(req.RcAuthorizations) != 0 || len(req.RcOperators) != 0 || len(req.RcSkills) != 0
	if (unread && sides) ||
		(!unread && (len(req.RcMachines) != int(req.MachineCount) || len(req.RcOperators) != int(req.OperatorCount))) {
		return rcInput{}, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	workTypes := uint32(len(req.RcWorkTypes))
	w := req.Windows[req.RcWindowIdx]
	// 窗口末端含点（完整计划止于点事件）时，末端那一刻也须落在日历视界内。
	if req.RcEndIncludesPoint && !unread && !cal.Covers(w.EndExclUs, w.EndExclUs) {
		return rcInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidWindow, SubjectIdx: req.RcWindowIdx}, false
	}
	for i, r := range req.RcRows {
		// 计划行落在窗口内：点事件 ws <= t < we（末端含点时 t == we 也算），正时长行与窗口严格相交。
		bad := int(r.ArrangementIdx) >= len(req.Arrangements) || !optionalIdxValid(r.HasWorkType, r.WorkTypeIdx, workTypes)
		if !bad {
			a := req.Arrangements[r.ArrangementIdx]
			if a.StartUs == a.EndUs {
				bad = a.StartUs < w.StartUs || a.StartUs > w.EndExclUs || a.StartUs == w.EndExclUs && !req.RcEndIncludesPoint
			} else {
				bad = a.StartUs >= w.EndExclUs || a.EndUs <= w.StartUs
			}
		}
		if !bad && !unread {
			a := req.Arrangements[r.ArrangementIdx]
			bad = (a.HasMachine && cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx}) == wire.CalResourceMissing) ||
				(a.HasOperator && cal.State(calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}) == wire.CalResourceMissing)
		}
		if bad {
			return rcInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidRcRow, SubjectIdx: uint32(i)}, false
		}
	}
	for i, p := range req.RcMachineTypes {
		if p.MachineIdx >= req.MachineCount || p.WorkTypeIdx >= workTypes || !req.RcMachines[p.MachineIdx].HasCapability ||
			(i > 0 && compareMachineType(req.RcMachineTypes[i-1], p) >= 0) {
			return rcInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidRcMachineType, SubjectIdx: uint32(i)}, false
		}
	}
	for i, p := range req.RcAuthorizations {
		if p.OperatorIdx >= req.OperatorCount || p.MachineIdx >= req.MachineCount ||
			(i > 0 && compareAuthorization(req.RcAuthorizations[i-1], p) >= 0) {
			return rcInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidRcAuthorization, SubjectIdx: uint32(i)}, false
		}
	}
	for i, p := range req.RcSkills {
		if p.OperatorIdx >= req.OperatorCount || p.WorkTypeIdx >= workTypes ||
			(i > 0 && compareSkill(req.RcSkills[i-1], p) >= 0) {
			return rcInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidRcSkill, SubjectIdx: uint32(i)}, false
		}
	}
	return rcInput{
		window:         w,
		windowIdx:      req.RcWindowIdx,
		arrangements:   req.Arrangements,
		rows:           req.RcRows,
		workTypes:      req.RcWorkTypes,
		machines:       req.RcMachines,
		machineTypes:   req.RcMachineTypes,
		authorizations: req.RcAuthorizations,
		operators:      req.RcOperators,
		skills:         req.RcSkills,
	}, wire.AdmissionRejection{}, true
}

func compareMachineType(a, b wire.RcMachineTypeInputRow) int {
	return cmp.Or(cmp.Compare(a.MachineIdx, b.MachineIdx), cmp.Compare(a.WorkTypeIdx, b.WorkTypeIdx))
}

func compareAuthorization(a, b wire.RcAuthorizationInputRow) int {
	return cmp.Or(cmp.Compare(a.OperatorIdx, b.OperatorIdx), cmp.Compare(a.MachineIdx, b.MachineIdx))
}

func compareSkill(a, b wire.RcSkillInputRow) int {
	return cmp.Or(cmp.Compare(a.OperatorIdx, b.OperatorIdx), cmp.Compare(a.WorkTypeIdx, b.WorkTypeIdx))
}

func rowConstraints(in rcInput, cal calendar.Calendar, projections *frameProjections) []wire.RcIssueCountRow {
	flags := make([]uint16, len(in.arrangements))
	mark := func(op uint32, issue wire.RcIssue) { flags[op] |= 1 << issue }
	if cal.Unread() {
		for _, r := range in.rows {
			mark(in.arrangements[r.ArrangementIdx].OpIdx, wire.RcIssueCalendarUnavailable)
		}
		return rcCounts(flags)
	}
	ws, we := in.window.StartUs, in.window.EndExclUs
	for _, r := range in.rows {
		a := in.arrangements[r.ArrangementIdx]
		op := a.OpIdx
		low, high := max(ws, a.StartUs), min(we, a.EndUs)
		point := a.StartUs == a.EndUs
		if point && !r.WipContinuation {
			subject := calendar.Subject{Kind: wire.CalSubjectGlobal}
			if a.HasOperator {
				subject = calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}
			}
			if owner, ok := cal.Owner(subject, low); ok {
				if !owner.Permits(r.PriorityUrgent) {
					mark(op, wire.RcIssueOutsideCalendar)
				}
			} else if cal.Day(subject, calendar.DayOf(low)).State == wire.CalStateInvalid {
				mark(op, wire.RcIssueCalendarUnavailable)
			} else {
				mark(op, wire.RcIssueOutsideCalendar)
			}
		}
		if !a.HasMachine {
			mark(op, wire.RcIssueResourceMissing)
		} else if cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx}) != wire.CalResourceActive {
			mark(op, wire.RcIssueResourceInactive)
		}
		if !a.HasOperator {
			mark(op, wire.RcIssueResourceMissing)
		} else {
			subject := calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}
			if cal.State(subject) != wire.CalResourceActive {
				mark(op, wire.RcIssueResourceInactive)
			}
			if !point && !r.WipContinuation {
				p := projections.get(subject, in.windowIdx)
				if !p.KnownCovers(low, high) {
					mark(op, wire.RcIssueCalendarUnavailable)
				} else if (low == a.StartUs && !p.Allows(r.PriorityUrgent, low)) ||
					(high == a.EndUs && !p.Allows(r.PriorityUrgent, high-1)) {
					mark(op, wire.RcIssueOutsideCalendar)
				}
			}
		}
		if !point && a.HasMachine &&
			downtimeHit(projections.get(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx}, in.windowIdx).Downtimes, low, high) {
			mark(op, wire.RcIssueMachineDowntime)
		}
		if !r.WipContinuation {
			rcTypeAndQualification(in, r, a, mark)
		}
	}
	return rcCounts(flags)
}

func rcTypeAndQualification(in rcInput, r wire.RcRowInputRow, a wire.ArrangementInputRow, mark func(uint32, wire.RcIssue)) {
	if !r.HasWorkType || !a.HasMachine || !in.machines[a.MachineIdx].HasCapability {
		mark(a.OpIdx, wire.RcIssueWorkTypeUnknown)
	} else if _, found := slices.BinarySearchFunc(in.machineTypes,
		wire.RcMachineTypeInputRow{MachineIdx: a.MachineIdx, WorkTypeIdx: r.WorkTypeIdx}, compareMachineType); !found ||
		!in.workTypes[r.WorkTypeIdx].InternalAllowed {
		mark(a.OpIdx, wire.RcIssueWorkTypeMismatch)
	}
	if !a.HasOperator {
		return
	}
	if a.HasMachine {
		if _, found := slices.BinarySearchFunc(in.authorizations,
			wire.RcAuthorizationInputRow{OperatorIdx: a.OperatorIdx, MachineIdx: a.MachineIdx}, compareAuthorization); !found {
			mark(a.OpIdx, wire.RcIssueNotAuthorized)
			return
		}
	}
	if !in.operators[a.OperatorIdx].SkillsDeclared {
		return
	}
	if !r.HasWorkType {
		mark(a.OpIdx, wire.RcIssueNotQualified)
	} else if _, found := slices.BinarySearchFunc(in.skills,
		wire.RcSkillInputRow{OperatorIdx: a.OperatorIdx, WorkTypeIdx: r.WorkTypeIdx}, compareSkill); !found {
		mark(a.OpIdx, wire.RcIssueNotQualified)
	}
}

// downtimeHit 判断 [low,high) 是否与按起点升序、互不重叠的停机段严格相交。
func downtimeHit(downtimes []calendar.Span, low, high int64) bool {
	i, _ := slices.BinarySearchFunc(downtimes, low, func(s calendar.Span, t int64) int {
		if s.EndUs <= t {
			return -1
		}
		return 1
	})
	return i < len(downtimes) && downtimes[i].StartUs < high
}

// rcCounts 按问题码升序给出至少命中一道工序的码及其工序数；码的编号即问题码字符串的字母序。
func rcCounts(flags []uint16) []wire.RcIssueCountRow {
	var out []wire.RcIssueCountRow
	for issue := wire.RcIssueCalendarUnavailable; issue <= wire.RcIssueWorkTypeUnknown; issue++ {
		var n uint32
		for _, f := range flags {
			n += uint32(f >> issue & 1)
		}
		if n > 0 {
			out = append(out, wire.RcIssueCountRow{Code: issue, OperationCount: n})
		}
	}
	return out
}
