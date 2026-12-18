// Package num 是 aps-solver 共用的精确整数底座：无符号 128 位整数 U128 承载可能越过 uint64 的非负累计量（缩放工时前缀、
// 产能需求与供给），Log2Q32 给出零浮点的定点对数。全部运算只用 math/bits，不用浮点与任意精度数。
package num

import "math/bits"

// U128 是无符号 128 位整数 Hi·2^64 + Lo。
type U128 struct{ Hi, Lo uint64 }

// Mul64 是 a×b 的完整 128 位积。
func Mul64(a, b uint64) U128 {
	hi, lo := bits.Mul64(a, b)
	return U128{Hi: hi, Lo: lo}
}

// Add 是 x+y 模 2^128。
func (x U128) Add(y U128) U128 {
	lo, carry := bits.Add64(x.Lo, y.Lo, 0)
	hi, _ := bits.Add64(x.Hi, y.Hi, carry)
	return U128{Hi: hi, Lo: lo}
}

// Sub 是 x−y 模 2^128。
func (x U128) Sub(y U128) U128 {
	lo, borrow := bits.Sub64(x.Lo, y.Lo, 0)
	hi, _ := bits.Sub64(x.Hi, y.Hi, borrow)
	return U128{Hi: hi, Lo: lo}
}

// Less 报告 x < y。
func (x U128) Less(y U128) bool { return x.Hi < y.Hi || x.Hi == y.Hi && x.Lo < y.Lo }

// IsZero 报告 x 为 0。
func (x U128) IsZero() bool { return x == U128{} }

// CeilDiv64 是 ⌈x/d⌉：调用方保证 d > 0 且结果落在 uint64（于是 x.Hi < d，满足 bits.Div64 的前提）。
func (x U128) CeilDiv64(d uint64) uint64 {
	q, r := bits.Div64(x.Hi, x.Lo, d)
	if r != 0 {
		q++
	}
	return q
}
