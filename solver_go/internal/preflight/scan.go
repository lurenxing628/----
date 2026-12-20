package preflight

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// scanSeg 是资源时间轴上的一段：历史段（处置的报工段、范围外占用）或计划段（续占尾段、仍保留的自制正时长种子）。row 是计划段
// 所属工序行，历史段为 0。
type scanSeg struct {
	resource model.ResourceID
	startUs  int64
	endUs    int64
	opID     int64
	history  bool
	row      int
}

func compareSeg(a, b scanSeg) int {
	return cmp.Or(cmp.Compare(a.resource, b.resource), cmp.Compare(a.startUs, b.startUs), cmp.Compare(a.endUs, b.endUs),
		cmp.Compare(a.opID, b.opID), compareFlag(a.history, b.history))
}

func compareFlag(a, b bool) int {
	switch {
	case a == b:
		return 0
	case b:
		return -1
	}
	return 1
}

// scan 是续占尾段与保留安排的资源重叠扫描线：冲突只由计划段引起，没有计划段
// 时不扫。归责按工序跨资源去重，保留安排优先于续占归责。
func (f *frame) scan(env *model.PreflightEnv, states []rowState) []wire.PfScanConflictRow {
	segs := f.timelines(env, states)
	if !slices.ContainsFunc(segs, func(s scanSeg) bool { return !s.history }) {
		return nil
	}
	slices.SortFunc(segs, compareSeg)
	var out []wire.PfScanConflictRow
	blamed := make([]bool, len(states))
	for lo := 0; lo < len(segs); {
		hi := lo + 1
		for hi < len(segs) && segs[hi].resource == segs[lo].resource {
			hi++
		}
		if cap := int(env.Capacity(segs[lo].resource)); cap > 0 {
			out = scanResource(segs[lo:hi], cap, states, blamed, out)
		}
		lo = hi
	}
	return out
}

// timelines 收集全部资源段：各处置的报工历史段与范围外占用入历史轴，续占尾段与仍保留的自制正时长种子入计划轴。
func (f *frame) timelines(env *model.PreflightEnv, states []rowState) []scanSeg {
	var segs []scanSeg
	both := func(machine, operator model.ResourceID, s scanSeg) {
		s.resource = machine
		segs = append(segs, s)
		s.resource = operator
		segs = append(segs, s)
	}
	first := 0
	for li, l := range f.ledger {
		opID, row := f.ops[l.OpIdx].OpID, int(l.OpIdx)
		for j := first; j < first+int(l.SegCount); j++ {
			machine, operator := env.FrozenSegResources(j)
			both(machine, operator, scanSeg{startUs: f.frozen[j].StartUs, endUs: f.frozen[j].EndUs, opID: opID, history: true})
		}
		first += int(l.SegCount)
		if l.Kind == wire.PfLedgerContinuation {
			machine, operator := env.LedgerResources(li)
			both(machine, operator, scanSeg{startUs: l.StartUs, endUs: l.EndUs, opID: opID, row: row})
		}
	}
	for j, o := range f.outside {
		machine, operator := env.OutsideResources(j)
		both(machine, operator, scanSeg{startUs: o.StartUs, endUs: o.EndUs, opID: o.OpID, history: true})
	}
	for i, s := range f.seeds {
		row := int(s.OpIdx)
		if !states[row].held || s.External || s.StartUs >= s.EndUs {
			continue
		}
		machine, operator := env.SeedResources(i)
		both(machine, operator, scanSeg{startUs: s.StartUs, endUs: s.EndUs, opID: f.ops[row].OpID, row: row})
	}
	return segs
}

// scanResource 扫一个容量为 cap 的资源按起点非降的段，把超容冲突追加到 out：
// 优先级为 历史(至多占 cap) > 在制续占(到达序) > 保留安排(到达序)，可用计划额度 L = max(0, cap - H)。
// 已归责行保持活跃作后续见证，blamed 仅去重输出。
func scanResource(segs []scanSeg, cap int, states []rowState, blamed []bool, out []wire.PfScanConflictRow) []wire.PfScanConflictRow {
	resource := uint32(segs[0].resource)
	conflict := func(blamedRow int, other scanSeg) {
		blamed[blamedRow] = true
		out = append(out, wire.PfScanConflictRow{
			BlamedIdx: uint32(blamedRow), OtherIsHistory: other.history, OtherIdx: uint32(other.row),
			OtherStartUs: other.startUs, OtherEndUs: other.endUs, ResourceIdx: resource,
		})
	}
	expire := func(active []int, at int64) []int {
		return slices.DeleteFunc(active, func(k int) bool { return segs[k].endUs <= at })
	}
	latestHistory := func(active []int) scanSeg {
		best := segs[active[0]]
		for _, k := range active[1:] {
			if segs[k].endUs > best.endUs {
				best = segs[k]
			}
		}
		return best
	}
	var activeHist, activeCont, activeHeld []int
	for idx, s := range segs {
		activeHist = expire(activeHist, s.startUs)
		activeCont = expire(activeCont, s.startUs)
		activeHeld = expire(activeHeld, s.startUs)
		if s.history {
			activeHist = append(activeHist, idx)
			limit := max(0, cap-len(activeHist))
			for i := limit; i < len(activeCont); i++ {
				if p := segs[activeCont[i]]; !blamed[p.row] {
					conflict(p.row, s)
				}
			}
			heldLimit := max(0, limit-len(activeCont))
			for i := heldLimit; i < len(activeHeld); i++ {
				if p := segs[activeHeld[i]]; !blamed[p.row] {
					conflict(p.row, s)
				}
			}
			continue
		}
		limit := max(0, cap-len(activeHist))
		if !states[s.row].held {
			heldLimit := max(0, limit-(len(activeCont)+1))
			for i := heldLimit; i < len(activeHeld); i++ {
				if p := segs[activeHeld[i]]; !blamed[p.row] {
					conflict(p.row, s)
				}
			}
			if !blamed[s.row] && len(activeCont) >= limit {
				if len(activeCont) > 0 {
					conflict(s.row, segs[activeCont[0]])
				} else {
					conflict(s.row, latestHistory(activeHist))
				}
			}
			activeCont = append(activeCont, idx)
		} else {
			if !blamed[s.row] && len(activeCont)+len(activeHeld) >= limit {
				switch {
				case len(activeCont) > 0 && len(activeHeld) > 0:
					conflict(s.row, segs[min(activeCont[0], activeHeld[0])])
				case len(activeCont) > 0:
					conflict(s.row, segs[activeCont[0]])
				case len(activeHeld) > 0:
					conflict(s.row, segs[activeHeld[0]])
				default:
					conflict(s.row, latestHistory(activeHist))
				}
			}
			activeHeld = append(activeHeld, idx)
		}
	}
	return out
}
