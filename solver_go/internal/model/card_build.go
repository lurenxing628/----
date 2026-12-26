package model

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// buildExpected 按批列出本卡解码目标（Pending − 保留底盘，含预隔离），批内沿用拓扑序的 (Seq, OpIdx) 序。
func (c *CardEnv) buildExpected() {
	nb := len(c.req.SolveBatches)
	c.expLo = make([]uint32, nb+1)
	for b := range nb {
		for _, i := range c.topo[c.batchLo[b]:c.batchLo[b+1]] {
			if c.pending[i] {
				c.exp = append(c.exp, uint32(i))
			}
		}
		c.expLo[b+1] = uint32(len(c.exp))
	}
}

// prove 以 prior 为起点做本卡日历可达证明（card_prove.go），再据结论派生其余卡级量：收紧候选、待排序、平均工时、最迟完工、需求链与派工图。
// ownCands 为真时 c.cands 已是本卡自有的表（松弛时克隆过），收紧可原地改写。
func (c *CardEnv) prove(prior proveResult, ownCands bool) {
	var nodes []Supernode
	c.proof, nodes = c.proveCard(proveInput{pending: c.pending, candidates: c.cands, windows: c.windows, prior: prior})
	c.extGroupBounds = c.proof.extGroupBounds
	c.settleCandidates(ownCands)
	c.buildPending()
	c.latestFinish = c.propagateFinish(nodes)
	c.softDueFinish = c.propagateSoftDue(nodes)
	if c.req.AutoAssign {
		c.buildDemandChains()
	}
	if c.GraphMode() {
		c.buildDispatchGraph()
	}
}

// settleCandidates 从候选里扣掉证明给出的排除人员，没有剩余人员的设备不进候选，并为候选与静态不同的工序（松弛或被收紧）各重算一次
// 覆盖描述，其余共用 Frame 的。证明只在工序有多名候选人员且有人能排时给排除人员（扣完仍至少一条配对），于是只出现在 AutoAssign 下
// 没有预设人员的工序上；非 AutoAssign 时既没有排除人员也没有松弛，候选与覆盖描述都共用 Frame 的。
func (c *CardEnv) settleCandidates(owned bool) {
	c.covers = c.Frame.covers
	ownCovers := false
	for i, ex := range c.proof.exhausted {
		switch {
		case len(ex) > 0:
			if !owned {
				c.cands, owned = slices.Clone(c.cands), true
			}
			c.cands[i] = withoutOperators(c.cands[i], ex)
		case len(c.relaxed) == 0 || !c.relaxed[i]:
			continue
		}
		if !ownCovers {
			c.covers, ownCovers = slices.Clone(c.Frame.covers), true
		}
		c.covers[i] = newPairCover(c.cands[i])
	}
}

// withoutOperators 是 cands 去掉 excluded（ResourceID 升序）里的人员后的候选：设备与人员的顺序不变，没有剩余人员的设备去掉。
func withoutOperators(cands []MachineCandidate, excluded []ResourceID) []MachineCandidate {
	var out []MachineCandidate
	for _, mc := range cands {
		var operators []RankedOperator
		for _, ro := range mc.Operators {
			if _, found := slices.BinarySearch(excluded, ro.Operator); !found {
				operators = append(operators, ro)
			}
		}
		if len(operators) > 0 {
			out = append(out, MachineCandidate{Machine: mc.Machine, Operators: operators})
		}
	}
	return out
}

// buildPending 按批列出本卡待排（解码目标去掉预隔离）与有待排的可移动批次，并算其中自制工序必需工时的向上取整平均数（没有待排自制
// 工序或工时全为 0 时为一小时）。
func (c *CardEnv) buildPending() {
	nb := len(c.req.SolveBatches)
	c.pendLo = make([]uint32, nb+1)
	c.pend = make([]uint32, 0, len(c.exp))
	c.movable = nil // 松弛卡从原卡复制而来，可移动批次从头重建
	var total num.U128
	count := uint64(0)
	for b := range nb {
		for _, i := range c.Expected(uint32(b)) {
			if c.proof.excluded[i] {
				continue
			}
			c.pend = append(c.pend, i)
			if op := &c.req.SolveOps[i]; !op.External {
				total = total.Add(num.U128{Lo: uint64(op.WorkUs)})
				count++
			}
		}
		c.pendLo[b+1] = uint32(len(c.pend))
		if c.pendLo[b+1] > c.pendLo[b] {
			c.movable = append(c.movable, uint32(b))
		}
	}
	c.avgProcUs = hourUs
	if !total.IsZero() {
		c.avgProcUs = int64(total.CeilDiv64(count))
	}
}

// buildDemandChains 建本卡资源需求链：有资源声明的待排工序（自制、工时非 0）按（批次，分件）成链，链内按 (Seq, OpIdx) 升序，同批的
// 链按首成员 (Seq, OpIdx) 升序。批内次序直接取 PendingOps。
func (c *CardEnv) buildDemandChains() {
	ops := c.req.SolveOps
	nb := len(c.req.SolveBatches)
	c.chainLo = make([]uint32, nb+1)
	c.chains = nil // 松弛卡从原卡复制而来，链表重建，不接在原卡的底层数组后面
	for b := range nb {
		var claims []uint32
		for _, i := range c.PendingOps(uint32(b)) {
			if !ops[i].External && ops[i].WorkUs != 0 {
				claims = append(claims, i)
			}
		}
		// 稳定按分件分组：组内保持 (Seq, OpIdx) 升序。
		slices.SortStableFunc(claims, func(x, y uint32) int {
			return cmp.Or(compareBool(ops[x].HasPiece, ops[y].HasPiece), cmp.Compare(ops[x].PieceIdx, ops[y].PieceIdx))
		})
		first := len(c.chains)
		for lo := 0; lo < len(claims); {
			x := &ops[claims[lo]]
			hi := lo + 1
			for hi < len(claims) && ops[claims[hi]].HasPiece == x.HasPiece && ops[claims[hi]].PieceIdx == x.PieceIdx {
				hi++
			}
			c.chains = append(c.chains, DemandChain{Members: claims[lo:hi]})
			lo = hi
		}
		slices.SortFunc(c.chains[first:], func(x, y DemandChain) int {
			a, d := x.Members[0], y.Members[0]
			return cmp.Or(cmp.Compare(ops[a].Seq, ops[d].Seq), cmp.Compare(a, d))
		})
		c.chainLo[b+1] = uint32(len(c.chains))
	}
}

func compareBool(a, b bool) int {
	switch {
	case a == b:
		return 0
	case a:
		return 1
	}
	return -1
}

// buildDispatchGraph 建本卡工艺图就绪派工图（口径见 DispatchPreds）：活动行是非待料、跳过且未被预隔离的行；
// 可移动合并外协组的所有成员共享组外前驱、不含组内边，其组外后道依赖该组全部成员；后道由前道反转，OpIdx 升序。
func (c *CardEnv) buildDispatchGraph() {
	ops := c.req.SolveOps
	n := len(ops)
	active := func(i uint32) bool { return ops[i].Role != wire.SolveOpInactive && !c.proof.excluded[i] }
	rawPreds := make([][]uint32, n)
	if c.pieceGraph {
		for i := range n {
			if !active(uint32(i)) {
				continue
			}
			for _, p := range c.preds[i] {
				if active(p) {
					rawPreds[i] = append(rawPreds[i], p)
				}
			}
		}
	} else {
		for b := range len(c.req.SolveBatches) {
			prev := -1
			for _, i := range c.topo[c.batchLo[b]:c.batchLo[b+1]] {
				if !active(uint32(i)) {
					continue
				}
				if prev >= 0 {
					rawPreds[i] = []uint32{uint32(prev)}
				}
				prev = i
			}
		}
	}
	movableGroupOf := func(i uint32) (uint32, bool) {
		if op := &ops[i]; op.HasExtGroup && !c.IsSeed(int(i)) && c.IsMovableExtGroup(op.ExtGroupIdx) {
			return op.ExtGroupIdx, true
		}
		return 0, false
	}
	var groupMembers, groupOutsidePreds [][]uint32
	if len(c.extGroupBounds) > 0 {
		groupMembers = make([][]uint32, len(c.extGroupBounds))
		for i := range n {
			if !active(uint32(i)) {
				continue
			}
			if g, ok := movableGroupOf(uint32(i)); ok {
				groupMembers[g] = append(groupMembers[g], uint32(i))
			}
		}
		groupOutsidePreds = make([][]uint32, len(c.extGroupBounds))
		for g, members := range groupMembers {
			if len(members) == 0 {
				continue
			}
			var ps []uint32
			for _, m := range members {
				for _, p := range rawPreds[m] {
					if pg, ok := movableGroupOf(p); ok {
						if pg == uint32(g) {
							continue
						}
						ps = append(ps, groupMembers[pg]...)
					} else {
						ps = append(ps, p)
					}
				}
			}
			slices.Sort(ps)
			groupOutsidePreds[g] = slices.Compact(ps)
		}
	}
	c.dispatchPreds = make([][]uint32, n)
	succCount := make([]int, n)
	totalEdges := 0
	for i := range n {
		if !active(uint32(i)) {
			continue
		}
		var ps []uint32
		if g, ok := movableGroupOf(uint32(i)); ok {
			ps = groupOutsidePreds[g]
		} else {
			for _, p := range rawPreds[i] {
				if pg, ok := movableGroupOf(p); ok {
					ps = append(ps, groupMembers[pg]...)
				} else {
					ps = append(ps, p)
				}
			}
			slices.Sort(ps)
			ps = slices.Compact(ps)
		}
		c.dispatchPreds[i] = ps
		totalEdges += len(ps)
		for _, p := range ps {
			succCount[p]++
		}
	}
	succItems := make([]uint32, totalEdges)
	c.dispatchSuccs = make([][]uint32, n)
	lo := 0
	for i, k := range succCount {
		c.dispatchSuccs[i] = succItems[lo : lo : lo+k]
		lo += k
	}
	for i := range n {
		for _, p := range c.dispatchPreds[i] {
			c.dispatchSuccs[p] = append(c.dispatchSuccs[p], uint32(i))
		}
	}
}
