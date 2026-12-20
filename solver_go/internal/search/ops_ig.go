package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// destroySizes 是批次级迭代贪心逐次尝试的拆除规模轮换。
var destroySizes = [...]int{3, 2, 4, 1, 5, 6}

var waveSizes = [...]int{24, 48, 80, 32, 64, 120, 16, 96}

func (o *ops) useOpSpace(cur *attempt) bool {
	return o.card.GraphMode() && cur.dec.Mode == wire.SolveDispatchSgs
}

// ruins 每四个工序级槽位做三次同秩派工、一次宽窗重插。批次级按实际批次序拆批，撞去重表不补抽。
func (o *ops) ruins(dir wire.SolveObjective, cur *attempt, r *rng, g *gather) {
	if o.useOpSpace(cur) {
		n := len(o.pending)
		if n < 2 {
			return
		}
		chain, rules := o.critical(dir, cur), rulesFrom(o.rule)
		for j := range g.n {
			var dec decode.Decision
			if j%4 == 3 {
				removed := chain.tardyPick(r, min(1+(j/4)%6, n-1))
				dec = o.withDispatchOrder(cur.dec, o.reinsert(chain.order, chain.positions, removed, r))
				dec.Pins = slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(p decode.Pin) bool {
					return slices.Contains(removed, int(o.pos[p.Op]))
				})
			} else {
				wave := j - j/4
				width := min(n, waveSizes[wave%len(waveSizes)])
				var at int
				if len(chain.anchors) > 0 && r.below(3) != 0 {
					op := chain.anchors[r.below(len(chain.anchors))]
					at = min(n-width, max(0, chain.positions[o.pos[op]]-r.below(width)))
				} else {
					at = r.below(n - width + 1)
				}
				dual := dir != wire.SolveObjMinChangeover && chain.risky && wave%2 == 0
				dec = o.waveDecision(withRule(cur.dec, rules[wave%len(rules)]), chain, at, at+width, dual)
			}
			o.offer(g, proposal{dec: dec})
		}
		return
	}
	order := o.actualBatchOrder(cur)
	if len(order) < 2 {
		return
	}
	for j := range g.n {
		o.offer(g, proposal{dec: o.batchRuin(cur, order, r, destroySizes[j%len(destroySizes)])})
	}
}

// sample 是 [0, n) 里 k 个互不相同的数，按抽取次序（部分 Fisher–Yates）。
func sample(r *rng, n, k int) []int {
	idx := make([]int, n)
	for i := range idx {
		idx[i] = i
	}
	for i := range k {
		j := i + r.below(n-i)
		idx[i], idx[j] = idx[j], idx[i]
	}
	return idx[:k]
}

// batchRuin 是批次级拆除重建：从 cur 的批次次序 order（本卡可移动批次的排列）里随机拆出 min(d, 批次数 − 1) 个位置（按位置降序逐个
// 拆下），再按拆下的次序逐个插到余下次序的随机位置。
func (o *ops) batchRuin(cur *attempt, order []uint32, r *rng, d int) decode.Decision {
	req := o.card.Request()
	rest := slices.Clone(order)
	pos := sample(r, len(rest), min(d, len(rest)-1))
	slices.Sort(pos)
	slices.Reverse(pos)
	gone := make([]bool, len(req.SolveBatches))
	var removed []uint32
	for _, p := range pos {
		removed = append(removed, rest[p])
		gone[rest[p]] = true
		rest = slices.Delete(rest, p, p+1)
	}
	for _, b := range removed {
		rest = slices.Insert(rest, r.below(len(rest)+1), b)
	}
	dec := withRule(cur.dec, ruleSpec{rule: wire.SolveRuleSlack})
	dec.Mode, dec.BatchOrder, dec.GraphRanks = wire.SolveDispatchBatchOrder, rest, nil
	dec.Pins = slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(p decode.Pin) bool { return gone[req.SolveOps[p.Op].BatchIdx] })
	return dec
}

// waveDecision 窗外保留派工顺序。逆拓扑赋窗内秩时，所有后继已定秩，沿边把首波资格传给前道。
func (o *ops) waveDecision(dec decode.Decision, chain *criticalChain, at, end int, dual bool) decode.Decision {
	ranks := make([]uint32, o.card.OpCount())
	for i, k := range chain.order[:at] {
		ranks[o.pending[k]] = uint32(i)
	}
	for i, k := range chain.order[end:] {
		ranks[o.pending[k]] = uint32(at + 2 + i)
	}
	hasFirst := !dual
	for _, k := range slices.Backward(chain.order[at:end]) {
		op := o.pending[k]
		ranks[op] = uint32(at)
		if !dual {
			continue
		}
		f := &chain.facts[o.card.Request().SolveOps[op].BatchIdx]
		if f.overdue() || f.failed || slices.ContainsFunc(o.flow.succ[k], func(s int) bool { return ranks[o.pending[s]] == uint32(at) }) {
			hasFirst = true
			continue
		}
		ranks[op]++
	}
	if !hasFirst {
		for _, k := range chain.order[at:end] {
			ranks[o.pending[k]] = uint32(at)
		}
	}
	dec.GraphRanks = ranks
	dec.Pins = slices.DeleteFunc(slices.Clone(dec.Pins), func(p decode.Pin) bool {
		pos := chain.positions[o.pos[p.Op]]
		return pos >= at && pos < end
	})
	return dec
}

// reinsert 每次只抽出一道，插回前后道之间。其余至多五道重插引起的位置变化小于两侧窗宽，交集必含当前位置。
func (o *ops) reinsert(seq, anchor, removed []int, r *rng) []int {
	kept := slices.Clone(seq)
	for _, k := range removed {
		p := slices.Index(kept, k)
		kept = slices.Delete(kept, p, p+1)
		lo, hi := 0, len(kept)
		for i, v := range kept {
			if slices.Contains(o.flow.pred[k], v) {
				lo = i + 1
			}
			if slices.Contains(o.flow.succ[k], v) {
				hi = min(hi, i)
			}
		}
		a, b := max(lo, anchor[k]-64), min(hi, anchor[k]+16)
		kept = slices.Insert(kept, a+r.below(b-a+1), k)
	}
	return kept
}

// riskyOps 为拓扑前移和宽窗重插共用的风险工序序列。拖期相同时保持父解派工顺序。
func (o *ops) riskyOps(seq []int, facts []batchFact) []int {
	ops := o.card.Request().SolveOps
	fact := func(k int) *batchFact { return &facts[ops[o.pending[k]].BatchIdx] }
	var flagged []int
	for _, k := range seq {
		if f := fact(k); f.overdue() || f.failed {
			flagged = append(flagged, k)
		}
	}
	slices.SortStableFunc(flagged, func(a, b int) int { return cmp.Compare(fact(b).tardinessUs(), fact(a).tardinessUs()) })
	return flagged
}

// tardyPick 一半优先从风险工序里取，不足的名额和另一半从剩余工序里随机取。
func (p *parentView) tardyPick(r *rng, d int) []int {
	take := p.picks[:min((d+1)/2, len(p.picks))]
	rest := make([]int, 0, len(p.order)-len(take))
	for _, k := range p.order {
		if !slices.Contains(take, k) {
			rest = append(rest, k)
		}
	}
	out := slices.Clone(take)
	for _, i := range sample(r, len(rest), d-len(take)) {
		out = append(out, rest[i])
	}
	return out
}

// dispatchOrder 保留 Results 的真实派工顺序，未排工序按拓扑序补在末尾。成功工序的待排前道一定已先派出。
func (o *ops) dispatchOrder(cur *attempt) []int {
	seq := make([]int, 0, len(o.pending))
	for _, r := range cur.out.Results {
		seq = append(seq, int(o.pos[r.OpIdx]))
	}
	if len(seq) == len(o.pending) {
		return seq
	}
	placed := make([]bool, len(o.pending))
	for _, k := range seq {
		placed[k] = true
	}
	for _, k := range o.flow.topo {
		if !placed[k] {
			seq = append(seq, k)
		}
	}
	return seq
}

// withDispatchOrder 将待排工序的拓扑序转为 SGS 图优先秩。
func (o *ops) withDispatchOrder(dec decode.Decision, seq []int) decode.Decision {
	dec.GraphRanks = make([]uint32, o.card.OpCount())
	for i, k := range seq {
		dec.GraphRanks[o.pending[k]] = uint32(i)
	}
	return dec
}
