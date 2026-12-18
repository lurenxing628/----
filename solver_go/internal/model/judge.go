package model

import (
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// Verdicts 是 model 名下的三张判定表，其余字段为零值；非 ValidateOnly 帧三张查询表恒空，判定也为空。
func (e *Env) Verdicts() wire.EvalResponse {
	return wire.EvalResponse{
		QualViolations: e.qualViolations(),
		DurVerdicts:    e.durVerdicts(),
		DowntimeHits:   e.downtimeHits(),
	}
}

// plannedCodes 是计划资质问题的判定序，也是 plannedGaps 位集从低到高的顺序。
var plannedCodes = [...]wire.ViolationCode{
	wire.ViolationMachineMissing, wire.ViolationOperatorMissing,
	wire.ViolationOperatorSkillMissing, wire.ViolationMachineAuthorizationMissing,
}

// qualViolations 按查询序给出资质问题，同一查询内按判定序（口径同 preflight_checks 的 resources 与 protected_resources）：
//   - QualPlanned：见 plannedGaps；
//   - QualProtected：原设备、原人员身份依次核对，未填或已不在目录（停用仍算在）记身份缺失；
//   - QualExternal：外协占了设备或人员记一条外协占内部资源。
func (e *Env) qualViolations() []wire.EvalQualViolationRow {
	var out []wire.EvalQualViolationRow
	for i, q := range e.qualQueries {
		add := func(code wire.ViolationCode) {
			out = append(out, wire.EvalQualViolationRow{QueryIdx: uint32(i), Code: code})
		}
		switch q.Kind {
		case wire.QualPlanned:
			gaps := e.plannedGaps(q.HasWorkType, q.WorkTypeIdx, q.HasMachine, q.MachineIdx, q.HasOperator, q.OperatorIdx)
			for _, code := range plannedCodes {
				if gaps&(1<<code) != 0 {
					add(code)
				}
			}
		case wire.QualProtected:
			if !q.HasMachine || e.machineState(q.MachineIdx) == wire.CalResourceMissing {
				add(wire.ViolationMachineIdentityMissing)
			}
			if !q.HasOperator || e.operatorState(q.OperatorIdx) == wire.CalResourceMissing {
				add(wire.ViolationOperatorIdentityMissing)
			}
		case wire.QualExternal:
			if q.HasMachine || q.HasOperator {
				add(wire.ViolationExternalInternalResource)
			}
		}
	}
	return out
}

// plannedGaps 是一组计划资源的资质问题位集（第 ViolationCode 位）：设备未填、不在用或不能做该工种记设备缺失；人员未填或不在用记
// 人员缺失，此时不再核技能与授权；否则先核技能（未声明技能视为合格，已声明则须有工种且在技能里），再仅当设备合格时核人机授权。
func (e *catalog) plannedGaps(hasWorkType bool, workType uint32, hasMachine bool, machine uint32, hasOperator bool, operator uint32) uint8 {
	var gaps uint8
	machineOK := hasMachine && e.machineState(machine) == wire.CalResourceActive && hasWorkType && e.machineDoes(machine, workType)
	if !machineOK {
		gaps |= 1 << wire.ViolationMachineMissing
	}
	if !hasOperator || e.operatorState(operator) != wire.CalResourceActive {
		return gaps | 1<<wire.ViolationOperatorMissing
	}
	if !e.qualifies(operator, hasWorkType, workType) {
		gaps |= 1 << wire.ViolationOperatorSkillMissing
	}
	if machineOK && !e.authorized(operator, machine) {
		gaps |= 1 << wire.ViolationMachineAuthorizationMissing
	}
	return gaps
}

func (e *catalog) machineState(idx uint32) wire.CalResourceState {
	return e.cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: idx})
}

func (e *catalog) operatorState(idx uint32) wire.CalResourceState {
	return e.cal.State(operatorSubject(idx))
}

func (e *catalog) machineDoes(machine, workType uint32) bool {
	_, found := slices.BinarySearchFunc(e.machineTypes,
		wire.RcMachineTypeInputRow{MachineIdx: machine, WorkTypeIdx: workType}, compareMachineType)
	return found
}

// qualifies 是人员的工种资格：未声明技能视为合格，已声明则须有工种且在技能里。
func (e *catalog) qualifies(operator uint32, hasWorkType bool, workType uint32) bool {
	if !e.qualOperators[operator].SkillsDeclared {
		return true
	}
	if !hasWorkType {
		return false
	}
	_, found := slices.BinarySearchFunc(e.skills,
		wire.RcSkillInputRow{OperatorIdx: operator, WorkTypeIdx: workType}, compareSkill)
	return found
}

func (e *catalog) authorized(operator, machine uint32) bool {
	_, found := slices.BinarySearchFunc(e.authorizations,
		wire.RcAuthorizationInputRow{OperatorIdx: operator, MachineIdx: machine}, compareAuthorization)
	return found
}

// durVerdicts 与 DurQueries 一一对应。外协按自然时长：EndUs-StartUs 等于 WorkUs 才相符，永远可证；自制（点事件同一规则）
// 按 calendarVerdict 判定，永久人员已删除的按全局工作日历推。
func (e *Env) durVerdicts() []wire.EvalDurVerdictRow {
	out := make([]wire.EvalDurVerdictRow, len(e.durQueries))
	for i, q := range e.durQueries {
		out[i].Verdict = e.durVerdict(q)
	}
	return out
}

func (e *Env) durVerdict(q wire.EvalDurQueryRow) wire.DurationVerdict {
	operator := NoResource
	switch q.Subject {
	case wire.DurSubjectExternal:
		if q.EndUs-q.StartUs == q.WorkUs {
			return wire.DurMatches
		}
		return wire.DurConflict
	case wire.DurSubjectGlobal:
	case wire.DurSubjectOperator:
		operator = e.operatorID(q.OperatorIdx)
	}
	return e.DurationVerdict(operator, q.Urgent, q.StartUs, q.EndUs, q.WorkUs)
}

// downtimeHits 是与该机停机并集严格相交的 DowntimeQueries 下标，升序。
func (e *Env) downtimeHits() []wire.EvalIndexRow {
	var out []wire.EvalIndexRow
	for i, q := range e.downtimeQueries {
		if _, hit := e.DowntimeHit(ResourceID(q.MachineIdx), q.StartUs, q.EndUs); hit {
			out = append(out, wire.EvalIndexRow{Idx: uint32(i)})
		}
	}
	return out
}
