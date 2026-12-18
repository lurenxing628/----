package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// randomDag 是 n 个节点的随机 DAG：边只从小节点连到大节点，再按随机置换重新编号（节点号不再是拓扑序）；dur 取 0..3，bucket 让
// 一些相邻节点共桶（同桶节点工时相同）。
func randomDag(r *rng, n int) (succ [][]int, dur []int64, bucket []int) {
	perm := sample(r, n, n)
	succ = make([][]int, n)
	for a := range n {
		for b := a + 1; b < n; b++ {
			if r.below(3) == 0 {
				succ[perm[a]] = append(succ[perm[a]], perm[b])
			}
		}
	}
	for v := range succ {
		slices.Sort(succ[v])
	}
	dur, bucket = make([]int64, n), make([]int, n)
	for v := range n {
		dur[v], bucket[v] = int64(r.below(4)), v
	}
	for a := range n {
		for _, b := range succ[perm[a]] {
			if r.below(4) == 0 && bucket[perm[a]] == perm[a] {
				bucket[b], dur[b] = bucket[perm[a]], dur[perm[a]]
			}
		}
	}
	return succ, dur, bucket
}

// TestDagTopoIsLayered：拓扑序按层展开（层 = 离源点的最长边数），层内节点升序。
func TestDagTopoIsLayered(t *testing.T) {
	r := newRng(wire.SolveStageGraphReady, wire.SolveObjMinOverdue, 0)
	for trial := range 300 {
		succ, _, _ := randomDag(&r, 1+trial%9)
		g := newDag(succ)
		n := len(succ)
		layer := make([]int, n)
		for changed := true; changed; {
			changed = false
			for v := range n {
				for _, s := range succ[v] {
					if layer[s] < layer[v]+1 {
						layer[s], changed = layer[v]+1, true
					}
				}
			}
		}
		want := make([]int, n)
		for v := range want {
			want[v] = v
		}
		slices.SortFunc(want, func(a, b int) int { return cmpPair(layer[a], a, layer[b], b) })
		if !slices.Equal(g.topo, want) {
			t.Fatalf("第 %d 例：拓扑序 %v，按层展开应为 %v（后继表 %v）", trial, g.topo, want, succ)
		}
		for v := range n {
			var pred []int
			for u := range n {
				if slices.Contains(succ[u], v) {
					pred = append(pred, u)
				}
			}
			if !slices.Equal(g.pred[v], pred) {
				t.Fatalf("第 %d 例：节点 %d 的前道 %v，应为 %v", trial, v, g.pred[v], pred)
			}
		}
	}
}

func cmpPair(a1, a2, b1, b2 int) int {
	if a1 != b1 {
		return a1 - b1
	}
	return a2 - b2
}

// TestDagDescendantSums：后代权重和与逐点深搜的后代集合（汇合处只计一次、不含自身）一致。
func TestDagDescendantSums(t *testing.T) {
	r := newRng(wire.SolveStageGraphReady, wire.SolveObjMinOverdue, 1)
	for trial := range 300 {
		n := 1 + trial%70
		succ, _, _ := randomDag(&r, n)
		weight := make([]int64, n)
		for v := range weight {
			weight[v] = int64(r.below(1000))
		}
		g := newDag(succ)
		got := g.descendantSums(weight)
		for v := range n {
			seen := make([]bool, n)
			stack := slices.Clone(succ[v])
			var want int64
			for len(stack) > 0 {
				x := stack[len(stack)-1]
				stack = stack[:len(stack)-1]
				if !seen[x] {
					seen[x] = true
					want += weight[x]
					stack = append(stack, succ[x]...)
				}
			}
			if got[v] != want {
				t.Fatalf("第 %d 例：节点 %d 的后代权重和 %d，应为 %d", trial, v, got[v], want)
			}
		}
	}
}

// pathLength 是路径 path 的长度：同桶节点沿路相连时只计一次。
func pathLength(path []int, dur []int64, bucket []int) int64 {
	var total int64
	for i, v := range path {
		if i == 0 || bucket[path[i-1]] != bucket[v] {
			total += dur[v]
		}
	}
	return total
}

// TestDagLongestAgainstPathEnumeration：关键路径与下游工时和穷举全部路径的结果一致——关键路径是从源点出发的最长路径里终点拓扑序最
// 前、自终点倒读字典序最小的一条（逐步取下标小的前道），工时全为 0 时为空；下游工时是从节点出发的最长路径长。
func TestDagLongestAgainstPathEnumeration(t *testing.T) {
	r := newRng(wire.SolveStageGraphReady, wire.SolveObjMinOverdue, 2)
	for trial := range 400 {
		succ, dur, bucket := randomDag(&r, 1+trial%8)
		n := len(succ)
		g := newDag(succ)
		rank, onPath, down := g.longest(dur, bucket)
		var paths [][]int
		var walk func(path []int)
		walk = func(path []int) {
			paths = append(paths, slices.Clone(path))
			for _, s := range succ[path[len(path)-1]] {
				walk(append(path, s))
			}
		}
		for v := range n {
			walk([]int{v})
		}
		wantDown := make([]int64, n)
		var best []int
		bestLen := int64(0)
		topoAt := make([]int, n)
		for i, v := range g.topo {
			topoAt[v] = i
		}
		for _, p := range paths {
			l := pathLength(p, dur, bucket)
			wantDown[p[0]] = max(wantDown[p[0]], l)
			end := p[len(p)-1]
			if len(g.pred[p[0]]) > 0 {
				continue
			}
			switch {
			case l > bestLen:
				best, bestLen = p, l
			case l == bestLen && best != nil:
				bend := best[len(best)-1]
				if topoAt[end] < topoAt[bend] || end == bend && reversedLess(p, best) {
					best = p
				}
			}
		}
		if !slices.Equal(down, wantDown) {
			t.Fatalf("第 %d 例：下游工时 %v，应为 %v（后继 %v 工时 %v 桶 %v）", trial, down, wantDown, succ, dur, bucket)
		}
		wantRank, wantOn := make([]int64, n), make([]int64, n)
		for v := range wantRank {
			wantRank[v] = noCritRank
		}
		for i, v := range best {
			wantRank[v], wantOn[v] = int64(i), 1
		}
		if !slices.Equal(rank, wantRank) || !slices.Equal(onPath, wantOn) {
			t.Fatalf("第 %d 例：关键路径位次 %v（在路径上 %v），应为 %v（路径 %v；后继 %v 工时 %v 桶 %v）",
				trial, rank, onPath, wantRank, best, succ, dur, bucket)
		}
	}
}

// reversedLess 是两条同终点路径自终点倒读的字典序比较。
func reversedLess(a, b []int) bool {
	for i, j := len(a)-1, len(b)-1; i >= 0 && j >= 0; i, j = i-1, j-1 {
		if a[i] != b[j] {
			return a[i] < b[j]
		}
	}
	return len(a) < len(b)
}
