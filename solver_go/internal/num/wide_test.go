package num

import (
	"math/big"
	"testing"
)

// randU128 是位长恰为 n（1 ≤ n ≤ 128）的随机正 U128。
func (r *splitMix) randU128(n int) U128 {
	if n <= 64 {
		return U128{Lo: r.bitsBelow(n)}
	}
	return U128{Hi: r.bitsBelow(n - 64), Lo: r.next()}
}

// TestU128CmpAgainstBig：三向比较逐对照 math/big，两半错位与相等都要命中。
func TestU128CmpAgainstBig(t *testing.T) {
	hits := map[int]int{}
	for _, x := range u128Values {
		for _, y := range u128Values {
			got, want := x.Cmp(y), toBig(x).Cmp(toBig(y))
			if got != want {
				t.Fatalf("Cmp(%x, %x) = %d，参照 %d", x, y, got, want)
			}
			hits[got]++
		}
	}
	if hits[-1] == 0 || hits[0] == 0 || hits[1] == 0 {
		t.Fatalf("三个方向没有全部命中：%v", hits)
	}
}

// TestCmpFracAgainstRat：随机分数与“同一分数的倍数写法”（必须判等）逐对照 math/big 的有理数比较。
func TestCmpFracAgainstRat(t *testing.T) {
	r := splitMix{state: 7}
	hits := map[int]int{}
	check := func(an, ad, bn, bd uint64) {
		want := new(big.Rat).SetFrac(new(big.Int).SetUint64(an), new(big.Int).SetUint64(ad)).Cmp(
			new(big.Rat).SetFrac(new(big.Int).SetUint64(bn), new(big.Int).SetUint64(bd)))
		if got := CmpFrac(an, ad, bn, bd); got != want {
			t.Fatalf("CmpFrac(%d/%d, %d/%d) = %d，参照 %d", an, ad, bn, bd, got, want)
		}
		hits[want]++
	}
	for range 2000 {
		an, ad := r.bitsBelow(1+int(r.next()%64))-1, r.bitsBelow(1+int(r.next()%64))
		bn, bd := r.bitsBelow(1+int(r.next()%64))-1, r.bitsBelow(1+int(r.next()%64))
		check(an, ad, bn, bd)
		k := r.bitsBelow(8)
		if an < 1<<55 && ad < 1<<55 {
			check(an, ad, an*k, ad*k)
		}
	}
	check(0, 1, 0, 7)
	check(^uint64(0), 1, ^uint64(0), 1)
	check(^uint64(0), ^uint64(0)-1, 1, 1)
	if hits[-1] == 0 || hits[0] == 0 || hits[1] == 0 {
		t.Fatalf("三个方向没有全部命中：%v", hits)
	}
}

// TestDiv64AgainstBig：随机被除数与除数（含除数 1、2^64−1 与被除数高半大于除数）逐对照 math/big 的下取整除法。
func TestDiv64AgainstBig(t *testing.T) {
	r := splitMix{state: 11}
	divisors := []uint64{1, 2, 3, 1 << 63, ^uint64(0)}
	for range 2000 {
		x := r.randU128(1 + int(r.next()%128))
		for _, d := range append(divisors, r.bitsBelow(1+int(r.next()%64))) {
			want := new(big.Int).Quo(toBig(x), new(big.Int).SetUint64(d))
			if got := toBig(x.Div64(d)); got.Cmp(want) != 0 {
				t.Fatalf("%x / %d = %v，参照 %v", x, d, got, want)
			}
		}
	}
}

// TestIsqrtAgainstBig：0、1、最大值、完全平方数与它的前后邻居、随机位长逐对照 math/big 的整数平方根。
func TestIsqrtAgainstBig(t *testing.T) {
	r := splitMix{state: 13}
	values := []U128{{}, {Lo: 1}, {Lo: 2}, {Lo: 3}, {Lo: 4}, {Hi: ^uint64(0), Lo: ^uint64(0)}, {Hi: 1}}
	for range 2000 {
		values = append(values, r.randU128(1+int(r.next()%128)))
		s := r.next()
		sq := Mul64(s, s)
		values = append(values, sq, sq.Add(U128{Lo: 1}), sq.Sub(U128{Lo: 1}))
	}
	for _, x := range values {
		want := new(big.Int).Sqrt(toBig(x))
		if got := x.Isqrt(); new(big.Int).SetUint64(got).Cmp(want) != 0 {
			t.Fatalf("Isqrt(%x) = %d，参照 %v", x, got, want)
		}
	}
}

// TestDivSqrtAgainstBig：⌊x/√k⌋ 是满足 q²·k ≤ x² 的最大整数 q，逐对照 math/big；k = 1 时就是 x，k 为完全平方数时整除。
func TestDivSqrtAgainstBig(t *testing.T) {
	r := splitMix{state: 17}
	ref := func(x, k uint64) *big.Int {
		x2 := new(big.Int).Mul(new(big.Int).SetUint64(x), new(big.Int).SetUint64(x))
		return new(big.Int).Sqrt(x2.Quo(x2, new(big.Int).SetUint64(k)))
	}
	cases := [][2]uint64{{0, 1}, {7, 1}, {12, 4}, {13, 4}, {10, 2}, {^uint64(0), 1}, {^uint64(0), ^uint64(0)}, {1, 2}}
	for range 2000 {
		cases = append(cases, [2]uint64{r.bitsBelow(1 + int(r.next()%64)), r.bitsBelow(1 + int(r.next()%20))})
	}
	for _, c := range cases {
		if got := DivSqrt(c[0], c[1]); new(big.Int).SetUint64(got).Cmp(ref(c[0], c[1])) != 0 {
			t.Fatalf("DivSqrt(%d, %d) = %d，参照 %v", c[0], c[1], got, ref(c[0], c[1]))
		}
	}
	if got := DivSqrt(7, 1); got != 7 {
		t.Fatalf("DivSqrt(7, 1) = %d", got)
	}
	if got := DivSqrt(12, 4); got != 6 {
		t.Fatalf("DivSqrt(12, 4) = %d", got)
	}
}

// TestU128Log2Q32 黄金表与神谕：低半（与包级 Log2Q32 同值）、恰好越出 64 位、最大值与 2 的幂（精确），随机位长都落在真值
// 下取整往下至多 2 个单位内。
func TestU128Log2Q32(t *testing.T) {
	golden := []struct {
		x    U128
		want int64
	}{
		{U128{Lo: 1}, 0},
		{U128{Lo: 3}, 6807362105},
		{U128{Hi: 1}, 64 << 32},
		{U128{Hi: 1 << 63}, 127 << 32},
		{U128{Hi: 3}, 64<<32 + 6807362105},
	}
	for _, g := range golden {
		if got := g.x.Log2Q32(); got != g.want {
			t.Errorf("Log2Q32(%x) = %d，want %d", g.x, got, g.want)
		}
	}
	r := splitMix{state: 19}
	values := []U128{{Hi: ^uint64(0), Lo: ^uint64(0)}, {Hi: 1, Lo: 1}}
	for range 3000 {
		values = append(values, r.randU128(1+int(r.next()%128)))
	}
	decided := 0
	for _, x := range values {
		floor, ok := refLog2Floor(toBig(x), big.NewInt(1), 32)
		if !ok {
			continue
		}
		decided++
		if got := x.Log2Q32(); got < floor-2 || got > floor {
			t.Fatalf("Log2Q32(%x) = %d，真值下取整 %d", x, got, floor)
		}
	}
	if decided < len(values)/2 {
		t.Fatalf("神谕只判定了 %d/%d 个值", decided, len(values))
	}
}
