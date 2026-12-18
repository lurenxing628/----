package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// scanTasks 是模式 1。第一遍按输入顺序数出每条任务与同机停机严格相交（StartUs < te 且 EndUs > ts）的条数，
// 全表累计超过 MaxIntersections 立即短路、只回 LimitExceeded；计数模式到此只回 OverlappedTaskCount。
// 明细模式第一遍把条数直接记进与任务一一对应的 TaskOverlaps.HitCount，第二遍只给有命中的机台建并集段与区间树、
// 只对有命中的任务取并集重叠时长并追加按 RowID 升序的 TaskHits（追加的恰是第一遍数到的那些停机）；
// 没有命中的任务只记 HitOffset。两种子模式共用同一遍计数，重叠任务数与是否超限的口径天然一致。
func scanTasks(req wire.ProjectRequest) wire.ProjectResponse {
	byMachine := rowsByMachine(req.Downtimes, req.MachineCount)
	machines := make([]machineHits, len(byMachine))
	for m, rows := range byMachine {
		machines[m] = newMachineHits(req.Downtimes, rows)
	}
	var resp wire.ProjectResponse
	if req.NeedHitDetails {
		resp.TaskOverlaps = make([]wire.TaskDowntimeOverlapRow, len(req.Tasks))
	}
	total := 0
	for i, t := range req.Tasks {
		if !occupiesMachine(t) {
			continue
		}
		h := &machines[t.MachineIdx]
		k := h.count(t.StartUs, t.EndUs)
		if k == 0 {
			continue
		}
		total += k
		if total > int(req.MaxIntersections) {
			return wire.ProjectResponse{LimitExceeded: true}
		}
		resp.OverlappedTaskCount++
		if req.NeedHitDetails {
			h.hit = true
			resp.TaskOverlaps[i].HitCount = uint32(k)
		}
	}
	if !req.NeedHitDetails {
		return resp
	}
	for m, rows := range byMachine {
		if machines[m].hit {
			machines[m].index(req.Downtimes, rows)
		}
	}
	for i, t := range req.Tasks {
		row := &resp.TaskOverlaps[i]
		row.HitOffset = uint32(len(resp.TaskHits))
		if row.HitCount == 0 {
			continue
		}
		h := &machines[t.MachineIdx]
		row.UnionOverlapUs, _ = h.union.overlap(t.StartUs, t.EndUs)
		resp.TaskHits = h.appendHits(req.Downtimes, t.StartUs, t.EndUs, resp.TaskHits)
	}
	return resp
}

// occupiesMachine 判断任务是否在某台机上占一段时长；无机台任务与点事件不与任何停机相交。
func occupiesMachine(t wire.TaskInputRow) bool {
	return t.HasMachine && t.StartUs != t.EndUs
}

// machineHits 是一台机的停机检索结构。计数只用两张升序端点表；明细模式再由 index 给有命中的机台补上并集段与区间树。
type machineHits struct {
	starts []int64      // 停机起点升序，与 rows 同序
	ends   []int64      // 停机终点升序
	hit    bool         // 明细模式：第一遍有任务与本机停机相交
	rows   []uint32     // 明细模式：按起点升序的停机下标
	union  segments     // 明细模式：同机停机的并集段
	tree   intervalTree // 明细模式：查覆盖某一时刻的停机
}

func newMachineHits(dts []wire.DowntimeInputRow, rows []uint32) machineHits {
	h := machineHits{starts: make([]int64, len(rows)), ends: make([]int64, len(rows))}
	for i, r := range rows {
		h.starts[i], h.ends[i] = dts[r].StartUs, dts[r].EndUs
	}
	slices.Sort(h.ends)
	return h
}

// index 为明细模式补建并集段与区间树；rows 与 newMachineHits 收到的是同一组按起点升序的停机。
func (h *machineHits) index(dts []wire.DowntimeInputRow, rows []uint32) {
	h.rows = rows
	h.union = newSegments(mergeOverlapping(dts, rows))
	h.tree = newIntervalTree(dts, rows)
}

// count 用容斥数出与 [ts,te) 严格相交的停机：起点早于 te 的条数，减去终点不晚于 ts 的条数
// （终点不晚于 ts 的停机起点必早于 te，已含在前者里）。
func (h *machineHits) count(ts, te int64) int {
	return countBelow(h.starts, te) - countAtMost(h.ends, ts)
}

// appendHits 追加与 [ts,te) 相交的停机：覆盖 ts 的由区间树给出，起点落在 (ts,te) 的是 rows 的连续一段，
// 两部分不重不漏，合起来按 RowID 升序。
func (h *machineHits) appendHits(dts []wire.DowntimeInputRow, ts, te int64, hits []wire.TaskDowntimeHitRow) []wire.TaskDowntimeHitRow {
	found := append(h.tree.stab(dts, ts), h.rows[countAtMost(h.starts, ts):countBelow(h.starts, te)]...)
	slices.SortFunc(found, func(a, b uint32) int { return cmp.Compare(dts[a].RowID, dts[b].RowID) })
	for _, r := range found {
		hits = append(hits, wire.TaskDowntimeHitRow{
			DowntimeIdx:    r,
			OverlapStartUs: max(dts[r].StartUs, ts),
			OverlapEndUs:   min(dts[r].EndUs, te),
		})
	}
	return hits
}
