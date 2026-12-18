package num

import (
	"math"
	"math/bits"
	"testing"
)

// limbs 是 128 位值的四个 32 位分量（低位在前）。S128 的测试神谕在它上面做竖式乘法与逐位取补，与被测实现所用的 64 位进位链
// 互相独立。
type limbs [4]uint64

func limbsOf(hi, lo uint64) limbs {
	return limbs{lo & 0xffff_ffff, lo >> 32, hi & 0xffff_ffff, hi >> 32}
}

func (l limbs) words() (hi, lo uint64) { return l[3]<<32 | l[2], l[1]<<32 | l[0] }

// refMul 是 a×b 模 2^128 的竖式乘法：每个分量积不超过 (2^32−1)^2，加上分量与进位仍小于 2^64。
func refMul(a, b limbs) limbs {
	var out limbs
	for i := range 4 {
		var carry uint64
		for j := 0; i+j < 4; j++ {
			t := out[i+j] + a[i]*b[j] + carry
			out[i+j], carry = t&0xffff_ffff, t>>32
		}
	}
	return out
}

// refAdd 是 a+b 模 2^128。
func refAdd(a, b limbs) limbs {
	var out limbs
	var carry uint64
	for i := range 4 {
		t := a[i] + b[i] + carry
		out[i], carry = t&0xffff_ffff, t>>32
	}
	return out
}

// refNeg 是 2^128−x 模 2^128（逐位取反再加一）。
func refNeg(x limbs) limbs {
	var inverted limbs
	for i := range 4 {
		inverted[i] = ^x[i] & 0xffff_ffff
	}
	return refAdd(inverted, limbs{1})
}

func limbsOfS(x S128) limbs { return limbsOf(uint64(x.Hi), x.Lo) }

func sOfLimbs(l limbs) S128 {
	hi, lo := l.words()
	return S128{Hi: int64(hi), Lo: lo}
}

func refMulSigned(a int64, b U128) S128 {
	magnitude := uint64(a)
	if a < 0 {
		magnitude = -magnitude
	}
	p := refMul(limbsOf(0, magnitude), limbsOf(b.Hi, b.Lo))
	if a < 0 {
		p = refNeg(p)
	}
	return sOfLimbs(p)
}

// refCmp 把符号位翻转后按无符号字典序比较：二补码下这与有符号大小同序。
func refCmp(x, y S128) int {
	xh, yh := uint64(x.Hi)^1<<63, uint64(y.Hi)^1<<63
	switch {
	case xh < yh || xh == yh && x.Lo < y.Lo:
		return -1
	case x == y:
		return 0
	}
	return 1
}

var (
	signedFactors = []int64{0, 1, -1, 2, -2, 6, -6, 160, -401, 1 << 31, -(1 << 31), 1 << 62, -(1 << 62),
		math.MaxInt64, math.MinInt64, -math.MaxInt64}
	s128Values = []S128{
		{}, {Lo: 1}, {Hi: -1, Lo: math.MaxUint64}, {Hi: -1}, {Lo: 1 << 63}, {Hi: 1}, {Hi: -1, Lo: 1},
		{Hi: math.MinInt64}, {Hi: math.MaxInt64, Lo: math.MaxUint64}, {Hi: 2, Lo: 1}, {Hi: 1, Lo: 2}, {Hi: -2, Lo: 1 << 63},
	}
)

// bitLen 是 U128 的位长。
func bitLen(x U128) int {
	if x.Hi != 0 {
		return 64 + bits.Len64(x.Hi)
	}
	return bits.Len64(x.Lo)
}

func TestMulSignedAgainstOracle(t *testing.T) {
	var factors []U128
	factors = append(factors, u128Values...)
	r := splitMix{state: 7}
	for range 64 {
		factors = append(factors, U128{Lo: r.next()}, U128{Hi: r.next() >> (1 + r.next()%63), Lo: r.next()})
	}
	checked, negative := 0, 0
	for _, a := range signedFactors {
		for _, b := range factors {
			// 契约：|a|·b < 2^127。
			if a != 0 && bits.Len64(uint64(max(a, -a)))+bitLen(b) > 127 {
				continue
			}
			got, want := MulSigned(a, b), refMulSigned(a, b)
			if got != want {
				t.Fatalf("MulSigned(%d, %x) = %+v，神谕 %+v", a, b, got, want)
			}
			checked++
			if got.Hi < 0 {
				negative++
			}
		}
	}
	if checked < 400 || negative < 100 {
		t.Fatalf("对拍 %d 组、负积 %d 组，覆盖不足", checked, negative)
	}
}

func TestMulSignedGolden(t *testing.T) {
	top := uint64(math.MaxUint64)
	for _, c := range []struct {
		a    int64
		b    U128
		want S128
	}{
		{0, U128{Hi: 5, Lo: 7}, S128{}},
		{-1, U128{Lo: 1}, S128{Hi: -1, Lo: top}},
		{-1, U128{}, S128{}},
		{3, U128{Lo: top}, S128{Hi: 2, Lo: top - 2}},
		{-3, U128{Lo: top}, S128{Hi: -3, Lo: 3}},
		{math.MinInt64, U128{Lo: 2}, S128{Hi: -1}},
		{math.MinInt64, U128{Lo: top}, S128{Hi: math.MinInt64, Lo: 1 << 63}}, // −2^127 + 2^63
		{-6, U128{Hi: 1}, S128{Hi: -6}},
	} {
		if got := MulSigned(c.a, c.b); got != c.want {
			t.Fatalf("MulSigned(%d, %x) = %+v，应为 %+v", c.a, c.b, got, c.want)
		}
	}
}

func TestU128MulU64AndSigned(t *testing.T) {
	values := []uint64{0, 1, 2, 6, 1 << 32, 1<<63 + 1, math.MaxUint64}
	for _, x := range u128Values {
		for _, y := range values {
			hi, lo := refMul(limbsOf(x.Hi, x.Lo), limbsOf(0, y)).words()
			if got := x.MulU64(y); got != (U128{Hi: hi, Lo: lo}) {
				t.Fatalf("%x × %d = %x，神谕 %x:%x", x, y, got, hi, lo)
			}
		}
	}
	for _, x := range []U128{{}, {Lo: math.MaxUint64}, {Hi: 1 << 62, Lo: 3}, {Hi: math.MaxInt64, Lo: math.MaxUint64}} {
		if got := x.Signed(); got.Hi != int64(x.Hi) || got.Lo != x.Lo || got.Hi < 0 {
			t.Fatalf("Signed(%x) = %+v", x, got)
		}
	}
}

func TestS128SubAndCmp(t *testing.T) {
	values := append([]S128(nil), s128Values...)
	r := splitMix{state: 11}
	for range 32 {
		values = append(values, S128{Hi: int64(r.next()), Lo: r.next()}, S128{Hi: int64(r.next() % 3), Lo: r.next()})
	}
	var hits [3]int // 按 Cmp+1 计数
	for _, x := range values {
		for _, y := range values {
			if got, want := x.Sub(y), sOfLimbs(refAdd(limbsOfS(x), refNeg(limbsOfS(y)))); got != want {
				t.Fatalf("%+v − %+v = %+v，神谕 %+v", x, y, got, want)
			}
			got := x.Cmp(y)
			if want := refCmp(x, y); got != want {
				t.Fatalf("Cmp(%+v, %+v) = %d，神谕 %d", x, y, got, want)
			}
			hits[got+1]++
		}
	}
	if hits[0] == 0 || hits[1] == 0 || hits[2] == 0 {
		t.Fatalf("三向比较的命中 %v，应三侧都有", hits)
	}
	// 借位穿过高半、低半相同只比高半、高半相同按低半无符号比。
	if got := (S128{}).Sub(S128{Lo: 1}); got != (S128{Hi: -1, Lo: math.MaxUint64}) {
		t.Fatalf("0 − 1 = %+v", got)
	}
	if (S128{Hi: -1, Lo: math.MaxUint64}).Cmp(S128{}) != -1 || (S128{Lo: 1 << 63}).Cmp(S128{Lo: 1}) != 1 ||
		(S128{Hi: math.MinInt64}).Cmp(S128{Hi: math.MaxInt64}) != -1 {
		t.Fatal("符号与无符号低半的比较方向错")
	}
}
