package model

import (
	"cmp"
	"slices"
)

// 本文件是可移动合并外协组收缩成超节点并按名次稳定拓扑排序的唯一实现，CMD_PREFLIGHT（产能概览与 DiagnoseSkipped 的链路推进）与
// CMD_SOLVE（每卡求解前日历可达证明）共用。

// SupernodeRow 是参与收缩的一行：Row 是工序行，Rank 是它的参照名次（全帧是排列），Merge 是它收缩进的可移动合并外协组（Has 为假时
// 自成一个节点）。
type SupernodeRow struct {
	Row   int
	Rank  uint32
	Merge GroupRef
}

// Supernode 是收缩后的一个节点：Members 是成员行，按参与序列的先后；Outside 是节点外参与收缩的直接前道，按成员先后 × 宿主前道
// 顺序去重；Group 为真时是可移动合并外协组。
type Supernode struct {
	Members []int
	Outside []int
	Group   bool
}

// Supernodes 把按处置行序排好的参与行 rows 收缩成超节点，按节点名次（成员名次最小者）最小优先交出拓扑序；preds 是全帧直接前道
// 整表，不参与的前道不算；收缩后成环的节点及其下游不出现。节点 k 收集外部前道时以 k+1 作时间戳去重，一遍走完全部前道边；就绪节点
// 放在按名次的二叉小顶堆里（名次两两不同）。
func Supernodes[I int | uint32](rows []SupernodeRow, preds [][]I) []Supernode {
	nodeOf := slices.Repeat([]int{-1}, len(preds))
	var nodes []Supernode
	var rank []uint32
	groupNode := map[uint32]int{}
	for _, r := range rows {
		if r.Merge.Has {
			if k, ok := groupNode[r.Merge.Idx]; ok {
				nodeOf[r.Row] = k
				nodes[k].Members = append(nodes[k].Members, r.Row)
				rank[k] = min(rank[k], r.Rank)
				continue
			}
			groupNode[r.Merge.Idx] = len(nodes)
		}
		nodeOf[r.Row] = len(nodes)
		nodes = append(nodes, Supernode{Members: []int{r.Row}, Group: r.Merge.Has})
		rank = append(rank, r.Rank)
	}
	indegree := make([]int, len(nodes))
	dependents := make([][]int, len(nodes))
	seenNode, seenRow := make([]int, len(nodes)), make([]int, len(preds))
	for k := range nodes {
		stamp := k + 1
		for _, m := range nodes[k].Members {
			for _, p := range preds[m] {
				pk := nodeOf[p]
				if pk < 0 || pk == k {
					continue
				}
				if seenNode[pk] != stamp {
					seenNode[pk] = stamp
					indegree[k]++
					dependents[pk] = append(dependents[pk], k)
				}
				if seenRow[p] != stamp {
					seenRow[p] = stamp
					nodes[k].Outside = append(nodes[k].Outside, int(p))
				}
			}
		}
	}
	var ready []int
	before := func(a, b int) bool { return cmp.Less(rank[ready[a]], rank[ready[b]]) }
	push := func(k int) {
		i := len(ready)
		ready = append(ready, k)
		for i > 0 {
			parent := (i - 1) / 2
			if before(parent, i) {
				break
			}
			ready[parent], ready[i] = ready[i], ready[parent]
			i = parent
		}
	}
	pop := func() int {
		top, last := ready[0], len(ready)-1
		ready[0] = ready[last]
		ready = ready[:last]
		for i := 0; ; {
			child := 2*i + 1
			if child >= last {
				break
			}
			if right := child + 1; right < last && before(right, child) {
				child = right
			}
			if before(i, child) {
				break
			}
			ready[i], ready[child] = ready[child], ready[i]
			i = child
		}
		return top
	}
	for k := range nodes {
		if indegree[k] == 0 {
			push(k)
		}
	}
	order := make([]Supernode, 0, len(nodes))
	for len(ready) > 0 {
		k := pop()
		order = append(order, nodes[k])
		for _, d := range dependents[k] {
			if indegree[d]--; indegree[d] == 0 {
				push(d)
			}
		}
	}
	return order
}
