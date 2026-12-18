package num

import "math/bits"

// Log2EQ32 是 log2(e)·2^32 = 6196328018.719… 四舍五入到最近的整数。
const Log2EQ32 = 6196328019

// Log2Q32 是 log2(num/den) 的 Q32.32 定点值：记真值 T = log2(num/den)·2^32，结果是 ⌊T⌋ 或 ⌊T⌋−1，从不高估；结果只依赖比值
// num/den（比例缩放不变，与约分后相同），2 的幂比值精确。调用方保证 num ≥ 1、1 ≤ den ≤ 2^63（规格化移位不越出 64 位）。
//
// 先取整数部分 e 使 x/div = (num/den)·2^−e ∈ [1, 2)，m = ⌊2^63·x/div⌋ 是该比值的 Q1.63 截断；再逐位平方 32 次，平方不小于 2
// 时该位为 1 并减半。状态始终是 64 位的 Q1.63，每步向下截断，所以从不高估。
func Log2Q32(num, den uint64) int64 {
	e := bits.Len64(num) - bits.Len64(den)
	if num<<max(-e, 0) < den<<max(e, 0) {
		e--
	}
	x, div := num<<max(-e, 0), den<<max(e, 0)
	m, _ := bits.Div64(x>>1, x<<63, div)
	frac := int64(0)
	for range 32 {
		hi, lo := bits.Mul64(m, m)
		frac <<= 1
		if hi>>63 == 1 {
			frac |= 1
			m = hi
		} else {
			m = hi<<1 | lo>>63
		}
	}
	return int64(e)*(1<<32) + frac
}
