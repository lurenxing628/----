package model

import (
	"slices"

	"aps/solver_go/internal/wire"
)

// CardSpec 是一张卡相对 Frame 的覆盖：Fills 是本卡保留的底盘候选（FillIdx 升序，须是 A 卡原安排可行的候选，即 FillIssues 没有
// 问题的那些）；硬底卡为空。
type CardSpec struct {
	Fills []uint32
}

// CardSeed 是本卡的一条固定安排（硬底种子或保留底盘）。
type CardSeed struct {
	OpIdx          uint32
	StartUs, EndUs int64
}

// CardEnv 是一张卡的解码环境：内嵌 Frame（按值），派生量（固定端点、日历可达证明、本卡候选、待排序、需求链、工艺图就绪派工图）派
// 生后只读，可并发解码。
type CardEnv struct {
	Frame
	spec    CardSpec
	windows boundResult // 本卡固定端点（card_bounds.go）；发布复核读其中的固定后继
	proof   proveResult // 本卡日历可达证明结论（card_prove.go）；松弛再证以它为起点
	pending []bool      // 按工序行：本卡待排 = Pending − 保留底盘（含预隔离）
	relaxed []bool      // 按工序行：已清预设的松弛工序；没有松弛时为空
	seeds   []CardSeed  // 硬底种子（宿主序）在前、保留底盘（FillIdx 序）在后

	fillOccLo []uint32    // 第 k 条保留底盘的占用是 fillOccs[fillOccLo[k]:fillOccLo[k+1]]
	fillOccs  []Occupancy // 保留底盘的整段占用：正长自制原安排一段，点与外协没有

	cands  [][]MachineCandidate // 按工序行：本卡待排自制工序的候选（预设或松弛后的空预设，扣掉本卡证明的排除人员）
	covers []pairCover          // AutoAssign 时按工序行：cands 的覆盖描述

	expLo, exp     []uint32 // 批次 b 的解码目标是 exp[expLo[b]:expLo[b+1]]，按 (Seq, OpIdx) 升序
	pendLo, pend   []uint32 // 批次 b 的待排（解码目标去掉预隔离）是 pend[pendLo[b]:pendLo[b+1]]
	movable        []uint32 // 本卡有待排工序的批次（可移动批次），批次下标升序
	avgProcUs      int64
	latestFinish   []finishLimit   // 按工序行，仅有待排工序受固定后道约束时建立
	softDueFinish  []finishLimit   // 按工序行，仅有待排工序有有限批次交期时建立（仅作派工评分参考）
	extGroupBounds []extGroupBound // 按合并外协组下标：未预隔离且无固定成员的可移动组统一放行下界与硬闭截止（不污染 f.hard）

	chainLo []uint32      // AutoAssign 时建：批次 b 的需求链是 chains[chainLo[b]:chainLo[b+1]]
	chains  []DemandChain // AutoAssign 时建：按（批次，首成员 (Seq, OpIdx)）升序

	dispatchPreds, dispatchSuccs [][]uint32 // GraphMode 时建：工艺图就绪派工图（按工序行，OpIdx 升序）
}

// extGroupBound 是本卡一个可移动合并外协组（无固定成员且未预隔离）的统一硬约束：组开工下界取所有成员自身放行之大者，
// 组硬闭截止取所有已知成员 FinishBy 之小者。
type extGroupBound struct {
	movable     bool
	releaseUs   int64
	hasFinishBy bool
	finishByUs  int64
}

// Card 派生一张卡：种子 = 硬底种子 + 保留底盘；本卡待排 = Pending − 保留底盘；固定端点（硬底卡直接用准入时建好的硬底端点）；按有效
// 预设的静态候选做日历可达证明，再据证明结论收紧候选、去掉预隔离工序后排待排序、算平均工时、需求链与工艺图就绪派工图。
func (f *Frame) Card(spec CardSpec) CardEnv {
	c := CardEnv{Frame: *f, spec: spec, windows: f.hard, seeds: f.hardSeeds, cands: f.candidates}
	c.pending = make([]bool, len(f.req.SolveOps))
	for i := range f.req.SolveOps {
		c.pending[i] = f.req.SolveOps[i].Role == wire.SolveOpPending
	}
	if len(spec.Fills) != 0 {
		c.windows = f.boundWindows(spec.Fills)
		c.seeds = slices.Grow(slices.Clone(f.hardSeeds), len(spec.Fills))
		c.fillOccLo = make([]uint32, len(spec.Fills)+1)
		for k, idx := range spec.Fills {
			fl := &f.req.SolveFills[idx]
			c.pending[fl.OpIdx] = false
			c.seeds = append(c.seeds, CardSeed{OpIdx: fl.OpIdx, StartUs: fl.StartUs, EndUs: fl.EndUs})
			if !f.req.SolveOps[fl.OpIdx].External && fl.StartUs < fl.EndUs {
				machine, operator := f.FillResources(int(idx))
				c.fillOccs = append(c.fillOccs, Occupancy{Machine: machine, Operator: operator, StartUs: fl.StartUs, EndUs: fl.EndUs})
			}
			c.fillOccLo[k+1] = uint32(len(c.fillOccs))
		}
	}
	c.buildExpected()
	c.prove(proveResult{}, false)
	return c
}

// Relax 在 AutoAssign 下的未松弛已证卡上清 ops（本卡未被隔离的待排自制工序）的预设设备与人员后再证：松弛工序按空预设取候选，以本
// 卡证明结论为起点再证，新增的预隔离接在原有之后、排除人员按这次证明重算。
func (c *CardEnv) Relax(ops []uint32) CardEnv {
	r := *c
	r.relaxed = make([]bool, len(c.req.SolveOps))
	for _, op := range ops {
		r.relaxed[op] = true
	}
	r.cands = slices.Clone(c.Frame.candidates)
	for i, on := range r.relaxed {
		if on {
			r.cands[i] = r.machineCandidates(false, 0, r.req.SolveOps[i].WorkTypeIdx)
		}
	}
	r.prove(c.proof, true)
	return r
}

// Spec 是本卡的覆盖。
func (c *CardEnv) Spec() CardSpec { return c.spec }

// HasPending 是本卡有待排工序（解码目标去掉预隔离后非空）。
func (c *CardEnv) HasPending() bool { return len(c.pend) > 0 }

// Pending 是本卡全部待排工序（解码目标去掉预隔离）：按批次下标、批内按 (Seq, OpIdx) 升序。只读。
func (c *CardEnv) Pending() []uint32 { return c.pend }

// MovableBatches 是本卡可移动批次：有待排工序（PendingOps 非空）的批次，批次下标升序。批次序只排这些批次（decode.BatchSequence）。
// 只读。
func (c *CardEnv) MovableBatches() []uint32 { return c.movable }

// PendingOps 是批次 batch 的本卡待排工序（自制与外协，去掉预隔离），按 (Seq, OpIdx) 升序。
func (c *CardEnv) PendingOps(batch uint32) []uint32 { return c.pend[c.pendLo[batch]:c.pendLo[batch+1]] }

// Expected 是批次 batch 的本卡解码目标：Pending − 保留底盘（含预隔离），按 (Seq, OpIdx) 升序，供评估。
func (c *CardEnv) Expected(batch uint32) []uint32 { return c.exp[c.expLo[batch]:c.expLo[batch+1]] }

// OpResources 是工序行 i 在本卡的有效预设设备与人员：被松弛的工序两侧都是 NoResource，其余同帧级预设（Frame.OpResources）。
func (c *CardEnv) OpResources(i int) (machine, operator ResourceID) {
	if len(c.relaxed) > 0 && c.relaxed[i] {
		return NoResource, NoResource
	}
	return c.Frame.OpResources(i)
}

// Candidates 是本卡待排自制工序 i 的合格候选设备（按 ResourceID 升序）：在有效预设（松弛工序为空预设）的静态候选上扣掉本卡证明的
// 排除人员，没有剩余人员的设备不进候选。双固定工序恰有一台一人。外协、种子与预隔离工序不读。
func (c *CardEnv) Candidates(i int) []MachineCandidate { return c.cands[i] }

// AddDemandMask 把挡住 op 全部候选的资源记上链首位 bit（只供 AutoAssign 下本卡待排自制工序调用）。
// 挡住首对至少要占它的一侧，其余候选若共用另一侧，则仅两者组成的精确配对能全部挡住；采用静态独占语义，
// 仅当该侧人员容量为 1 时才登记人员单侧与涉人精确配对掩码。exact 回调允许重复或与单侧掩码重叠，由调用方按位或吸收。
func (c *CardEnv) AddDemandMask(op uint32, bit uint64, resMask []uint64, exact func(ResourceID, ResourceID, uint64)) {
	cv := c.covers[op]
	switch cv.offMachine.distinct {
	case 0:
		resMask[cv.firstMachine] |= bit
	case 1:
		if c.Capacity(cv.offMachine.only) == 1 {
			exact(cv.firstMachine, cv.offMachine.only, bit)
		}
	}
	if c.Capacity(cv.firstOperator) == 1 {
		switch cv.offOperator.distinct {
		case 0:
			resMask[cv.firstOperator] |= bit
		case 1:
			exact(cv.offOperator.only, cv.firstOperator, bit)
		}
	}
}

// DemandChains 是批次 batch 的本卡资源需求链，只供 AutoAssign 模式调用。
func (c *CardEnv) DemandChains(batch uint32) []DemandChain {
	return c.chains[c.chainLo[batch]:c.chainLo[batch+1]]
}

// AvgProcUs 是本卡待排自制工序必需工时的向上取整平均数；没有待排自制工序或工时全为 0 时为一小时。
func (c *CardEnv) AvgProcUs() int64 { return c.avgProcUs }

// IsMovableExtGroup 是合并外协组 g 在本卡无固定成员且存在未预隔离待排成员（成员共享组开工下界、组周期与组硬闭截止）。
func (c *CardEnv) IsMovableExtGroup(g uint32) bool {
	return int(g) < len(c.extGroupBounds) && c.extGroupBounds[g].movable
}

// ReleaseUs 是本卡待排工序 i 的放行下界（可移动合并外协组成员统一取组内所有成员自身放行之大者）。
func (c *CardEnv) ReleaseUs(i int) int64 {
	if op := &c.req.SolveOps[i]; op.HasExtGroup && !c.IsSeed(i) && c.IsMovableExtGroup(op.ExtGroupIdx) {
		return c.extGroupBounds[op.ExtGroupIdx].releaseUs
	}
	return c.windows.releaseUs(&c.Frame, i)
}

// FinishBy 是本卡待排工序 i 的可达固定后道闭截止（可移动合并外协组成员统一取组内所有已知成员闭截止之小者）。
func (c *CardEnv) FinishBy(i int) (int64, bool) {
	if op := &c.req.SolveOps[i]; op.HasExtGroup && !c.IsSeed(i) && c.IsMovableExtGroup(op.ExtGroupIdx) {
		g := &c.extGroupBounds[op.ExtGroupIdx]
		return g.finishByUs, g.hasFinishBy
	}
	return c.windows.finishBy(i)
}

// LatestFinish 是派工参考的最迟完工，已从固定后道截止中扣除中间工序所需时间。
func (c *CardEnv) LatestFinish(i int) (int64, bool) {
	if c.latestFinish == nil {
		return 0, false
	}
	limit := c.latestFinish[i]
	return limit.us, limit.known
}

// SoftDueFinish 是批次交期逆推的工序级软最迟完工（仅作派工评分参考）；未建表或无有限交期时返回 NoDueUs 与 false。
func (c *CardEnv) SoftDueFinish(i int) (int64, bool) {
	if c.softDueFinish == nil || !c.softDueFinish[i].known {
		return NoDueUs, false
	}
	return c.softDueFinish[i].us, true
}

// Seeds 是本卡全部固定安排：硬底在前（宿主序）、保留底盘在后（FillIdx 序）。
func (c *CardEnv) Seeds() []CardSeed { return c.seeds }

// CardSeedOccupancies 是本卡固定安排 s 的正长资源占用：硬底种子同 SeedOccupancies，保留底盘按原安排整段占原设备、人员（点与外协
// 不占）。
func (c *CardEnv) CardSeedOccupancies(s int) []Occupancy {
	nh := len(c.hardSeeds)
	if s < nh {
		return c.SeedOccupancies(s)
	}
	k := s - nh
	return c.fillOccs[c.fillOccLo[k]:c.fillOccLo[k+1]]
}

// IsSeed 是工序行 i 在本卡是固定安排（硬底种子或保留底盘）。
func (c *CardEnv) IsSeed(i int) bool { return c.windows.rows[i].seeded }

// PreExclusions 是本卡求解前日历可达证明隔离的工序，按证明推进顺序（松弛卡在原卡之后接新增）。
func (c *CardEnv) PreExclusions() []wire.SolveCardPreExclusionRow { return c.proof.rows }

// GraphMode 是本卡有工艺图就绪派工图：活动分件工艺图（强制按图就绪 SGS），或配置启用了工艺图搜索（GraphSearchEnabled）。某次解码
// 是否按图就绪派工由决策定：分件图下每次都按图（构造不评分），非分件只有带图优先秩的解码按图。
func (c *CardEnv) GraphMode() bool { return c.pieceGraph || c.req.GraphSearchEnabled }

// DispatchPreds 是工序行 i 在本卡工艺图就绪派工图上的直接前道（OpIdx 升序），只在 GraphMode 下可调用。图的节点是本卡活动行（Seeds
// 与 PendingOps：不含待料、跳过与预隔离的工序）：分件图的边是未裁剪前道在活动行上的导出子图（只滤不越过），非分件图把每批活动行按
// (Seq, OpIdx) 首尾串成链（越过不在场的行）。解码与图特征共用这一份。
func (c *CardEnv) DispatchPreds(i int) []uint32 { return c.dispatchPreds[i] }

// DispatchSuccs 是工序行 i 在本卡工艺图就绪派工图上的直接后道（OpIdx 升序），只在 GraphMode 下可调用。
func (c *CardEnv) DispatchSuccs(i int) []uint32 { return c.dispatchSuccs[i] }

// BuildSolveResultRow 是结果行的唯一出口：把工序 op 的安排与所用设备、人员（外协为 NoResource）写成 SolveResultRow。
func (c *CardEnv) BuildSolveResultRow(op uint32, machine, operator ResourceID, startUs, endUs int64) wire.SolveResultRow {
	row := wire.SolveResultRow{OpIdx: op, StartUs: startUs, EndUs: endUs}
	if machine != NoResource {
		row.HasMachine, row.MachineIdx = true, uint32(machine)
	}
	if operator != NoResource {
		row.HasOperator, row.OperatorIdx = true, uint32(operator)-c.machineCount
	}
	return row
}

// ResultResources 是 BuildSolveResultRow 的逆：结果行所用的设备与人员（外协行两侧为 NoResource）。
func (c *CardEnv) ResultResources(row wire.SolveResultRow) (machine, operator ResourceID) {
	return machineID(row.HasMachine, row.MachineIdx), c.optionalOperator(row.HasOperator, row.OperatorIdx)
}
