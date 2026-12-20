package search

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// TestDepthTiers：三档逻辑预算、档案停滞阈值与方向配额是可读常量表；配额加起来恰是预算，贪心只做 1 次构造。
func TestDepthTiers(t *testing.T) {
	cases := []struct {
		tier     wire.SolveDepthTier
		budget   uint32
		patience uint32
		quota    [dirCount]uint32
	}{
		{wire.SolveDepthFast, 101, 32, [dirCount]uint32{61, 20, 20}},
		{wire.SolveDepthStandard, 420, 64, [dirCount]uint32{252, 84, 84}},
		{wire.SolveDepthDeep, 1168, 128, [dirCount]uint32{702, 233, 233}},
	}
	for _, c := range cases {
		d := depthOf(c.tier)
		q := quotas(d.budget)
		if d.budget != c.budget || d.patience != c.patience || q != c.quota || q[0]+q[1]+q[2] != c.budget {
			t.Fatalf("档位 %d：预算 %d 停滞阈值 %d 配额 %v，期望 %d %d %v", c.tier, d.budget, d.patience, q, c.budget, c.patience, c.quota)
		}
		improve := wire.SolveRequest{AlgoMode: wire.SolveAlgoImprove, SearchDepthTier: c.tier}
		greedy := wire.SolveRequest{AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: c.tier}
		if searchBudget(&improve) != c.budget || searchBudget(&greedy) != 1 {
			t.Fatalf("档位 %d：improve 预算 %d、贪心预算 %d", c.tier, searchBudget(&improve), searchBudget(&greedy))
		}
	}
}
