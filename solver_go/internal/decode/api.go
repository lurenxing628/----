// Package decode 是 CMD_SOLVE 的确定性单趟构造解码：在一张卡（model.CardEnv）上按一次决策（Decision）把卡的固定安排与范围外占用注
// 入运行状态，按批次序或 SGS（线性批头或工艺图就绪集）逐道派工（缺资源时自动派工），记成功、失败与连带阻塞，最后给出精确整数目标
// 指标与评分范围。
//
// 资源只经 model.CardEnv 取得（ResourceID）；本包读请求里的工序、批次等非资源字段，不读任何机人、资质、停机字段。
package decode

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// Pin 是一道待排自制工序的资源钉选覆盖（精英修补用）：解码把它视同本趟双侧预设在 (Machine, Operator) 上直接放置（不经自动派工，失
// 败归因同双预设工序），资源需求声明也只含这一对。钉定的一对须是该工序的一条本卡候选配对。
type Pin struct {
	Op                uint32
	Machine, Operator model.ResourceID
}

// Decision 是一次解码的决策：构造方式与可选覆盖。Rule 只在 SGS 起作用；AtcKNum/AtcKDen 只在 Rule 为 ATC 时非 0；PriorityWeight/
// DueWeight 只在 Sort 为 Weighted 时非 0。BatchOrder 非 nil 时是本卡可移动批次（CardEnv.MovableBatches）的一个排列（覆盖 Sort）；GraphRanks 非 nil 时按工序行
// 给出图优先秩（越小越优先，排在可行惩罚之后、派工主键之前），只用于 SGS 且卡 GraphMode，这趟按工艺图就绪派工（分件卡的 SGS
// 不带秩也按图）；Pins 按 Op 升序、互不相同。
type Decision struct {
	Mode                      wire.SolveDispatchMode
	Sort                      wire.SolveSortStrategy
	Rule                      wire.SolveDispatchRule
	AtcKNum, AtcKDen          uint32
	PriorityWeight, DueWeight uint16
	BatchOrder                []uint32
	GraphRanks                []uint32
	Pins                      []Pin
}

// Metrics 是一趟解码的 9 项精确目标指标（口径见 evaluate）。
type Metrics struct {
	CompletionKind     wire.SolveCompletionKind
	FailedOps          uint32
	OverdueCount       uint32
	TotalTardiness     num.U128
	WeightedTardiness  num.U128
	MakespanUs         int64
	ChangeoverCount    uint32
	CompletedBatches   uint32
	UnscheduledBatches uint32
}

// Scope 是一趟解码的评分范围：ScheduledOps 是有结果的工序（本卡固定安排与本趟排出，OpIdx 升序），CompleteBatches 是完工批次（批次
// 下标升序）；ComponentsKnown 是目标分量描述真实批次（全部完工，或缺口都有失败证据），IsComplete 是全部完工。部分解只在
// (ScheduledOps, CompleteBatches) 相同的范围内互相比较。
type Scope struct {
	ScheduledOps    []uint32
	CompleteBatches []uint32
	ComponentsKnown bool
	IsComplete      bool
}

// Outcome 是一趟解码的结果：Results 按派工顺序只列本趟排出的待排工序；Failures 按记账顺序，Conflicts 按失败行顺序铺满各行的
// ConflictCount。全部切片归本次调用所有，不与 Workspace 共享。
type Outcome struct {
	Results   []wire.SolveResultRow
	Failures  []wire.SolveFailureRow
	Conflicts []wire.SolveFailureConflictRow
	Metrics   Metrics
	Scope     Scope
}

// Workspace 是一个并发槽的可复用解码缓冲（时间线、活跃工序记忆槽、就绪集、资源需求与评估的计数），按建它的卡所在 Frame 的维度分配，
// 可在同一 Frame 的各卡之间复用。每趟解码开始时全部复位，结果与复用历史无关。一个 Workspace 只归一个 goroutine，不可复制后并用
// （副本共享底层数组与记忆槽）；每个槽各用 NewWorkspace 建一份。
type Workspace struct{ d decoder }

// NewWorkspace 为卡 c 所在的 Frame 建一个解码槽。
func NewWorkspace(c *model.CardEnv) Workspace {
	return Workspace{d: newDecoder(c)}
}

// Decode 在卡 c 上按决策 d 解码一趟。c 与 d 只读，可被多个槽并发共享。
func Decode(c *model.CardEnv, d *Decision, ws *Workspace) Outcome {
	ws.d.reset(c, d)
	return ws.d.run()
}
