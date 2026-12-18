package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// intervalTree 是一台机停机的静态中点区间树，回答“哪些停机覆盖时刻 x”（StartUs <= x < EndUs）。
//
// 不变量: 由 [TestIntervalTreeBoundedWork] 核对——每个节点以子集按起点居中那条停机的起点为中心，节点上挂的停机都覆盖中心；
// 终点不晚于中心的进左子树，起点晚于中心的进右子树；两侧子集都不超过父集合的一半，树深不超过 ⌊log2 D⌋+1。
// 节点内 byStart 按起点升序、byEnd 按终点降序，于是一次查询只走一条根到叶的路径，每个节点顺序取出覆盖 x 的停机、
// 遇到第一条不覆盖的就停，查询工作量为 O(log D + 命中数)，全跨度长停机也不会拖成线性扫描。
type intervalTree struct {
	root    int // 根节点下标；没有停机时为 -1
	nodes   []treeNode
	byStart []uint32 // 各节点挂的停机下标，节点内按起点升序
	byEnd   []uint32 // 同一批停机，节点内按终点降序
}

// treeNode 的停机在 byStart、byEnd 中占同一段下标 [lo,hi)；left、right 是子节点下标，-1 表示没有。
type treeNode struct {
	center      int64
	lo, hi      int
	left, right int
}

// newIntervalTree 用按起点升序的 rows 建树。
func newIntervalTree(dts []wire.DowntimeInputRow, rows []uint32) intervalTree {
	var t intervalTree
	t.root = t.add(dts, rows)
	return t
}

// add 把按起点升序的 rows 建成子树，返回子树根的下标；rows 为空返回 -1。
// 居中那条停机必挂在本节点，所以两侧子集严格变小。
func (t *intervalTree) add(dts []wire.DowntimeInputRow, rows []uint32) int {
	if len(rows) == 0 {
		return -1
	}
	mid := len(rows) / 2
	center := dts[rows[mid]].StartUs
	lo := len(t.byStart)
	var left, right []uint32
	for _, r := range rows[:mid] { // 起点不晚于中心：终点也不晚于中心的整条在中心左侧
		if dts[r].EndUs <= center {
			left = append(left, r)
		} else {
			t.byStart = append(t.byStart, r)
		}
	}
	t.byStart = append(t.byStart, rows[mid])
	for _, r := range rows[mid+1:] { // 起点不早于中心：起点晚于中心的整条在中心右侧
		if dts[r].StartUs > center {
			right = append(right, r)
		} else {
			t.byStart = append(t.byStart, r)
		}
	}
	hi := len(t.byStart)
	t.byEnd = append(t.byEnd, t.byStart[lo:hi]...)
	slices.SortFunc(t.byEnd[lo:hi], func(a, b uint32) int { return cmp.Compare(dts[b].EndUs, dts[a].EndUs) })
	id := len(t.nodes)
	t.nodes = append(t.nodes, treeNode{center: center, lo: lo, hi: hi})
	leftID := t.add(dts, left)
	rightID := t.add(dts, right)
	t.nodes[id].left, t.nodes[id].right = leftID, rightID
	return id
}

// stab 返回覆盖时刻 x 的停机下标。路径上每个节点从端点表头顺序取，遇到第一条不覆盖 x 的就停，
// 每层至多多看 1 条停机。
func (t intervalTree) stab(dts []wire.DowntimeInputRow, x int64) []uint32 {
	var out []uint32
	for id := t.root; id >= 0; {
		n := t.nodes[id]
		switch cmp.Compare(x, n.center) {
		case 0: // 本节点停机全部覆盖中心；左子树都在 x 之前结束，右子树都在 x 之后开始
			return append(out, t.byStart[n.lo:n.hi]...)
		case -1: // 本节点停机终点都晚于中心，覆盖 x 当且仅当起点不晚于 x；起点升序，之后的起点更晚
			for _, r := range t.byStart[n.lo:n.hi] {
				if dts[r].StartUs > x {
					break
				}
				out = append(out, r)
			}
			id = n.left
		default: // 本节点停机起点都不晚于中心，覆盖 x 当且仅当终点晚于 x；终点降序，之后的终点更早
			for _, r := range t.byEnd[n.lo:n.hi] {
				if dts[r].EndUs <= x {
					break
				}
				out = append(out, r)
			}
			id = n.right
		}
	}
	return out
}
