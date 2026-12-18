package search

import (
	"math/big"
	"testing"

	"aps/solver_go/internal/wire"
)

// TestRngSplitMixReference：状态 0 起的前三个输出是 SplitMix64 参考实现（Vigna splitmix64.c，种子 0）的公开值。
func TestRngSplitMixReference(t *testing.T) {
	r := rng{}
	for i, want := range []uint64{0xE220A8397B1DCDAF, 0x6E789E6AA1B965F4, 0x06C45D188009454F} {
		if got := r.next(); got != want {
			t.Fatalf("第 %d 个输出 = %#x，参考值 %#x", i, got, want)
		}
	}
}

// TestRngStreamKeyedByStageDirGen：一代的流只由 (阶段, 方向, 代) 决定——同键逐位相同、按值复制后各自从同一点继续；黄金值钉住
// 根常量与打包键；改进阶段 × 方向 × 前 256 代的首个输出两两不同。
func TestRngStreamKeyedByStageDirGen(t *testing.T) {
	golden := []struct {
		stage wire.SolveStage
		dir   wire.SolveObjective
		gen   uint32
		want  [2]uint64
	}{
		{wire.SolveStageProfiles, wire.SolveObjMinOverdue, 0, [2]uint64{0x8C94E32D2CDC72D8, 0x7323178EE47E4668}},
		{wire.SolveStageIteratedGreedy, wire.SolveObjMinChangeover, 41, [2]uint64{0x8473777ACA370D17, 0xEFD0A0998BAED0FF}},
		{wire.SolveStageVns, wire.SolveObjMinWeightedTardiness, 1<<32 - 1, [2]uint64{0xAC616D260DD7EA16, 0x1F999D62457EC170}},
	}
	for _, g := range golden {
		r := newRng(g.stage, g.dir, g.gen)
		if got := [2]uint64{r.next(), r.next()}; got != g.want {
			t.Fatalf("newRng(%d, %d, %d) 的前两个输出 = %#x，应为 %#x（按同一公式独立核算）", g.stage, g.dir, g.gen, got, g.want)
		}
	}
	a, b := newRng(wire.SolveStageRepair, wire.SolveObjMinTardiness, 9), newRng(wire.SolveStageRepair, wire.SolveObjMinTardiness, 9)
	for range 100 {
		if a.next() != b.next() {
			t.Fatal("同键的两条流不同")
		}
	}
	c := a
	if a.next() != c.next() || a.next() != c.next() {
		t.Fatal("按值复制的流没有从同一点继续")
	}
	seen := map[uint64]bool{}
	for stage := wire.SolveStageProfiles; stage <= wire.SolveStageIteratedGreedy; stage++ {
		for dir := wire.SolveObjMinOverdue; dir <= wire.SolveObjMinChangeover; dir++ {
			for gen := range uint32(256) {
				r := newRng(stage, dir, gen)
				x := r.next()
				if seen[x] {
					t.Fatalf("(%d, %d, %d) 的首个输出与先前的流相同", stage, dir, gen)
				}
				seen[x] = true
			}
		}
	}
}

// TestRngBelowAndUnit：below(n) 是 next·n 的高 64 位（math/big 逐个核对）并落在 [0, n)；unit 是输出高 32 位置最低位，落在
// [1, 2^32) 的奇数上。
func TestRngBelowAndUnit(t *testing.T) {
	r := newRng(wire.SolveStageVns, wire.SolveObjMinOverdue, 3)
	for i := range 2000 {
		n := 1 + i%37
		if i%5 == 0 {
			n = 1 << (i % 62)
		}
		probe := r
		x := probe.next()
		want := new(big.Int).Rsh(new(big.Int).Mul(new(big.Int).SetUint64(x), big.NewInt(int64(n))), 64).Int64()
		got := r.below(n)
		if int64(got) != want || got < 0 || got >= n {
			t.Fatalf("below(%d) = %d，next = %#x 时应为 %d", n, got, x, want)
		}
	}
	for range 2000 {
		probe := r
		x := probe.next()
		u := r.unit()
		if u != x>>32|1 || u&1 == 0 || u >= 1<<32 {
			t.Fatalf("unit = %#x，next = %#x", u, x)
		}
	}
}
