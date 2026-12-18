package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 精英修补的邻域规模：风险批取拖期最大的 3 个，资源修补取最晚完工的 8 道可改工序。
const (
	riskyBatches   = 3
	resourceRepair = 8
)

// candidatePairs 是工序 op 的全部候选配对（设备、人员），按 (授权秩, 设备, 人员) 升序；不足两对时为空——没有可改的资源。
func candidatePairs(op uint32, cands []model.MachineCandidate) []decode.Pin {
	type ranked struct {
		rank int32
		pin  decode.Pin
	}
	var all []ranked
	for _, c := range cands {
		for _, p := range c.Operators {
			all = append(all, ranked{rank: p.Rank, pin: decode.Pin{Op: op, Machine: c.Machine, Operator: p.Operator}})
		}
	}
	if len(all) < 2 {
		return nil
	}
	slices.SortFunc(all, func(a, b ranked) int {
		return cmp.Or(cmp.Compare(a.rank, b.rank), cmp.Compare(a.pin.Machine, b.pin.Machine), cmp.Compare(a.pin.Operator, b.pin.Operator))
	})
	out := make([]decode.Pin, len(all))
	for i, r := range all {
		out[i] = r.pin
	}
	return out
}

// inheritedPins 是当前解的资源钉选：可改资源的工序按它在当前解里实际用的设备与人员钉住，按 Op 升序。
func (o *ops) inheritedPins(cur *attempt) []decode.Pin {
	var out []decode.Pin
	for _, r := range cur.out.Results {
		if len(o.pairs[r.OpIdx]) > 0 {
			m, p := o.card.ResultResources(r)
			out = append(out, decode.Pin{Op: r.OpIdx, Machine: m, Operator: p})
		}
	}
	slices.SortFunc(out, func(a, b decode.Pin) int { return cmp.Compare(a.Op, b.Op) })
	return out
}

// repairMove 是一条修补移动的描述符：batch 时把父解批次次序第 from 位的批次移到第 to 位（相邻交换即 to = from + 1），否则把
// 继承钉选第 at 条换成 alt。
type repairMove struct {
	batch    bool
	from, to int
	at       int
	alt      decode.Pin
}

// repairCursor 是一个方向的精英修补游标，绑定父解序号 seq：父解的批次次序、继承钉选与交错排好的移动描述符（见 interleave）各算一
// 次，next 是下一条描述符；trial* 是试算去重键用的暂存缓冲，只有新鲜候选才复制出去。
type repairCursor struct {
	seq        uint32
	order      []uint32
	pins       []decode.Pin
	moves      []repairMove
	next       int
	trialOrder []uint32
	trialRanks []uint32
	trialPins  []decode.Pin
}

// repair 是精英修补的一代：当前解 cur 换了就为它重建游标，再沿描述符逐条试算去重键，收满本代或描述符尽为止。
//   - 批次修补在 cur 的批次次序上做相邻交换（挨着风险批的在前）与风险批的单批插入（插到队首、前移两位、后移两位、队尾），可改
//     工序钉在 cur 的资源上；cur 带图优先秩时，秩换成新次序的批次名次（按图解码的批次修补）；不带来源档案。
//   - 资源修补取最晚完工的可改工序，把它的钉选换成第一对不同的候选配对，其余照 cur；图优先秩不变，来源档案沿用 cur 的。
func (o *ops) repair(dir wire.SolveObjective, cur *attempt, g *gather) {
	rc := &o.repairs[dir]
	if rc.seq != cur.seq {
		*rc = o.repairPlan(cur)
	}
	for !g.full() && rc.next < len(rc.moves) {
		m := rc.moves[rc.next]
		rc.next++
		d := o.repairTrial(rc, cur, m)
		if !o.admit(g, &d) {
			continue
		}
		p := proposal{dec: d}
		if m.batch {
			p.dec.BatchOrder, p.dec.GraphRanks = slices.Clone(d.BatchOrder), slices.Clone(d.GraphRanks)
		} else {
			p.dec.Pins, p.hasProfile, p.profile = slices.Clone(d.Pins), cur.hasProfile, cur.profile
		}
		g.props = append(g.props, p)
	}
}

// repairPlan 是父解 cur 的修补游标：批次修补与资源修补逐条交错；可移动批次不足两个时没有批次修补。
func (o *ops) repairPlan(cur *attempt) repairCursor {
	order := decode.BatchSequence(&o.card, &cur.dec)
	pins := o.inheritedPins(cur)
	var batches []repairMove
	if len(order) >= 2 {
		batches = batchRepairs(order, o.batchFacts(cur))
	}
	rc := repairCursor{
		seq: cur.seq, order: order, pins: pins, moves: interleave(batches, o.resourceRepairs(cur, pins)),
		trialOrder: make([]uint32, len(order)), trialPins: make([]decode.Pin, len(pins)),
	}
	if cur.dec.GraphRanks != nil {
		rc.trialRanks = make([]uint32, o.card.OpCount())
	}
	return rc
}

// repairTrial 是移动 m 作用在父解 cur 上的决策，切片写在游标的暂存缓冲里（到下一次试算前有效）。
func (o *ops) repairTrial(rc *repairCursor, cur *attempt, m repairMove) decode.Decision {
	d := cur.dec
	if !m.batch {
		copy(rc.trialPins, rc.pins)
		rc.trialPins[m.at] = m.alt
		d.Pins = rc.trialPins
		return d
	}
	d.BatchOrder, d.Pins = moveInto(rc.trialOrder, rc.order, m.from, m.to), rc.pins
	if d.GraphRanks != nil {
		o.batchRanks(rc.trialRanks, d.BatchOrder)
		d.GraphRanks = rc.trialRanks
	}
	return d
}

// batchRepairs 是批次次序 order 上的修补描述符（facts 是父解的批次完工事实）：相邻交换（挨着风险批的在前，各组按位置升序）与
// 风险批单批插入交错排列。风险批是拖期为正的批次里拖期最大的 riskyBatches 个（同拖期按位置在前）。
func batchRepairs(order []uint32, facts []batchFact) []repairMove {
	nb := len(order)
	var risky []int
	for i, b := range order {
		if facts[b].tardinessUs() > 0 {
			risky = append(risky, i)
		}
	}
	slices.SortStableFunc(risky, func(a, b int) int { return cmp.Compare(facts[order[b]].tardinessUs(), facts[order[a]].tardinessUs()) })
	risky = risky[:min(riskyBatches, len(risky))]
	near := make([]bool, nb)
	for _, i := range risky {
		near[i] = true
	}
	var swaps []repairMove
	for _, want := range [2]bool{true, false} {
		for i := range nb - 1 {
			if (near[i] || near[i+1]) == want {
				swaps = append(swaps, repairMove{batch: true, from: i, to: i + 1})
			}
		}
	}
	var inserts []repairMove
	for _, i := range risky {
		targets := []int{0, max(i-2, 0), min(i+2, nb-1), nb - 1}
		slices.Sort(targets)
		for _, t := range slices.Compact(targets) {
			if t != i {
				inserts = append(inserts, repairMove{batch: true, from: i, to: t})
			}
		}
	}
	return interleave(swaps, inserts)
}

// resourceRepairs 是资源修补的描述符：可改工序按 cur 里的完工降序（同完工按工序行升序）取前 resourceRepair 道，各把钉选换成第一对
// 与当前不同的候选配对（pins 是 cur 的继承钉选）。
func (o *ops) resourceRepairs(cur *attempt, pins []decode.Pin) []repairMove {
	res := cur.out.Results
	var rows []int
	for i, r := range res {
		if len(o.pairs[r.OpIdx]) > 0 {
			rows = append(rows, i)
		}
	}
	slices.SortFunc(rows, func(a, b int) int {
		return cmp.Or(cmp.Compare(res[b].EndUs, res[a].EndUs), cmp.Compare(res[a].OpIdx, res[b].OpIdx))
	})
	var out []repairMove
	for _, i := range rows[:min(resourceRepair, len(rows))] {
		at, _ := slices.BinarySearchFunc(pins, res[i].OpIdx, func(p decode.Pin, op uint32) int { return cmp.Compare(p.Op, op) })
		for _, alt := range o.pairs[res[i].OpIdx] {
			if alt != pins[at] {
				out = append(out, repairMove{at: at, alt: alt})
				break
			}
		}
	}
	return out
}

// batchRanks 把按批次次序 order（本卡可移动批次的排列）的图优先秩写进 ranks：待排工序取它所在批次的名次，其余行保持 0。
func (o *ops) batchRanks(ranks, order []uint32) {
	for rank, b := range order {
		for _, row := range o.card.PendingOps(b) {
			ranks[row] = uint32(rank)
		}
	}
}

// moveInto 把 order 第 from 位的元素移到第 to 位（其余保持相对次序），结果写在与 order 等长的另一缓冲 buf 里并返回。
func moveInto[T any](buf, order []T, from, to int) []T {
	copy(buf, order)
	return slices.Insert(slices.Delete(buf, from, from+1), to, order[from])
}

// moved 是 moveInto 写在新缓冲里的次序。
func moved[T any](order []T, from, to int) []T {
	return moveInto(make([]T, len(order)), order, from, to)
}

// interleave 把 a、b 两张表逐条交错（a 在先），较长一张的余下部分接在末尾。
func interleave[T any](a, b []T) []T {
	var out []T
	for i := range max(len(a), len(b)) {
		if i < len(a) {
			out = append(out, a[i])
		}
		if i < len(b) {
			out = append(out, b[i])
		}
	}
	return out
}
