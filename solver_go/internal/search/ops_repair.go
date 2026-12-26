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
	graphPromoteLimit        = 10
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

// machineSeg 是机台视图里的一条正长自制占用段：batch 为本卡工序批次下标 + 1（0 表示范围外占用或纯换型背景，是否可作换型锚点由其在
// 可移动批次序里的位置决定）；result 时 res 是它所在的本趟排出结果行。
type machineSeg struct {
	startUs, endUs int64
	opID           int64
	hasType        bool
	workType       uint32
	batch          uint32
	billable       bool // 进入本段的换型计入父解目标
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
			billable: true, batch: row.BatchIdx + 1,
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
		s := machineSeg{startUs: out.StartUs, endUs: out.EndUs, opID: out.OpID, hasType: out.HasWorkType, workType: out.WorkTypeIdx}
		if owner := o.card.OutsideOwner(j); owner >= 0 {
			// ScheduledOps 含本卡种子和本趟成功工序。
			_, s.billable = slices.BinarySearch(cur.out.Scope.ScheduledOps, uint32(owner))
		}
		add(m, s)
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
//   - 资源修补：单点 Pin 替换，保持派工模式与图优先秩不变，沿用父解来源档案（换型方向优先消异工种相邻切换，活动分件图继承全量
//     钉选保护聚类；其余方向先卸载关键链资源阻塞者，不足基础上限时按风险工序补齐）；
//   - 批次顺序与跨模式投影（仅非分件图且可移动批次 ≥ 2）：SGS 父解先产出纯跨模式批次序投影，换型做同工种 A-B-A 聚类加少量拖期前移，
//     其余方向做目标导向拖期前移，批次序父解补风险批邻接优先的相邻交换；
//   - 图级拓扑前移（工序空间、非换型方向且待排工序 ≥ 2）：先沿关键链阻塞边把受阻工序及必要祖先前移到阻塞者之前，再按风险工序前移至
//     最晚前道之后，并解钉被移动工序。
func (o *ops) repairMoves(dir wire.SolveObjective, cur *attempt) []proposal {
	facts := o.parent(cur).facts
	isPiece := o.card.PieceGraph()
	isSGS := cur.dec.Mode == wire.SolveDispatchSgs

	var view machineView
	var resMoves []proposal
	if dir == wire.SolveObjMinChangeover {
		view = o.machineView(cur)
		resMoves = o.changeoverResourceMoves(cur, &view)
	} else {
		resMoves = o.tardyResourceMoves(dir, cur)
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
	if o.useOpSpace(cur) && dir != wire.SolveObjMinChangeover && len(o.pending) >= 2 {
		graphMoves = o.graphPromoteMoves(cur, o.critical(dir, cur))
	}

	return interleave3(ordMoves, graphMoves, resMoves)
}

// adjacentSwapProposals 是批次序 order 上的相邻交换候选：挨着风险批（拖期最大的 riskyBatches 个）的相邻对在前，总条数不超过 capLimit。
func adjacentSwapProposals(order []uint32, facts []batchFact, base decode.Decision, capLimit int) []proposal {
	nb := len(order)
	var risky []int
	for i, b := range order {
		if facts[b].overdue() {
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

// clusterChangeoverMoves 在机台时间线上找同工种被异工种隔开的 A-B-A 段对，把靠后的同工种可移动锚点批次拉到前一批次之后（上限
// changeoverClusterLimit）。place 按 batch（批次下标 + 1）存其在 order 里的 1-based 位置，0 表示非可移动锚点。
func (o *ops) clusterChangeoverMoves(v *machineView, order []uint32, base decode.Decision) []proposal {
	place := make([]int, len(o.card.Request().SolveBatches)+1)
	for i, b := range order {
		place[b+1] = i + 1
	}
	var out []proposal
	for _, segs := range v.segs {
		for i := 0; i < len(segs) && len(out) < changeoverClusterLimit; i++ {
			a := &segs[i]
			pa := place[a.batch]
			if !a.hasType || pa == 0 {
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
				if pb := place[b.batch]; sawDiff && pb != 0 && b.batch != a.batch {
					if pb > pa+1 {
						d := base
						d.BatchOrder = moved(order, pb-1, pa)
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
		key := f.priorityKey(dir, req.SolveBatches[b].Priority)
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

// changeoverResourceMoves 生成换型方向的单点资源修补候选：挑计入目标的相邻异工种切换涉及的结果工序，按机台忙时降序、工序升序，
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
			if y.billable && x.hasType && y.hasType && x.workType != y.workType {
				for _, s := range [2]*machineSeg{y, x} {
					if s.result && len(o.pairs[s.res.OpIdx]) > 0 {
						_, p := o.card.ResultResources(s.res)
						targets = append(targets, chgTarget{op: s.res.OpIdx, busy: view.busy[m], curM: model.ResourceID(m), curP: p, workType: s.workType})
					}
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

// 先释放挡住下游的资源（因果上限 8），不足基础上限时再按风险工序补齐。两种排序都只比较时差或完工先后。
func (o *ops) tardyResourceMoves(dir wire.SolveObjective, cur *attempt) []proposal {
	if !o.card.Request().AutoAssign {
		return nil
	}
	c := o.critical(dir, cur)
	baseLimit := resourceRepairDefault
	if cur.dec.GraphRanks != nil && !o.card.PieceGraph() {
		baseLimit = resourceRepairRanked
	}
	const causalLimit = 8
	var out []proposal
	offer := func(pin decode.Pin) {
		out = append(out, proposal{dec: withPin(cur.dec, pin), hasProfile: cur.hasProfile, profile: cur.profile})
	}
	offered := make([]bool, o.card.OpCount())
	type alt struct {
		pin          decode.Pin
		released     int
		machineBusy  int64
		operatorBusy int64
		operatorCap  uint8
	}
	var alts []alt
	for _, op := range c.anchors {
		side := c.sides[op]
		if side == 0 || len(o.pairs[op]) == 0 {
			continue
		}
		m, w := o.card.ResultResources(cur.out.Results[c.resultAt[op]-1])
		alts = alts[:0]
		for _, pin := range o.pairs[op] {
			score := 0
			if side&machineSide != 0 && pin.Machine != m {
				score++
			}
			if side&operatorSide != 0 && pin.Operator != w {
				score++
			}
			if score > 0 {
				alts = append(alts, alt{pin, score, c.busy[pin.Machine], c.busy[pin.Operator], o.card.Capacity(pin.Operator)})
			}
		}
		slices.SortStableFunc(alts, func(a, b alt) int {
			return cmp.Or(cmp.Compare(b.released, a.released),
				model.CompareNormalizedBusy(a.machineBusy, a.operatorBusy, a.operatorCap, b.machineBusy, b.operatorBusy, b.operatorCap))
		})
		for _, a := range alts[:min(2, len(alts))] {
			offered[op] = true
			offer(a.pin)
			if len(out) == causalLimit {
				return out
			}
		}
	}
	req := o.card.Request()
	type target struct {
		op             uint32
		risky          bool
		primary, endUs int64
	}
	var targets []target
	for _, r := range cur.out.Results {
		op := r.OpIdx
		if len(o.pairs[op]) == 0 || offered[op] {
			continue
		}
		b := req.SolveOps[op].BatchIdx
		f := &c.facts[b]
		targets = append(targets, target{op, f.overdue() || f.failed, f.priorityKey(dir, req.SolveBatches[b].Priority), r.EndUs})
	}
	slices.SortFunc(targets, func(a, b target) int {
		if a.risky != b.risky {
			if a.risky {
				return -1
			}
			return 1
		}
		return cmp.Or(cmp.Compare(b.primary, a.primary), cmp.Compare(b.endUs, a.endUs), cmp.Compare(a.op, b.op))
	})
	for _, t := range targets {
		if len(out) >= baseLimit {
			break
		}
		m, w := o.card.ResultResources(cur.out.Results[c.resultAt[t.op]-1])
		offer(pickResourceAlt(o.pairs[t.op], m, w))
	}
	return out
}

// 沿阻塞边逆扫区间，只搬走受阻工序及其必要祖先，保持两组内部的拓扑次序。
func (o *ops) graphPromoteMoves(cur *attempt, c *criticalChain) []proposal {
	seq, pos := c.order, c.positions
	var out []proposal
	marked := make([]bool, len(seq))
	offer := func(order []int) {
		dec := o.withDispatchOrder(cur.dec, order)
		dec.Pins = slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(pin decode.Pin) bool { return marked[o.pos[pin.Op]] })
		out = append(out, proposal{dec: dec})
	}
	for _, edge := range c.edges {
		u, v := o.pos[edge.from], o.pos[edge.to]
		lo, hi := pos[u], pos[v]
		clear(marked)
		marked[v] = true
		size := 1
		for i := hi; i > lo && size <= 16 && !marked[u]; i-- {
			if marked[seq[i]] {
				for _, p := range o.flow.pred[seq[i]] {
					if pos[p] >= lo && !marked[p] {
						marked[p] = true
						size++
					}
				}
			}
		}
		if marked[u] || size > 16 {
			continue
		}
		order := slices.Clone(seq)
		left, right := lo, lo+size
		for _, k := range seq[lo : hi+1] {
			if marked[k] {
				order[left] = k
				left++
			} else {
				order[right] = k
				right++
			}
		}
		marked[u] = true
		offer(order)
		if len(out) == graphPromoteLimit {
			return out
		}
	}
	clear(marked)
	for _, k := range c.picks {
		lo := 0
		for _, p := range o.flow.pred[k] {
			lo = max(lo, pos[p]+1)
		}
		if lo < pos[k] {
			marked[k] = true
			offer(moved(seq, pos[k], lo))
			marked[k] = false
			if len(out) == graphPromoteLimit {
				break
			}
		}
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

func (f *batchFact) priorityKey(dir wire.SolveObjective, priority wire.SolvePriority) int64 {
	key := f.tardinessUs()
	switch dir {
	case wire.SolveObjMinOverdue:
		key = -key
		if f.failed {
			key = 1
		}
	case wire.SolveObjMinWeightedTardiness:
		key *= decode.PriorityWeight(priority)
	case wire.SolveObjMinTardiness, wire.SolveObjMinChangeover:
	}
	return key
}

const (
	machineSide  uint8 = 1
	operatorSide uint8 = 2
)

type blockerEdge struct{ from, to uint32 }

type criticalChain struct {
	parentView
	anchors []uint32
	sides   []uint8
	edges   []blockerEdge
}

// 风险批取失败工序（连带跳过归一到根失败）和最后派完的待排工序。全按期时只从严格超出固定终点的可变终点出发。
func (c *criticalChain) trace(card *model.CardEnv, dir wire.SolveObjective, out *decode.Outcome) {
	req := card.Request()
	seen := make([]bool, card.OpCount())
	add := func(op uint32) bool {
		if !seen[op] && len(c.anchors) < 36 {
			seen[op] = true
			c.anchors = append(c.anchors, op)
		}
		return seen[op]
	}
	if c.risky {
		var batches []uint32
		for _, b := range card.MovableBatches() {
			if f := &c.facts[b]; f.overdue() || f.failed {
				batches = append(batches, b)
			}
		}
		key := func(b uint32) int64 { return c.facts[b].priorityKey(dir, req.SolveBatches[b].Priority) }
		slices.SortStableFunc(batches, func(a, b uint32) int {
			return cmp.Or(cmp.Compare(key(b), key(a)), cmp.Compare(c.facts[b].finishUs, c.facts[a].finishUs))
		})
		for _, b := range batches[:min(6, len(batches))] {
			for _, f := range out.Failures {
				if req.SolveOps[f.OpIdx].BatchIdx == b {
					op := f.OpIdx
					if f.HasSourceOp {
						op = f.SourceOpIdx
					}
					add(op)
				}
			}
			if i := c.facts[b].last; i >= 0 {
				add(out.Results[i].OpIdx)
			}
		}
	} else if len(out.Results) > 0 {
		resEnd := out.Results[0].EndUs
		for _, r := range out.Results[1:] {
			resEnd = max(resEnd, r.EndUs)
		}
		seeds := card.Seeds()
		fixedDominates := false
		if len(seeds) > 0 {
			seedEnd := seeds[0].EndUs
			for _, s := range seeds[1:] {
				seedEnd = max(seedEnd, s.EndUs)
			}
			fixedDominates = seedEnd >= resEnd
		}
		if !fixedDominates {
			for _, r := range out.Results {
				if r.EndUs == resEnd {
					add(r.OpIdx)
				}
			}
		}
	}
	// anchors 同时是 BFS 队列。只保留每个资源前驱的一条边，两侧并列时合并掩码。
	head := 0
	for depth := 0; depth < 5 && head < len(c.anchors); depth++ {
		for stop := len(c.anchors); head < stop; head++ {
			op := c.anchors[head]
			b := c.blockers[op]
			if u := b.MachBlocker; u >= 0 && add(uint32(u)) {
				c.sides[u] |= machineSide
				c.edges = append(c.edges, blockerEdge{uint32(u), op})
			}
			for i := range b.OperBlockers.N {
				u := b.OperBlockers.Ops[i]
				if add(uint32(u)) {
					c.sides[u] |= operatorSide
					if u != b.MachBlocker {
						c.edges = append(c.edges, blockerEdge{uint32(u), op})
					}
				}
			}
			if !b.HasRelease {
				continue
			}
			var preds []uint32
			if card.GraphMode() {
				preds = card.DispatchPreds(int(op))
			} else {
				rows := card.PendingOps(req.SolveOps[op].BatchIdx)
				var i int
				if row := &req.SolveOps[op]; row.HasExtGroup && card.IsMovableExtGroup(row.ExtGroupIdx) {
					i = slices.IndexFunc(rows, func(r uint32) bool {
						return req.SolveOps[r].HasExtGroup && req.SolveOps[r].ExtGroupIdx == row.ExtGroupIdx
					})
				} else {
					i = slices.Index(rows, op)
				}
				if i > 0 {
					preds = rows[i-1 : i]
				}
			}
			for _, p := range preds {
				if i := c.resultAt[p]; i > 0 && out.Results[i-1].EndUs >= b.ReleaseUs {
					add(p)
				}
			}
		}
	}
}
