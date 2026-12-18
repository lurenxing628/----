package decode

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// typeEntry 是机台上一段带实际工种的占用 (起, 止, OpID, 工种)：工种缺省为 -1（见 workType）；owner 是它算作结果段所依的工序——固定
// 安排与本趟结果是它自己，范围外占用是 OpID 命中的工序（没有命中为 -1），终评时该工序已完成即为结果段。宿主的工种与归属都由 OpID
// 唯一决定，(起, 止, OpID) 相同的段彼此无从区分。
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

// spanIndex 是邻接表里 (起, 止, OpID) 小于 row 的段数，即 row 的键在表里的位置（同键段无从区分，排在它们之前即可）。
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

// insertionPenalty 是把已知工种 workType 的正长占用 [startUs, endUs) 插进机台工种邻接表的换型增量：插入点按 spanIndex 定位，左右
// 新切换之和减去原相邻切换。
func (d *decoder) insertionPenalty(machine model.ResourceID, startUs, endUs, opID, workType int64) int32 {
	entries := d.machineTypes[machine]
	k := spanIndex(entries, typeEntry{startUs: startUs, endUs: endUs, opID: opID})
	var penalty int32
	if k > 0 {
		before := entries[k-1]
		penalty += typeTransition(before.workType, workType)
		if k < len(entries) {
			penalty -= typeTransition(before.workType, entries[k].workType)
		}
	}
	if k < len(entries) {
		penalty += typeTransition(workType, entries[k].workType)
	}
	return penalty
}

// countChangeovers 统计已知工种切换次数：每台机台上的段是它工种邻接表里的全部段（范围外占用、固定安排占用与本趟正长结果），再补上
// 与已有段 (起, 止, OpID) 都不同的纯换型背景（背景不算结果段）；按 (起, 止, OpID) 排序的序列里，进入结果段的相邻已知工种切换各记
// 一次。
func (d *decoder) countChangeovers() uint32 {
	total := uint32(0)
	for m := model.ResourceID(0); d.c.IsMachine(m); m++ {
		total += d.machineChangeovers(d.machineTypes[m], d.c.ChangeoverBg(m))
	}
	return total
}

// machineChangeovers 是一台机台的切换数：邻接表与该机背景（都按 (起, 止, OpID) 有序）线性归并。早于当前段的背景只更新前邻工种、不
// 计数；结果段与前邻的已知工种切换计一次。还没有前邻时前邻工种记为未知，不构成切换。与已有段同键的背景就是那一段：工种由 OpID 唯一
// 决定，归并停在它前面、不改当前段的前邻，下一段扫过它时重赋的也是同一工种，于是无需单独跳过。
func (d *decoder) machineChangeovers(entries []typeEntry, bg []wire.SolveChangeoverBgRow) uint32 {
	count := uint32(0)
	prevType := int64(-1)
	j := 0
	for _, e := range entries {
		for ; j < len(bg) && compareSpan(e, bg[j].StartUs, bg[j].EndUs, bg[j].OpID) > 0; j++ {
			prevType = workType(bg[j].HasWorkType, bg[j].WorkTypeIdx)
		}
		if e.owner >= 0 && d.done[e.owner] && typeTransition(prevType, e.workType) == 1 {
			count++
		}
		prevType = e.workType
	}
	return count
}

// workType 是可缺的工种身份：缺省为 -1，是未知工种，不构成已知切换。
func workType(has bool, idx uint32) int64 {
	if !has {
		return -1
	}
	return int64(idx)
}
