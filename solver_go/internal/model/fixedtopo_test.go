package model

import (
	"slices"
	"testing"
)

// TestEndpointOrder：完工“更晚”按 (时刻, 工序序号) 严格更大、不看工序主键；首开“更早”按 (时刻, 工序主键) 严格更小、不看序号；
// 完全相同的端点两边都不算更优。
func TestEndpointOrder(t *testing.T) {
	base := Endpoint{At: 10, Seq: 5, OpID: 70}
	cases := []struct {
		name           string
		a              Endpoint
		later, earlier bool
	}{
		{"相同", base, false, false},
		{"时刻更晚", Endpoint{At: 11, Seq: 0, OpID: 10}, true, false},
		{"时刻更早", Endpoint{At: 9, Seq: 9, OpID: 90}, false, true},
		{"同刻序号更大主键更小", Endpoint{At: 10, Seq: 6, OpID: 60}, true, true},
		{"同刻序号更小主键更大", Endpoint{At: 10, Seq: 4, OpID: 80}, false, false},
		{"同刻同序号主键更大", Endpoint{At: 10, Seq: 5, OpID: 80}, false, false},
		{"同刻同序号主键更小", Endpoint{At: 10, Seq: 5, OpID: 60}, false, true},
	}
	for _, c := range cases {
		if got := LaterFinish(c.a, base); got != c.later {
			t.Errorf("%s：LaterFinish %v，期望 %v", c.name, got, c.later)
		}
		if got := EarlierStart(c.a, base); got != c.earlier {
			t.Errorf("%s：EarlierStart %v，期望 %v", c.name, got, c.earlier)
		}
	}
}

func topoAt(at int64, row int, g GroupRef) Endpoint { return Endpoint{At: at, Row: row, Group: g} }

// TestReachableTopTwo：随机工艺图上，每行经前道可达（不含自身）的端点里与本行异组的最优端点，与逐个枚举可达集合的参照相同；int 与
// uint32 两种邻接下标的实例逐行相同。
func TestReachableTopTwo(t *testing.T) {
	state := uint64(20261215)
	next := func(n int) int {
		state = state*6364136223846793005 + 1442695040888963407
		return int(state>>33) % n
	}
	hits := 0
	for round := 0; round < 300; round++ {
		n := 2 + next(9)
		preds := make([][]int, n)
		own := make([]MaybeEndpoint, n)
		order := make([]int, n)
		values := topoPermutation(next, n)
		for row := range n {
			order[row] = row
			for p := range row {
				if next(3) == 0 {
					preds[row] = append(preds[row], p)
				}
			}
			g := GroupRef{}
			if k := next(3); k > 0 {
				g = GroupRef{Has: true, Idx: uint32(k)}
			}
			if next(4) > 0 {
				own[row] = MaybeEndpoint{OK: true, E: Endpoint{At: int64(values[row]), Row: row, Group: g}}
			} else {
				own[row].E.Group = g
			}
		}
		got := topoReachable(t, order, preds, own, LaterFinish)
		for row := range n {
			want, found := Endpoint{}, false
			seen := make([]bool, n)
			var visit func(int)
			visit = func(v int) {
				for _, p := range preds[v] {
					if seen[p] {
						continue
					}
					seen[p] = true
					if e := own[p]; e.OK && !e.E.Group.Same(own[row].E.Group) && (!found || LaterFinish(e.E, want)) {
						want, found = e.E, true
					}
					visit(p)
				}
			}
			visit(row)
			e, ok := got[row].Other(own[row].E.Group)
			if ok != found || ok && e != want {
				t.Fatalf("第 %d 轮行 %d：得 %+v %v，参照 %+v %v", round, row, e, ok, want, found)
			}
			if found && own[row].E.Group.Has {
				hits++
			}
		}
	}
	if hits == 0 {
		t.Fatal("没有命中有组行的异组端点")
	}
}

// topoReachable 按 int 与 uint32 两种邻接下标各跑一遍 Reachable，断言两个实例结果相同后交出。
func topoReachable(t *testing.T, order []int, neighbors [][]int, own []MaybeEndpoint, better func(a, b Endpoint) bool) []TopTwo {
	t.Helper()
	narrow := make([][]uint32, len(neighbors))
	for row, list := range neighbors {
		for _, v := range list {
			narrow[row] = append(narrow[row], uint32(v))
		}
	}
	got := Reachable(order, neighbors, own, better)
	if other := Reachable(order, narrow, own, better); !slices.Equal(got, other) {
		t.Fatalf("两种邻接下标的结果不同：%+v 与 %+v", got, other)
	}
	return got
}

// topoPermutation 是 0..n-1 的一个随机排列（端点时刻互不相同，排除并列先到者胜的歧义）。
func topoPermutation(next func(int) int, n int) []int {
	out := make([]int, n)
	for i := range out {
		out[i] = i
	}
	for i := n - 1; i > 0; i-- {
		j := next(i + 1)
		out[i], out[j] = out[j], out[i]
	}
	return out
}
