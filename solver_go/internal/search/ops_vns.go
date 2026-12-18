package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// vnsMove 是 VNS 的一种业务移动（资源替换归精英修补）。
type vnsMove uint8

const (
	moveTardyWindow vnsMove = iota
	moveTimeWindow
	moveCriticalChain
	moveBottleneck
	moveChangeover
)

// pullBy 是业务移动把选中批次前移的位数。
const pullBy = 2

// vnsPlan 是方向 dir 的业务移动次序：方向偏好的移动在前，其余按注册表序。
func vnsPlan(dir wire.SolveObjective) []vnsMove {
	var plan []vnsMove
	switch dir {
	case wire.SolveObjMinOverdue, wire.SolveObjMinTardiness:
		plan = []vnsMove{moveTardyWindow, moveTimeWindow, moveCriticalChain, moveBottleneck, moveChangeover}
	case wire.SolveObjMinWeightedTardiness:
		plan = []vnsMove{moveTardyWindow, moveCriticalChain, moveBottleneck, moveChangeover, moveTimeWindow}
	case wire.SolveObjMinChangeover:
		plan = []vnsMove{moveChangeover, moveCriticalChain, moveTardyWindow, moveBottleneck, moveTimeWindow}
	}
	return plan
}

// vnsCursor 是一个方向的 VNS 游标：绑定父解序号 seq，moves 是父解上的确定性邻域，next 是下一条。
type vnsCursor struct {
	seq   uint32
	moves []proposal
	next  int
}

// vns 是 VNS 的一代：当前解 cur 换了就为它重建确定性邻域，沿游标收到满或见底；见底后本代还差 rem 个就做至多 rem 次随机扰动
// 尝试（取本代随机流 r），撞去重表的照常计复用、不补抽。
func (o *ops) vns(dir wire.SolveObjective, cur *attempt, r *rng, g *gather) {
	vc := &o.vnss[dir]
	if vc.seq != cur.seq {
		*vc = vnsCursor{seq: cur.seq, moves: o.vnsMoves(dir, cur)}
	}
	for !g.full() && vc.next < len(vc.moves) {
		o.offer(g, vc.moves[vc.next])
		vc.next++
	}
	if !g.full() {
		o.shakes(cur, r, g, g.n-len(g.props))
	}
}

// vnsMoves 是 VNS 在当前解 cur 上的确定性邻域（对任何在任解都按线性解码、不评图，候选沿用 cur 的排序策略、权重、钉选与已解码的批
// 次次序，不带图优先秩与来源档案）：SGS 解换派工规则（规则池里 cur 规则之外的各条）；批次序解按方向次序做业务移动（可移动批次不足
// 两个时没有），与 cur 或彼此相同的次序由去重表认作同决策。
func (o *ops) vnsMoves(dir wire.SolveObjective, cur *attempt) []proposal {
	order := decode.BatchSequence(&o.card, &cur.dec)
	base := cur.dec
	base.BatchOrder, base.GraphRanks = order, nil
	var out []proposal
	if cur.dec.Mode == wire.SolveDispatchSgs {
		for _, r := range rulesFrom(ruleSpec{rule: cur.dec.Rule, kNum: cur.dec.AtcKNum, kDen: cur.dec.AtcKDen})[1:] {
			out = append(out, proposal{dec: withRule(base, r)})
		}
		return out
	}
	if len(order) < 2 {
		return nil
	}
	p := vnsParent{results: cur.out.Results, facts: o.batchFacts(cur), view: o.machineView(cur)}
	for _, m := range vnsPlan(dir) {
		if next := o.businessMove(m, order, &p); next != nil {
			d := base
			d.BatchOrder = next
			out = append(out, proposal{dec: d})
		}
	}
	return out
}

// vnsParent 是批次序父解上业务移动共用的事实：排出结果、批次完工事实与机台正长占用视图，每个父解建一次。
type vnsParent struct {
	results []wire.SolveResultRow
	facts   []batchFact
	view    machineView
}

// businessMove 是业务移动 m 在批次次序 order 上的新次序；没有可移动的批次时为 nil。
func (o *ops) businessMove(m vnsMove, order []uint32, p *vnsParent) []uint32 {
	var next []uint32
	switch m {
	case moveTardyWindow:
		next = pullEarlier(order, mostTardy(p.facts, o.card.MovableBatches()))
	case moveTimeWindow:
		next = pullEarlier(order, earliestAtRisk(p.facts, o.card.MovableBatches()))
	case moveCriticalChain:
		next = pullEarlier(order, o.latestBatch(p.results))
	case moveBottleneck:
		next = pullEarlier(order, o.bottleneckBatch(&p.view))
	case moveChangeover:
		next = p.view.changeoverMove(order, len(p.facts))
		if next == nil {
			next = pullEarlier(order, o.latestBatch(p.results))
		}
	}
	return next
}

// pullEarlier 是把批次 b 在 order 里前移 pullBy 位（到队首为止）的新次序；b < 0 表示没有选中批次，为 nil。
func pullEarlier(order []uint32, b int) []uint32 {
	if b < 0 {
		return nil
	}
	i := slices.Index(order, uint32(b))
	return moved(order, i, max(i-pullBy, 0))
}

// mostTardy 是可移动批次 movable（批次下标升序）里逾期的 (拖期, 批次) 最大者（恰在交期上完工的以拖期 0 参选），没有为 −1。
func mostTardy(facts []batchFact, movable []uint32) int {
	best := -1
	for _, b := range movable {
		if facts[b].overdue() && (best < 0 || facts[b].tardinessUs() >= facts[best].tardinessUs()) {
			best = int(b)
		}
	}
	return best
}

// earliestAtRisk 是可移动批次 movable（批次下标升序）里有交期、且逾期或有失败工序的 (排他交期, 批次) 最小者，没有为 −1。
func earliestAtRisk(facts []batchFact, movable []uint32) int {
	best := -1
	for _, b := range movable {
		f := &facts[b]
		if f.hasDue && (f.overdue() || f.failed) && (best < 0 || f.dueUs < facts[best].dueUs) {
			best = int(b)
		}
	}
	return best
}

// later 比较两条结果行的 (完工, 批次, 序号)，供“最晚一行”取最大。
func (o *ops) later(a, b wire.SolveResultRow) int {
	ops := o.card.Request().SolveOps
	x, y := &ops[a.OpIdx], &ops[b.OpIdx]
	return cmp.Or(cmp.Compare(a.EndUs, b.EndUs), cmp.Compare(x.BatchIdx, y.BatchIdx), cmp.Compare(x.Seq, y.Seq))
}

// latestBatch 是结果里最晚一行（按 later 取最大）所在的批次，没有结果为 −1。
func (o *ops) latestBatch(rows []wire.SolveResultRow) int {
	if len(rows) == 0 {
		return -1
	}
	return int(o.card.Request().SolveOps[slices.MaxFunc(rows, o.later).OpIdx].BatchIdx)
}

// machineSeg 是机台视图里的一条正长自制占用段：anchored 时 batch 是它能作换型锚点的批次（本卡有待排工序的批次）；result 时 res 是
// 它所在的本趟排出结果行（可移动；固定安排与范围外占用不是）。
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

// machineView 是父解在各设备上的正长自制占用（瓶颈批与换型块移动读的机台时间线）：本趟排出结果、本卡固定安排与范围外占用三类，点
// 事件与外协不在；按资源号铺开（人员的表恒空），各设备的段按 (开工, 完工, OpID) 排序，busy 是设备忙时。
type machineView struct {
	segs [][]machineSeg
	busy []int64
}

// machineView 建父解 cur 的机台视图。范围外占用计忙时、占时间序，但没有批次身份（OpID 命中暂停工序也不移动）。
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
	for _, segs := range v.segs {
		slices.SortFunc(segs, func(a, b machineSeg) int {
			return cmp.Or(cmp.Compare(a.startUs, b.startUs), cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.opID, b.opID))
		})
	}
	return v
}

// bottleneckBatch 是瓶颈设备上最晚一条本趟结果所在的批次：瓶颈设备在至少有一条本趟结果的设备里按 (忙时, 段数, 设备) 取最大；没有
// 这样的设备为 −1。
func (o *ops) bottleneckBatch(v *machineView) int {
	var used []int
	moves := make([][]wire.SolveResultRow, len(v.segs))
	for m, segs := range v.segs {
		for _, s := range segs {
			if s.result {
				moves[m] = append(moves[m], s.res)
			}
		}
		if len(moves[m]) > 0 {
			used = append(used, m)
		}
	}
	if len(used) == 0 {
		return -1
	}
	best := slices.MaxFunc(used, func(a, b int) int {
		return cmp.Or(cmp.Compare(v.busy[a], v.busy[b]), cmp.Compare(len(v.segs[a]), len(v.segs[b])), cmp.Compare(a, b))
	})
	return o.latestBatch(moves[best])
}

// changeoverMove 是换型块移动：在批次次序 order（本卡可移动批次的排列，nb 是总批次数）上，按设备升序、设备内按时间序找第一对紧
// 邻、工种都已知且不同、都有锚点批次，且后一段的批次在次序里排在前一段批次之后的段，把后一段的批次移到前一段批次之前；没有这样的
// 换型为 nil。
func (v *machineView) changeoverMove(order []uint32, nb int) []uint32 {
	place := make([]int, nb)
	for i, b := range order {
		place[b] = i
	}
	for _, segs := range v.segs {
		for j := 1; j < len(segs); j++ {
			x, y := &segs[j-1], &segs[j]
			if x.hasType && y.hasType && x.workType != y.workType && x.anchored && y.anchored && place[y.batch] > place[x.batch] {
				return moved(order, place[y.batch], place[x.batch])
			}
		}
	}
	return nil
}

// shakeSpan 是随机扰动强度的周期：第 j 次扰动尝试做 j mod shakeSpan + 1 次随机移动。
const shakeSpan = 8

// shakes 是 VNS 余下槽位的至多 rem 次随机扰动尝试：在 cur 已解码的批次次序上做若干次随机移动，每次以 3/5 交换两个不同位置、2/5 把
// 一个位置的批次插到随机位置；同 vnsMoves 不带图优先秩与来源档案。可移动批次不足两个时没有扰动。
func (o *ops) shakes(cur *attempt, r *rng, g *gather, rem int) {
	order := decode.BatchSequence(&o.card, &cur.dec)
	nb := len(order)
	if nb < 2 {
		return
	}
	for j := range rem {
		next := slices.Clone(order)
		for range j%shakeSpan + 1 {
			if r.below(5) < 3 {
				a, b := r.below(nb), r.below(nb-1)
				if b >= a {
					b++
				}
				next[a], next[b] = next[b], next[a]
			} else {
				next = moved(next, r.below(nb), r.below(nb))
			}
		}
		d := cur.dec
		d.BatchOrder, d.GraphRanks = next, nil
		o.offer(g, proposal{dec: d})
	}
}
