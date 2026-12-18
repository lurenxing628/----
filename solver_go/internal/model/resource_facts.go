package model

import "aps/solver_go/internal/wire"

// ResourceFacts 是一张有效卡的 5 项内部资源展示事实（宿主存档口径 core/services/workbench/facts/candidate_artifact.py 的
// METRICS_FIELDS）：只计本卡固定安排（硬底种子与保留底盘）的正长自制占用、本卡新排的正长自制结果与本卡结果工序（暂停工序）的范围
// 外历史段；点事件与外协不计。
type ResourceFacts struct {
	makespanInternalUs            int64
	machineUsed, operatorUsed     uint32
	machineBusyUs, operatorBusyUs int64
}

// Fill 把 5 项资源事实写进卡头：这 5 个字段只经这里写出。
func (r *ResourceFacts) Fill(row *wire.SolveCardRow) {
	row.MakespanInternalUs = r.makespanInternalUs
	row.MachineUsedCount, row.OperatorUsedCount = r.machineUsed, r.operatorUsed
	row.MachineBusyUsTotal, row.OperatorBusyUsTotal = r.machineBusyUs, r.operatorBusyUs
}

// ResourceFacts 算本卡一组结果的 5 项内部资源事实：内部跨度是全部计入占用的最早开工到最晚完工（没有占用为 0）；设备、人员使用数
// 是出现过的不同资源数，忙时是各段时长之和（同一资源的占用互不相交，和即并集长度）。
func (c *CardEnv) ResourceFacts(results []wire.SolveResultRow) ResourceFacts {
	acc := factsAcc{used: make([]bool, c.ResourceCount())}
	for s := range c.Seeds() {
		for _, o := range c.CardSeedOccupancies(s) {
			acc.add(o)
		}
	}
	ops := c.Request().SolveOps
	placed := make([]bool, len(ops))
	for _, r := range results {
		placed[r.OpIdx] = true
		if !ops[r.OpIdx].External && r.StartUs < r.EndUs {
			machine, operator := c.ResultResources(r)
			acc.add(Occupancy{Machine: machine, Operator: operator, StartUs: r.StartUs, EndUs: r.EndUs})
		}
	}
	for j, o := range c.Request().SolveOutside {
		if i := c.OutsideOwner(j); i >= 0 && placed[i] {
			machine, operator := c.OutsideResources(j)
			acc.add(Occupancy{Machine: machine, Operator: operator, StartUs: o.StartUs, EndUs: o.EndUs})
		}
	}
	acc.facts.makespanInternalUs = acc.endUs - acc.startUs
	return acc.facts
}

// factsAcc 是资源事实的累加器：seen 时 [startUs, endUs) 是已计入占用的包络。
type factsAcc struct {
	facts          ResourceFacts
	used           []bool
	seen           bool
	startUs, endUs int64
}

// add 计入一段正长占用（设备与人员都在）。
func (a *factsAcc) add(o Occupancy) {
	if !a.seen {
		a.startUs, a.endUs, a.seen = o.StartUs, o.EndUs, true
	}
	a.startUs, a.endUs = min(a.startUs, o.StartUs), max(a.endUs, o.EndUs)
	if !a.used[o.Machine] {
		a.used[o.Machine] = true
		a.facts.machineUsed++
	}
	if !a.used[o.Operator] {
		a.used[o.Operator] = true
		a.facts.operatorUsed++
	}
	a.facts.machineBusyUs += o.EndUs - o.StartUs
	a.facts.operatorBusyUs += o.EndUs - o.StartUs
}
