package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// destroySizes 是批次级迭代贪心逐次尝试的拆除规模轮换。
var destroySizes = [...]int{3, 2, 4, 1, 5, 6}

// opRuinSpec 显式绑定按图工序级拆除的规模与拆除方式。
// 不变量：window=false（tardyPick 乱序拆）仅用于 size ≤ probeWindow，window=true（按原位置升序拆连续时间窗）允许 size > probeWindow
// 且重插区间 [a, b] 恒非空，见 [TestOpRuin] 与 [TestReinsertKeepsTopology]。
type opRuinSpec struct {
	size   int
	window bool
}

var opRuinPlan = [...]opRuinSpec{
	{size: 3, window: true},
	{size: 2, window: false},
	{size: 5, window: true},
	{size: 1, window: false},
	{size: 8, window: true},
	{size: 4, window: false},
	{size: 10, window: true},
	{size: 6, window: false},
}

// probeWindow 是按图重插时离原位置的最大偏移。
const probeWindow = 6

// unscheduledUs 是没有排出的工序在“解码次序”里的开工与完工键：排在全部排出工序之后。
const unscheduledUs = 1<<63 - 1

// ruins 是迭代贪心的一代：在当前解 cur 上做至多 n 次拆除重建尝试，逐次取本代随机流 r，撞去重表的照常计复用、不补抽：
//   - 按图解码（活动分件图，或 cur 带图优先秩）的解按 opRuinPlan 轮换拆工序：window=true 拆解码次序连续一段（时间窗），
//     window=false 一半取拖期批次的工序（拖期降序）、其余随机；被拆工序逐个在原位置附近重插到派工图允许的区间里，新次序即图优先秩。
//   - 其余的解按 actualBatchOrder 与 destroySizes 拆批次：批次序 + SLACK 构造，随机拆出若干批次再逐个随机插回。
//
// 被拆工序（批次）的资源钉选去掉，其余照 cur。待排工序或可移动批次不足两个时没有候选。
func (o *ops) ruins(cur *attempt, r *rng, g *gather) {
	if o.card.PieceGraph() || cur.dec.GraphRanks != nil {
		if len(o.pending) < 2 {
			return
		}
		seq, facts := o.decodedOrder(cur), o.batchFacts(cur)
		for j := range g.n {
			sp := opRuinPlan[j%len(opRuinPlan)]
			o.offer(g, proposal{dec: o.opRuin(cur, seq, facts, r, sp.size, sp.window)})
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

// opRuin 是按图的工序级拆除重建（seq 是 cur 的解码次序，facts 是 cur 的批次完工事实）：window 为真拆解码次序里随机位置起的连续
// d 道（时间窗），否则按 tardyPick 取；被拆工序按 reinsert 逐道重插，新次序即图优先秩。
func (o *ops) opRuin(cur *attempt, seq []int, facts []batchFact, r *rng, d int, window bool) decode.Decision {
	n := len(seq)
	d = min(d, n-1)
	var removed []int
	if window {
		at := r.below(n - d + 1)
		removed = seq[at : at+d]
	} else {
		removed = o.tardyPick(seq, facts, r, d)
	}
	gone := make([]bool, n)
	for _, k := range removed {
		gone[k] = true
	}
	ranks := make([]uint32, o.card.OpCount())
	for i, k := range o.reinsert(seq, removed, r) {
		ranks[o.pending[k]] = uint32(i)
	}
	dec := cur.dec
	dec.GraphRanks = ranks
	dec.Pins = slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(p decode.Pin) bool { return gone[o.pos[p.Op]] })
	return dec
}

// reinsert 在拓扑序 seq 上逐道重插 removed 里的工序：每道先从当前的完整拓扑序里单点抽出（其余工序都在场，它的前道与后道都在），
// 再在 [最晚前道之后, 最早后道之前] 与它在 seq 里的原位置 ± probeWindow 的交里均匀随机取位置插回，所以每一步都保持拓扑序。
func (o *ops) reinsert(seq, removed []int, r *rng) []int {
	anchor := make([]int, len(seq))
	for i, k := range seq {
		anchor[k] = i
	}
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
		a, b := max(lo, anchor[k]-probeWindow), min(hi, anchor[k]+probeWindow)
		kept = slices.Insert(kept, a+r.below(b-a+1), k)
	}
	return kept
}

// tardyPick 取 d 道要拆的工序：一半（向上取整）取拖期批次的工序（拖期降序，同拖期按解码次序 seq），其余从剩下的工序里随机取。
func (o *ops) tardyPick(seq []int, facts []batchFact, r *rng, d int) []int {
	ops := o.card.Request().SolveOps
	late := func(k int) int64 { return facts[ops[o.pending[k]].BatchIdx].tardinessUs() }
	var flagged, rest []int
	for _, k := range seq {
		if late(k) > 0 {
			flagged = append(flagged, k)
		}
	}
	slices.SortStableFunc(flagged, func(a, b int) int { return cmp.Compare(late(b), late(a)) })
	take := flagged[:min((d+1)/2, len(flagged))]
	for _, k := range seq {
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

// decodedOrder 是当前解的待排工序次序（pending 下标）：排出的按 (开工, 完工, 下标)、没排出的排在后面按下标，再按派工图做稳定拓扑
// 整理——每道工序之前先放它还没放的前道。
func (o *ops) decodedOrder(cur *attempt) []int {
	n := len(o.pending)
	start, end := make([]int64, n), make([]int64, n)
	for k := range start {
		start[k], end[k] = unscheduledUs, unscheduledUs
	}
	for _, res := range cur.out.Results {
		k := o.pos[res.OpIdx]
		start[k], end[k] = res.StartUs, res.EndUs
	}
	byTime := make([]int, n)
	for k := range byTime {
		byTime[k] = k
	}
	slices.SortFunc(byTime, func(a, b int) int {
		return cmp.Or(cmp.Compare(start[a], start[b]), cmp.Compare(end[a], end[b]), cmp.Compare(a, b))
	})
	p := placer{pred: o.flow.pred, placed: make([]bool, n)}
	for _, k := range byTime {
		p.place(k)
	}
	return p.out
}

// placer 是稳定拓扑整理的状态：placed 是已放的节点，out 是放好的次序。
type placer struct {
	pred   [][]int
	placed []bool
	out    []int
}

// place 放节点 k：先递归放它还没放的前道。
func (p *placer) place(k int) {
	if p.placed[k] {
		return
	}
	p.placed[k] = true
	for _, q := range p.pred[k] {
		p.place(q)
	}
	p.out = append(p.out, k)
}
