package model

import (
	"cmp"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// AdmitEval 一次核对请求里 model 名下的全部表：先核只属 ValidateOnly 的停机、资质与工时、停机查询表在其他模式下为空，
// ValidateOnly 时人员资质行恰好每人一行；再准入目录（admitCatalog：日历上下文含停机行，再是三张资质对表）；最后核每张带机人
// 字段的表：有资源则下标在目录内，没有则下标为 0。拒绝时第三个返回值为 false，拒绝码与出错行下标在第二个返回值里。
func AdmitEval(req wire.EvalRequest) (Env, wire.AdmissionRejection, bool) {
	if rejection, ok := admitModeTables(&req); !ok {
		return Env{}, rejection, false
	}
	cal, rejection, ok := calendar.AdmitEval(calendar.Tables{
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
	})
	if !ok {
		return Env{}, rejection, false
	}
	cat, rejection, ok := admitCatalog(cal, req.MachineCount, req.OperatorCount,
		req.QualMachineTypes, req.QualAuthorizations, req.QualOperators, req.QualSkills)
	if !ok {
		return Env{}, rejection, false
	}
	if rejection, ok := admitResourceRows(&req); !ok {
		return Env{}, rejection, false
	}
	return Env{
		catalog:         cat,
		qualQueries:     req.QualQueries,
		durQueries:      req.DurQueries,
		downtimeQueries: req.DowntimeQueries,
		adjustments:     req.Adjustments,
		cascadeRows:     req.CascadeRows,
		occIntervals:    req.OccIntervals,
		occHolders:      req.OccHolders,
		occChecks:       req.OccChecks,
		adoptSegments:   req.AdoptSegments,
	}, wire.AdmissionRejection{}, true
}

// admitCatalog 在各命令已准入的日历上下文（含停机行，视界上限因命令而异）上准入共用的目录：三张资质对表按键严格升序、机人下标
// 在目录内（工种下标只是身份，不核范围）。人员资质行的行数由各命令按自己的模式核对。
func admitCatalog(
	cal calendar.Calendar,
	m, p uint32,
	machineTypes []wire.RcMachineTypeInputRow,
	authorizations []wire.RcAuthorizationInputRow,
	qualOperators []wire.RcOperatorInputRow,
	skills []wire.RcSkillInputRow,
) (catalog, wire.AdmissionRejection, bool) {
	for i, r := range machineTypes {
		if r.MachineIdx >= m || i > 0 && compareMachineType(machineTypes[i-1], r) >= 0 {
			rejection, ok := reject(wire.RejectInvalidRcMachineType, i)
			return catalog{}, rejection, ok
		}
	}
	for i, r := range authorizations {
		if r.OperatorIdx >= p || r.MachineIdx >= m || i > 0 && compareAuthorization(authorizations[i-1], r) >= 0 {
			rejection, ok := reject(wire.RejectInvalidRcAuthorization, i)
			return catalog{}, rejection, ok
		}
	}
	for i, r := range skills {
		if r.OperatorIdx >= p || i > 0 && compareSkill(skills[i-1], r) >= 0 {
			rejection, ok := reject(wire.RejectInvalidRcSkill, i)
			return catalog{}, rejection, ok
		}
	}
	return catalog{
		cal: cal, machineCount: m, operatorCount: p,
		machineTypes: machineTypes, authorizations: authorizations, qualOperators: qualOperators, skills: skills,
	}, wire.AdmissionRejection{}, true
}

func reject(code wire.RejectCode, idx int) (wire.AdmissionRejection, bool) {
	return wire.AdmissionRejection{Code: code, SubjectIdx: uint32(idx)}, false
}

func admitModeTables(req *wire.EvalRequest) (wire.AdmissionRejection, bool) {
	validate := req.Mode == wire.EvalModeValidateOnly
	switch {
	case !validate && !validateOnlyTablesEmpty(req):
		return wire.AdmissionRejection{Code: wire.RejectInvalidMode}, false
	case validate && len(req.QualOperators) != int(req.OperatorCount):
		return wire.AdmissionRejection{Code: wire.RejectInvalidEvalQualOperators}, false
	}
	return wire.AdmissionRejection{}, true
}

func validateOnlyTablesEmpty(req *wire.EvalRequest) bool {
	return len(req.Downtimes) == 0 && len(req.QualMachineTypes) == 0 && len(req.QualAuthorizations) == 0 &&
		len(req.QualOperators) == 0 && len(req.QualSkills) == 0 && len(req.QualQueries) == 0 &&
		len(req.DurQueries) == 0 && len(req.DowntimeQueries) == 0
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

// slotOK：有资源时下标在计数内，没有时下标为 0，于是每个请求只有一种规范编码。
func slotOK(has bool, idx, count uint32) bool {
	if has {
		return idx < count
	}
	return idx == 0
}

// admitResourceRows 逐表核对机人下标。工时查询只有 DurSubjectOperator 带人员；调整与顺延行的人员只由“是否外协”（顺延行
// 还有 Blocked）决定有无；资源持有者恰好占一种资源；停机查询是某台机上的正长区间。
func admitResourceRows(req *wire.EvalRequest) (wire.AdmissionRejection, bool) {
	m, p := req.MachineCount, req.OperatorCount
	pairOK := func(hasMachine bool, machine uint32, hasOperator bool, operator uint32) bool {
		return slotOK(hasMachine, machine, m) && slotOK(hasOperator, operator, p)
	}
	for i, q := range req.QualQueries {
		if !pairOK(q.HasMachine, q.MachineIdx, q.HasOperator, q.OperatorIdx) || !q.HasWorkType && q.WorkTypeIdx != 0 {
			return reject(wire.RejectInvalidEvalQualQuery, i)
		}
	}
	for i, q := range req.DurQueries {
		if !slotOK(q.Subject == wire.DurSubjectOperator, q.OperatorIdx, p) {
			return reject(wire.RejectInvalidEvalDurQuery, i)
		}
	}
	for i, q := range req.DowntimeQueries {
		if q.MachineIdx >= m || q.StartUs >= q.EndUs {
			return reject(wire.RejectInvalidEvalDowntimeQuery, i)
		}
	}
	for i, r := range req.OccIntervals {
		if !pairOK(r.HasMachine, r.MachineIdx, r.HasOperator, r.OperatorIdx) {
			return reject(wire.RejectInvalidEvalOccInterval, i)
		}
	}
	for i, h := range req.OccHolders {
		if h.HasMachine == h.HasOperator || !pairOK(h.HasMachine, h.MachineIdx, h.HasOperator, h.OperatorIdx) {
			return reject(wire.RejectInvalidEvalOccHolder, i)
		}
	}
	for i, c := range req.OccChecks {
		if !pairOK(c.HasMachine, c.MachineIdx, c.HasOperator, c.OperatorIdx) {
			return reject(wire.RejectInvalidEvalOccCheck, i)
		}
	}
	for i, s := range req.AdoptSegments {
		if !pairOK(s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx) {
			return reject(wire.RejectInvalidEvalAdoptSegment, i)
		}
	}
	for i, a := range req.Adjustments {
		if !slotOK(!a.External, a.OperatorIdx, p) {
			return reject(wire.RejectInvalidEvalAdjustment, i)
		}
	}
	for i, r := range req.CascadeRows {
		if !slotOK(!r.External && !r.Blocked, r.OperatorIdx, p) {
			return reject(wire.RejectInvalidEvalCascadeRow, i)
		}
	}
	return wire.AdmissionRejection{}, true
}
