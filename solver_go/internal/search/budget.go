package search

import "aps/solver_go/internal/wire"

// genSlots 是一代并发解码的槽数上限：一代的作业表只由搜索状态决定，与 GOMAXPROCS 无关（GOMAXPROCS 只决定同时跑几个槽）。
const genSlots = 16

// depth 是一档搜索深度：budget 是 improve 的逻辑解码预算 B（含构造），patience 是一个方向连续多少次本方向解码未换解（档案停滞阈值）就停。
type depth struct {
	budget, patience uint32
}

// depthOf 是三档搜索深度的唯一常量表。
func depthOf(tier wire.SolveDepthTier) depth {
	var d depth
	switch tier {
	case wire.SolveDepthFast:
		d = depth{budget: 101, patience: 32}
	case wire.SolveDepthStandard:
		d = depth{budget: 420, patience: 64}
	case wire.SolveDepthDeep:
		d = depth{budget: 1168, patience: 128}
	}
	return d
}

// quotas 把一张卡的搜索预算 b 分给三个方向：每个辅方向 ⌊b/5⌋，主方向拿余下的 b − 2⌊b/5⌋（含它的构造解码）。
func quotas(b uint32) [dirCount]uint32 {
	aux := b / 5
	return [dirCount]uint32{b - 2*aux, aux, aux}
}

// searchBudget 是 searchCard 的逻辑预算：贪心只做配置的单趟构造（1 次），improve 按搜索深度档位。
func searchBudget(req *wire.SolveRequest) uint32 {
	var b uint32
	switch req.AlgoMode {
	case wire.SolveAlgoGreedy:
		b = 1
	case wire.SolveAlgoImprove:
		b = depthOf(req.SearchDepthTier).budget
	}
	return b
}
