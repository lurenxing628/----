package search

import (
	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

func seqTo(n int) []uint32 {
	out := make([]uint32, n)
	for i := range out {
		out[i] = uint32(i)
	}
	return out
}

// commitOn 在硬底卡上按决策 dec 真实解码一次并做发布复核，以阶段 stage、方向 dir 记进过程账（改进搜索并发槽的提交口径：attemptOn
// 后 commit，不写进度帧），交出条目。
func commitOn(s *solver, r *chassisRun, stage wire.SolveStage, dir wire.SolveObjective, dec decode.Decision) entry {
	ws := decode.NewWorkspace(&r.cards[0])
	return s.commit(attemptOn(&r.cards[0], &ws, proposal{dec: dec}, stage, dir))
}
