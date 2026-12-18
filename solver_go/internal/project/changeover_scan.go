package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// chgScanner 是一个请求里全部扫描共用的工序戳记表：值等于当次扫描号表示该工序在范围内（scope）、是成员工序（covered）、
// 或已计入未知工作（unknown）。扫描号从 1 起，零值表不需要逐次清空。
type chgScanner struct {
	scope   []uint32
	covered []uint32
	unknown []uint32
}

// scan 用扫描号 stamp 在半开窗口 [window.StartUs, window.EndExclUs) 里扫描来源 src，范围工序是 scope，结果追加进 resp：
//
//   - 成员：每台设备上起点落在窗口内、工序在范围内的安排；成员工序（covered）另含起点不早于窗口起点的范围内无设备阻断安排。
//   - 要读的证据：成员、成员的机内直接前驱，以及起点早于窗口终点的无设备安排（阻断）。
//   - 受影响：证据中缺设备、缺工种或物理占用卷入冲突者。计入的冲突是两端物理占用之一被证据读到的那些。
//   - 有阻断时不出任何切换，全部成员工序未知；否则成员的前驱受影响则成员工序未知，前驱与成员是已知切换则出一条事件。
//   - 未知工作是受影响证据中属于成员工序者与上面未知的成员工序之并；只有范围外的证据受影响时，取受影响证据的全部工序。
//   - 咨询过的物理占用是证据与计入冲突两端的组代表，按下标升序；缺口行按下标升序、同 (设备, 工序) 只留首条。
func (sc *chgScanner) scan(src *chgSource, scope []wire.ChgScopeOperationRow, window wire.WindowInputRow, stamp uint32, resp *wire.ProjectResponse) {
	for _, op := range scope {
		sc.scope[op.OperationIdx] = stamp
	}
	rows := src.rows
	var relevant, covered, consulted []uint32
	var events []wire.ChgEventRow
	unknownCount := uint32(0)
	consult := func(g uint32) {
		if src.evidence[g] != stamp {
			src.evidence[g] = stamp
			consulted = append(consulted, g)
		}
	}
	read := func(i uint32) {
		if src.relevant[i] != stamp {
			src.relevant[i] = stamp
			relevant = append(relevant, i)
			consult(src.group[i])
		}
	}
	cover := func(op uint32) {
		if sc.covered[op] != stamp {
			sc.covered[op] = stamp
			covered = append(covered, op)
		}
	}
	unknown := func(op uint32) {
		if sc.unknown[op] != stamp {
			sc.unknown[op] = stamp
			unknownCount++
		}
	}
	blocked := false
	for _, i := range src.unplaced {
		r := rows[i]
		if r.StartUs >= window.EndExclUs {
			continue
		}
		blocked = true
		if sc.scope[r.OperationIdx] == stamp && r.StartUs >= window.StartUs {
			cover(r.OperationIdx)
		}
		read(i)
	}
	changedMachines := uint32(0)
	for _, m := range src.machines {
		found := len(events)
		first, last := countBelow(m.starts, window.StartUs), countBelow(m.starts, window.EndExclUs)
		for p := first; p < last; p++ {
			i := m.seq[p]
			op := rows[i].OperationIdx
			if sc.scope[op] != stamp {
				continue
			}
			cover(op)
			read(i)
			if blocked {
				unknown(op)
			}
			if p == 0 {
				continue
			}
			prev := m.seq[p-1]
			read(prev)
			if !blocked && src.affected(prev) {
				unknown(op)
			}
			if !blocked && src.changed[i] {
				events = append(events, wire.ChgEventRow{
					PreviousIdx: prev, CurrentIdx: i, Sequence: uint32(p),
					Conflict: src.conflicted[src.group[prev]] || src.conflicted[src.group[i]],
				})
			}
		}
		if len(events) > found {
			changedMachines++
		}
	}
	var conflicts []wire.ChgConflictRow
	for _, m := range src.machines {
		for _, c := range m.conflicts {
			if src.evidence[src.group[c.PreviousIdx]] == stamp || src.evidence[src.group[c.CurrentIdx]] == stamp {
				conflicts = append(conflicts, c)
			}
		}
	}
	for _, c := range conflicts {
		consult(src.group[c.PreviousIdx])
		consult(src.group[c.CurrentIdx])
	}
	slices.Sort(relevant)
	incomplete := false
	var gaps []wire.ChgGapRow
	gapSeen := map[[2]int64]bool{}
	for _, i := range relevant {
		if !src.affected(i) {
			continue
		}
		incomplete = true
		r := rows[i]
		if sc.covered[r.OperationIdx] == stamp {
			unknown(r.OperationIdx)
		}
		if r.HasMachine && r.HasType {
			continue
		}
		key := [2]int64{int64(r.MachineIdx), int64(r.OperationIdx)}
		if !r.HasMachine {
			key[0] = -1
		}
		if gapSeen[key] {
			continue
		}
		gapSeen[key] = true
		gaps = append(gaps, wire.ChgGapRow{ArrangementIdx: i, MissingMachine: !r.HasMachine, MissingType: !r.HasType})
	}
	if incomplete && unknownCount == 0 {
		for _, i := range relevant {
			if src.affected(i) {
				unknown(rows[i].OperationIdx)
			}
		}
	}
	result := wire.ChgScanResultRow{
		UnknownCount: unknownCount, ChangedMachineCount: changedMachines, CoveredCount: uint32(len(covered)),
		EventCount: uint32(len(events)), GapCount: uint32(len(gaps)), ConflictCount: uint32(len(conflicts)),
		ConsultedCount: uint32(len(consulted)),
	}
	switch {
	case incomplete && len(src.machines) > 0:
		result.State = wire.ChgScanPartial
	case incomplete:
		result.State = wire.ChgScanUnavailable
	}
	switch {
	case len(conflicts) > 0:
		result.ConflictState = wire.ChgConflictConfirmed
	case blocked:
		result.ConflictState = wire.ChgConflictUnknown
	}
	slices.Sort(consulted)
	for _, g := range consulted {
		result.ConsultedRowActuals = result.ConsultedRowActuals || src.rowActual[g]
		result.ConsultedBackground = result.ConsultedBackground || src.background[g]
		resp.ChgConsulted = append(resp.ChgConsulted, wire.ChgConsultedRow{ArrangementIdx: g})
	}
	slices.Sort(covered)
	for _, op := range covered {
		resp.ChgCovered = append(resp.ChgCovered, wire.ChgCoveredRow{OperationIdx: op})
	}
	slices.SortFunc(events, func(a, b wire.ChgEventRow) int {
		x, y := rows[a.CurrentIdx], rows[b.CurrentIdx]
		return cmp.Or(cmp.Compare(x.StartUs, y.StartUs), cmp.Compare(x.MachineIdx, y.MachineIdx), cmp.Compare(a.Sequence, b.Sequence))
	})
	resp.ChgScanResults = append(resp.ChgScanResults, result)
	resp.ChgEvents = append(resp.ChgEvents, events...)
	resp.ChgGaps = append(resp.ChgGaps, gaps...)
	resp.ChgConflicts = append(resp.ChgConflicts, conflicts...)
}
