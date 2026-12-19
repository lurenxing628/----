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

// TestIGRngsDualStream：迭代贪心双流 igRngs(dir, gen) 返回互异的提案流 prop 与接受流 acc（按 igAcceptSalt 分离）；
// 同键逐位相同、按值复制后各自从同一点继续；黄金值钉住根常量与打包键；四个方向 × 前 256 代的提案流与接受流首输出两两不同。
func TestIGRngsDualStream(t *testing.T) {
	golden := []struct {
		dir      wire.SolveObjective
		gen      uint32
		wantProp [2]uint64
	}{
		{wire.SolveObjMinChangeover, 41, [2]uint64{0x8473777ACA370D17, 0xEFD0A0998BAED0FF}},
	}
	for _, g := range golden {
		prop, acc := igRngs(g.dir, g.gen)
		if got := [2]uint64{prop.next(), prop.next()}; got != g.wantProp {
			t.Fatalf("igRngs(%d, %d) 提案流前两个输出 = %#x，应为 %#x", g.dir, g.gen, got, g.wantProp)
		}
		wantAcc := igRng(g.dir, g.gen^igAcceptSalt)
		if acc != wantAcc {
			t.Fatalf("igRngs(%d, %d) 接受流未按 igAcceptSalt 派生", g.dir, g.gen)
		}
	}
	a1, a2 := igRngs(wire.SolveObjMinTardiness, 9)
	b1, b2 := igRngs(wire.SolveObjMinTardiness, 9)
	for range 100 {
		if a1.next() != b1.next() || a2.next() != b2.next() {
			t.Fatal("同键的两对 IG 双流不同")
		}
	}
	c := a1
	if a1.next() != c.next() || a1.next() != c.next() {
		t.Fatal("按值复制的流没有从同一点继续")
	}
	seen := map[uint64]bool{}
	for dir := wire.SolveObjMinOverdue; dir <= wire.SolveObjMinChangeover; dir++ {
		for gen := range uint32(256) {
			prop, acc := igRngs(dir, gen)
			px, ax := prop.next(), acc.next()
			if seen[px] || seen[ax] || px == ax {
				t.Fatalf("(%d, %d) 的提案/接受首输出冲突：%#x / %#x", dir, gen, px, ax)
			}
			seen[px], seen[ax] = true, true
		}
	}
}

// TestRngBelowAndUnit：below(n) 是 next·n 的高 64 位（math/big 逐个核对）并落在 [0, n)；unit 是输出高 32 位置最低位，落在
// [1, 2^32) 的奇数上。
func TestRngBelowAndUnit(t *testing.T) {
	r, _ := igRngs(wire.SolveObjMinOverdue, 3)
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
