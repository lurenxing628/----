package model

import "aps/solver_go/internal/wire"

// 交期与时刻的整数口径（CMD_SOLVE）。时刻是本地 naive 时刻的纪元微秒，日是纪元日。
const (
	DayUs = 86_400_000_000
	// NoDueDay 是 9999-12-31 的纪元日：ERP 的“无交期”哨兵，派工与拖期评估把它与无交期同视，交期优先策略仍把它排在无交期之前。
	NoDueDay = 2932896
	// NoDueUs 是 datetime.max（9999-12-31 23:59:59.999999）的纪元微秒，无交期批次的排他交期时刻。
	NoDueUs = (NoDueDay+1)*DayUs - 1

	maxInternalWorkUs = 900_000_000_000_000
	maxExternalWorkUs = 3_153_600_000_000_000
	// hourUs 是没有可用平均工时（本卡没有待排自制工序或其必需工时全为 0）时派工规则的工时尺度。
	hourUs = 3_600_000_000
)

// DueExclusive 是批次交期的排他时刻：有限交期 D 是 D 次日零点，known 为真；没有交期或交期为 NoDueDay 时是 NoDueUs，known 为假。
func DueExclusive(hasDueDay bool, dueDay int32) (dueExclUs int64, known bool) {
	if !hasDueDay || dueDay == NoDueDay {
		return NoDueUs, false
	}
	return (int64(dueDay) + 1) * DayUs, true
}

// Frame 是通过准入的 CMD_SOLVE 冻结事实闭包：目录、各表已核过的行与准入时一次建好的只读索引（静态候选与硬底资源池、未裁剪工艺图
// 及其按批切分的拓扑序、种子与底盘下标、硬底种子占用、按设备分桶的纯换型背景、硬底固定端点）。准入之后不再写入，按值复制的副本共享
// 同一份底层数组，全部卡与并发解码共用。
type Frame struct {
	catalog
	req wire.SolveRequest

	preds   [][]uint32 // 按工序行：未裁剪直接前道，宿主原序（同一底层数组的逐行切片）
	succs   [][]uint32 // 按工序行：直接后道，OpIdx 升序
	topo    []int      // 未裁剪图的拓扑序：全部工序行按 (BatchIdx, Seq, OpIdx) 升序（准入核过 OrderRank 恰是它的名次）
	revTopo []int      // topo 的逆序：后道总在前道之前（固定首开沿直接后道向上游传）
	batchLo []uint32   // 批次 b 的全部工序行是 topo[batchLo[b]:batchLo[b+1]]（(Seq, OpIdx) 升序）

	groupLo   []uint32 // 合并外协组 g 的成员是 groupRows[groupLo[g]:groupLo[g+1]]（OpIdx 升序）
	groupRows []uint32

	seedOf []int32 // 按工序行：硬底种子下标，-1 没有
	fillOf []int32 // 按工序行：底盘候选下标，-1 没有

	seedOccLo  []uint32    // 硬底种子 s 的占用是 seedOccs[seedOccLo[s]:seedOccLo[s+1]]
	seedHistHi []uint32    // 其中已闭合历史实占是 seedOccs[seedOccLo[s]:seedHistHi[s]]
	seedOccs   []Occupancy // 硬底种子占用，按种子顺序
	hardSeeds  []CardSeed  // 硬底种子的固定安排（宿主序），全部卡共用

	unproven []bool // 按 ResourceID：可用时刻不明

	outsideOwner []int32 // 按范围外占用：OpID 命中的工序行（暂停工序的历史段），没有命中为 -1

	authRow      []uint32                     // 目录授权表（人员、设备升序）第 k 行对应的 SolveAuthorizations 行
	authLo       []uint32                     // AutoAssign 时建：设备 m 的授权是 SolveAuthorizations[authLo[m]:authLo[m+1]]（人员升序）
	typeMachines []wire.RcMachineTypeInputRow // AutoAssign 时建：设备工种表按（工种，设备）升序的副本
	candidates   [][]MachineCandidate         // 按工序行：Pending 自制工序在有效预设下的静态候选，其余为空
	covers       []pairCover                  // AutoAssign 时按工序行：静态候选配对的覆盖描述
	hardPool     hardResourcePool             // AutoAssign 时建：硬底证明前的消费级资源池（急单争用资源的口径）

	bgLo   []uint32 // 设备 m 的纯换型背景是 bgRows[bgLo[m]:bgLo[m+1]]
	bgRows []wire.SolveChangeoverBgRow

	strategyCards bool // 有在用底盘批次
	pieceGraph    bool // 有活动分件工艺图

	hard boundResult // 硬底固定端点（只有硬底种子时的 boundWindows，card_bounds.go）：硬底卡直接用，A 卡 S4 在它上面核前后顺序
}

// hardResourcePool 是硬底证明前全部待排自制工序 P 消费的资源池（B 卡急单争用资源在硬底卡上查的就是它）。设备只取在用且可用时刻已
// 证的（M）。
type hardResourcePool struct {
	// machinesByType 是工种 → 能做它的 M 中设备（ResourceID 升序）。P 非空时键恰是 P 的工种（没有可用设备的工种也留空键），P 为空时
	// 键是 M 中设备的全部工种。出现在某个值里的设备是相关设备。
	machinesByType map[uint32][]ResourceID
	// operatorsByMachine 按 MachineIdx：相关设备上被 P 消费的有效授权人员（在用、可用时刻已证、授权算数），OperatorIdx 升序。
	operatorsByMachine [][]uint32
	// machinesByOperator 按 OperatorIdx：同一批消费授权的设备，ResourceID 升序。
	machinesByOperator [][]ResourceID
	// filterSkills 是有相关设备能做多个工种（按设备的完整工种数）：此时设备上的人员还要有该工种资格才算。
	filterSkills bool
}

// MachineCandidate 是一道待排自制工序的一台合格设备：Operators 是这台设备上的合格人员（按 ResourceID 升序）。
type MachineCandidate struct {
	Machine   ResourceID
	Operators []RankedOperator
}

// RankedOperator 是候选人员与他在这台设备上的授权秩（越小越优先）。
type RankedOperator struct {
	Operator ResourceID
	Rank     int32
}

// Occupancy 是一段正长资源占用：设备与人员都在（自制硬底种子与底盘候选的资源由准入保证）。
type Occupancy struct {
	Machine, Operator ResourceID
	StartUs, EndUs    int64
}

// DemandChain 是一条资源需求链：同批同分件（没有分件的同批工序合为一条）的有资源声明（自制、工时非 0）待排工序，按 (Seq, OpIdx)
// 升序。
type DemandChain struct{ Members []uint32 }

// Request 是已准入的请求：下游读标量与非资源字段。
func (f *Frame) Request() *wire.SolveRequest { return &f.req }

// CalFirstUs 是日历可查询起点（CalFirstDay 次日零点）。
func (f *Frame) CalFirstUs() int64 { return int64(f.req.CalFirstDay+1) * DayUs }

// OpCount 是工序行数。
func (f *Frame) OpCount() int { return len(f.req.SolveOps) }

// Preds 是工序行 i 的未裁剪直接前道（宿主原序，含待料、跳过的行）。
func (f *Frame) Preds(i int) []uint32 { return f.preds[i] }

// Succs 是工序行 i 的直接后道（OpIdx 升序）。
func (f *Frame) Succs(i int) []uint32 { return f.succs[i] }

// PredLists 是按工序行的整张前道表（与 Preds 同一份数据）。
func (f *Frame) PredLists() [][]uint32 { return f.preds }

// TopoOrder 是未裁剪工艺图的拓扑序：全部工序行按 (BatchIdx, Seq, OpIdx) 升序（即 OrderRank 序），前道（准入保证 OrderRank 更小）
// 总在后道之前。
func (f *Frame) TopoOrder() []int { return f.topo }

// Group 是工序行 i 的合并外协组身份。
func (f *Frame) Group(i int) GroupRef {
	op := &f.req.SolveOps[i]
	return GroupRef{Has: op.HasExtGroup, Idx: op.ExtGroupIdx}
}

// GroupMembers 是合并外协组 g 的全部成员（OpIdx 升序）。
func (f *Frame) GroupMembers(g uint32) []uint32 { return f.groupRows[f.groupLo[g]:f.groupLo[g+1]] }

// SeedOf 是工序行 i 的硬底种子下标。
func (f *Frame) SeedOf(i int) (int, bool) { return int(f.seedOf[i]), f.seedOf[i] >= 0 }

// FillOf 是工序行 i 的底盘候选下标。
func (f *Frame) FillOf(i int) (int, bool) { return int(f.fillOf[i]), f.fillOf[i] >= 0 }

// SeedOccupancies 是硬底种子 s 占用的资源时段（都是正长、有设备与人员）：正长自制的 Completed 与 Continuation 按分段，Pinned 与
// HoldWindow 整段占原设备、人员；点种子与外协种子为空。
func (f *Frame) SeedOccupancies(s int) []Occupancy {
	return f.seedOccs[f.seedOccLo[s]:f.seedOccLo[s+1]]
}

// SeedHistory 是硬底种子 s 的占用里已闭合的历史实占：Completed 的全部分段、Continuation 除末段（未来续占尾段）外的分段，其余为空。
func (f *Frame) SeedHistory(s int) []Occupancy { return f.seedOccs[f.seedOccLo[s]:f.seedHistHi[s]] }

// FillResources 是底盘候选 k 的底盘版本原安排设备与人员：工序现为自制时恒有（准入 arrangementOK），现为外协时两侧都是 NoResource。
func (f *Frame) FillResources(k int) (machine, operator ResourceID) {
	fl := &f.req.SolveFills[k]
	return machineID(fl.HasMachine, fl.MachineIdx), f.optionalOperator(fl.HasOperator, fl.OperatorIdx)
}

// OpResources 是工序行 i 的有效预设设备与人员（宿主已按资源缺口单边清空；没有为 NoResource，外协恒为 NoResource）。
func (f *Frame) OpResources(i int) (machine, operator ResourceID) {
	op := &f.req.SolveOps[i]
	return machineID(op.HasMachine, op.MachineIdx), f.optionalOperator(op.HasOperator, op.OperatorIdx)
}

// Unproven 报告资源可用时刻不明（SolveUnproven）；NoResource（外协或缺失的一侧）不在。
func (f *Frame) Unproven(r ResourceID) bool { return r != NoResource && f.unproven[r] }

// RushBatch 是批次 b 是急件（urgent 或 critical，同宿主 core/models/batch.py 的 RUSH_BATCH_PRIORITIES）：急件批次按急件日历许可派
// 工、也是急单争用资源与特征的口径，全仓只此一处判定。
func (f *Frame) RushBatch(b uint32) bool {
	return f.req.SolveBatches[b].Priority != wire.SolvePriorityNormal
}

// StrategyCards 是本帧走策略卡：有活跃批次在在用底盘里。
func (f *Frame) StrategyCards() bool { return f.strategyCards }

// PieceGraph 是本帧有活动分件工艺图：有非待料、跳过的工序带分件，解码强制按工艺图就绪 SGS。
func (f *Frame) PieceGraph() bool { return f.pieceGraph }

// OutsideResources 是范围外占用 j 的设备与人员（恒在，准入保证）。
func (f *Frame) OutsideResources(j int) (machine, operator ResourceID) {
	o := &f.req.SolveOutside[j]
	return ResourceID(o.MachineIdx), f.operatorID(o.OperatorIdx)
}

// OutsideOwner 是范围外占用 j 的 OpID 命中的工序行（暂停工序的历史段属于它），没有命中为 -1。
func (f *Frame) OutsideOwner(j int) int32 { return f.outsideOwner[j] }

// ChangeoverBg 是设备 machine 上的纯换型背景，按 (StartUs, EndUs, OpID) 升序。
func (f *Frame) ChangeoverBg(machine ResourceID) []wire.SolveChangeoverBgRow {
	return f.bgRows[f.bgLo[machine]:f.bgLo[machine+1]]
}
