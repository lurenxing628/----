package model

import (
	"cmp"
	"slices"
	"sort"

	"aps/solver_go/internal/wire"
)

// 本文件是 CMD_SOLVE 的静态资源池：每道 Pending 自制工序在有效预设下的合格候选与资源准入（未证资源从资源事实里剔除）：设备在用且
// 能做该工种、人员在用且有该工种资格（未声明技能视为合格）、有人机授权，两侧都不是可用时刻不明的资源。授权秩取授权行。

// buildCandidates 为每道 Pending 自制工序建静态候选并核静态资源（RejectSolveResourceUnavailable 与工序下标）：非 AutoAssign 时工
// 序须预设设备与人员；自制工序须有工种；每道至少要有一条候选配对（预设的设备或人员可用时刻不明、无授权、停用或无资格即没有候
// 选）。再核硬底种子：未完工的自制种子不得占用可用时刻不明的资源（已完工实绩豁免，零时长点仍须证明）。AutoAssign 时同时建松弛候选
// 用的设备索引与每道工序候选配对的覆盖描述。
func (f *Frame) buildCandidates() (wire.AdmissionRejection, bool) {
	ops := f.req.SolveOps
	f.candidates = make([][]MachineCandidate, len(ops))
	if f.req.AutoAssign {
		f.buildMachineIndex()
		f.covers = make([]pairCover, len(ops))
	}
	for i := range ops {
		op := &ops[i]
		if !pendingInternal(op) {
			continue
		}
		if !f.req.AutoAssign && !(op.HasMachine && op.HasOperator) || !op.HasWorkType {
			return reject(wire.RejectSolveResourceUnavailable, i)
		}
		var cands []MachineCandidate
		if op.HasOperator {
			cands = f.operatorCandidates(op)
		} else {
			cands = f.machineCandidates(op.HasMachine, op.MachineIdx, op.WorkTypeIdx)
		}
		if len(cands) == 0 {
			return reject(wire.RejectSolveResourceUnavailable, i)
		}
		f.candidates[i] = cands
		if f.req.AutoAssign {
			f.covers[i] = newPairCover(cands)
		}
	}
	for _, s := range f.req.SolveSeeds {
		if !ops[s.OpIdx].External && s.Kind != wire.SolveSeedCompleted &&
			(f.Unproven(ResourceID(s.MachineIdx)) || f.Unproven(f.operatorID(s.OperatorIdx))) {
			return reject(wire.RejectSolveResourceUnavailable, int(s.OpIdx))
		}
	}
	return wire.AdmissionRejection{}, true
}

// buildMachineIndex 建没有预设人员的候选用的设备索引：authLo 按设备切分 SolveAuthorizations（已按（设备，人员）严格升序），
// typeMachines 是设备工种表按（工种，设备）升序的副本（同一工种的设备连续）。
func (f *Frame) buildMachineIndex() {
	m := f.machineCount
	f.authLo = make([]uint32, m+1)
	for _, a := range f.req.SolveAuthorizations {
		f.authLo[a.MachineIdx+1]++
	}
	for k := range m {
		f.authLo[k+1] += f.authLo[k]
	}
	f.typeMachines = slices.Clone(f.machineTypes)
	slices.SortFunc(f.typeMachines, func(a, b wire.RcMachineTypeInputRow) int {
		return cmp.Or(cmp.Compare(a.WorkTypeIdx, b.WorkTypeIdx), cmp.Compare(a.MachineIdx, b.MachineIdx))
	})
}

// buildHardResourcePool 在全部 Pending 自制工序上建硬底证明前的消费级资源池：P 非空时工种键取 P 的工种，否则取在用已证设备的全部
// 工种；相关设备是键下的设备。buildCandidates 已核过 P 的每道工序有工种，预设设备在用、可用时刻已证且能做该工种（于是它就在相关设
// 备里），预设人员在用且可用时刻已证。P 中工序按预设消费授权：两侧都不预设消费该工种全部设备上的授权，只预设设备消费该设备上的，
// 只预设人员消费他在该工种设备上的，双预设只消费这一对；消费授权还要人员在用、可用时刻已证且授权算数（authorizationApplies）。只
// 在 AutoAssign 下、buildCandidates 成功之后调用。
func (f *Frame) buildHardResourcePool() {
	ops := f.req.SolveOps
	pool := hardResourcePool{
		machinesByType:     map[uint32][]ResourceID{},
		operatorsByMachine: make([][]uint32, f.machineCount),
		machinesByOperator: make([][]ResourceID, f.operatorCount),
	}
	consumers := false
	for i := range ops {
		if pendingInternal(&ops[i]) {
			consumers = true
			pool.machinesByType[ops[i].WorkTypeIdx] = nil
		}
	}
	typeCount := make([]int, f.machineCount)
	relevant := make([]bool, f.machineCount)
	for _, r := range f.machineTypes {
		typeCount[r.MachineIdx]++
		machines, keyed := pool.machinesByType[r.WorkTypeIdx]
		if f.usableMachine(r.MachineIdx) && (keyed || !consumers) {
			pool.machinesByType[r.WorkTypeIdx] = append(machines, ResourceID(r.MachineIdx))
			relevant[r.MachineIdx] = true
		}
	}
	for m, rel := range relevant {
		pool.filterSkills = pool.filterSkills || rel && typeCount[m] > 1
	}
	open := make([]bool, f.machineCount) // 全部授权都被消费的设备
	pairs := map[[2]uint32]bool{}        // 逐对被消费的（设备，人员）
	for i := range ops {
		op := &ops[i]
		if !pendingInternal(op) {
			continue
		}
		switch {
		case op.HasMachine && op.HasOperator:
			pairs[[2]uint32{op.MachineIdx, op.OperatorIdx}] = true
		case op.HasMachine:
			open[op.MachineIdx] = true
		case op.HasOperator:
			for _, m := range pool.machinesByType[op.WorkTypeIdx] {
				pairs[[2]uint32{uint32(m), op.OperatorIdx}] = true
			}
		default:
			for _, m := range pool.machinesByType[op.WorkTypeIdx] {
				open[m] = true
			}
		}
	}
	for _, a := range f.req.SolveAuthorizations {
		m, o := a.MachineIdx, a.OperatorIdx
		if (open[m] || pairs[[2]uint32{m, o}]) && f.operatorState(o) == wire.CalResourceActive &&
			!f.Unproven(f.operatorID(o)) && f.authorizationApplies(o, m) {
			pool.operatorsByMachine[m] = append(pool.operatorsByMachine[m], o)
			pool.machinesByOperator[o] = append(pool.machinesByOperator[o], ResourceID(m))
		}
	}
	f.hardPool = pool
}

// operatorCandidates 是预设人员的工序的候选：只看该人员的授权行（目录授权表按（人员，设备）严格升序，他的行连续且按设备升序），
// 预设设备时只看那一行；每行一台设备、一名人员。预设人员可用时刻不明时没有候选。
func (f *Frame) operatorCandidates(op *wire.SolveOpRow) []MachineCandidate {
	o := op.OperatorIdx
	operator := f.operatorID(o)
	if f.Unproven(operator) {
		return nil
	}
	auths := f.authorizations
	lo := sort.Search(len(auths), func(k int) bool {
		a := auths[k]
		return a.OperatorIdx > o || a.OperatorIdx == o && (!op.HasMachine || a.MachineIdx >= op.MachineIdx)
	})
	var out []MachineCandidate
	for row := lo; row < len(auths) && auths[row].OperatorIdx == o; row++ {
		machine := auths[row].MachineIdx
		if op.HasMachine && machine != op.MachineIdx {
			break
		}
		if !f.Unproven(ResourceID(machine)) && f.qualifiedPair(machine, o, op.WorkTypeIdx) {
			out = append(out, MachineCandidate{
				Machine:   ResourceID(machine),
				Operators: []RankedOperator{{Operator: operator, Rank: authRank(f.req.SolveAuthorizations[f.authRow[row]])}},
			})
		}
	}
	return out
}

// machineCandidates 是没有预设人员的工序的候选（松弛工序按两侧都不预设）：eachTypeMachine 给出的设备里在用且可用时刻已证的，候选
// 人员取 rankedOperators，没有候选人员的设备不进候选。只在 AutoAssign 下调用（准入保证非 AutoAssign 的待排自制工序双固定）。
func (f *Frame) machineCandidates(hasMachine bool, machine, workType uint32) []MachineCandidate {
	var out []MachineCandidate
	f.eachTypeMachine(hasMachine, machine, workType, func(m uint32) {
		if !f.usableMachine(m) {
			return
		}
		if operators := f.rankedOperators(m, workType); len(operators) > 0 {
			out = append(out, MachineCandidate{Machine: ResourceID(m), Operators: operators})
		}
	})
	return out
}

// eachTypeMachine 按 ResourceID 升序给出能做工种 workType 的设备：预设设备时只看它，否则是设备工种表里该工种的连续区间。只在
// AutoAssign 下调用。
func (f *Frame) eachTypeMachine(hasMachine bool, machine, workType uint32, visit func(m uint32)) {
	if hasMachine {
		if f.machineDoes(machine, workType) {
			visit(machine)
		}
		return
	}
	rows := f.typeMachines
	lo := sort.Search(len(rows), func(k int) bool { return rows[k].WorkTypeIdx >= workType })
	hi := sort.Search(len(rows), func(k int) bool { return rows[k].WorkTypeIdx > workType })
	for _, r := range rows[lo:hi] {
		visit(r.MachineIdx)
	}
}

// usableMachine 是设备在用且可用时刻已证。
func (f *Frame) usableMachine(m uint32) bool {
	return f.machineState(m) == wire.CalResourceActive && !f.Unproven(ResourceID(m))
}

// rankedOperators 是能做工种 workType 的设备 m 上的授权人员里合格（operatorQualified）且可用时刻已证的，按 ResourceID 升序带授权
// 秩。只在 AutoAssign 下调用。
func (f *Frame) rankedOperators(m, workType uint32) []RankedOperator {
	var operators []RankedOperator
	for _, a := range f.req.SolveAuthorizations[f.authLo[m]:f.authLo[m+1]] {
		operator := f.operatorID(a.OperatorIdx)
		if f.operatorQualified(a.OperatorIdx, workType) && !f.Unproven(operator) {
			operators = append(operators, RankedOperator{Operator: operator, Rank: authRank(a)})
		}
	}
	return operators
}

// authorizationApplies 是人员 o 对设备 m 的授权算数：未声明技能一律算，已声明的要能做这台设备的某个工种（资源池只收这样的授权）。
func (f *Frame) authorizationApplies(o, m uint32) bool {
	if !f.qualOperators[o].SkillsDeclared {
		return true
	}
	rows := f.machineTypes
	lo := sort.Search(len(rows), func(k int) bool { return rows[k].MachineIdx >= m })
	for _, r := range rows[lo:] {
		if r.MachineIdx != m {
			break
		}
		if f.qualifies(o, true, r.WorkTypeIdx) {
			return true
		}
	}
	return false
}

// pairCover 是一道待排自制工序全部候选配对的覆盖描述，供 BlocksAllPairs 常数时间判定：first* 是首条候选配对，offMachine 是设备
// 不是 firstMachine 的配对里人员的取值，offOperator 是人员不是 firstOperator 的配对里设备的取值。
type pairCover struct {
	firstMachine, firstOperator ResourceID
	offMachine, offOperator     sideValues
}

// sideValues 是一组配对在一侧上的取值：distinct 是不同取值数（封顶 2），为 1 时 only 是那个取值。
type sideValues struct {
	distinct uint8
	only     ResourceID
}

func (v sideValues) with(r ResourceID) sideValues {
	switch {
	case v.distinct == 0:
		return sideValues{distinct: 1, only: r}
	case v.only != r:
		v.distinct = 2
	}
	return v
}

// allEqual 是这组取值是否都等于 r（空组为真）。
func (v sideValues) allEqual(r ResourceID) bool {
	return v.distinct == 0 || v.distinct == 1 && v.only == r
}

func newPairCover(cands []MachineCandidate) pairCover {
	c := pairCover{firstMachine: cands[0].Machine, firstOperator: cands[0].Operators[0].Operator}
	for _, mc := range cands {
		for _, ro := range mc.Operators {
			if mc.Machine != c.firstMachine {
				c.offMachine = c.offMachine.with(ro.Operator)
			}
			if ro.Operator != c.firstOperator {
				c.offOperator = c.offOperator.with(mc.Machine)
			}
		}
	}
	return c
}

// blocks 报告配对 (machine, operator) 是否挡住全部候选配对：设备是首条配对的设备时，其余设备上的配对须都用这名人员；否则首条配对
// 须用这名人员，且人员不是它的配对须都用这台设备。
func (c pairCover) blocks(machine, operator ResourceID) bool {
	if machine == c.firstMachine {
		return c.offMachine.allEqual(operator)
	}
	return operator == c.firstOperator && c.offOperator.allEqual(machine)
}
