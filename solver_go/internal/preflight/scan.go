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
		out = scanResource(segs[lo:hi], states, blamed, out)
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

// scanResource 扫一个资源按起点非降的段，把冲突追加到 out。计划段都是正时长，止点不晚于当前段起点的只会是已扫过的段，且到期后一直
// 到期，所以 firstAlive、firstCont 两个游标只前移，分别停在仍活跃的最早计划段与最早续占上。保留安排到达时与最早活跃计划段对照；
// 续占到达时，自上一条续占以来到达、仍活跃未归责的保留安排归责到保留行、以这条续占作对照，续占自己只与最早活跃续占对照；历史段
// 到达时，自上一条历史段以来到达、仍活跃未归责的计划段归责到计划行；计划段还与已到历史段里止点最晚的一条对照。
func scanResource(segs []scanSeg, states []rowState, blamed []bool, out []wire.PfScanConflictRow) []wire.PfScanConflictRow {
	resource := uint32(segs[0].resource)
	conflict := func(blamedRow int, other scanSeg) {
		blamed[blamedRow] = true
		out = append(out, wire.PfScanConflictRow{
			BlamedIdx: uint32(blamedRow), OtherIsHistory: other.history, OtherIdx: uint32(other.row),
			OtherStartUs: other.startUs, OtherEndUs: other.endUs, ResourceIdx: resource,
		})
	}
	blamePending := func(pending []int, by scanSeg) {
		for _, k := range pending {
			if p := segs[k]; !blamed[p.row] && p.endUs > by.startUs {
				conflict(p.row, by)
			}
		}
	}
	var unblamedList, heldList []int
	var latest scanSeg
	hasLatest := false
	firstAlive, firstCont := 0, 0
	for idx, s := range segs {
		if s.history {
			blamePending(unblamedList, s)
			unblamedList = unblamedList[:0]
			if !hasLatest || s.endUs > latest.endUs {
				latest, hasLatest = s, true
			}
			continue
		}
		// 当前段自己是活跃计划段（续占到达时也是活跃续占），两个游标至多前移到 idx。
		held := states[s.row].held
		if held {
			for segs[firstAlive].history || segs[firstAlive].endUs <= s.startUs {
				firstAlive++
			}
			if firstAlive < idx && !blamed[s.row] {
				conflict(s.row, segs[firstAlive])
			}
		} else {
			blamePending(heldList, s)
			heldList = heldList[:0]
			for segs[firstCont].history || states[segs[firstCont].row].held || segs[firstCont].endUs <= s.startUs {
				firstCont++
			}
			if firstCont < idx && !blamed[s.row] {
				conflict(s.row, segs[firstCont])
			}
		}
		if hasLatest && latest.endUs > s.startUs && !blamed[s.row] {
			conflict(s.row, latest)
		}
		unblamedList = append(unblamedList, idx)
		if held {
			heldList = append(heldList, idx)
		}
	}
	return out
}
