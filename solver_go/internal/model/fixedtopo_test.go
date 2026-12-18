package model

import (
	"slices"
	"testing"
)

// TestGroupRefSame：同组当且仅当两边都有组且组号相同；无组与任何一方（含同样无组、组号同为 0）都异组。
func TestGroupRefSame(t *testing.T) {
	g3, g4 := GroupRef{Has: true, Idx: 3}, GroupRef{Has: true, Idx: 4}
	none, none3 := GroupRef{}, GroupRef{Idx: 3}
	cases := []struct {
		a, b GroupRef
		want bool
	}{
		{g3, g3, true},
		{g3, g4, false},
		{g3, none, false},
		{none, g3, false},
		{none, none, false},
		{none3, g3, false},
		{GroupRef{Has: true}, GroupRef{Has: true}, true},
	}
	for _, c := range cases {
		if got := c.a.Same(c.b); got != c.want {
			t.Errorf("%+v 与 %+v 同组 %v，期望 %v", c.a, c.b, got, c.want)
		}
	}
}

// TestEndpointOrder：完工“更晚”按 (时刻, 工序序号) 严格更大、不看名次；首开“更早”按 (时刻, 工序序号, 名次) 严格更小；完全相同的
// 端点两边都不算更优。
func TestEndpointOrder(t *testing.T) {
	base := Endpoint{At: 10, Seq: 5, Rank: 7}
	cases := []struct {
		name           string
		a              Endpoint
		later, earlier bool
	}{
		{"相同", base, false, false},
		{"时刻更晚", Endpoint{At: 11, Seq: 0, Rank: 0}, true, false},
		{"时刻更早", Endpoint{At: 9, Seq: 9, Rank: 9}, false, true},
		{"同刻序号更大", Endpoint{At: 10, Seq: 6, Rank: 0}, true, false},
		{"同刻序号更小", Endpoint{At: 10, Seq: 4, Rank: 9}, false, true},
		{"同刻同序号名次更大", Endpoint{At: 10, Seq: 5, Rank: 8}, false, false},
		{"同刻同序号名次更小", Endpoint{At: 10, Seq: 5, Rank: 6}, false, true},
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

// topoExpectOther 断言两槽 t 对组 g 交出的异组最优端点。
func topoExpectOther(t *testing.T, step string, tt TopTwo, g GroupRef, want Endpoint, wantOK bool) {
	t.Helper()
	got, ok := tt.Other(g)
	if ok != wantOK || ok && got != want {
		t.Errorf("%s：对组 %+v 得 %+v %v，期望 %+v %v", step, g, got, ok, want, wantOK)
	}
}

// TestTopTwoAdd 逐步并入端点（LaterFinish 口径），每步用 Other 观察两槽：同组只换更优者；更优的有组端点把原最优挤到第二槽，更优的
// 无组端点独占；最优无组时不留第二槽；异组次优按更优替换，同分先到者胜。
func TestTopTwoAdd(t *testing.T) {
	g1, g2, g3 := GroupRef{Has: true, Idx: 1}, GroupRef{Has: true, Idx: 2}, GroupRef{Has: true, Idx: 3}
	none := GroupRef{}
	var tt TopTwo
	topoExpectOther(t, "空两槽", tt, none, Endpoint{}, false)
	topoExpectOther(t, "空两槽", tt, g1, Endpoint{}, false)

	a := topoAt(10, 0, g1)
	tt = tt.Add(a, LaterFinish)
	topoExpectOther(t, "并入首个有组端点", tt, g1, Endpoint{}, false)
	topoExpectOther(t, "并入首个有组端点", tt, g2, a, true)

	tt = tt.Add(topoAt(8, 1, g1), LaterFinish)
	topoExpectOther(t, "同组更差不换", tt, none, a, true)
	a2 := topoAt(12, 2, g1)
	tt = tt.Add(a2, LaterFinish)
	topoExpectOther(t, "同组更优替换", tt, none, a2, true)
	topoExpectOther(t, "同组更优替换后仍无异组", tt, g1, Endpoint{}, false)

	b := topoAt(9, 3, g2)
	tt = tt.Add(b, LaterFinish)
	topoExpectOther(t, "异组更差进第二槽", tt, g1, b, true)
	topoExpectOther(t, "异组更差进第二槽", tt, g2, a2, true)

	tt = tt.Add(topoAt(7, 4, g3), LaterFinish)
	topoExpectOther(t, "第三组比第二槽更差不换", tt, g1, b, true)
	tt = tt.Add(topoAt(9, 5, g3), LaterFinish)
	topoExpectOther(t, "第三组与第二槽同分先到者胜", tt, g1, b, true)
	c := topoAt(11, 6, g3)
	tt = tt.Add(c, LaterFinish)
	topoExpectOther(t, "第三组比第二槽更优替换", tt, g1, c, true)

	d := topoAt(13, 7, g2)
	tt = tt.Add(d, LaterFinish)
	topoExpectOther(t, "更优有组端点挤下原最优", tt, g2, a2, true)
	topoExpectOther(t, "更优有组端点挤下原最优", tt, g1, d, true)

	free := topoAt(20, 8, none)
	tt = tt.Add(free, LaterFinish)
	topoExpectOther(t, "更优无组端点独占", tt, g2, free, true)
	topoExpectOther(t, "更优无组端点独占", tt, none, free, true)
	tt = tt.Add(topoAt(5, 9, g1), LaterFinish)
	topoExpectOther(t, "最优无组时不留第二槽", tt, g1, free, true)

	var first TopTwo
	first = first.Add(topoAt(4, 0, g1), EarlierStart).Add(topoAt(6, 1, g2), EarlierStart)
	topoExpectOther(t, "首开口径下更晚的异组进第二槽", first, g1, topoAt(6, 1, g2), true)
}

// TestReachableThroughAndStrict：沿逆拓扑序经直接后道传首开（EarlierStart）。行 0 → 行 1 → 行 2 → 行 3，行 2、行 3 同属组 5：
// 每行只汇总可达的其他行、不含自身（行 0 自己最早却看不到自己）；没有自身端点的行 1 照样把下游端点传上去；同组的后道对组内行不算。
// 行 1 换成组 6 的端点后，它在行 0 的两槽里是组 5 之外的次优。两种邻接下标的实例结果相同。
func TestReachableThroughAndStrict(t *testing.T) {
	g5 := GroupRef{Has: true, Idx: 5}
	succs := [][]int{{1}, {2}, {3}, nil}
	reverse := []int{3, 2, 1, 0}
	own := []MaybeEndpoint{
		{OK: true, E: topoAt(1, 0, GroupRef{})},
		{},
		{OK: true, E: topoAt(30, 2, g5)},
		{OK: true, E: topoAt(20, 3, g5)},
	}
	got := topoReachable(t, reverse, succs, own, EarlierStart)
	topoExpectOther(t, "末行没有后道", got[3], GroupRef{}, Endpoint{}, false)
	topoExpectOther(t, "同组后道不算", got[2], g5, Endpoint{}, false)
	topoExpectOther(t, "无组看得到同组后道", got[2], GroupRef{}, own[3].E, true)
	topoExpectOther(t, "穿过无端点的行", got[1], GroupRef{}, own[3].E, true)
	topoExpectOther(t, "穿过无端点的行且同组时无异组", got[1], g5, Endpoint{}, false)
	topoExpectOther(t, "不含自身端点", got[0], GroupRef{}, own[3].E, true)

	own[1] = MaybeEndpoint{OK: true, E: topoAt(25, 1, GroupRef{Has: true, Idx: 6})}
	got = topoReachable(t, reverse, succs, own, EarlierStart)
	topoExpectOther(t, "组 5 的行看到异组更晚的行 1", got[0], g5, own[1].E, true)
	topoExpectOther(t, "组 6 的行看到最早的行 3", got[0], GroupRef{Has: true, Idx: 6}, own[3].E, true)
}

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
