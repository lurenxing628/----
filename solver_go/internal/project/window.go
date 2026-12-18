package project

import "aps/solver_go/internal/wire"

// windowMachine 累计一台机在统计窗口里的停机段与计划重叠。
type windowMachine struct {
	segs      segments
	overlapUs int64
	pairs     int
}

// summarizeWindow 是模式 0：同机停机严格重叠才合并，合并段裁到统计窗口后，累计窗口内停机总时长、
// 与计划任务的重叠时长和相交（停机段, 任务）对数。只输出至少有 1 条停机的机台，按机台下标升序。
func summarizeWindow(req wire.ProjectRequest) wire.ProjectResponse {
	byMachine := rowsByMachine(req.Downtimes, req.MachineCount)
	machines := make([]windowMachine, len(byMachine))
	for m, rows := range byMachine {
		starts, ends := mergeOverlapping(req.Downtimes, rows)
		clipToWindow(starts, ends, req.WindowStartUs, req.WindowEndExclUs)
		machines[m].segs = newSegments(starts, ends)
	}
	for _, t := range req.Tasks {
		w := &machines[t.MachineIdx]
		us, pairs := w.segs.overlap(t.StartUs, t.EndUs)
		w.overlapUs += us
		w.pairs += pairs
	}
	var impacts []wire.MachineDowntimeImpactRow
	for m, rows := range byMachine {
		if len(rows) == 0 {
			continue
		}
		w := machines[m]
		impacts = append(impacts, wire.MachineDowntimeImpactRow{
			MachineIdx:       uint32(m),
			RawCount:         uint32(len(rows)),
			MergedWindowUs:   w.segs.total(),
			OverlapUs:        w.overlapUs,
			OverlapPairCount: uint32(w.pairs),
		})
	}
	return wire.ProjectResponse{MachineImpacts: impacts}
}

// clipToWindow 把刚合并出的段原地裁到 [ws,we)。准入保证每条停机与窗口严格相交，合并段包含其中的停机，裁后必有长度。
func clipToWindow(starts, ends []int64, ws, we int64) {
	for i := range starts {
		starts[i], ends[i] = max(starts[i], ws), min(ends[i], we)
	}
}
