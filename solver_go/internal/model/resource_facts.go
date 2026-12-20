package model

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// ResourceFacts 是一张有效卡的 7 项内部资源展示事实：只计本卡固定安排（硬底种子与保留底盘）的正长自制占用、本卡新排的正长自制结果与
// 本卡结果工序（暂停工序）的范围外历史段；点事件与外协不计。
type ResourceFacts struct {
	makespanInternalUs             int64
	machineUsed, operatorUsed      uint32
	operatorUsedCapacity           uint32
	machineBusyUs, operatorBusyUs  int64
	operatorEffectiveBusyUs        int64
}

// Fill 把 7 项资源事实写进卡头：这 7 个字段只经这里写出。
func (r *ResourceFacts) Fill(row *wire.SolveCardRow) {
	row.MakespanInternalUs = r.makespanInternalUs
	row.MachineUsedCount, row.OperatorUsedCount = r.machineUsed, r.operatorUsed
	row.OperatorUsedCapacityTotal = r.operatorUsedCapacity
	row.MachineBusyUsTotal, row.OperatorBusyUsTotal = r.machineBusyUs, r.operatorBusyUs
	row.OperatorEffectiveBusyUsTotal = r.operatorEffectiveBusyUs
}

// ResourceFacts 算本卡一组结果的 7 项内部资源事实：内部跨度是全部计入占用的最早开工到最晚完工（没有占用为 0）；设备、人员使用数
// 是出现过的不同资源数；operatorUsedCapacity 是已用人员的 MaxMachines 之和；machineBusyUs 与 operatorBusyUs 是各段时长之和；
// operatorEffectiveBusyUs 按人做端点扫描累计 Σ duration * min(layers, K_o)。
func (c *CardEnv) ResourceFacts(results []wire.SolveResultRow) ResourceFacts {
	acc := factsAcc{used: make([]bool, c.ResourceCount())}
	for s := range c.Seeds() {
		for _, o := range c.CardSeedOccupancies(s) {
			acc.add(c, o)
		}
	}
	ops := c.Request().SolveOps
	placed := make([]bool, len(ops))
	for _, r := range results {
		placed[r.OpIdx] = true
		if !ops[r.OpIdx].External && r.StartUs < r.EndUs {
			machine, operator := c.ResultResources(r)
			acc.add(c, Occupancy{Machine: machine, Operator: operator, StartUs: r.StartUs, EndUs: r.EndUs})
		}
	}
	for j, o := range c.Request().SolveOutside {
		if i := c.OutsideOwner(j); i >= 0 && placed[i] {
			machine, operator := c.OutsideResources(j)
			acc.add(c, Occupancy{Machine: machine, Operator: operator, StartUs: o.StartUs, EndUs: o.EndUs})
		}
	}
	acc.facts.makespanInternalUs = acc.endUs - acc.startUs
	acc.facts.operatorEffectiveBusyUs = effectiveBusyUs(c, acc.opPlaced)
	return acc.facts
}

// factsAcc 是资源事实的累加器：seen 时 [startUs, endUs) 是已计入占用的包络。
type factsAcc struct {
	facts          ResourceFacts
	used           []bool
	opPlaced       []capPlaced
	seen           bool
	startUs, endUs int64
}

// add 计入一段正长占用（设备与人员都在）。
func (a *factsAcc) add(c *CardEnv, o Occupancy) {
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
		a.facts.operatorUsedCapacity += uint32(c.Capacity(o.Operator))
	}
	dur := o.EndUs - o.StartUs
	a.facts.machineBusyUs += dur
	a.facts.operatorBusyUs += dur
	a.opPlaced = append(a.opPlaced, capPlaced{resource: o.Operator, startUs: o.StartUs, endUs: o.EndUs})
}

func effectiveBusyUs(c *CardEnv, placed []capPlaced) int64 {
	if len(placed) == 0 {
		return 0
	}
	slices.SortFunc(placed, func(a, b capPlaced) int {
		return cmp.Compare(a.resource, b.resource)
	})
	var total int64
	var events []depthEvent
	for lo := 0; lo < len(placed); {
		r := placed[lo].resource
		hi := lo + 1
		for hi < len(placed) && placed[hi].resource == r {
			hi++
		}
		cap := int32(c.Capacity(r))
		if cap > 0 {
			events = events[:0]
			for _, p := range placed[lo:hi] {
				events = append(events, depthEvent{at: p.startUs, delta: 1}, depthEvent{at: p.endUs, delta: -1})
			}
			slices.SortFunc(events, func(a, b depthEvent) int {
				return cmp.Compare(a.at, b.at)
			})
			var cur int32
			for i := 0; i < len(events); {
				t := events[i].at
				for i < len(events) && events[i].at == t {
					cur += events[i].delta
					i++
				}
				if i < len(events) && cur > 0 {
					total += (events[i].at - t) * int64(min(cur, cap))
				}
			}
		}
		lo = hi
	}
	return total
}
