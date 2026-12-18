package search

import (
	"math/bits"
	"slices"
)

// dag 是 GraphReady 特征用的一张有向无环图：节点 0..n−1，succ 是后继表，pred 由它反转（节点升序），topo 是 Kahn 逐层展开的拓扑序
// （层内节点升序）。
type dag struct {
	succ, pred [][]int
	topo       []int
}

// newDag 由后继表 succ 建图。
func newDag(succ [][]int) dag {
	n := len(succ)
	g := dag{succ: succ, pred: make([][]int, n)}
	for v, ss := range succ {
		for _, s := range ss {
			g.pred[s] = append(g.pred[s], v)
		}
	}
	indeg := make([]int, n)
	var layer []int
	for v := range n {
		indeg[v] = len(g.pred[v])
		if indeg[v] == 0 {
			layer = append(layer, v)
		}
	}
	for len(layer) > 0 {
		g.topo = append(g.topo, layer...)
		var next []int
		for _, v := range layer {
			for _, s := range g.succ[v] {
				indeg[s]--
				if indeg[s] == 0 {
					next = append(next, s)
				}
			}
		}
		slices.Sort(next)
		layer = next
	}
	return g
}

// descendantSums 是每个节点全部后代（不含自身，汇合处按集合只计一次）的权重和：图特征的后继数与可达工作桶工时之和都是它。位集按弱
// 连通分量分别开，一个分量只占自身规模平方的位。
func (g *dag) descendantSums(weight []int64) []int64 {
	n := len(g.succ)
	root := make([]int, n)
	for v := range root {
		root[v] = v
	}
	find := func(v int) int {
		for root[v] != v {
			v = root[v]
		}
		return v
	}
	for v, ss := range g.succ {
		for _, s := range ss {
			a, b := find(v), find(s)
			root[max(a, b)] = min(a, b)
		}
	}
	local := make([]int, n)
	members := make([][]int, n)
	for _, v := range g.topo {
		r := find(v)
		local[v] = len(members[r])
		members[r] = append(members[r], v)
	}
	out := make([]int64, n)
	for _, nodes := range members {
		words := (len(nodes) + 63) / 64
		sets := make([]uint64, len(nodes)*words)
		for i := len(nodes) - 1; i >= 0; i-- {
			v := nodes[i]
			row := sets[i*words : (i+1)*words]
			for _, s := range g.succ[v] {
				j := local[s]
				row[j/64] |= 1 << (j % 64)
				for w, x := range sets[j*words : (j+1)*words] {
					row[w] |= x
				}
			}
			var sum int64
			for w, x := range row {
				for ; x != 0; x &= x - 1 {
					sum += weight[nodes[w*64+bits.TrailingZeros64(x)]]
				}
			}
			out[v] = sum
		}
	}
	return out
}

// noCritRank 是不在关键路径上的工序的关键路径位次，大于路径上的任何位次。
const noCritRank = 1_000_000_000

// longest 是关键路径与各节点的下游工时：路径长是沿路工时之和，同一工作桶（合并外协组）的成员沿路相连时组工时只计一次。关键路径是
// 最长路径：平局取拓扑序在先的终点、节点小的前道，全部工时为 0 时为空。rank 是关键路径上的位次（从 0 起，不在路径上为
// noCritRank），onPath 在路径上为 1、否则为 0；down 是从节点出发的最长路径长。
func (g *dag) longest(dur []int64, bucket []int) (rank, onPath, down []int64) {
	n := len(dur)
	dist := make([]int64, n)
	parent := make([]int, n)
	end, endDist := -1, int64(0)
	for _, v := range g.topo {
		best, from := int64(-1), -1
		for _, p := range g.pred[v] {
			if c := dist[p] + joinGain(dur, bucket, v, p); c > best {
				best, from = c, p
			}
		}
		dist[v], parent[v] = max(best, dur[v]), from
		if dist[v] > endDist {
			end, endDist = v, dist[v]
		}
	}
	var path []int
	for v := end; v >= 0; v = parent[v] {
		path = append(path, v)
	}
	slices.Reverse(path)
	rank, onPath = make([]int64, n), make([]int64, n)
	for v := range rank {
		rank[v] = noCritRank
	}
	for i, v := range path {
		rank[v], onPath[v] = int64(i), 1
	}
	down = make([]int64, n)
	for i := len(g.topo) - 1; i >= 0; i-- {
		v := g.topo[i]
		d := dur[v]
		for _, s := range g.succ[v] {
			d = max(d, down[s]+joinGain(dur, bucket, v, s))
		}
		down[v] = d
	}
	return rank, onPath, down
}

// joinGain 是把节点 v 接到同路邻点 u 上新增的工时：与 u 同一工作桶时组工时已经计过，为 0（同组成员沿路相连时只计一次）。
func joinGain(dur []int64, bucket []int, v, u int) int64 {
	if bucket[v] == bucket[u] {
		return 0
	}
	return dur[v]
}
