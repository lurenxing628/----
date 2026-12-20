package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

const (
	// featureHourUs 是一小时的微秒数：图加分把以小时计的项（关键路径、后继数）乘它，与以微秒计的下游工时、瓶颈机分同尺度。
	featureHourUs = 3_600_000_000
	// noDueHorizonUs 是没有交期的工序的交期距离与交期预算：10^9 小时。
	noDueHorizonUs = 1_000_000_000 * featureHourUs
	// capacityWindowUs 是剩余产能窗口的上限 30 天。
	capacityWindowUs = 30 * model.DayUs
	// microSeed 是 micro_perturbation 档的扰动种子：编译期常量，同一请求的扰动恒定。
	microSeed = 1
)

// graphFeatures 是本卡待排工序（下标 k 是 ops.pending 的下标）的 GraphReady 特征：v1 加分的四项原值（关键路径上为 1 的 onPath、
// 后继数、下游工时、瓶颈机分，后两项以微秒计）、关键路径位次，按特征视图与特征给出的等价类秩（rankOf），以及两档扰动原值。
type graphFeatures struct {
	onPath, impact, down, bott []int64
	critRank                   []int64
	ranks                      [basisCount][featureCount][]uint32
	jitter, microJitter        []int64
}

// bonus 是 v1 图加分乘以一小时的微秒数再乘 2（w 是 2 倍权重）：关键路径·w0 + 后继数·w1 + 下游小时·w2 + 瓶颈小时·w3。
func (f *graphFeatures) bonus(w [4]int64, k int) int64 {
	return featureHourUs*(w[0]*f.onPath[k]+w[1]*f.impact[k]) + w[2]*f.down[k] + w[3]*f.bott[k]
}

// frac 是非负有理数 n/d（d > 0）。
type frac struct{ n, d uint64 }

func compareFrac(a, b frac) int { return num.CmpFrac(a.n, a.d, b.n, b.d) }

// 临界比的四类（按取值次序）：−inf、有限值、float 最大值、+inf。
const (
	ratioNegInf uint8 = iota
	ratioFinite
	ratioMax
	ratioPosInf
)

// critRatio 是临界比 D/R：有限值是有符号分子 n 与正分母 d，其余类 n = 0、d = 1。
type critRatio struct {
	class uint8
	n     int64
	d     uint64
}

func compareRatio(a, b critRatio) int {
	return cmp.Or(cmp.Compare(a.class, b.class),
		num.MulSigned(a.n, num.U128{Lo: b.d}).Cmp(num.MulSigned(b.n, num.U128{Lo: a.d})))
}

// dueFeature 是一道工序在一个特征视图下的交期特征（时长按微秒，比值按精确有理数）：交期预算 D、松弛 D − R（R 是剩余工作量）、交期
// 压力、可救度、牺牲惩罚、临界比、瓶颈交期门（Q64 定点）与加权交期压力。
type dueFeature struct {
	budget, slack             int64
	pressure, save, sacrifice frac
	ratio                     critRatio
	gate                      num.U128
	weighted                  frac
}

func (o *ops) buildGraphReady() graphReady {
	f := o.graphFeatures()
	ranks := make([][]uint32, len(profileSpecs))
	for _, dir := range specOf(o.card.Request().Objective).targets {
		for _, p := range o.activePool(dir) {
			if ranks[p] == nil {
				ranks[p] = f.profileRanks(profileSpecs[p], o.pending, o.card.OpCount())
			}
		}
	}
	sgs := withRule(o.base, o.rule)
	sgs.Mode = wire.SolveDispatchSgs
	return graphReady{ranks: ranks, sgs: sgs}
}

// graphFeatures 算本卡待排工序的全部 GraphReady 特征，图是 o.flow；工时是自制与单道外协的 WorkUs、合并外协的组总工时；合并外协组
// 共一个工作桶。
func (o *ops) graphFeatures() graphFeatures {
	req := o.card.Request()
	n := len(o.pending)
	dur, bucket, work, lead := o.workBuckets()
	g := &o.flow
	var f graphFeatures
	f.critRank, f.onPath, f.down = g.longest(dur, bucket)
	ones := make([]int64, n)
	for k := range ones {
		ones[k] = 1
	}
	f.impact = g.descendantSums(ones)
	f.bott = o.bottlenecks(dur)
	f.jitter, f.microJitter = make([]int64, n), make([]int64, n)
	for k, row := range o.pending {
		id := req.SolveOps[row].OpID
		f.jitter[k], f.microJitter[k] = jitterOf(id, 0), jitterOf(id, microSeed)
	}

	remS, capS := o.successorWorkload(g, bucket, work, lead)
	remB, capB := o.batchWorkload(bucket, work)
	cv := o.newCapacityView()
	var due [basisCount][]dueFeature
	for v := range basisCount {
		due[v] = make([]dueFeature, n)
	}
	for k := range o.pending {
		due[basisSuccessor][k], due[basisBatch][k] = o.dueFeatures(&cv, k, f.bott[k], remS[k], capS[k], remB[k], capB[k])
	}

	// 两个视图共用一份交期距离秩，按批次交期与固定后道倒推截止的较早者排序。
	deadline := make([]int64, n)
	family := make([][2]uint32, n)
	weightedProc := make([]frac, n)
	hybrid := make([]int64, n)
	for k, row := range o.pending {
		op := &req.SolveOps[row]
		batch := &req.SolveBatches[op.BatchIdx]
		dueUs, known := model.DueExclusive(batch.HasDueDay, batch.DueDay)
		if lf, hasLF := o.card.LatestFinish(int(row)); hasLF {
			if known {
				dueUs = min(dueUs, lf)
			} else {
				dueUs, known = lf, true
			}
		}
		deadline[k] = noDueHorizonUs
		if known {
			deadline[k] = dueUs
		}
		hasType := uint32(1)
		if op.HasWorkType {
			hasType = 0
		}
		family[k] = [2]uint32{hasType, op.WorkTypeIdx}
		weightedProc[k] = frac{n: uint64(dur[k]), d: uint64(decode.PriorityWeight(batch.Priority))}
		hybrid[k] = f.bonus(hybridWeights, k)
	}
	shared := [featureCount][]uint32{
		featDueDeadline:        rankOf(n, compareInt64s(deadline)),
		featProcessing:         rankOf(n, compareInt64s(dur)),
		featWeightedProcessing: rankOf(n, func(a, b int) int { return compareFrac(weightedProc[a], weightedProc[b]) }),
		featFamily:             rankOf(n, func(a, b int) int { return slices.Compare(family[a][:], family[b][:]) }),
		featGraphBonus:         rankOf(n, compareInt64s(hybrid)),
	}
	for v := range basisCount {
		d := due[v]
		r := shared
		rem := remS
		if basis(v) == basisBatch {
			rem = remB
		}
		r[featRemaining] = rankOf(n, compareInt64s(rem))
		r[featDueBudget] = rankOf(n, func(a, b int) int { return cmp.Compare(d[a].budget, d[b].budget) })
		r[featSlack] = rankOf(n, func(a, b int) int { return cmp.Compare(d[a].slack, d[b].slack) })
		r[featDuePressure] = rankOf(n, func(a, b int) int { return compareFrac(d[a].pressure, d[b].pressure) })
		r[featSaveability] = rankOf(n, func(a, b int) int { return compareFrac(d[a].save, d[b].save) })
		r[featSacrifice] = rankOf(n, func(a, b int) int { return compareFrac(d[a].sacrifice, d[b].sacrifice) })
		r[featCriticalRatio] = rankOf(n, func(a, b int) int { return compareRatio(d[a].ratio, d[b].ratio) })
		r[featGate] = rankOf(n, func(a, b int) int { return d[a].gate.Cmp(d[b].gate) })
		r[featWeightedDuePressure] = rankOf(n, func(a, b int) int { return compareFrac(d[a].weighted, d[b].weighted) })
		f.ranks[v] = r
	}
	return f
}

// workBuckets 是待排工序的工时与工作桶：工时是自制与单道外协的 WorkUs、合并外协的组总工时；合并外协组的成员共一个桶，其余各自一个
// 桶，桶按首成员的 pending 序编号。work 是桶 → 工时，lead 是桶 → 首成员。
func (o *ops) workBuckets() (dur []int64, bucket []int, work []int64, lead []int) {
	req := o.card.Request()
	dur, bucket = make([]int64, len(o.pending)), make([]int, len(o.pending))
	groupBucket := make([]int, len(req.SolveExtGroups))
	for k, row := range o.pending {
		op := &req.SolveOps[row]
		dur[k] = op.WorkUs
		b := len(work)
		if op.HasExtGroup {
			dur[k] = req.SolveExtGroups[op.ExtGroupIdx].TotalUs
			if gb := groupBucket[op.ExtGroupIdx]; gb != 0 {
				b = gb - 1
			} else {
				groupBucket[op.ExtGroupIdx] = b + 1
			}
		}
		if b == len(work) {
			work, lead = append(work, dur[k]), append(lead, k)
		}
		bucket[k] = b
	}
	return dur, bucket, work, lead
}

// bottlenecks 是各工序的瓶颈机分（微秒）：每道自制工序把工时均摊到它的候选设备上，一道工序的分是它候选设备里最小负荷除以 √候选
// 数；外协为 0。
func (o *ops) bottlenecks(dur []int64) []int64 {
	req := o.card.Request()
	load := make([]int64, o.card.ResourceCount())
	for k, row := range o.pending {
		if req.SolveOps[row].External {
			continue
		}
		cands := o.card.Candidates(int(row))
		for _, c := range cands {
			load[c.Machine] += dur[k] / int64(len(cands))
		}
	}
	out := make([]int64, len(o.pending))
	for k, row := range o.pending {
		if req.SolveOps[row].External {
			continue
		}
		cands := o.card.Candidates(int(row))
		least := load[cands[0].Machine]
		for _, c := range cands {
			least = min(least, load[c.Machine])
		}
		out[k] = int64(num.DivSqrt(uint64(least), uint64(len(cands))))
	}
	return out
}

// successorWorkload 是后继视图的剩余工作量与产能窗口起点：工作桶按派工图连成桶图，剩余工作量是自身桶与全部可达桶的工时之和；起点
// 是桶的放行估计——先取排产起点与成员放行下界的最大者，再沿桶图按拓扑序把每个有后继的桶从它的放行估计起毛推进（grossFinish）的完工
// 传给后继桶。
func (o *ops) successorWorkload(g *dag, bucket []int, work []int64, lead []int) (rem, start []int64) {
	nb := len(work)
	links := make([][]int, nb)
	for k, ss := range g.succ {
		for _, s := range ss {
			if from, to := bucket[k], bucket[s]; from != to {
				links[from] = append(links[from], to)
			}
		}
	}
	bg := newDag(links)
	reach := bg.descendantSums(work)
	release := make([]int64, nb)
	for b := range release {
		release[b] = o.card.Request().WindowStartUs
	}
	for k, row := range o.pending {
		release[bucket[k]] = max(release[bucket[k]], o.card.ReleaseUs(int(row)))
	}
	for _, b := range bg.topo {
		if len(links[b]) == 0 {
			continue
		}
		finish := o.grossFinish(o.pending[lead[b]], release[b], work[b])
		for _, c := range links[b] {
			release[c] = max(release[c], finish)
		}
	}
	rem, start = make([]int64, len(bucket)), make([]int64, len(bucket))
	for k, b := range bucket {
		rem[k], start[k] = work[b]+reach[b], release[b]
	}
	return rem, start
}

// grossFinish 是工序 row 从 startUs 起毛推进 workUs 的完工：外协按自然时长；自制按候选人员依次试日历推进，取第一个推得出的，都推
// 不出时停在 startUs。只是图特征的毛估计，不是资源可行的安排。
func (o *ops) grossFinish(row uint32, startUs, workUs int64) int64 {
	req := o.card.Request()
	op := &req.SolveOps[row]
	if op.External {
		return startUs + workUs
	}
	urgent := o.card.RushBatch(op.BatchIdx)
	for _, c := range o.card.Candidates(int(row)) {
		for _, p := range c.Operators {
			if _, end, ok := o.card.Forward(p.Operator, urgent, startUs, workUs); ok {
				return end
			}
		}
	}
	return startUs
}

// batchWorkload 是整批视图的剩余工作量与产能窗口起点：剩余工作量是本批全部工作桶的工时之和；起点是排产起点加本批按 (Seq, OpIdx)
// 排在它所在工作桶之前的桶工时。
func (o *ops) batchWorkload(bucket []int, work []int64) (rem, start []int64) {
	req := o.card.Request()
	rem, start = make([]int64, len(bucket)), make([]int64, len(bucket))
	bucketStart := make([]int64, len(work))
	stamp := make([]int, len(work))
	k0 := 0
	for b := range req.SolveBatches {
		rows := o.card.PendingOps(uint32(b))
		var elapsed int64
		for k := k0; k < k0+len(rows); k++ {
			if w := bucket[k]; stamp[w] != b+1 {
				stamp[w], bucketStart[w] = b+1, req.WindowStartUs+elapsed
				elapsed += work[w]
			}
			start[k] = bucketStart[bucket[k]]
		}
		for k := k0; k < k0+len(rows); k++ {
			rem[k] = elapsed
		}
		k0 += len(rows)
	}
	return rem, start
}

// span 是一段固定阻塞 [lo, hi)。
type span struct{ lo, hi int64 }

// capacityView 是一次 graphFeatures 构建里的剩余产能量取：产能都是按人员日历各段效率折算的缩放量（µs·万分比，
// model.EffectiveScaledBetween，越出已下发日历的部分为 0）。各资源的固定阻塞（设备停机，加本卡固定安排与范围外实占在设备、人员两
// 侧的占用）建量取时归并成互不相交的正长段；实际查到的配对把两侧阻塞归并成并集、人员在同一窗口按同一优先级许可的整窗产能都只算一
// 次，在本次构建里复用。
type capacityView struct {
	blocks  [][]span
	pairs   map[[2]model.ResourceID][]span
	windows map[opWinKey]uint64
}

// opWinKey 是整窗产能的身份：窗口 [lo, hi)、人员 operator 与是否按急件许可。
type opWinKey struct {
	lo, hi   int64
	operator model.ResourceID
	urgent   bool
}

// newCapacityView 建本卡的剩余产能量取：各资源的固定阻塞按 (lo, hi) 排序后归并成互不相交的段。
func (o *ops) newCapacityView() capacityView {
	c := &o.card
	raw := make([][]span, c.ResourceCount())
	for r := range raw {
		if id := model.ResourceID(r); c.IsMachine(id) {
			for _, d := range c.Downtimes(id) {
				raw[r] = append(raw[r], span{lo: d.StartUs, hi: d.EndUs})
			}
		}
	}
	for s := range c.Seeds() {
		for _, oc := range c.CardSeedOccupancies(s) {
			raw[oc.Machine] = append(raw[oc.Machine], span{lo: oc.StartUs, hi: oc.EndUs})
			raw[oc.Operator] = append(raw[oc.Operator], span{lo: oc.StartUs, hi: oc.EndUs})
		}
	}
	for j, row := range c.Request().SolveOutside {
		m, p := c.OutsideResources(j)
		raw[m] = append(raw[m], span{lo: row.StartUs, hi: row.EndUs})
		raw[p] = append(raw[p], span{lo: row.StartUs, hi: row.EndUs})
	}
	for r, xs := range raw {
		raw[r] = saturatedSpans(xs, int(c.Capacity(model.ResourceID(r))))
	}
	return capacityView{blocks: raw, pairs: map[[2]model.ResourceID][]span{}, windows: map[opWinKey]uint64{}}
}

// saturatedSpans 求区间集 xs 上并发深度 >= cap 的正长饱和段（升序、互不相交也不首尾相接）；cap == 0 返回空，cap == 1 等价于并集。
func saturatedSpans(xs []span, cap int) []span {
	if len(xs) == 0 || cap == 0 {
		return nil
	}
	if cap == 1 {
		slices.SortFunc(xs, func(a, b span) int { return cmp.Or(cmp.Compare(a.lo, b.lo), cmp.Compare(a.hi, b.hi)) })
		return unionSpans(xs, nil)
	}
	type ev struct {
		at    int64
		delta int
	}
	events := make([]ev, 0, 2*len(xs))
	for _, s := range xs {
		events = append(events, ev{at: s.lo, delta: 1}, ev{at: s.hi, delta: -1})
	}
	slices.SortFunc(events, func(a, b ev) int { return cmp.Compare(a.at, b.at) })
	var out []span
	cur := 0
	for i := 0; i < len(events); {
		t := events[i].at
		for i < len(events) && events[i].at == t {
			cur += events[i].delta
			i++
		}
		if i < len(events) && cur >= cap {
			lo, hi := t, events[i].at
			if n := len(out); n > 0 && out[n-1].hi == lo {
				out[n-1].hi = hi
			} else {
				out = append(out, span{lo: lo, hi: hi})
			}
		}
	}
	return out
}

// unionSpans 是两张按起点升序的阻塞表的并集：双指针按起点归并，再沿覆盖前沿（已输出段的终点）切成互不相交的正长段（被前面覆盖掉的
// 部分切掉，整段被覆盖的不输出）。输出按起点严格递增，终点也严格递增。
func unionSpans(a, b []span) []span {
	out := make([]span, 0, len(a)+len(b))
	i, j := 0, 0
	for range len(a) + len(b) {
		var x span
		if j == len(b) || i < len(a) && a[i].lo == min(a[i].lo, b[j].lo) {
			x, i = a[i], i+1
		} else {
			x, j = b[j], j+1
		}
		if k := len(out); k > 0 {
			x.lo = max(x.lo, out[k-1].hi)
		}
		if x.lo < x.hi {
			out = append(out, x)
		}
	}
	return out
}

// residualCapacity 是一道工序在一个特征视图下的产能窗口结论：internal 是自制；自制工序的窗口是 [起点, min(起点 + 30 天, 交期))，
// has 是窗口非空，这时 window、rest 是最优配对的缩放整窗产能 W 与剩余产能 R = W − B（B 是配对两侧阻塞并集在窗内占去的产能）。
type residualCapacity struct {
	internal, has bool
	window, rest  uint64
}

// residual 是工序 row 从 startUs 起、交期 dueUs 的产能窗口结论：配对按 (剩余占比, 剩余, 窗口) 取最大，平局取在先者（候选按设备、
// 人员升序）。结论从 (0, 0) 起只换严格更大的配对：(0, 0) 是这个序的最小值，全零配对落不落座结论都相同。窗口至多 30 天，缩放产能至
// 多 30 × 86.4×10^9 × 20000 < 2^56，装得进 uint64。
func (o *ops) residual(cv *capacityView, row uint32, startUs, dueUs int64) residualCapacity {
	op := &o.card.Request().SolveOps[row]
	rc := residualCapacity{internal: !op.External}
	endUs := min(startUs+capacityWindowUs, dueUs)
	if op.External || endUs <= startUs {
		return rc
	}
	rc.has = true
	urgent := o.card.RushBatch(op.BatchIdx)
	for _, mc := range o.card.Candidates(int(row)) {
		for _, p := range mc.Operators {
			w := o.window(cv, opWinKey{lo: startUs, hi: endUs, operator: p.Operator, urgent: urgent})
			r := w - o.blocked(cv, mc.Machine, p.Operator, urgent, startUs, endUs)
			if betterCapacity(w, r, rc.window, rc.rest) {
				rc.window, rc.rest = w, r
			}
		}
	}
	return rc
}

// window 是整窗产能 key（人员在窗口里按该优先级许可）的缩放量，本次构建里每个 key 只算一次。
func (o *ops) window(cv *capacityView, key opWinKey) uint64 {
	w, ok := cv.windows[key]
	if !ok {
		w = o.card.EffectiveScaledBetween(key.operator, key.urgent, key.lo, key.hi).Lo
		cv.windows[key] = w
	}
	return w
}

// blocked 是设备 machine 与人员 operator 的阻塞并集落在 [s, e) 里的段按人员日历占去的缩放产能之和：并集的起点、终点都单调，二分出与
// 窗口相交的段，逐段裁到窗口。
func (o *ops) blocked(cv *capacityView, machine, operator model.ResourceID, urgent bool, s, e int64) uint64 {
	key := [2]model.ResourceID{machine, operator}
	segs, ok := cv.pairs[key]
	if !ok {
		segs = unionSpans(cv.blocks[machine], cv.blocks[operator])
		cv.pairs[key] = segs
	}
	lo, _ := slices.BinarySearchFunc(segs, s, func(x span, t int64) int { return cmp.Compare(x.hi, t) })
	hi, _ := slices.BinarySearchFunc(segs, e, func(x span, t int64) int { return cmp.Compare(x.lo, t) })
	var total uint64
	for _, sg := range segs[lo:hi] {
		total += o.card.EffectiveScaledBetween(operator, urgent, max(sg.lo, s), min(sg.hi, e)).Lo
	}
	return total
}

// betterCapacity 是配对 (w, r) 的 (剩余占比, 剩余, 窗口) 严格大于 (bw, br)，0 ≤ r ≤ w。窗口为 0 时剩余也为 0，占比记作 0/1（0/0
// 按占比 0 算），分母恒正；窗口照原值破平。
func betterCapacity(w, r, bw, br uint64) bool {
	return cmp.Or(compareFrac(frac{r, max(w, 1)}, frac{br, max(bw, 1)}), cmp.Compare(r, br), cmp.Compare(w, bw)) > 0
}

// dueFeatures 是第 k 道工序在后继视图（剩余工作量 remS、产能窗口起点 startS）与整批视图（remB、startB）下的交期特征：只有有限交期才
// 量剩余产能；两个视图的窗口起点相同时窗口也相同，共用一份最优配对。
func (o *ops) dueFeatures(cv *capacityView, k int, bott, remS, startS, remB, startB int64) (succ, whole dueFeature) {
	req := o.card.Request()
	row := o.pending[k]
	batch := &req.SolveBatches[req.SolveOps[row].BatchIdx]
	dueUs, known := model.DueExclusive(batch.HasDueDay, batch.DueDay)
	var rs, rb residualCapacity
	if known {
		rs = o.residual(cv, row, startS, dueUs)
		rb = rs
		if startB != startS {
			rb = o.residual(cv, row, startB, dueUs)
		}
	}
	return o.dueFeatureOf(rs, k, bott, remS, dueUs-startS, known), o.dueFeatureOf(rb, k, bott, remB, dueUs-req.WindowStartUs, known)
}

// dueFeatureOf 是第 k 道工序在一个特征视图下的交期特征：rc 是视图的产能窗口结论，rem 是视图的剩余工作量 R，wall 是交期距离（后继
// 视图从窗口起点、整批视图从排产起点量到排他交期），bott 是瓶颈机分。没有交期时取无交期常量 noDueHorizonUs。
func (o *ops) dueFeatureOf(rc residualCapacity, k int, bott, rem, wall int64, known bool) dueFeature {
	if !known {
		return dueFeature{
			budget: noDueHorizonUs, slack: noDueHorizonUs - rem, pressure: frac{0, 1}, save: frac{0, 1},
			sacrifice: frac{2, 1}, ratio: critRatio{class: ratioPosInf, d: 1}, weighted: frac{0, 1},
		}
	}
	req := o.card.Request()
	row := o.pending[k]
	batch := &req.SolveBatches[req.SolveOps[row].BatchIdx]
	// 交期预算：自制工序窗口非空（这时交期距离必为正）时是最优配对的整窗有效产能（缩放量只在这里折回微秒一次）；窗口为空时预算仍
	// 是交期距离、产能压力为满、配对设备数按 1 计。压力是阻塞占去的整窗产能份额（缩放量精确相比），窗口没有产能时为满。
	budget := wall
	press, count := frac{0, 1}, uint64(0)
	if rc.internal {
		press, count = frac{1, 1}, 1
		if rc.has {
			count = uint64(len(o.card.Candidates(int(row))))
			if rc.window > 0 {
				press = frac{rc.window - rc.rest, rc.window}
			}
			budget = int64(rc.window / model.FullEffBp)
		}
	}
	f := dueFeature{budget: budget, slack: budget - rem, save: frac{0, 1}, sacrifice: frac{1, 1}}
	r, d := uint64(rem), uint64(budget)
	switch {
	case budget <= 0:
		f.pressure = frac{uint64(model.DayUs + min(-budget, 10*model.DayUs)), model.DayUs}
	case rem == 0:
		f.pressure, f.save, f.sacrifice = frac{0, d}, frac{1, 1}, frac{0, 1}
	default:
		long := uint64(0)
		if num.Mul64(10, r).Cmp(num.Mul64(7, d)) >= 0 {
			long = 1
		}
		f.pressure, f.save = frac{min(r, d), d}, frac{min(d, r), r}
		f.sacrifice = frac{long*r + r - min(d, r), r}
	}
	switch {
	case rem > 0:
		f.ratio = critRatio{class: ratioFinite, n: budget, d: r}
	case budget < 0:
		f.ratio = critRatio{class: ratioNegInf, d: 1}
	case budget == 0:
		f.ratio = critRatio{class: ratioFinite, d: 1}
	default:
		f.ratio = critRatio{class: ratioMax, d: 1}
	}
	f.weighted = frac{f.pressure.n * uint64(decode.PriorityWeight(batch.Priority)), f.pressure.d}
	// 瓶颈交期门 = (瓶颈机分 + 产能压力·一小时/√配对设备数) × 交期压力 × 可救度；后两项截成 Q32 定点，结果是 Q64。
	on := uint64(bott)
	if count > 0 {
		on += num.DivSqrt(num.Mul64(press.n, featureHourUs).Div64(press.d).Lo, count)
	}
	f.gate = num.Mul64(on, q32(f.pressure)).MulU64(q32(f.save))
	return f
}

// q32 是 x 的 Q32 定点（向下取整）。
func q32(x frac) uint64 { return num.U128{Hi: x.n >> 32, Lo: x.n << 32}.Div64(x.d).Lo }
