package eval

import (
	"slices"

	"aps/solver_go/internal/wire"
)

// unitKind 是顺延单元的种类。
type unitKind uint8

const (
	unitRow        unitKind = iota // 一条顺延行：被拖行、无组的行，或与被拖行同组的行
	unitGroup                      // 一个非主组的合并外协组：组内有行与无槽成员合成一个单元
	unitUnarranged                 // 一道没有行、也不在非主组里的工序
)

// cascadeUnit 的 ops 先按行序列出有行工序，再按图序列出无槽工序；rows 是有行工序的顺延行，按行序。
type cascadeUnit struct {
	kind unitKind
	rows []int
	ops  []int
}

// groupRef 是可缺的合并外协组号。
type groupRef struct {
	has bool
	idx uint32
}

// holds 判断工序 o 是否属于组 g；g 缺省时谁也不属于。
func (g groupRef) holds(o wire.EvalCascadeOpRow) bool {
	return g.has && o.HasGroup && o.GroupIdx == g.idx
}

// cascadeGraph 是准入后的顺延单元图：order 是单元的拓扑序（Kahn，入度归零的单元按单元序先进先出）。
// group 是主组，即被拖行工序所在的合并外协组。只有 CascadeDrag 且带顺延行时非空。
type cascadeGraph struct {
	units  []cascadeUnit
	order  []int
	unitOf []int // 工序 → 单元
	rowOf  []int // 工序 → 顺延行，没有行为 -1
	preds  [][]wire.EvalIndexRow
	group  groupRef
}

func (g *cascadeGraph) hasRow(op int) bool { return g.rowOf[op] >= 0 }

func rejected(code wire.RejectCode, idx int) (cascadeGraph, wire.AdmissionRejection, bool) {
	return cascadeGraph{}, wire.AdmissionRejection{Code: code, SubjectIdx: uint32(idx)}, false
}

// admit 在 model 准入之后核对本包名下的表：不属本模式的表为空；行边计数不超过前序边表；合并外协组计数行各至少一名
// 成员并恰好铺满成员表；CascadeDrag 恰好一条调整；顺延表结构完整、单元图无环。通过后交出顺延单元图，下游直接按下标索引。
func admit(req *wire.EvalRequest) (cascadeGraph, wire.AdmissionRejection, bool) {
	if !ownTablesFitMode(req) {
		return rejected(wire.RejectInvalidMode, 0)
	}
	if int(req.PredRowEdgeCount) > len(req.PredEdges) {
		return rejected(wire.RejectInvalidEvalPredEdge, 0)
	}
	members := 0
	for i, g := range req.SplitGroups {
		if g.Count == 0 {
			return rejected(wire.RejectInvalidEvalSplitGroup, i)
		}
		members += int(g.Count)
	}
	if members != len(req.SplitMembers) {
		return rejected(wire.RejectInvalidEvalSplitGroup, 0)
	}
	if req.Mode == wire.EvalModeCascadeDrag && len(req.Adjustments) != 1 {
		return rejected(wire.RejectInvalidEvalAdjustment, 0)
	}
	return admitCascade(req)
}

// ownTablesFitMode：只属 ValidateOnly 的表、调整表（RebaseReplay 与 CascadeDrag）与三张顺延表（CascadeDrag）在其他模式
// 下为空。
func ownTablesFitMode(req *wire.EvalRequest) bool {
	mode := req.Mode
	validateEmpty := len(req.BoundQueries) == 0 && len(req.PredEdges) == 0 && len(req.SplitGroups) == 0 &&
		len(req.SplitMembers) == 0 && len(req.OccIntervals) == 0 && len(req.OccHolders) == 0 &&
		len(req.OccChecks) == 0 && len(req.AdoptSegments) == 0
	cascadeEmpty := len(req.CascadeRows) == 0 && len(req.CascadeOps) == 0 && len(req.CascadePreds) == 0
	return (mode == wire.EvalModeValidateOnly || validateEmpty) &&
		(mode != wire.EvalModeValidateOnly || len(req.Adjustments) == 0) &&
		(mode == wire.EvalModeCascadeDrag || cascadeEmpty)
}

// admitCascade 核对顺延表：各工序的前序数恰好铺满前序表、前序下标指向工序表；有顺延行时被拖行在行表内，每行的工序在
// 工序表内且互不相同；再建单元与单元边并定拓扑序，单元图成环时拒绝。
func admitCascade(req *wire.EvalRequest) (cascadeGraph, wire.AdmissionRejection, bool) {
	rows, ops := req.CascadeRows, req.CascadeOps
	total := 0
	for _, o := range ops {
		total += int(o.PredCount)
	}
	if total != len(req.CascadePreds) {
		return rejected(wire.RejectInvalidEvalCascadeOp, 0)
	}
	for j, p := range req.CascadePreds {
		if int(p.Idx) >= len(ops) {
			return rejected(wire.RejectInvalidEvalCascadePred, j)
		}
	}
	if len(rows) == 0 {
		return cascadeGraph{}, wire.AdmissionRejection{}, true
	}
	if int(req.CascadePrimaryRow) >= len(rows) {
		return rejected(wire.RejectInvalidEvalCascadeRow, int(req.CascadePrimaryRow))
	}
	rowOf := slices.Repeat([]int{-1}, len(ops))
	for r, row := range rows {
		if int(row.OpIdx) >= len(ops) || rowOf[row.OpIdx] >= 0 {
			return rejected(wire.RejectInvalidEvalCascadeRow, r)
		}
		rowOf[row.OpIdx] = r
	}
	primary := ops[rows[req.CascadePrimaryRow].OpIdx]
	g := cascadeGraph{
		unitOf: make([]int, len(ops)),
		rowOf:  rowOf,
		preds:  make([][]wire.EvalIndexRow, len(ops)),
		group:  groupRef{has: primary.HasGroup, idx: primary.GroupIdx},
	}
	first := 0
	for i, o := range ops {
		g.preds[i] = req.CascadePreds[first : first+int(o.PredCount)]
		first += int(o.PredCount)
	}
	g.buildUnits(rows, ops)
	if op, ok := g.sortUnits(); !ok {
		return rejected(wire.RejectInvalidEvalCascadeOp, op)
	}
	return g, wire.AdmissionRejection{}, true
}

// buildUnits 先按行序给每条顺延行定单元，再按图序给没有行的工序定单元：工序属于非主组的合并外协组就并进该组的单元
// （同组号只有一个单元），否则自成一个行单元或无槽单元。
func (g *cascadeGraph) buildUnits(rows []wire.EvalCascadeRow, ops []wire.EvalCascadeOpRow) {
	var groups []uint32
	for _, o := range ops {
		if o.HasGroup {
			groups = append(groups, o.GroupIdx)
		}
	}
	slices.Sort(groups)
	groups = slices.Compact(groups)
	groupUnit := slices.Repeat([]int{-1}, len(groups))
	place := func(op int, kind unitKind) int {
		o := ops[op]
		u := len(g.units)
		if o.HasGroup && !g.group.holds(o) {
			k, _ := slices.BinarySearch(groups, o.GroupIdx)
			if groupUnit[k] < 0 {
				groupUnit[k] = u
				g.units = append(g.units, cascadeUnit{kind: unitGroup})
			}
			u = groupUnit[k]
		} else {
			g.units = append(g.units, cascadeUnit{kind: kind})
		}
		g.unitOf[op] = u
		g.units[u].ops = append(g.units[u].ops, op)
		return u
	}
	for r, row := range rows {
		u := place(int(row.OpIdx), unitRow)
		g.units[u].rows = append(g.units[u].rows, r)
	}
	for op := range ops {
		if !g.hasRow(op) {
			place(op, unitUnarranged)
		}
	}
}

// sortUnits 按单元序、单元内工序序、前序序收集跨单元的单元边（同一对单元只记一条），再用 Kahn 定拓扑序：
// 初始队列是入度为 0 的单元（按单元序），出队单元的后继按边的收集先后减入度。有单元始终没出队时返回 false 与
// 所在单元剩余入度不为 0 的最小工序下标。
func (g *cascadeGraph) sortUnits() (int, bool) {
	n := len(g.units)
	outgoing := make([][]int, n)
	indegree := make([]int, n)
	lastTo := slices.Repeat([]int{-1}, n)
	for u, unit := range g.units {
		for _, op := range unit.ops {
			for _, p := range g.preds[op] {
				from := g.unitOf[p.Idx]
				if from != u && lastTo[from] != u {
					lastTo[from] = u
					outgoing[from] = append(outgoing[from], u)
					indegree[u]++
				}
			}
		}
	}
	g.order = make([]int, 0, n)
	for u := range n {
		if indegree[u] == 0 {
			g.order = append(g.order, u)
		}
	}
	for head := 0; head < len(g.order); head++ {
		for _, next := range outgoing[g.order[head]] {
			indegree[next]--
			if indegree[next] == 0 {
				g.order = append(g.order, next)
			}
		}
	}
	if len(g.order) == n {
		return 0, true
	}
	return slices.IndexFunc(g.unitOf, func(u int) bool { return indegree[u] != 0 }), false
}
