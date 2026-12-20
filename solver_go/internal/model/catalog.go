package model

import (
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// 下面是三条命令共用的资源判定：都以 ResourceID 为入参、在目录上实现一次，Env、PreflightEnv 与 Frame（CMD_SOLVE，CardEnv 经它）
// 经嵌入直接使用。

// DowntimeHit 是机台 machine 的停机并集里与正长区间 [startUs, endUs) 严格相交的首段；首尾相接不算相交。
func (e *catalog) DowntimeHit(machine ResourceID, startUs, endUs int64) (calendar.Span, bool) {
	spans := e.cal.Downtimes(uint32(machine))
	k := sort.Search(len(spans), func(k int) bool { return spans[k].EndUs > startUs })
	if k < len(spans) && spans[k].StartUs < endUs {
		return spans[k], true
	}
	return calendar.Span{}, false
}

// Downtimes 是机台 machine 的停机并集：按时间升序、两两既不相交也不相接。
func (e *catalog) Downtimes(machine ResourceID) []calendar.Span {
	return e.cal.Downtimes(uint32(machine))
}

// DurationVerdict 是自制安排 [startUs, endUs) 按人员 operator 的日历（NoResource 按全局日历）推 workUs 的工时判定：推不出（视界
// 外、工时不够）不可证，推出的开工或完工与 [startUs, endUs) 不同即冲突。
func (e *catalog) DurationVerdict(operator ResourceID, urgent bool, startUs, endUs, workUs int64) wire.DurationVerdict {
	slotStartUs, forwardEndUs, ok := e.Forward(operator, urgent, startUs, workUs)
	switch {
	case !ok:
		return wire.DurUnproven
	case slotStartUs != startUs || forwardEndUs != endUs:
		return wire.DurConflict
	}
	return wire.DurMatches
}

// ForwardBounded 按人员 operator 的日历（NoResource 按全局日历）做有界推进，口径见 calendar.Calendar.ForwardBounded。
func (e *catalog) ForwardBounded(
	operator ResourceID, urgent bool, startUs, workUs int64, maxDay int32, hasFinishBy bool, finishByUs int64,
) (slotStartUs, endUs int64, status calendar.ForwardStatus) {
	return e.cal.ForwardBounded(e.subject(operator), urgent, startUs, workUs, maxDay, hasFinishBy, finishByUs)
}

// WorkingUsBetween 是人员 operator 的日历（NoResource 按全局日历）在 [startUs, endUs) 里许可该优先级的工作微秒（有符号），口径见
// calendar.Calendar.WorkingUsBetween；两端须在日历可查询范围内（CMD_SOLVE 由 AdmitSolve 保证）。
func (e *catalog) WorkingUsBetween(operator ResourceID, urgent bool, startUs, endUs int64) int64 {
	return e.cal.WorkingUsBetween(e.subject(operator), urgent, startUs, endUs)
}

// FullEffBp 是 EffectiveScaledBetween 缩放量的满效率因子：缩放产能（µs·万分比）除以它折回微秒（calendar.FullEffBp）。
const FullEffBp = calendar.FullEffBp

// EffectiveScaledBetween 是人员 operator 的日历（NoResource 按全局日历）在 [startUs, endUs) 里许可该优先级的缩放有效产能
// （µs·万分比），口径见 calendar.Calendar.EffectiveScaledBetween（越出日历末日的部分为 0）。
func (e *catalog) EffectiveScaledBetween(operator ResourceID, urgent bool, startUs, endUs int64) num.U128 {
	return e.cal.EffectiveScaledBetween(e.subject(operator), urgent, startUs, endUs)
}

// OperatorBucket 是人员 operator 所在的日历桶；同桶人员的班段相同。
func (e *catalog) OperatorBucket(operator ResourceID) int {
	return e.cal.Bucket(e.subject(operator))
}

// Capacity 是资源 r 的最大同时看机数：机台恒为 1，人员取日历目录里的 MaxMachines（在岗/停用为 1..16，缺失为 0）。
func (e *catalog) Capacity(r ResourceID) uint8 {
	if e.IsMachine(r) {
		return 1
	}
	return e.cal.OperatorCapacity(uint32(r) - e.machineCount)
}

// CompareNormalizedBusy 用 U128 交叉相乘精确比较两对资源的归一化忙时 mA + oA/capA 与 mB + oB/capB（capA, capB ∈ [1, 16]）。
func CompareNormalizedBusy(mA, oA int64, capA uint8, mB, oB int64, capB uint8) int {
	ka, kb := uint64(capA), uint64(capB)
	kab := ka * kb
	lhs := num.Mul64(uint64(mA), kab).Add(num.Mul64(uint64(oA), kb))
	rhs := num.Mul64(uint64(mB), kab).Add(num.Mul64(uint64(oB), ka))
	switch {
	case lhs.Less(rhs):
		return -1
	case rhs.Less(lhs):
		return 1
	}
	return 0
}

// Days 是人员 operator 从自然日 fromDay 起的日游标，见 calendar.DayCursor。
func (e *catalog) Days(operator ResourceID, fromDay int32) calendar.DayCursor {
	return e.cal.Days(e.subject(operator), fromDay)
}

// qualifiedPair 是有授权的一对设备与人员能否做该工种：设备在用且能做该工种、人员合格（operatorQualified）。授权由调用方按授权表
// 取得。
func (e *catalog) qualifiedPair(machine, operator, workType uint32) bool {
	return e.machineState(machine) == wire.CalResourceActive && e.machineDoes(machine, workType) && e.operatorQualified(operator, workType)
}

// operatorQualified 是人员能否做该工种：在用且有该工种资格（未声明技能视为合格）。
func (e *catalog) operatorQualified(operator, workType uint32) bool {
	return e.operatorState(operator) == wire.CalResourceActive && e.qualifies(operator, true, workType)
}
