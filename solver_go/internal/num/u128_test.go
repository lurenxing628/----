package num

import (
	"math/big"
	"testing"
)

var two128 = new(big.Int).Lsh(big.NewInt(1), 128)

func toBig(x U128) *big.Int {
	return new(big.Int).Or(new(big.Int).Lsh(new(big.Int).SetUint64(x.Hi), 64), new(big.Int).SetUint64(x.Lo))
}

// u128Values 覆盖 0、各半边的 0/1/满、两半错位（高半大低半小与相反）与一般值。
var u128Values = func() []U128 {
	top := ^uint64(0)
	return []U128{
		{}, {Lo: 1}, {Lo: top}, {Hi: 1}, {Hi: 1, Lo: top}, {Hi: top, Lo: top}, {Hi: top}, {Hi: 2, Lo: 1}, {Hi: 1, Lo: 2},
		{Hi: 0x1234_5678_9abc_def0, Lo: 0x0fed_cba9_8765_4321}, {Hi: 3, Lo: 1 << 63},
	}
}()

// TestU128Arithmetic：加减（模 2^128）、小于与判零逐对照 math/big；Less 的两半错位用例分开高半与低半的比较方向。
func TestU128Arithmetic(t *testing.T) {
	lessHits, notLessHits := 0, 0
	for _, x := range u128Values {
		for _, y := range u128Values {
			bx, by := toBig(x), toBig(y)
			if got, want := toBig(x.Add(y)), new(big.Int).Mod(new(big.Int).Add(bx, by), two128); got.Cmp(want) != 0 {
				t.Fatalf("%x + %x = %v，参照 %v", x, y, got, want)
			}
			diff := new(big.Int).Sub(bx, by)
			if got, want := toBig(x.Sub(y)), diff.Mod(diff, two128); got.Cmp(want) != 0 {
				t.Fatalf("%x − %x = %v，参照 %v", x, y, got, want)
			}
			want := bx.Cmp(by) < 0
			if got := x.Less(y); got != want {
				t.Fatalf("%x < %x 得 %v，参照 %v", x, y, got, want)
			}
			if want {
				lessHits++
			} else {
				notLessHits++
			}
		}
		if got, want := x.IsZero(), toBig(x).Sign() == 0; got != want {
			t.Fatalf("IsZero(%x) 得 %v，参照 %v", x, got, want)
		}
	}
	if lessHits == 0 || notLessHits == 0 {
		t.Fatalf("小于的两侧命中 %d / %d，应都非零", lessHits, notLessHits)
	}
}

// TestMul64：完整 128 位积对照 math/big，含满值平方。
func TestMul64(t *testing.T) {
	top := ^uint64(0)
	values := []uint64{0, 1, 2, 10000, 20000, 1 << 32, 1<<32 + 1, 1 << 63, top - 1, top, 86_400_000_000, 900_000_000_000_000}
	for _, a := range values {
		for _, b := range values {
			want := new(big.Int).Mul(new(big.Int).SetUint64(a), new(big.Int).SetUint64(b))
			if got := Mul64(a, b); toBig(got).Cmp(want) != 0 {
				t.Fatalf("%d × %d = %x，参照 %v", a, b, got, want)
			}
		}
	}
	if got := Mul64(top, top); got != (U128{Hi: top - 1, Lo: 1}) {
		t.Fatalf("满值平方 %x", got)
	}
}

// TestCeilDiv64：向上取整商对照 math/big，整除与不整除、商贴近 uint64 上限各有用例。
func TestCeilDiv64(t *testing.T) {
	top := ^uint64(0)
	cases := []struct {
		x U128
		d uint64
	}{
		{U128{Lo: 0}, 7}, {U128{Lo: 1}, 7}, {U128{Lo: 14}, 7}, {U128{Lo: 15}, 7}, {U128{Lo: 1}, 1},
		{U128{Lo: 1_728_000_000_000_000}, 20000}, {U128{Lo: 1_728_000_000_000_001}, 20000},
		{U128{Hi: 1, Lo: 0}, 2}, {U128{Hi: 1, Lo: 1}, 2}, {Mul64(top, 3), 3}, {Mul64(top-1, 3).Add(U128{Lo: 1}), 3},
		{U128{Hi: top - 1}, top},
	}
	exact, inexact := 0, 0
	for _, c := range cases {
		d := new(big.Int).SetUint64(c.d)
		q, r := new(big.Int).QuoRem(toBig(c.x), d, new(big.Int))
		if r.Sign() != 0 {
			q.Add(q, big.NewInt(1))
			inexact++
		} else {
			exact++
		}
		if got := c.x.CeilDiv64(c.d); new(big.Int).SetUint64(got).Cmp(q) != 0 {
			t.Fatalf("⌈%x / %d⌉ = %d，参照 %v", c.x, c.d, got, q)
		}
	}
	if exact == 0 || inexact == 0 {
		t.Fatalf("整除 %d 例、不整除 %d 例，应都非零", exact, inexact)
	}
}
