// Package search 是 CMD_SOLVE 的完整求解：Frame 准入、策略卡或业务代表卡、确定性多核批搜索与统一过程 v2。
//
// 一次求解的解码都编进同一条序号轴（seq 从 1 起），预算、进度帧、过程点与卡的首次发现都用它，不读挂钟。
package search

import (
	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// dirCount 是一个主目标的搜索方向数：主目标在前，再两个辅方向（同宿主 core/models/objective.py 的 target_objectives，各目标都是 3
// 个）。
const dirCount = 3

// solver 是一次求解的全部状态：只读 frame、目标序、逻辑预算、过程账本、停止原因与进度出口。
type solver struct {
	frame   model.Frame
	targets [dirCount]wire.SolveObjective
	emit    func(wire.SolveProgress)
	total   uint32
	led     ledger
	stop    wire.SolveStopReason
}

// attempt 是一次计入预算与过程的解码：seq 是它在序号轴上的位置（undecoded 占位为 0），dec 与 hasProfile/profile 是来源元数据，
// dir 是产出它的搜索方向；rejected 时 rejection 是三项结果相关发布复核的拒绝行。
type attempt struct {
	seq        uint32
	dec        decode.Decision
	hasProfile bool
	profile    uint16
	stage      wire.SolveStage
	dir        wire.SolveObjective
	out        decode.Outcome
	rejected   bool
	rejection  wire.SolveCardRejectionRow
}

// Run 是 CMD_SOLVE 的唯一入口：emit 在终帧前按搜索进度同步写出进度帧。有在用底盘批次时出 A/B/C 三张策略卡，否则出业务代表卡。
func Run(req wire.SolveRequest, emit func(wire.SolveProgress)) (wire.SolveResponse, wire.AdmissionRejection, bool) {
	frame, rejection, ok := model.AdmitFrame(&req)
	if !ok {
		return wire.SolveResponse{}, rejection, false
	}
	s := newSolver(frame, emit)
	if s.frame.StrategyCards() {
		plan := s.chassisPlanDecodes()
		s.total += plan
		s.led.dirs[0].allotted += plan
		cards, held, fill, selected, hasSelected, winners := s.strategyCards()
		return s.respond(cards, held, fill, selected, hasSelected, winners), wire.AdmissionRejection{}, true
	}
	cards, selected, hasSelected, winners := s.representatives()
	return s.respond(cards, nil, nil, selected, hasSelected, winners), wire.AdmissionRejection{}, true
}

// newSolver 建一次求解的状态：目标序按主目标展开，逻辑预算先计入 searchCard 的预算（有底盘时 Run 再加 A/B 结构解码数）。
func newSolver(frame model.Frame, emit func(wire.SolveProgress)) solver {
	s := solver{frame: frame, emit: emit}
	req := s.frame.Request()
	s.targets = specOf(req.Objective).targets
	s.total = searchBudget(req)
	return s
}
