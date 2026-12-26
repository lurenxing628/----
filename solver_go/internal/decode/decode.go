package decode

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

// groupBlock 是含固定安排（硬底种子或保留底盘）的合并外协组的固定组块：在 injectTiming 注入，其余待排成员共用。
// 可移动合并外协组（无固定成员）不写 d.groups，直接由组统一放行下界、组外前驱实际完工、组周期与组硬闭截止定窗。
type groupBlock struct {
	set            bool
	startUs, endUs int64
}

// decoder 是一个解码槽的全部状态。Frame 静态量（交期、范围外占用的归属工序）在建槽时算好；其余缓冲按 Frame 维度分配，每趟由
// reset 复位后只服务这一趟：资源侧按 ResourceID 下标（机台与人员的取值不相交），工序侧按 OpIdx，批次侧按批次下标。c 与 dec 是
// 本趟的卡与决策（按值持有，切片与其余槽共享、只读）。
type decoder struct {
	c      model.CardEnv
	dec    Decision
	graph  bool // 本趟按工艺图就绪派工（见 reset）
	ranked bool // 本趟按图优先秩评分

	dueExclUs  []int64 // 按批次：交期排他时刻（model.DueExclusive）
	dueKnown   []bool
	calFirstUs int64

	batchOrder []uint32 // 本卡可移动批次按名次排好
	batchRank  []uint32 // 按批次下标：可移动批次 → 名次（SGS 派键只读待排工序所在的批次）

	timelines    []slot.Timeline
	busyUs       []int64       // 设备与人员的忙时（自动派工按负荷比较配对）
	machineTypes [][]typeEntry // 按 ResourceID（只用机台段）：机台的工种邻接表，按 (起, 止, OpID) 升序
	progress     []int64       // 非图模式：批次进度
	groups       []groupBlock
	memoOf       []int32    // SGS 活跃工序 → activeOps 下标 + 1（0 表示未分配）
	activeOps    []opMemo   // SGS 活跃工序记忆槽池（跨调用只存下标，防扩容悬空）
	freeSlots    []int32    // 已归还的记忆槽下标
	prevTies     []tieCoord // autoAssign 复用：暂存上轮并列集

	pinOf []int32 // 工序 → Decision.Pins 下标，没有钉选为 -1

	done          []bool   // 固定安排或本趟已排出
	lower         []int64  // 图模式：待排工序的前道完工下界（批次进度起点与已排出前道完工的最大者）
	blocked       []bool   // 图模式：因失败传播阻塞
	remainingPred []uint32 // 图模式：尚未排出的待排前道数
	nextIdx       []int    // 非图 SGS：批次 → 批头在 PendingOps 里的位置

	ready    []uint32 // SGS 本轮候选（每趟派空为止）：有图优先秩时按 (秩, OpIdx) 升序，否则无序（派键末项是 OpIdx，次序与选择无关）
	readyPos []int    // 没有图优先秩的 SGS：工序 → 在 ready 里的位置，不在为 -1

	demand demandState
	tally  tally

	results   []wire.SolveResultRow
	failures  []wire.SolveFailureRow
	conflicts []wire.SolveFailureConflictRow
	failedOps uint32
}

// newDecoder 按卡 c 所在 Frame 的维度分配一个槽，并算好 Frame 静态量。
func newDecoder(c *model.CardEnv) decoder {
	req := c.Request()
	n, nb, nr := c.OpCount(), len(req.SolveBatches), c.ResourceCount()
	d := decoder{
		dueExclUs: make([]int64, nb), dueKnown: make([]bool, nb),
		calFirstUs: c.CalFirstUs(),
		batchRank:  make([]uint32, nb),
		timelines:  make([]slot.Timeline, nr), busyUs: make([]int64, nr), machineTypes: make([][]typeEntry, nr),
		progress: make([]int64, nb), groups: make([]groupBlock, len(req.SolveExtGroups)), memoOf: make([]int32, n),
		pinOf: make([]int32, n), done: make([]bool, n), lower: make([]int64, n), blocked: make([]bool, n),
		remainingPred: make([]uint32, n), nextIdx: make([]int, nb), readyPos: make([]int, n),
		demand: newDemandState(n, nb, nr), tally: newTally(nb),
	}
	for r := range d.timelines {
		d.timelines[r].Init(c.Capacity(model.ResourceID(r)))
	}
	for i, batch := range req.SolveBatches {
		d.dueExclUs[i], d.dueKnown[i] = model.DueExclusive(batch.HasDueDay, batch.DueDay)
	}
	return d
}

// reset 让槽从干净状态开始卡 c 上按决策 dec 的一趟：清空时间线、活跃工序记忆槽、忙时、工种邻接、组块与完成标记，重建
// 钉选、批次名次与资源需求链。只在某一派工模式下才读的状态由该模式的初始化覆盖（见 initReady）。
//
// 按工艺图就绪派工只在 SGS 下，且卡有活动分件图（每趟都按图）或决策带图优先秩；非分件卡上不带秩的解码（构造、局部搜索、GRASP/IG）
// 按线性 SGS。带秩的决策只出自有图就绪派工图的卡。
func (d *decoder) reset(c *model.CardEnv, dec *Decision) {
	d.c, d.dec = *c, *dec
	d.ranked = dec.GraphRanks != nil
	d.graph = dec.usesGraph(c)
	for k := range d.timelines {
		d.timelines[k].Reset()
		d.machineTypes[k] = d.machineTypes[k][:0]
	}
	clear(d.busyUs)
	clear(d.groups)
	clear(d.done)
	clear(d.nextIdx)
	clear(d.memoOf)
	d.freeSlots = d.freeSlots[:0]
	for i := range d.activeOps {
		d.freeSlots = append(d.freeSlots, int32(i))
	}
	d.ready = d.ready[:0]
	d.setPins()
	d.rankBatches()
	d.demand.reset(c, d.batchOrder)
	d.results = make([]wire.SolveResultRow, 0, len(c.Pending()))
	d.failures, d.conflicts, d.failedOps = nil, nil, 0
}

// setPins 按决策重建工序到钉选的索引。
func (d *decoder) setPins() {
	for i := range d.pinOf {
		d.pinOf[i] = -1
	}
	for k, p := range d.dec.Pins {
		d.pinOf[p.Op] = int32(k)
	}
}

// run 注入固定安排与范围外占用，按派工模式解码一趟并评估。
func (d *decoder) run() Outcome {
	d.inject()
	switch d.dec.Mode {
	case wire.SolveDispatchBatchOrder:
		d.runBatchOrder()
	case wire.SolveDispatchSgs:
		d.runSgs()
	}
	return d.evaluate()
}

func (dec *Decision) usesGraph(c *model.CardEnv) bool {
	return dec.Mode == wire.SolveDispatchSgs && (c.PieceGraph() || dec.GraphRanks != nil)
}

func (d *decoder) injectTiming() {
	req := d.c.Request()
	ops := req.SolveOps
	if d.graph {
		for _, op := range d.c.Pending() {
			d.lower[op] = req.SolveBatches[ops[op].BatchIdx].BaseUs
		}
	} else {
		for b, batch := range req.SolveBatches {
			d.progress[b] = batch.BaseUs
		}
	}
	for j, o := range req.SolveOutside {
		m, p := d.c.OutsideResources(j)
		d.occupy(m, p, o.StartUs, o.EndUs, -1)
	}
	for s, seed := range d.c.Seeds() {
		for _, occ := range d.c.CardSeedOccupancies(s) {
			d.occupy(occ.Machine, occ.Operator, occ.StartUs, occ.EndUs, -1)
		}
		if d.graph {
			for _, succ := range d.c.DispatchSuccs(int(seed.OpIdx)) {
				d.lower[succ] = max(d.lower[succ], seed.EndUs)
			}
		}
		if op := ops[seed.OpIdx]; op.HasExtGroup {
			d.groups[op.ExtGroupIdx] = groupBlock{set: true, startUs: seed.StartUs, endUs: seed.EndUs}
		}
	}
}

// inject 先铺纯换型背景，再注入范围外占用（宿主顺序：占设备、人员时间线并记工种邻接，不计忙时；OpID 命中工序的记下该工序，终评时它已排出的段算
// 结果段），再注入本卡固定安排（硬底在前、保留底盘在后：占用时段进时间线、计忙时、记工种邻接，完工供图模式后道的前道完工下界；
// 合并外协成员重建组块）。固定安排不推进批次进度。
func (d *decoder) inject() {
	d.injectChangeoverBg()
	d.injectTiming()
	req := d.c.Request()
	ops := req.SolveOps
	for j, o := range req.SolveOutside {
		machine, _ := d.c.OutsideResources(j)
		d.recordMachine(machine, o.StartUs, o.EndUs, o.OpID, workType(o.HasWorkType, o.WorkTypeIdx), d.c.OutsideOwner(j))
	}
	for s, seed := range d.c.Seeds() {
		op := ops[seed.OpIdx]
		for _, occ := range d.c.CardSeedOccupancies(s) {
			d.addBusy(occ.Machine, occ.Operator, occ.EndUs-occ.StartUs)
			d.recordMachine(occ.Machine, occ.StartUs, occ.EndUs, op.OpID, workType(op.HasWorkType, op.WorkTypeIdx), int32(seed.OpIdx))
		}
		d.done[seed.OpIdx] = true
	}
}

// occupy 把正长占用写进设备与人员的时间线。
func (d *decoder) occupy(machine, operator model.ResourceID, startUs, endUs int64, owner int32) {
	d.timelines[machine].Occupy(startUs, endUs, owner)
	d.timelines[operator].Occupy(startUs, endUs, owner)
}

// addBusy 给设备与人员计忙时。
func (d *decoder) addBusy(machine, operator model.ResourceID, us int64) {
	d.busyUs[machine] += us
	d.busyUs[operator] += us
}

// prevEnd 是工序的进度下界：图模式是前道完工下界（工序就绪时全部前道都已排出），否则是批次进度。
func (d *decoder) prevEnd(op uint32) int64 {
	if d.graph {
		return d.lower[op]
	}
	return d.progress[d.c.Request().SolveOps[op].BatchIdx]
}
