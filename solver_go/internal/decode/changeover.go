package decode

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
)

// typeEntry 是机台上一段带实际工种的占用 (起, 止, OpID, 工种)：工种缺省为 -1（见 workType）；owner 是它算作结果段所依的工序——固定
// 安排与本趟结果是它自己，范围外占用是 OpID 命中的工序，未命中和纯背景为 -1。
type typeEntry struct {
	startUs, endUs int64
	opID           int64
	workType       int64
	owner          int32
}

// compareSpan 按 (起, 止, OpID) 比较一段与给定键。
func compareSpan(a typeEntry, startUs, endUs, opID int64) int {
	return cmp.Or(cmp.Compare(a.startUs, startUs), cmp.Compare(a.endUs, endUs), cmp.Compare(a.opID, opID))
}

// recordMachine 把一段机台占用按 (起, 止, OpID) 有序插进该机台的工种邻接表。
func (d *decoder) recordMachine(machine model.ResourceID, startUs, endUs, opID, workType int64, owner int32) {
	row := typeEntry{startUs: startUs, endUs: endUs, opID: opID, workType: workType, owner: owner}
	entries := d.machineTypes[machine]
	d.machineTypes[machine] = slices.Insert(entries, spanIndex(entries, row), row)
}

// spanIndex 是邻接表里 (起, 止, OpID) 小于 row 的段数，即 row 的键在表里的位置（同键时结果在纯背景之前）。
func spanIndex(entries []typeEntry, row typeEntry) int {
	k, _ := slices.BinarySearchFunc(entries, row, func(e, r typeEntry) int { return compareSpan(e, r.startUs, r.endUs, r.opID) })
	return k
}

// typeTransition 是相邻两段的已知工种切换：任一侧工种缺省为未知（记 0），否则工种不同为 1。
func typeTransition(prevType, nextType int64) int32 {
	if prevType < 0 || nextType < 0 || prevType == nextType {
		return 0
	}
	return 1
}

func (d *decoder) injectChangeoverBg() {
	for m := model.ResourceID(0); d.c.IsMachine(m); m++ {
		for _, bg := range d.c.ChangeoverBg(m) {
			d.recordMachine(m, bg.StartUs, bg.EndUs, bg.OpID, workType(bg.HasWorkType, bg.WorkTypeIdx), -1)
		}
	}
}

// insertionPenalty 只计算进入结果段的切换差。暂停历史的归属工序排入后，右邻即使没移动也会开始计费。
func (d *decoder) insertionPenalty(machine model.ResourceID, startUs, endUs, opID, workType int64) (penalty, pendingRightOwner int32) {
	entries := d.machineTypes[machine]
	k := spanIndex(entries, typeEntry{startUs: startUs, endUs: endUs, opID: opID})
	prev := int64(-1)
	if k > 0 {
		prev = entries[k-1].workType
	}
	penalty = typeTransition(prev, workType)
	if k < len(entries) && entries[k].owner >= 0 {
		r := entries[k]
		if !d.done[r.owner] {
			return penalty, r.owner
		}
		penalty += typeTransition(workType, r.workType) - typeTransition(prev, r.workType)
	}
	return penalty, -1
}

func (d *decoder) countChangeovers() uint32 {
	var total uint32
	for m := model.ResourceID(0); d.c.IsMachine(m); m++ {
		prev := int64(-1)
		for _, e := range d.machineTypes[m] {
			if e.owner >= 0 && d.done[e.owner] {
				total += uint32(typeTransition(prev, e.workType))
			}
			prev = e.workType
		}
	}
	return total
}

// workType 是可缺的工种身份：缺省为 -1，是未知工种，不构成已知切换。
func workType(has bool, idx uint32) int64 {
	if !has {
		return -1
	}
	return int64(idx)
}
