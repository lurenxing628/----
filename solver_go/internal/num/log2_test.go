package num

import (
	"math/big"
	"math/bits"
	"testing"
)

// refPrec 是区间神谕的定点小数位数：32 次平方把相对误差放大 2^32 倍，320 位仍留下远多于判定所需的余量。
const refPrec = 320

// refLog2Floor 是 ⌊log2(num/den)·2^fracBits⌋ 的区间神谕（num、den 为正的任意精度整数），与被测实现不共用任何函数：先精确定出
// 整数部分 e（2^e ≤ num/den < 2^(e+1)），再把 y = (num/den)·2^−e ∈ [1, 2) 夹在 refPrec 位定点的上下界之间逐位平方——下界
// 平方后不小于 2 判 1 并把两界减半，上界平方后小于 2 判 0；两界跨过 2 时真值离分界太近、无法判定，ok 为假。
func refLog2Floor(num, den *big.Int, fracBits int) (int64, bool) {
	e := num.BitLen() - den.BitLen()
	if new(big.Int).Lsh(num, uint(max(-e, 0))).Cmp(new(big.Int).Lsh(den, uint(max(e, 0)))) < 0 {
		e--
	}
	lo, rem := new(big.Int).QuoRem(new(big.Int).Lsh(num, uint(refPrec-e)), den, new(big.Int))
	hi := new(big.Int).Set(lo)
	if rem.Sign() != 0 {
		hi.Add(hi, big.NewInt(1))
	}
	ulp := new(big.Int).Sub(new(big.Int).Lsh(big.NewInt(1), refPrec), big.NewInt(1))
	two := new(big.Int).Lsh(big.NewInt(1), refPrec+1)
	result := int64(e)
	for range fracBits {
		lo.Rsh(lo.Mul(lo, lo), refPrec)
		hi.Rsh(hi.Add(hi.Mul(hi, hi), ulp), refPrec)
		result <<= 1
		switch {
		case lo.Cmp(two) >= 0:
			result |= 1
			lo.Rsh(lo, 1)
			hi.Rsh(hi.Add(hi, big.NewInt(1)), 1)
		case hi.Cmp(two) < 0:
		default:
			return 0, false
		}
	}
	return result, true
}

func refLog2Q32(num, den uint64) (int64, bool) {
	return refLog2Floor(new(big.Int).SetUint64(num), new(big.Int).SetUint64(den), 32)
}

// checkLog2 核对 Log2Q32(num, den) 落在 {⌊T⌋−1, ⌊T⌋}；交出它是否恰为 ⌊T⌋ 与神谕能否判定。
func checkLog2(t *testing.T, num, den uint64) (exact, decided bool) {
	t.Helper()
	floor, ok := refLog2Q32(num, den)
	if !ok {
		return false, false
	}
	got := Log2Q32(num, den)
	if got != floor && got != floor-1 {
		t.Fatalf("Log2Q32(%d, %d) = %d，真值下取整 %d：应为它或少 1", num, den, got, floor)
	}
	return got == floor, true
}

// splitMix 是测试用的确定性随机源。
type splitMix struct{ state uint64 }

func (r *splitMix) next() uint64 {
	r.state += 0x9e3779b97f4a7c15
	z := r.state
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9
	z = (z ^ (z >> 27)) * 0x94d049bb133111eb
	return z ^ (z >> 31)
}

// bitsBelow 是位长恰为 n（1 ≤ n ≤ 64）的随机正整数。
func (r *splitMix) bitsBelow(n int) uint64 {
	v := r.next() >> (64 - n)
	return v | 1<<(n-1)
}

// TestLog2Q32Golden：可读黄金表，每行同时过区间神谕。覆盖 1 与 2 的幂（精确）、整数部分的正负两侧、2 的幂两侧的相邻值、
// 定义域两端（1/2^63、(2^64−1)/2^63、(2^64−1)/1）与 ATC 用到的权重/工时比值。
func TestLog2Q32Golden(t *testing.T) {
	top := ^uint64(0)
	cases := []struct {
		num, den uint64
		want     int64
	}{
		{1, 1, 0},
		{2, 1, 1 << 32},
		{1, 2, -1 << 32},
		{3, 3, 0},
		{6, 3, 1 << 32},
		{3, 1, 6807362105},
		{1, 3, -6807362106},
		{3, 2, 2512394809},
		{2, 3, -2512394810},
		{1 << 63, 1, 63 << 32},
		{1, 1 << 63, -63 << 32},
		{top, 1 << 63, 4294967295},
		{top, 1, 274877906943},
		{1<<32 + 1, 1 << 32, 1},
		{1 << 32, 1<<32 + 1, -2},
		{1<<63 - 1, 1 << 63, -1},
		{1, 900_000_000_000_000, -213360739593},
		{3, 900_000_000_000_000, -206553377487},
		{2, 3_600_000_000, -132050271726},
	}
	for _, c := range cases {
		if got := Log2Q32(c.num, c.den); got != c.want {
			t.Errorf("Log2Q32(%d, %d) = %d，want %d", c.num, c.den, got, c.want)
		}
		if _, decided := checkLog2(t, c.num, c.den); !decided {
			t.Errorf("神谕判定不了 (%d, %d)", c.num, c.den)
		}
	}
}

// TestLog2Q32PowersOfTwo：比值是 2 的幂时精确等于整数部分（含乘上奇数公因子后）。
func TestLog2Q32PowersOfTwo(t *testing.T) {
	count := 0
	for a := 0; a < 64; a++ {
		for b := 0; b < 64; b++ {
			for _, c := range []uint64{1, 3, 5, 1<<20 + 1} {
				num, den := c<<a, c<<b
				if num>>a != c || den>>b != c || den > 1<<63 {
					continue
				}
				if got := Log2Q32(num, den); got != int64(a-b)<<32 {
					t.Fatalf("Log2Q32(%d·2^%d, %d·2^%d) = %d，want %d", c, a, c, b, got, int64(a-b)<<32)
				}
				count++
			}
		}
	}
	if count < 64*64 {
		t.Fatalf("2 的幂用例只有 %d 个", count)
	}
}

// TestLog2Q32AgainstOracle：各种位长组合的随机比值与 ATC 生产值域（权重 1..3、工时 1µs..9×10^14µs）都落在
// {⌊T⌋−1, ⌊T⌋}，且绝大多数恰为 ⌊T⌋。
func TestLog2Q32AgainstOracle(t *testing.T) {
	r := &splitMix{state: 20261216}
	nRand, nATC, minTotal := 20000, 2000, 25000
	if testing.Short() {
		nRand, nATC, minTotal = 4000, 400, 5000
	}
	exact, total := 0, 0
	for i := 0; i < nRand; i++ {
		num, den := r.bitsBelow(1+int(r.next()%64)), r.bitsBelow(1+int(r.next()%63))
		hit, decided := checkLog2(t, num, den)
		if !decided {
			continue
		}
		total++
		if hit {
			exact++
		}
	}
	for w := uint64(1); w <= 3; w++ {
		for i := 0; i < nATC; i++ {
			p := 1 + r.next()%900_000_000_000_000
			if hit, decided := checkLog2(t, w, p); decided {
				total++
				if hit {
					exact++
				}
			}
		}
	}
	if total < minTotal || exact*100 < total*99 {
		t.Fatalf("判定 %d 例，恰为下取整 %d 例：应几乎全部判定且绝大多数精确", total, exact)
	}
	t.Logf("判定 %d 例，恰为 ⌊T⌋ %d 例", total, exact)
}

// TestLog2Q32ScaleInvariance：Log2Q32(c·num, c·den) 与约分后的 Log2Q32(num/g, den/g) 逐位相等。
func TestLog2Q32ScaleInvariance(t *testing.T) {
	r := &splitMix{state: 7}
	n, minChecked := 20000, 10000
	if testing.Short() {
		n, minChecked = 4000, 2000
	}
	checked := 0
	for i := 0; i < n; i++ {
		num, den := r.bitsBelow(1+int(r.next()%40)), r.bitsBelow(1+int(r.next()%40))
		c := r.bitsBelow(1 + int(r.next()%24))
		hi1, cn := bits.Mul64(c, num)
		hi2, cd := bits.Mul64(c, den)
		if hi1 != 0 || hi2 != 0 || cd > 1<<63 {
			continue
		}
		g := new(big.Int).GCD(nil, nil, new(big.Int).SetUint64(num), new(big.Int).SetUint64(den)).Uint64()
		want := Log2Q32(num/g, den/g)
		if got := Log2Q32(num, den); got != want {
			t.Fatalf("Log2Q32(%d, %d) = %d，约分后 %d", num, den, got, want)
		}
		if got := Log2Q32(cn, cd); got != want {
			t.Fatalf("Log2Q32(%d·%d, %d·%d) = %d，原比值 %d", c, num, c, den, got, want)
		}
		checked++
	}
	if checked < minChecked {
		t.Fatalf("缩放用例只有 %d 个", checked)
	}
}

// TestLog2Q32Monotone：分子增大或分母减小时结果不降，2 的幂两侧的相邻值与随机值都核。
func TestLog2Q32Monotone(t *testing.T) {
	r := &splitMix{state: 99}
	n := 20000
	if testing.Short() {
		n = 4000
	}
	var pairs [][2]uint64
	for k := 1; k < 63; k++ {
		for _, n := range []uint64{1<<k - 1, 1 << k, 1<<k + 1} {
			pairs = append(pairs, [2]uint64{n, 3}, [2]uint64{7, n}, [2]uint64{n, 1<<k + 1})
		}
	}
	for i := 0; i < n; i++ {
		pairs = append(pairs, [2]uint64{r.bitsBelow(1 + int(r.next()%63)), r.bitsBelow(1 + int(r.next()%62))})
	}
	strict := 0
	for _, p := range pairs {
		num, den := p[0], p[1]
		base := Log2Q32(num, den)
		if up := Log2Q32(num+1, den); up < base {
			t.Fatalf("分子 %d→%d（分母 %d）结果 %d→%d 下降", num, num+1, den, base, up)
		} else if up > base {
			strict++
		}
		if den > 1 {
			if up := Log2Q32(num, den-1); up < base {
				t.Fatalf("分母 %d→%d（分子 %d）结果 %d→%d 下降", den, den-1, num, base, up)
			}
		}
	}
	if strict == 0 {
		t.Fatal("没有一例分子加 1 后结果严格增大：用例全落在平台上")
	}
}

// TestLog2EQ32：常量是 log2(e)·2^32 四舍五入的整数。e 夹在级数部分和 Σ_{k≤30} 1/k! 与它加 2/31! 之间，两界上按 33 位小数
// 取的 ⌊2T⌋ 相同，四舍五入即 (⌊2T⌋+1)/2。
func TestLog2EQ32(t *testing.T) {
	sum := new(big.Rat)
	fact := big.NewInt(1)
	for k := int64(0); k <= 30; k++ {
		if k > 0 {
			fact.Mul(fact, big.NewInt(k))
		}
		sum.Add(sum, new(big.Rat).SetFrac(big.NewInt(1), fact))
	}
	tail := new(big.Rat).SetFrac(big.NewInt(2), new(big.Int).Mul(fact, big.NewInt(31)))
	upper := new(big.Rat).Add(sum, tail)
	lo, okLo := refLog2Floor(sum.Num(), sum.Denom(), 33)
	hi, okHi := refLog2Floor(upper.Num(), upper.Denom(), 33)
	if !okLo || !okHi || lo != hi {
		t.Fatalf("e 的两界给出 ⌊2T⌋ = %d / %d（判定 %v %v）", lo, hi, okLo, okHi)
	}
	if want := (lo + 1) >> 1; Log2EQ32 != want {
		t.Fatalf("Log2EQ32 = %d，log2(e)·2^32 四舍五入应为 %d", int64(Log2EQ32), want)
	}
}

// FuzzLog2Q32：定义域（num ≥ 1、1 ≤ den ≤ 2^63）内的任意输入落在 {⌊T⌋−1, ⌊T⌋}，且与约分后的结果相同。
func FuzzLog2Q32(f *testing.F) {
	for _, seed := range [][2]uint64{{1, 1}, {3, 1}, {1, 3}, {^uint64(0), 1}, {1, 1 << 63}, {^uint64(0), 1 << 63}, {3, 900_000_000_000_000}} {
		f.Add(seed[0], seed[1])
	}
	f.Fuzz(func(t *testing.T, num, den uint64) {
		if num == 0 || den == 0 || den > 1<<63 {
			t.Skip()
		}
		checkLog2(t, num, den)
		g := new(big.Int).GCD(nil, nil, new(big.Int).SetUint64(num), new(big.Int).SetUint64(den)).Uint64()
		if got, want := Log2Q32(num, den), Log2Q32(num/g, den/g); got != want {
			t.Fatalf("Log2Q32(%d, %d) = %d，约分后 %d", num, den, got, want)
		}
	})
}
