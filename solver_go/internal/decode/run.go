package decode

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// batchOrderCandidate 组装批次序单道待排工序的候选（不借活跃记忆槽、直调 slot.Place）。
func (d *decoder) batchOrderCandidate(op uint32) candidate {
	c := candidate{op: op}
	prevEndUs := d.prevEnd(op)
	if d.c.Request().SolveOps[op].External {
		c.extStart, c.extEnd = d.externalWindow(op, prevEndUs)
	} else {
		c.internal = d.estimateInternal(op, prevEndUs, nil)
	}
	return c
}

// failBatchRemainder 在批次序一道工序失败后作废该批资源需求并记其余待排工序连带跳过。
func (d *decoder) failBatchRemainder(b, failedOp uint32, rest []uint32) {
	d.demand.blockBatch(b)
	for _, s := range rest {
		d.failedOps++
		d.recordFailure(s, wire.SolveFailSkippedAfterBatchFailure, false, 0, true, failedOp)
	}
}

// runBatchOrder 是批次序派工：按 (批次名次, Seq, OpIdx) 逐道排；一道失败后同批的资源需求声明整批作废，其余工序记连带跳过（来源是
// 这道失败工序）。
func (d *decoder) runBatchOrder() {
	for _, b := range d.batchOrder {
		pending := d.c.PendingOps(b)
		for k, op := range pending {
			d.dispatch(d.batchOrderCandidate(op))
			if d.done[op] {
				continue
			}
			d.failBatchRemainder(b, op, pending[k+1:])
			break
		}
	}
}

// runSgs 是 SGS 派工：每轮给候选打分、派键最小者。线性模式的候选是各未阻塞批次的批头；图模式的候选是就绪（待排前道全部排出）、未
// 完成、未阻塞且所在批次未阻塞的工序。候选集随成功与失败增量维护（见 succeed、fail）。线性模式首现全员受罚时，失败不再释放资源或
// 改变其余批头估算，一次性按派键序收尾。
func (d *decoder) runSgs() {
	d.initReady()
	for len(d.ready) > 0 {
		best := d.pickCandidate()
		if !d.graph && best.key.penalty {
			d.drainLinearPenaltyTail()
			return
		}
		d.dispatch(best)
	}
}

// linearPenaltyTailCandidates 从当前就绪集与活跃槽提取线性全罚尾段的独立候选快照，并按派键升序排好。
func (d *decoder) linearPenaltyTailCandidates() []candidate {
	ops := d.c.Request().SolveOps
	tail := make([]candidate, len(d.ready))
	for i, op := range d.ready {
		m := &d.activeOps[d.memoOf[op]-1]
		c := candidate{op: op, key: m.lastKey}
		if ops[op].External {
			c.extStart, c.extEnd = m.lastKeyIn.startUs, m.lastKeyIn.endUs
		} else {
			c.internal = m.est
		}
		tail[i] = c
	}
	slices.SortFunc(tail, func(a, b candidate) int { return d.compareKeys(&a.key, &b.key) })
	return tail
}

// drainLinearPenaltyTail 是线性 SGS 全员受罚尾段的一次性收尾：按派键序逐项派发独立候选快照。
func (d *decoder) drainLinearPenaltyTail() {
	for _, c := range d.linearPenaltyTailCandidates() {
		d.dispatch(c)
	}
}

// initReady 建首轮候选集：线性模式是各批的首道待排工序（批次序只含可移动批次，各批都有）；图模式的候选是派工图
// （CardEnv.DispatchPreds）上待排前道数为 0 的工序。
func (d *decoder) initReady() {
	if !d.ranked {
		for i := range d.readyPos {
			d.readyPos[i] = -1
		}
	}
	if d.graph {
		clear(d.blocked)
		for _, b := range d.batchOrder {
			for _, op := range d.c.PendingOps(b) {
				var remaining uint32
				for _, p := range d.c.DispatchPreds(int(op)) {
					if !d.c.IsSeed(int(p)) {
						remaining++
					}
				}
				d.remainingPred[op] = remaining
				if remaining == 0 {
					d.addReady(op)
				}
			}
		}
		return
	}
	for _, b := range d.batchOrder {
		d.addReady(d.c.PendingOps(b)[0])
	}
}

// pickCandidate 是本轮派键最小的候选。派键前两项是 (可行惩罚, 图优先秩)；有图优先秩时候选集按 (秩, OpIdx) 升序，于是当前最优不受罚
// 时，秩更大的候选（受罚或不受罚）派键都更大，扫到第一个秩不同的候选即可停；当前最优受罚时继续扫，后面不受罚的候选派键更小。
func (d *decoder) pickCandidate() candidate {
	best := d.scoreCandidate(d.ready[0])
	for _, op := range d.ready[1:] {
		if d.ranked && !best.key.penalty && d.dec.GraphRanks[op] != best.key.graphRank {
			break
		}
		if c := d.scoreCandidate(op); d.compareKeys(&c.key, &best.key) == -1 { // 派键末项是 OpIdx，两个候选恒不相等
			best = c
		}
	}
	return best
}

// compareRanked 按 (图优先秩, OpIdx) 比较两道工序。
func (d *decoder) compareRanked(a, b uint32) int {
	ranks := d.dec.GraphRanks
	return cmp.Or(cmp.Compare(ranks[a], ranks[b]), cmp.Compare(a, b))
}

// addReady 把工序加入候选集：有图优先秩时按 (秩, OpIdx) 有序插入，否则追加在末位。
func (d *decoder) addReady(op uint32) {
	if d.ranked {
		k, _ := slices.BinarySearchFunc(d.ready, op, d.compareRanked)
		d.ready = slices.Insert(d.ready, k, op)
		return
	}
	d.readyPos[op] = len(d.ready)
	d.ready = append(d.ready, op)
}

// removeReady 把工序移出候选集并归还其活跃记忆槽（不在集里或未评分时对应动作不变）：有图优先秩时保持有序删除，否则末位候选换到它的位置。
func (d *decoder) removeReady(op uint32) {
	if ref := d.memoOf[op]; ref != 0 {
		d.memoOf[op] = 0
		d.freeSlots = append(d.freeSlots, ref-1)
	}
	if d.ranked {
		if k, found := slices.BinarySearchFunc(d.ready, op, d.compareRanked); found {
			d.ready = slices.Delete(d.ready, k, k+1)
		}
		return
	}
	k := d.readyPos[op]
	if k < 0 {
		return
	}
	last := d.ready[len(d.ready)-1]
	d.ready[k], d.readyPos[last] = last, k
	d.ready = d.ready[:len(d.ready)-1]
	d.readyPos[op] = -1
}

// dispatch 正式派一道工序（SGS 直接用评分时的估算）：外协越界、自制估算失败都按失败记账，否则写结果与运行状态。
func (d *decoder) dispatch(c candidate) {
	op := c.op
	row := d.c.Request().SolveOps[op]
	if row.External {
		if code, violated := d.boundViolation(op, c.extStart, c.extEnd); violated {
			d.fail(op, code, true, c.extEnd)
			return
		}
		d.succeed(op, model.NoResource, model.NoResource, c.extStart, c.extEnd)
		return
	}
	if code, hasEst, estUs, failed := d.failureOf(op, c.internal); failed {
		d.fail(op, code, hasEst, estUs)
		return
	}
	s, pair := c.internal.slot, c.internal.pair
	d.succeed(op, pair.machine, pair.operator, s.StartUs, s.EndUs)
}

// succeed 记一次成功：写结果；正长自制结果占设备与人员时间线、计忙时并记工种邻接；资源需求声明失效。图模式下工序移出候选集，待排
// 后道的前道完工下界抬到本道完工（合并外协组成员用组块完工）、待排前道数减一，减到 0 且未阻塞即入集；否则推进批次进度，线性 SGS
// 下工序移出候选集、换上该批下一道。
func (d *decoder) succeed(op uint32, machine, operator model.ResourceID, startUs, endUs int64) {
	row := d.c.Request().SolveOps[op]
	d.results = append(d.results, d.c.BuildSolveResultRow(op, machine, operator, startUs, endUs))
	if machine != model.NoResource && startUs != endUs {
		d.occupy(machine, operator, startUs, endUs, int32(op))
		d.addBusy(machine, operator, endUs-startUs)
		d.recordMachine(machine, startUs, endUs, row.OpID, int64(row.WorkTypeIdx), int32(op))
	}
	d.demand.complete(op)
	d.done[op] = true
	if d.graph {
		d.removeReady(op)
		for _, s := range d.c.DispatchSuccs(int(op)) {
			if d.c.IsSeed(int(s)) {
				continue
			}
			d.lower[s] = max(d.lower[s], endUs)
			d.remainingPred[s]--
			// 前道都排出时它不可能已完成；所在批次已阻塞时它在失败传播里已标阻塞。
			if d.remainingPred[s] == 0 && !d.blocked[s] {
				d.addReady(s)
			}
		}
		return
	}
	b := row.BatchIdx
	pending, next := d.advanceLinearProgress(b, &row, endUs)
	if d.dec.Mode == wire.SolveDispatchBatchOrder {
		return
	}
	d.removeReady(op)
	if next < len(pending) {
		d.addReady(pending[next])
	}
}

// advanceLinearProgress 推进非图模式下批次 b 的线性游标与进度：同属一个可移动合并外协组的连续成员共享进入该组前的批次进度，
// 仅在该组最后一名成员排出后按整组推进一次进度。
func (d *decoder) advanceLinearProgress(b uint32, row *wire.SolveOpRow, endUs int64) (pending []uint32, next int) {
	pending = d.c.PendingOps(b)
	next = d.nextIdx[b] + 1
	d.nextIdx[b] = next
	sameMovableGroup := row.HasExtGroup && d.c.IsMovableExtGroup(row.ExtGroupIdx) &&
		next < len(pending) && d.c.Request().SolveOps[pending[next]].HasExtGroup &&
		d.c.Request().SolveOps[pending[next]].ExtGroupIdx == row.ExtGroupIdx
	if !sameMovableGroup {
		d.progress[b] = max(d.progress[b], endUs)
	}
	return pending, next
}

// fail 记一次派工失败：线性 SGS 把同批剩余工序记连带跳过；图模式先沿后继传播阻塞（见 propagate），批内剩余未完成、未阻塞的工序记
// 连带跳过并各自传播；批次序的连带跳过由 runBatchOrder 记。记账顺序是图阻塞（按 OpIdx 升序）、固定后继顺序冲突、失败工序本身、连
// 带跳过。失败计数含失败工序、连带跳过与图阻塞，不含顺序冲突。SGS 下新阻塞的工序（线性模式是该批批头）移出候选集。资源需求不在这
// 里作废：SGS 首现失败时就绪候选已全员没有可行槽位，失败又不释放资源，此后不再有排入与配对破平，需求不再读取；只有批次序的失败要
// 作废同批未排的声明（见 runBatchOrder）。
func (d *decoder) fail(op uint32, code wire.SolveFailCode, hasEstEnd bool, estEndUs int64) {
	b := d.c.Request().SolveOps[op].BatchIdx
	var skipped []uint32
	switch {
	case d.dec.Mode == wire.SolveDispatchBatchOrder:
	case !d.graph:
		skipped = d.c.PendingOps(b)[d.nextIdx[b]+1:]
		d.removeReady(op)
	default:
		skipped = d.failGraph(op, b)
	}
	d.failedOps += 1 + uint32(len(skipped))
	d.recordFailure(op, code, hasEstEnd, estEndUs, false, 0)
	for _, s := range skipped {
		d.recordFailure(s, wire.SolveFailSkippedAfterBatchFailure, false, 0, true, op)
	}
}

// failGraph 是图模式失败的传播与前两段记账（图阻塞、固定后继顺序冲突），交出同批连带跳过的工序。失败工序自己的传播排在前段，首个
// 就是它自己（它是未阻塞的候选），其余都是图阻塞（同批的图后继已标阻塞，不会再进连带跳过）；连带跳过工序的传播排在后段：其中不在
// 本批的是图阻塞，在本批的就是连带跳过的工序本身或它的同批后继（它们未阻塞时都已列入连带跳过）。
func (d *decoder) failGraph(op, b uint32) []uint32 {
	ops := d.c.Request().SolveOps
	var newlyBlocked, conflicts, skipped []uint32
	newlyBlocked, conflicts = d.propagate(op, newlyBlocked, conflicts)
	firstLen := len(newlyBlocked)
	for _, s := range d.c.PendingOps(b) {
		if !d.done[s] && !d.blocked[s] {
			skipped = append(skipped, s)
		}
	}
	for _, s := range skipped {
		newlyBlocked, conflicts = d.propagate(s, newlyBlocked, conflicts)
	}
	for _, g := range newlyBlocked {
		d.removeReady(g)
	}
	graphBlocked := newlyBlocked[1:firstLen] // 原地筛选后段：写入位不超过读到的位置
	for _, g := range newlyBlocked[firstLen:] {
		if ops[g].BatchIdx != b {
			graphBlocked = append(graphBlocked, g)
		}
	}
	slices.Sort(graphBlocked)
	for _, g := range graphBlocked {
		d.failedOps++
		d.recordFailure(g, wire.SolveFailGraphBlockedAfterFailure, false, 0, true, op)
	}
	if len(conflicts) > 0 {
		slices.Sort(conflicts)
		conflicts = slices.Compact(conflicts)
		conflicts = conflicts[:min(len(conflicts), maxConflicts)]
		d.recordFailure(op, wire.SolveFailGraphFixedSuccessorOrderConflict, false, 0, false, 0)
		d.failures[len(d.failures)-1].ConflictCount = uint32(len(conflicts))
		for _, f := range conflicts {
			d.conflicts = append(d.conflicts, wire.SolveFailureConflictRow{FixedOpIdx: f})
		}
	}
	return skipped
}

// maxConflicts 是顺序冲突明细至多列出的固定后继数。
const maxConflicts = 20

// propagate 从工序 from 起沿派工图的后继深度优先阻塞尚未阻塞的待排工序：撞到本卡固定安排（输入即固定的后继）记顺序冲突、不再往下
// 传播。新阻塞的工序（含 from 自己）追加进 newlyBlocked。
func (d *decoder) propagate(from uint32, newlyBlocked, conflicts []uint32) ([]uint32, []uint32) {
	stack := []uint32{from}
	for len(stack) > 0 {
		cur := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		switch {
		case d.blocked[cur]:
		case d.c.IsSeed(int(cur)):
			conflicts = append(conflicts, cur)
		default:
			d.blocked[cur] = true
			newlyBlocked = append(newlyBlocked, cur)
			stack = append(stack, d.c.DispatchSuccs(int(cur))...)
		}
	}
	return newlyBlocked, conflicts
}

// recordFailure 追加一条失败明细。
func (d *decoder) recordFailure(op uint32, code wire.SolveFailCode, hasEstEnd bool, estEndUs int64, hasSource bool, source uint32) {
	d.failures = append(d.failures, wire.SolveFailureRow{
		OpIdx: op, Code: code, HasEstimatedEnd: hasEstEnd, EstimatedEndUs: estEndUs, HasSourceOp: hasSource, SourceOpIdx: source,
	})
}
