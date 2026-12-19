package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 精英修补各维度的邻域上限。
const (
	riskyBatches             = 3
	batchRepairCap           = 18
	changeoverClusterLimit   = 8
	changeoverTardyPullLimit = 3
	tardyPullLimit           = 10
	graphPromoteLimit        = 8
	resourceRepairDefault    = 4
	resourceRepairChangeover = 6
	resourceRepairRanked     = 2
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
// 专供活动分件图换型方向在局部资源替换时保留父解聚类。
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

// withPin 在决策 base 的钉选表里按 Op 升序覆盖或插入单条钉选 pin，返回新决策副本。
func withPin(base decode.Decision, pin decode.Pin) decode.Decision {
	d := base
	pins := slices.Clone(base.Pins)
	if idx, found := slices.BinarySearchFunc(pins, pin.Op, func(p decode.Pin, op uint32) int { return cmp.Compare(p.Op, op) }); found {
		pins[idx] = pin
	} else {
		pins = slices.Insert(pins, idx, pin)
	}
	d.Pins = pins
	return d
}

// machineSeg 是机台视图里的一条正长自制占用段：anchored 时 batch 是它能作换型锚点的批次（本卡有待排工序的批次）；result 时 res 是
// 它所在的本趟排出结果行（固定安排、范围外占用与纯换型背景不是）。
type machineSeg struct {
	startUs, endUs int64
	opID           int64
	hasType        bool
	workType       uint32
	anchored       bool
	batch          uint32
	result         bool
	res            wire.SolveResultRow
}

// machineView 是父解在各设备上的正长自制占用：本趟排出结果、本卡固定安排、范围外占用三类正长段计入忙时，再与纯换型背景
// ChangeoverBg 按 (开工, 完工, OpID) 去重归并进邻接序列（与 decode/changeover.go 同口径）；点事件与外协不在。
type machineView struct {
	segs [][]machineSeg
	busy []int64
}

// machineView 建父解 cur 的机台视图：先合并本趟排出结果、固定安排与范围外占用三类正长段并仅对三类累计忙时，再按 (开工, 完工, OpID)
// 线性归并纯换型背景 ChangeoverBg（同键保留已有段不重复插段、不增忙时；独立纯背景仅入邻接序列、不增忙时）。
func (o *ops) machineView(cur *attempt) machineView {
	req := o.card.Request()
	v := machineView{segs: make([][]machineSeg, o.card.ResourceCount()), busy: make([]int64, o.card.ResourceCount())}
	add := func(m model.ResourceID, s machineSeg) {
		if s.startUs < s.endUs {
			v.segs[m] = append(v.segs[m], s)
			v.busy[m] += s.endUs - s.startUs
		}
	}
	own := func(op uint32, startUs, endUs int64) machineSeg {
		row := &req.SolveOps[op]
		return machineSeg{
			startUs: startUs, endUs: endUs, opID: row.OpID, hasType: row.HasWorkType, workType: row.WorkTypeIdx,
			anchored: len(o.card.PendingOps(row.BatchIdx)) > 0, batch: row.BatchIdx,
		}
	}
	for _, r := range cur.out.Results {
		if m, _ := o.card.ResultResources(r); m != model.NoResource {
			s := own(r.OpIdx, r.StartUs, r.EndUs)
			s.result, s.res = true, r
			add(m, s)
		}
	}
	for k, seed := range o.card.Seeds() {
		for _, occ := range o.card.CardSeedOccupancies(k) {
			add(occ.Machine, own(seed.OpIdx, occ.StartUs, occ.EndUs))
		}
	}
	for j, out := range req.SolveOutside {
		m, _ := o.card.OutsideResources(j)
		add(m, machineSeg{startUs: out.StartUs, endUs: out.EndUs, opID: out.OpID, hasType: out.HasWorkType, workType: out.WorkTypeIdx})
	}
	for m := model.ResourceID(0); o.card.IsMachine(m); m++ {
		slices.SortFunc(v.segs[m], func(a, b machineSeg) int {
			return cmp.Or(cmp.Compare(a.startUs, b.startUs), cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.opID, b.opID))
		})
		v.segs[m] = mergeChangeoverBg(v.segs[m], o.card.ChangeoverBg(m))
	}
	return v
}

// mergeChangeoverBg 将已按 (开工, 完工, OpID) 升序排好的单机占用段与纯换型背景线性归并：同键保留已有段，独立纯背景仅补入邻接序列。
func mergeChangeoverBg(segs []machineSeg, bgs []wire.SolveChangeoverBgRow) []machineSeg {
	if len(bgs) == 0 {
		return segs
	}
	out := make([]machineSeg, 0, len(segs)+len(bgs))
	i, j := 0, 0
	for i < len(segs) && j < len(bgs) {
		s, bg := segs[i], bgs[j]
		c := cmp.Or(cmp.Compare(s.startUs, bg.StartUs), cmp.Compare(s.endUs, bg.EndUs), cmp.Compare(s.opID, bg.OpID))
		switch {
		case c < 0:
			out = append(out, s)
			i++
		case c > 0:
			out = append(out, machineSeg{startUs: bg.StartUs, endUs: bg.EndUs, opID: bg.OpID, hasType: bg.HasWorkType, workType: bg.WorkTypeIdx})
			j++
		default:
			out = append(out, s)
			i++
			j++
		}
	}
	out = append(out, segs[i:]...)
	for ; j < len(bgs); j++ {
		bg := bgs[j]
		out = append(out, machineSeg{startUs: bg.StartUs, endUs: bg.EndUs, opID: bg.OpID, hasType: bg.HasWorkType, workType: bg.WorkTypeIdx})
	}
	return out
}

// repairCursor 是一个方向的精英修补游标，绑定父解序号 seq：moves 是该父解在各活跃维度交错排好的候选，next 是下一条。
type repairCursor struct {
	seq   uint32
	moves []proposal
	next  int
}

// repairHasPending 判定方向 dir 在父解序号 seq 上是否仍有未耗尽的精英修补候选（父解换新或游标未见底）。
func (o *ops) repairHasPending(dir wire.SolveObjective, seq uint32) bool {
	rc := &o.repairs[dir]
	return rc.seq != seq || rc.next < len(rc.moves)
}

// repair 是精英修补的一代：父解 cur 换了就为它重建候选表，再沿游标逐条过全卡去重表，收到满或见底为止。
func (o *ops) repair(dir wire.SolveObjective, cur *attempt, g *gather) {
	rc := &o.repairs[dir]
	if rc.seq != cur.seq {
		*rc = repairCursor{seq: cur.seq, moves: o.repairMoves(dir, cur)}
	}
	for !g.full() && rc.next < len(rc.moves) {
		o.offer(g, rc.moves[rc.next])
		rc.next++
	}
}

// repairMoves 生成父解 cur 在方向 dir 上的分决策空间修补候选，再按批次/图/资源三路交错：
//   - 资源修补：单点 Pin 替换，保持派工模式与图优先秩不变，沿用父解来源档案（活动分件图换型方向继承父解全量钉选保护聚类）；
//   - 批次顺序与跨模式投影（仅非分件图且可移动批次 ≥ 2）：SGS 父解先产出纯跨模式批次序投影，换型做同工种 A-B-A 聚类加少量拖期前移，
//     其余方向做目标导向拖期前移，批次序父解补风险批邻接优先的相邻交换；
//   - 图级拓扑前移（带图优先秩或活动分件图、非换型方向、GraphMode 且待排工序 ≥ 2）：逾期/失败批次工序前移至最晚前道之后并解钉。
func (o *ops) repairMoves(dir wire.SolveObjective, cur *attempt) []proposal {
	facts := o.batchFacts(cur)
	isPiece := o.card.PieceGraph()
	isRanked := cur.dec.GraphRanks != nil
	isSGS := cur.dec.Mode == wire.SolveDispatchSgs

	var view machineView
	var resMoves []proposal
	if dir == wire.SolveObjMinChangeover {
		view = o.machineView(cur)
		resMoves = o.changeoverResourceMoves(cur, &view)
	} else {
		resMoves = o.tardyResourceMoves(dir, cur, facts)
	}

	var ordMoves []proposal
	if !isPiece {
		order := o.actualBatchOrder(cur)
		if len(order) >= 2 {
			baseBO := withRule(cur.dec, ruleSpec{rule: wire.SolveRuleSlack})
			baseBO.Mode, baseBO.GraphRanks, baseBO.Pins = wire.SolveDispatchBatchOrder, nil, nil
			if isSGS {
				proj := baseBO
				proj.BatchOrder = order
				ordMoves = append(ordMoves, proposal{dec: proj})
			}
			if dir == wire.SolveObjMinChangeover {
				ordMoves = append(ordMoves, o.clusterChangeoverMoves(&view, order, baseBO)...)
				ordMoves = append(ordMoves, o.tardyPullMoves(dir, facts, order, baseBO, changeoverTardyPullLimit)...)
			} else {
				ordMoves = append(ordMoves, o.tardyPullMoves(dir, facts, order, baseBO, tardyPullLimit)...)
			}
			if !isSGS {
				ordMoves = append(ordMoves, adjacentSwapProposals(order, facts, baseBO, batchRepairCap-len(ordMoves))...)
			}
		}
	}

	var graphMoves []proposal
	if (isRanked || isPiece) && dir != wire.SolveObjMinChangeover && len(o.pending) >= 2 {
		graphMoves = o.graphPromoteMoves(cur, facts)
	}

	return interleave3(ordMoves, graphMoves, resMoves)
}

// adjacentSwapProposals 是批次序 order 上的相邻交换候选：挨着风险批（拖期最大的 riskyBatches 个）的相邻对在前，总条数不超过 capLimit。
func adjacentSwapProposals(order []uint32, facts []batchFact, base decode.Decision, capLimit int) []proposal {
	nb := len(order)
	var risky []int
	for i, b := range order {
		if facts[b].tardinessUs() > 0 {
			risky = append(risky, i)
		}
	}
	slices.SortStableFunc(risky, func(a, b int) int {
		return cmp.Compare(facts[order[b]].tardinessUs(), facts[order[a]].tardinessUs())
	})
	risky = risky[:min(riskyBatches, len(risky))]
	near := make([]bool, nb)
	for _, i := range risky {
		near[i] = true
	}
	var out []proposal
	for _, want := range [2]bool{true, false} {
		for i := range nb - 1 {
			if len(out) >= capLimit {
				return out
			}
			if (near[i] || near[i+1]) == want {
				d := base
				d.BatchOrder = moved(order, i, i+1)
				out = append(out, proposal{dec: d})
			}
		}
	}
	return out
}

// clusterChangeoverMoves 在机台时间线上找同工种被异工种隔开的 A-B-A 段对，把靠后的同工种锚点批次拉到前一批次之后（上限
// changeoverClusterLimit）。
func (o *ops) clusterChangeoverMoves(v *machineView, order []uint32, base decode.Decision) []proposal {
	place := make([]int, len(o.card.Request().SolveBatches))
	for i, b := range order {
		place[b] = i
	}
	var out []proposal
	for _, segs := range v.segs {
		for i := 0; i < len(segs) && len(out) < changeoverClusterLimit; i++ {
			a := &segs[i]
			if !a.hasType || !a.anchored {
				continue
			}
			sawDiff := false
			for j := i + 1; j < len(segs); j++ {
				b := &segs[j]
				if !b.hasType {
					continue
				}
				if b.workType != a.workType {
					sawDiff = true
					continue
				}
				if sawDiff && b.anchored && b.batch != a.batch {
					pa, pb := place[a.batch], place[b.batch]
					if pb > pa+1 {
						d := base
						d.BatchOrder = moved(order, pb, pa+1)
						out = append(out, proposal{dec: d})
					}
					break
				}
			}
		}
	}
	return out
}

// tardyPullMoves 按方向目标把逾期或失败批次前移到 {0, pos/2, max(pos-4, 0)}（无逾期时改按最晚完工前移），上限 limit。
func (o *ops) tardyPullMoves(dir wire.SolveObjective, facts []batchFact, order []uint32, base decode.Decision, limit int) []proposal {
	req := o.card.Request()
	type cand struct {
		pos    int
		key    int64
		finish int64
	}
	var cands []cand
	for pos, b := range order {
		f := &facts[b]
		if !f.overdue() && !f.failed {
			continue
		}
		tard := f.tardinessUs()
		var key int64
		switch dir {
		case wire.SolveObjMinOverdue:
			key = -tard
		case wire.SolveObjMinWeightedTardiness:
			key = tard * decode.PriorityWeight(req.SolveBatches[b].Priority)
		case wire.SolveObjMinTardiness, wire.SolveObjMinChangeover:
			key = tard
		}
		cands = append(cands, cand{pos: pos, key: key, finish: f.finishUs})
	}
	if len(cands) == 0 {
		for pos, b := range order {
			if facts[b].hasFinish {
				cands = append(cands, cand{pos: pos, key: facts[b].finishUs, finish: facts[b].finishUs})
			}
		}
	}
	slices.SortStableFunc(cands, func(a, b cand) int {
		return cmp.Or(cmp.Compare(b.key, a.key), cmp.Compare(b.finish, a.finish), cmp.Compare(a.pos, b.pos))
	})
	var out []proposal
	for _, c := range cands {
		if len(out) >= limit {
			break
		}
		if c.pos == 0 {
			continue
		}
		targets := []int{0, c.pos / 2, max(c.pos-4, 0)}
		slices.Sort(targets)
		for _, to := range slices.Compact(targets) {
			if len(out) >= limit {
				break
			}
			d := base
			d.BatchOrder = moved(order, c.pos, to)
			out = append(out, proposal{dec: d})
		}
	}
	return out
}

// pickResourceAlt 从至少两对互异候选配对 cands 里为当前 (curM, curP) 选一条替代配对：优先换设备，否则全在同设备上且人员互异，
// 取首对人员不同的配对。
func pickResourceAlt(cands []decode.Pin, curM, curP model.ResourceID) decode.Pin {
	for _, alt := range cands {
		if alt.Machine != curM {
			return alt
		}
	}
	if cands[0].Operator != curP {
		return cands[0]
	}
	return cands[1]
}

// pickChangeoverAlt 在换型方向选一条替代配对：优先换向已跑同工种 workType 的异机台，其次走 pickResourceAlt。
func pickChangeoverAlt(cands []decode.Pin, curM, curP model.ResourceID, workType uint32, machHasType map[uint64]bool) decode.Pin {
	for _, alt := range cands {
		if alt.Machine != curM && machHasType[uint64(alt.Machine)<<32|uint64(workType)] {
			return alt
		}
	}
	return pickResourceAlt(cands, curM, curP)
}

// changeoverResourceMoves 生成换型方向的单点资源修补候选：挑机台视图上相邻异工种段的涉及结果工序，按机台忙时降序、工序升序，
// 优先换向已跑同工种的异机台；PieceGraph 下继承父解全量钉选保护聚类且上限为 genSlots；只改 Pins 并沿用父解 hasProfile/profile。
func (o *ops) changeoverResourceMoves(cur *attempt, view *machineView) []proposal {
	base := cur.dec
	limit := resourceRepairChangeover
	if cur.dec.GraphRanks != nil && !o.card.PieceGraph() {
		limit = resourceRepairRanked
	}
	if o.card.PieceGraph() {
		base.Pins = o.inheritedPins(cur)
		limit = genSlots
	}

	type chgTarget struct {
		op       uint32
		busy     int64
		curM     model.ResourceID
		curP     model.ResourceID
		workType uint32
	}
	var targets []chgTarget
	for m, segs := range view.segs {
		for j := 1; j < len(segs); j++ {
			x, y := &segs[j-1], &segs[j]
			if x.hasType && y.hasType && x.workType != y.workType {
				if y.result && len(o.pairs[y.res.OpIdx]) > 0 {
					_, p := o.card.ResultResources(y.res)
					targets = append(targets, chgTarget{op: y.res.OpIdx, busy: view.busy[m], curM: model.ResourceID(m), curP: p, workType: y.workType})
				}
				if x.result && len(o.pairs[x.res.OpIdx]) > 0 {
					_, p := o.card.ResultResources(x.res)
					targets = append(targets, chgTarget{op: x.res.OpIdx, busy: view.busy[m], curM: model.ResourceID(m), curP: p, workType: x.workType})
				}
			}
		}
	}
	slices.SortStableFunc(targets, func(a, b chgTarget) int {
		return cmp.Or(cmp.Compare(b.busy, a.busy), cmp.Compare(a.op, b.op))
	})

	machHasType := make(map[uint64]bool)
	for m, segs := range view.segs {
		for _, s := range segs {
			if s.hasType {
				machHasType[uint64(m)<<32|uint64(s.workType)] = true
			}
		}
	}

	seenOp := make([]bool, o.card.OpCount())
	var out []proposal
	for _, t := range targets {
		if len(out) >= limit {
			break
		}
		if seenOp[t.op] {
			continue
		}
		seenOp[t.op] = true
		chosen := pickChangeoverAlt(o.pairs[t.op], t.curM, t.curP, t.workType, machHasType)
		out = append(out, proposal{dec: withPin(base, chosen), hasProfile: cur.hasProfile, profile: cur.profile})
	}
	return out
}

// tardyResourceMoves 生成非换型方向的单点资源修补候选：只改 Pins，沿用父解 hasProfile/profile；按
// (tardy desc, primary desc, endUs desc, op asc) 分组排序（不变量：整体时间平移不改变排序，见 [TestResourceMovesTimeShiftInvariant]）。
func (o *ops) tardyResourceMoves(dir wire.SolveObjective, cur *attempt, facts []batchFact) []proposal {
	limit := resourceRepairDefault
	if cur.dec.GraphRanks != nil && !o.card.PieceGraph() {
		limit = resourceRepairRanked
	}
	req := o.card.Request()
	type opTarget struct {
		op      uint32
		tardy   bool
		primary int64
		endUs   int64
		curM    model.ResourceID
		curP    model.ResourceID
	}
	var targets []opTarget
	for _, r := range cur.out.Results {
		if len(o.pairs[r.OpIdx]) == 0 {
			continue
		}
		row := &req.SolveOps[r.OpIdx]
		f := &facts[row.BatchIdx]
		m, p := o.card.ResultResources(r)
		tard := f.tardinessUs()
		isTardy := tard > 0
		prim := tard
		if isTardy && dir == wire.SolveObjMinWeightedTardiness {
			prim *= decode.PriorityWeight(req.SolveBatches[row.BatchIdx].Priority)
		}
		targets = append(targets, opTarget{op: r.OpIdx, tardy: isTardy, primary: prim, endUs: r.EndUs, curM: m, curP: p})
	}
	slices.SortStableFunc(targets, func(a, b opTarget) int {
		if a.tardy != b.tardy {
			if a.tardy {
				return -1
			}
			return 1
		}
		if a.tardy {
			return cmp.Or(cmp.Compare(b.primary, a.primary), cmp.Compare(b.endUs, a.endUs), cmp.Compare(a.op, b.op))
		}
		return cmp.Or(cmp.Compare(b.endUs, a.endUs), cmp.Compare(a.op, b.op))
	})
	var out []proposal
	for _, t := range targets {
		if len(out) >= limit {
			break
		}
		chosen := pickResourceAlt(o.pairs[t.op], t.curM, t.curP)
		out = append(out, proposal{dec: withPin(cur.dec, chosen), hasProfile: cur.hasProfile, profile: cur.profile})
	}
	return out
}

// graphPromoteMoves 把逾期或失败批次的待排工序按拖期降序在拓扑序里前移到最晚前道之后 lo（lo < p），重建 GraphRanks 并解钉该工序。
func (o *ops) graphPromoteMoves(cur *attempt, facts []batchFact) []proposal {
	seq := o.decodedOrder(cur)
	req := o.card.Request()
	var picks []int
	for _, k := range seq {
		b := req.SolveOps[o.pending[k]].BatchIdx
		if facts[b].overdue() || facts[b].failed {
			picks = append(picks, k)
		}
	}
	slices.SortStableFunc(picks, func(a, b int) int {
		ba, bb := req.SolveOps[o.pending[a]].BatchIdx, req.SolveOps[o.pending[b]].BatchIdx
		return cmp.Compare(facts[bb].tardinessUs(), facts[ba].tardinessUs())
	})
	var out []proposal
	for _, k := range picks {
		if len(out) >= graphPromoteLimit {
			break
		}
		p := slices.Index(seq, k)
		lo := 0
		for i := range p {
			if slices.Contains(o.flow.pred[k], seq[i]) {
				lo = i + 1
			}
		}
		if lo >= p {
			continue
		}
		kept := moved(seq, p, lo)
		ranks := make([]uint32, o.card.OpCount())
		for i, q := range kept {
			ranks[o.pending[q]] = uint32(i)
		}
		dec := cur.dec
		dec.GraphRanks = ranks
		dec.Pins = slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(pin decode.Pin) bool { return pin.Op == o.pending[k] })
		out = append(out, proposal{dec: dec})
	}
	return out
}

// moved 把 order 第 from 位的元素移到第 to 位（其余保持相对次序），写在新切片里返回。
func moved[T any](order []T, from, to int) []T {
	buf := slices.Clone(order)
	return slices.Insert(slices.Delete(buf, from, from+1), to, order[from])
}

// interleave3 把 a、b、c 三张候选表逐条交错，较长的余下部分依次接在末尾。
func interleave3(a, b, c []proposal) []proposal {
	n := max(len(a), max(len(b), len(c)))
	out := make([]proposal, 0, len(a)+len(b)+len(c))
	for i := range n {
		if i < len(a) {
			out = append(out, a[i])
		}
		if i < len(b) {
			out = append(out, b[i])
		}
		if i < len(c) {
			out = append(out, c[i])
		}
	}
	return out
}
