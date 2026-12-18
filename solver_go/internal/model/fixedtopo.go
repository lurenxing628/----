package model

import "cmp"

// 本文件是固定端点沿工艺图可达传播的唯一实现，CMD_PREFLIGHT（保留种子的前道完工下界、固定前后道）与 CMD_SOLVE（每卡固定时窗、A 卡
// 原安排复核、发布复核的固定后继）共用。

// GroupRef 是可缺的合并外协组身份：两道工序同组当且仅当都有组且组号相同；无组的工序与任何工序都异组。
type GroupRef struct {
	Has bool
	Idx uint32
}

// Same 报告 g 与 o 同组。
func (g GroupRef) Same(o GroupRef) bool { return g.Has && o.Has && g.Idx == o.Idx }

// Endpoint 是沿工艺图传播的一个固定端点：时刻、所在行与该行的工序序号、名次、组。
type Endpoint struct {
	At    int64
	Seq   int64
	Rank  uint32
	Row   int
	Group GroupRef
}

// LaterFinish 是前道完工的“更晚”：(时刻, 工序序号) 严格更大。
func LaterFinish(a, b Endpoint) bool {
	return cmp.Or(cmp.Compare(a.At, b.At), cmp.Compare(a.Seq, b.Seq)) == 1
}

// EarlierStart 是后道首开的“更早”：(时刻, 工序序号, 名次) 严格更小。
func EarlierStart(a, b Endpoint) bool {
	return cmp.Or(cmp.Compare(a.At, b.At), cmp.Compare(a.Seq, b.Seq), cmp.Compare(a.Rank, b.Rank)) == -1
}

// MaybeEndpoint 是一行可缺的自身端点。
type MaybeEndpoint struct {
	OK bool
	E  Endpoint
}

// TopTwo 是按组保留的最优两个端点：e[0] 最优；e[1] 是与 e[0] 异组的最优，只在 e[0] 有组时保留（所以 n 为 2 时 e[0] 必有组）。
// 同分时先到者胜。
type TopTwo struct {
	n int
	e [2]Endpoint
}

// Add 把候选 c 按 better 并入两槽。
func (t TopTwo) Add(c Endpoint, better func(a, b Endpoint) bool) TopTwo {
	switch {
	case t.n == 0:
		return TopTwo{n: 1, e: [2]Endpoint{c}}
	case t.e[0].Group.Same(c.Group):
		if better(c, t.e[0]) {
			t.e[0] = c
		}
		return t
	case better(c, t.e[0]):
		if !c.Group.Has {
			return TopTwo{n: 1, e: [2]Endpoint{c}}
		}
		return TopTwo{n: 2, e: [2]Endpoint{c, t.e[0]}}
	case !t.e[0].Group.Has:
		return t
	case t.n == 1 || better(c, t.e[1]):
		t.e[1], t.n = c, 2
	}
	return t
}

// Other 是与组 g 异组的最优端点；没有时第二个返回值为假。
func (t TopTwo) Other(g GroupRef) (Endpoint, bool) {
	if t.e[0].Group.Same(g) {
		return t.e[1], t.n == 2
	}
	return t.e[0], t.n > 0
}

// Reachable 沿 order（neighbors 方向的拓扑序）走一遍：每行汇总经 neighbors 可达（可穿过没有自身端点的行）的全部端点，不含自身；
// 向下游传递时并入自身端点 own。沿直接前道传完工用 LaterFinish，沿直接后道（逆拓扑序）传首开用 EarlierStart。邻接下标按各命令
// 准入后的原样类型传入（CMD_PREFLIGHT 是 int，CMD_SOLVE 是 uint32），不做转换。
func Reachable[I int | uint32](order []int, neighbors [][]I, own []MaybeEndpoint, better func(a, b Endpoint) bool) []TopTwo {
	strict := make([]TopTwo, len(own))
	through := make([]TopTwo, len(own))
	for _, node := range order {
		var t TopTwo
		for _, other := range neighbors[node] {
			for _, e := range through[other].e[:through[other].n] {
				t = t.Add(e, better)
			}
		}
		strict[node] = t
		if own[node].OK {
			t = t.Add(own[node].E, better)
		}
		through[node] = t
	}
	return strict
}
