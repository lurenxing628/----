// Package model 是 CMD_EVALUATE 与 CMD_PREFLIGHT 的资源边界：一次准入请求里全部机台、人员下标与资质、停机表，把机人下标翻译成
// 统一的 ResourceID（机台占 [0, M)，人员占 [M, M+P)），并给出资质判定、工时判定、停机命中与配对池。下游只经 Env 或 PreflightEnv
// 取资源，不再读 wire 行上的机人字段，也不再校验下标。
package model

import (
	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// ResourceID 是本帧目录里的一台机台或一名人员：机台 m 是 m，人员 o 是 M+o。
type ResourceID uint32

// NoResource 表示该侧没有资源（外协、缺设备或缺人员）。
const NoResource = ^ResourceID(0)

// catalog 是两条命令共用的资源目录：日历已准入（各桶班段首次用到时才展开，按值复制共享同一份缓存），资质三张对表已按键严格
// 升序，人员资质行为空或恰好每人一行。资质、工时、停机与配对的判定都在它上面实现一次。
type catalog struct {
	cal            calendar.Calendar
	machineCount   uint32
	operatorCount  uint32
	machineTypes   []wire.RcMachineTypeInputRow
	authorizations []wire.RcAuthorizationInputRow
	qualOperators  []wire.RcOperatorInputRow
	skills         []wire.RcSkillInputRow
}

// Env 是通过准入的评估环境：目录之外是各表已核过机人下标的行。
type Env struct {
	catalog
	qualQueries     []wire.EvalQualQueryRow
	durQueries      []wire.EvalDurQueryRow
	downtimeQueries []wire.EvalDowntimeQueryRow
	adjustments     []wire.EvalAdjustmentRow
	cascadeRows     []wire.EvalCascadeRow
	occIntervals    []wire.EvalOccIntervalRow
	occHolders      []wire.EvalOccHolderRow
	occChecks       []wire.EvalOccCheckRow
	adoptSegments   []wire.EvalAdoptSegmentRow
}

// ResourceCount 是本帧资源总数 M+P，即 ResourceID 的取值上界。
func (e *catalog) ResourceCount() int { return int(e.machineCount + e.operatorCount) }

func (e *catalog) IsMachine(r ResourceID) bool { return r < ResourceID(e.machineCount) }

func machineID(has bool, idx uint32) ResourceID {
	if !has {
		return NoResource
	}
	return ResourceID(idx)
}

func (e *catalog) operatorID(idx uint32) ResourceID { return ResourceID(e.machineCount + idx) }

func (e *catalog) optionalOperator(has bool, idx uint32) ResourceID {
	if !has {
		return NoResource
	}
	return e.operatorID(idx)
}

// subject 是按日历推算用的主体：人员按其日历，没有人员（NoResource）按全局工作日历。
func (e *catalog) subject(operator ResourceID) calendar.Subject {
	if operator == NoResource {
		return calendar.Subject{Kind: wire.CalSubjectGlobal}
	}
	return operatorSubject(uint32(operator) - e.machineCount)
}

// Forward 从 startUs 起按人员 operator 的日历（NoResource 按全局日历）推 workUs 有效工时（0 是点事件），口径见
// calendar.Calendar.Forward。
func (e *catalog) Forward(operator ResourceID, urgent bool, startUs, workUs int64) (slotStartUs, endUs int64, ok bool) {
	return e.cal.Forward(e.subject(operator), urgent, startUs, workUs)
}

func operatorSubject(idx uint32) calendar.Subject {
	return calendar.Subject{Kind: wire.CalSubjectOperator, Idx: idx}
}

func (e *Env) AdjustmentOperator(i int) ResourceID {
	a := e.adjustments[i]
	return e.optionalOperator(!a.External, a.OperatorIdx)
}

// CascadeOperator 是顺延行的人员，外协没有人员。
func (e *Env) CascadeOperator(i int) ResourceID {
	r := e.cascadeRows[i]
	return e.optionalOperator(!r.External, r.OperatorIdx)
}

func (e *Env) OccIntervalResources(i int) (machine, operator ResourceID) {
	r := e.occIntervals[i]
	return machineID(r.HasMachine, r.MachineIdx), e.optionalOperator(r.HasOperator, r.OperatorIdx)
}

// OccHolderResource 是持有者所在的那一种资源（准入保证恰好一种）。
func (e *Env) OccHolderResource(i int) ResourceID {
	h := e.occHolders[i]
	if h.HasMachine {
		return ResourceID(h.MachineIdx)
	}
	return e.operatorID(h.OperatorIdx)
}

func (e *Env) OccCheckResources(i int) (machine, operator ResourceID) {
	c := e.occChecks[i]
	return machineID(c.HasMachine, c.MachineIdx), e.optionalOperator(c.HasOperator, c.OperatorIdx)
}

func (e *Env) AdoptSegmentResources(i int) (machine, operator ResourceID) {
	s := e.adoptSegments[i]
	return machineID(s.HasMachine, s.MachineIdx), e.optionalOperator(s.HasOperator, s.OperatorIdx)
}
