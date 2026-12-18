package project

import (
	"cmp"
	"math"
	"slices"
	"testing"
	"time"

	"aps/solver_go/internal/wire"
)

// bitLen 是 ⌊log2 n⌋+1（n > 0）。
func bitLen(n int) int {
	l := 0
	for ; n > 0; n >>= 1 {
		l++
	}
	return l
}

// checkTree 核对区间树的结构保证并返回树深：每个节点非空且挂的停机都覆盖中心；左子树停机终点不晚于祖先中心、
// 右子树停机起点晚于祖先中心；节点内 byStart 按起点升序、byEnd 按终点降序且是同一批停机；
// 每条停机恰好挂在一个节点上；树深不超过 ⌊log2 D⌋+1。
func checkTree(t *testing.T, dts []wire.DowntimeInputRow, rows []uint32, tr intervalTree) int {
	t.Helper()
	if len(rows) == 0 {
		if len(tr.nodes) != 0 || tr.root != -1 {
			t.Fatalf("无停机却建出 %d 个节点、根下标 %d", len(tr.nodes), tr.root)
		}
		return 0
	}
	seen := make([]int, len(dts))
	var walk func(id int, endAtMost, startAbove int64) int
	walk = func(id int, endAtMost, startAbove int64) int {
		n := tr.nodes[id]
		if n.lo >= n.hi {
			t.Fatalf("节点 %d 没有挂任何停机", id)
		}
		byStart, byEnd := tr.byStart[n.lo:n.hi], tr.byEnd[n.lo:n.hi]
		for _, r := range byStart {
			d := dts[r]
			if !(d.StartUs <= n.center && n.center < d.EndUs) {
				t.Fatalf("节点 %d 中心 %d 不在停机 %d [%d,%d) 内", id, n.center, r, d.StartUs, d.EndUs)
			}
			if d.EndUs > endAtMost || d.StartUs <= startAbove {
				t.Fatalf("停机 %d [%d,%d) 越出所在子树的范围 (%d, %d]", r, d.StartUs, d.EndUs, startAbove, endAtMost)
			}
			seen[r]++
		}
		if !slices.IsSortedFunc(byStart, func(a, b uint32) int { return cmp.Compare(dts[a].StartUs, dts[b].StartUs) }) ||
			!slices.IsSortedFunc(byEnd, func(a, b uint32) int { return cmp.Compare(dts[b].EndUs, dts[a].EndUs) }) {
			t.Fatalf("节点 %d 的起点表没有按起点升序或终点表没有按终点降序", id)
		}
		a, b := slices.Clone(byStart), slices.Clone(byEnd)
		slices.Sort(a)
		slices.Sort(b)
		if !slices.Equal(a, b) {
			t.Fatalf("节点 %d 的起点表与终点表不是同一批停机", id)
		}
		depth := 1
		if n.left >= 0 {
			depth = max(depth, 1+walk(n.left, min(endAtMost, n.center), startAbove))
		}
		if n.right >= 0 {
			depth = max(depth, 1+walk(n.right, endAtMost, max(startAbove, n.center)))
		}
		return depth
	}
	depth := walk(tr.root, math.MaxInt64, math.MinInt64)
	want := make([]int, len(dts))
	for _, r := range rows {
		want[r]++
	}
	if !slices.Equal(seen, want) {
		t.Fatalf("有停机在树里漏挂或重复挂")
	}
	if depth > bitLen(len(rows)) {
		t.Fatalf("%d 条停机建出深 %d 的树，超过 %d", len(rows), depth, bitLen(len(rows)))
	}
	return depth
}

// boundedWorkBudget 是 [TestIntervalTreeBoundedWork] 明细查询的耗时上限。
const boundedWorkBudget = 400 * time.Millisecond

// TestIntervalTreeBoundedWork：单机 1 条全跨度长停机 + 49,999 条短停机，50,000 条任务各落在两条短停机之间的空档里、
// 只命中长停机；停机条数、任务条数与全表命中都恰为生产读取上限 50,000。结构保证让每次查询只走一条深度不超过
// ⌊log2 D⌋+1 的根到叶路径、每个节点遇到第一条不覆盖查询点的停机就停，明细查询远在 boundedWorkBudget 之内；
// 逐任务比较全部同机停机要做 25 亿次比较，必然超出预算。
func TestIntervalTreeBoundedWork(t *testing.T) {
	const shorts, tasks = 49_999, 50_000
	dts := []wire.DowntimeInputRow{downtime(0, 0, (shorts+1)*1000, 0)}
	for i := int64(0); i < shorts; i++ {
		dts = append(dts, downtime(0, i*1000, i*1000+500, i+1))
	}
	var ts []wire.TaskInputRow
	for j := int64(0); j < tasks; j++ {
		start := j*1000 + 600
		ts = append(ts, task(0, start, start+100))
	}

	req := scanRequest(1, true, tasks, dts, ts)
	started := time.Now()
	resp, _, ok := Run(req)
	elapsed := time.Since(started)
	if !ok || resp.LimitExceeded || resp.OverlappedTaskCount != tasks || len(resp.TaskOverlaps) != tasks || len(resp.TaskHits) != tasks {
		t.Fatalf("明细结果规模不对: ok=%t limit=%t overlapped=%d overlaps=%d hits=%d", ok, resp.LimitExceeded, resp.OverlappedTaskCount, len(resp.TaskOverlaps), len(resp.TaskHits))
	}
	for j, o := range resp.TaskOverlaps {
		want := wire.TaskDowntimeOverlapRow{UnionOverlapUs: 100, HitOffset: uint32(j), HitCount: 1}
		if o != want {
			t.Fatalf("任务 %d 的重叠行为 (%d,%d,%d)", j, o.UnionOverlapUs, o.HitOffset, o.HitCount)
		}
		start := ts[j].StartUs
		if long := (wire.TaskDowntimeHitRow{DowntimeIdx: 0, OverlapStartUs: start, OverlapEndUs: start + 100}); resp.TaskHits[j] != long {
			t.Fatalf("任务 %d 的命中不是只有全跨度长停机", j)
		}
	}
	if elapsed > boundedWorkBudget {
		t.Fatalf("%d 条停机、%d 条任务的明细查询耗时 %v，超过预算 %v", len(dts), tasks, elapsed, boundedWorkBudget)
	}
	t.Logf("明细查询耗时 %v（预算 %v）", elapsed, boundedWorkBudget)

	counted, _, ok := Run(scanRequest(1, false, tasks, dts, ts))
	if !ok || counted.LimitExceeded || counted.OverlappedTaskCount != tasks || len(counted.TaskOverlaps) != 0 || len(counted.TaskHits) != 0 {
		t.Fatalf("计数模式: ok=%t limit=%t overlapped=%d overlaps=%d hits=%d", ok, counted.LimitExceeded, counted.OverlappedTaskCount, len(counted.TaskOverlaps), len(counted.TaskHits))
	}

	rows := rowsByMachine(dts, 1)[0]
	tree := newIntervalTree(dts, rows)
	checkTree(t, dts, rows, tree)
	root := tree.nodes[tree.root]
	if !slices.Contains(tree.byStart[root.lo:root.hi], 0) {
		t.Fatalf("全跨度长停机应挂在根节点")
	}
}
