package search

import (
	"slices"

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

// sameDecision 是两个决策逐字段相同。
func sameDecision(a, b decode.Decision) bool {
	return a.Mode == b.Mode && a.Sort == b.Sort && a.Rule == b.Rule && a.AtcKNum == b.AtcKNum && a.AtcKDen == b.AtcKDen &&
		a.PriorityWeight == b.PriorityWeight && a.DueWeight == b.DueWeight && slices.Equal(a.BatchOrder, b.BatchOrder) &&
		slices.Equal(a.GraphRanks, b.GraphRanks) && slices.Equal(a.Pins, b.Pins)
}

// commitOn 在硬底卡上按决策 dec 真实解码一次并做发布复核，以阶段 stage、方向 dir 记进过程账（改进搜索并发槽的提交口径：attemptOn
// 后 commit，不写进度帧），交出条目。
func commitOn(s *solver, r *chassisRun, stage wire.SolveStage, dir wire.SolveObjective, dec decode.Decision) entry {
	ws := decode.NewWorkspace(&r.cards[0])
	return s.commit(attemptOn(&r.cards[0], &ws, proposal{dec: dec}, stage, dir))
}
