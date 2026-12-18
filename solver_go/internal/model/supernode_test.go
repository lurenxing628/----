package model

import (
	"fmt"
	"slices"
	"strings"
	"testing"
)

// supernodesBoth 同时跑 Supernodes 的 int 与 uint32 两个实例，断言结论相同后交出。
func supernodesBoth(t *testing.T, rows []SupernodeRow, preds [][]int) []Supernode {
	t.Helper()
	wide := make([][]uint32, len(preds))
	for i, ps := range preds {
		for _, p := range ps {
			wide[i] = append(wide[i], uint32(p))
		}
	}
	got, again := Supernodes(rows, preds), Supernodes(rows, wide)
	if !slices.EqualFunc(got, again, supernodeEqual) {
		t.Fatalf("int 实例 %+v 与 uint32 实例 %+v 不同", got, again)
	}
	return got
}

func supernodeEqual(a, b Supernode) bool {
	return slices.Equal(a.Members, b.Members) && slices.Equal(a.Outside, b.Outside) && a.Group == b.Group
}

// supernodeFormat 是超节点序的可读快照：每个节点写成员与外部前道，组节点前缀“组”。
func supernodeFormat(nodes []Supernode) string {
	var parts []string
	for _, nd := range nodes {
		s := fmt.Sprint(nd.Members)
		if nd.Group {
			s = "组" + s
		}
		if len(nd.Outside) > 0 {
			s += fmt.Sprint("←", nd.Outside)
		}
		parts = append(parts, s)
	}
	return strings.Join(parts, " ")
}

// TestSupernodesGolden：参与序列（处置行序）与行号不同；不参与的前道（行 4）不算；组成员按参与先后、组内前道不算、外部前道按成员先后
// × 宿主序去重；同时就绪时名次小的先出（行 0 先于参与序列更靠前的行 2）；Has 为假的行即使组号相同也不收缩；收缩成环的节点及其下游
// 不出现。
func TestSupernodesGolden(t *testing.T) {
	merge := func(g uint32) GroupRef { return GroupRef{Has: true, Idx: g} }
	preds := [][]int{0: nil, 1: {4, 0}, 2: nil, 3: {1, 2, 0, 5}, 4: nil, 5: {2}, 6: {5, 3}}
	rows := []SupernodeRow{
		{Row: 2, Rank: 5}, {Row: 0, Rank: 4}, {Row: 5, Rank: 6, Merge: merge(7)}, {Row: 1, Rank: 1},
		{Row: 3, Rank: 0, Merge: merge(7)}, {Row: 6, Rank: 2, Merge: GroupRef{Idx: 7}},
	}
	cases := []struct {
		name  string
		rows  []SupernodeRow
		preds [][]int
		want  string
	}{
		{"收缩与名次", rows, preds, "[0] [1]←[0] [2] 组[5 3]←[2 1 0] [6]←[5 3]"},
		{"不收缩", slices.Concat(rows[:2], []SupernodeRow{{Row: 5, Rank: 6}}, rows[3:4], []SupernodeRow{{Row: 3, Rank: 0}}, rows[5:]),
			preds, "[0] [1]←[0] [2] [5]←[2] [3]←[1 2 0 5] [6]←[5 3]"},
		{"收缩成环", []SupernodeRow{{Row: 0, Rank: 3, Merge: merge(1)}, {Row: 1, Rank: 0}, {Row: 2, Rank: 1, Merge: merge(1)},
			{Row: 3, Rank: 2}, {Row: 4, Rank: 4}}, [][]int{nil, {0}, {1}, {2}, nil}, "[4]"},
		{"空", nil, [][]int{nil, nil}, ""},
	}
	for _, c := range cases {
		if got := supernodeFormat(supernodesBoth(t, c.rows, c.preds)); got != c.want {
			t.Errorf("%s：得 %q，期望 %q", c.name, got, c.want)
		}
	}
}

// supernodeReference 按定义逐步构造超节点：参与行按先后，可移动行按组首次出现聚成一个节点，其余每行一个节点；每轮在外部前道节点都
// 已交出的节点里线性挑名次最小者。第二个返回值是过程中同时就绪的最多节点数。
func supernodeReference(rows []SupernodeRow, preds [][]int) ([]Supernode, int) {
	var nodes []Supernode
	var keys []GroupRef
	var rank []uint32
	nodeOf := map[int]int{}
	for _, r := range rows {
		k := slices.IndexFunc(keys, r.Merge.Same)
		if k < 0 {
			k = len(nodes)
			nodes, keys, rank = append(nodes, Supernode{Group: r.Merge.Has}), append(keys, r.Merge), append(rank, r.Rank)
		}
		nodes[k].Members = append(nodes[k].Members, r.Row)
		rank[k] = min(rank[k], r.Rank)
		nodeOf[r.Row] = k
	}
	predNodes := make([][]int, len(nodes))
	for k := range nodes {
		for _, m := range nodes[k].Members {
			for _, p := range preds[m] {
				pk, ok := nodeOf[p]
				if !ok || pk == k {
					continue
				}
				if !slices.Contains(predNodes[k], pk) {
					predNodes[k] = append(predNodes[k], pk)
				}
				if !slices.Contains(nodes[k].Outside, p) {
					nodes[k].Outside = append(nodes[k].Outside, p)
				}
			}
		}
	}
	done := make([]bool, len(nodes))
	var order []Supernode
	widest := 0
	for {
		best, ready := -1, 0
		for k := range nodes {
			if done[k] || slices.ContainsFunc(predNodes[k], func(pk int) bool { return !done[pk] }) {
				continue
			}
			ready++
			if best < 0 || rank[k] < rank[best] {
				best = k
			}
		}
		widest = max(widest, ready)
		if best < 0 {
			return order, widest
		}
		done[best] = true
		order = append(order, nodes[best])
	}
}

// TestSupernodesReference：随机工艺图、随机参与子集与参与先后、随机合并外协组上，超节点与拓扑序同逐步线性参照一致（int、uint32
// 两个实例）；覆盖多成员组、不参与的前道、收缩成环与多个节点同时就绪。
func TestSupernodesReference(t *testing.T) {
	next := boundNext(20261216)
	merged, skipped, cycles, wide := 0, 0, 0, 0
	for round := 0; round < 500; round++ {
		n := 1 + next(20)
		ranks := boundRand(next, n)
		preds := make([][]int, n)
		for row := range n {
			for _, p := range boundRand(next, n) {
				if p < row && next(4) == 0 {
					preds[row] = append(preds[row], p)
				}
			}
		}
		var rows []SupernodeRow
		for _, row := range boundRand(next, n) {
			if next(6) > 0 {
				rows = append(rows, SupernodeRow{Row: row, Rank: uint32(ranks[row]), Merge: GroupRef{Has: next(3) == 0, Idx: uint32(next(3))}})
			}
		}
		got := supernodesBoth(t, rows, preds)
		want, widest := supernodeReference(rows, preds)
		if !slices.EqualFunc(got, want, supernodeEqual) {
			t.Fatalf("第 %d 轮：得 %s，参照 %s", round, supernodeFormat(got), supernodeFormat(want))
		}
		total := 0
		for _, nd := range want {
			total += len(nd.Members)
			if nd.Group && len(nd.Members) > 1 {
				merged++
			}
		}
		if total < len(rows) {
			cycles++
		}
		if widest >= 4 {
			wide++
		}
		if len(rows) < n {
			skipped++
		}
	}
	if merged == 0 || skipped == 0 || cycles == 0 || wide == 0 {
		t.Fatalf("随机样本覆盖不足：多成员组 %d、不参与行 %d、收缩成环 %d、同时就绪≥4 %d", merged, skipped, cycles, wide)
	}
}
