package num

import (
	"cmp"
	"math/bits"
)

// Cmp 是 x 与 y 的三向比较（-1、0、+1）。
func (x U128) Cmp(y U128) int { return cmp.Or(cmp.Compare(x.Hi, y.Hi), cmp.Compare(x.Lo, y.Lo)) }

// CmpFrac 是非负分数 an/ad 与 bn/bd 的精确三向比较（调用方保证分母为正）：交叉相乘，在 128 位上比较 an·bd 与 bn·ad。
func CmpFrac(an, ad, bn, bd uint64) int { return Mul64(an, bd).Cmp(Mul64(bn, ad)) }

// Div64 是 ⌊x/d⌋（调用方保证 d > 0）：先除高半，余数与低半再经 bits.Div64 相除（余数小于 d，满足它的前提）。
func (x U128) Div64(d uint64) U128 {
	lo, _ := bits.Div64(x.Hi%d, x.Lo, d)
	return U128{Hi: x.Hi / d, Lo: lo}
}

// Isqrt 是 ⌊√x⌋：从最高位起逐位试探，c² 不超过 x 就保留该位；结果恒小于 2^64。
func (x U128) Isqrt() uint64 {
	var r uint64
	for i := range 64 {
		c := r | 1<<(63-i)
		if !x.Less(Mul64(c, c)) {
			r = c
		}
	}
	return r
}

// DivSqrt 是 ⌊x/√k⌋（调用方保证 k ≥ 1）：⌊x/√k⌋ = ⌊√(x²/k)⌋ = ⌊√⌊x²/k⌋⌋，全程整数、精确到下取整。
func DivSqrt(x, k uint64) uint64 { return Mul64(x, x).Div64(k).Isqrt() }

// Log2Q32 是 log2(x) 的 Q32.32 定点值（调用方保证 x ≥ 1），口径同包级 Log2Q32、从不高估：x 越出 64 位时先右移 s 位取它的高 64 位
// （截断），再加回 s。记真值 T = log2(x)·2^32，结果落在 [⌊T⌋−2, ⌊T⌋]。
func (x U128) Log2Q32() int64 {
	s := bits.Len64(x.Hi)
	top := x.Hi<<(64-s) | x.Lo>>s
	return Log2Q32(top, 1) + int64(s)<<32
}
