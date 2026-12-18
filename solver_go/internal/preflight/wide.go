package preflight

import (
	"cmp"
	"math/bits"

	"aps/solver_go/internal/num"
)

// u256 是无符号 256 位整数，低位在前；只用于精确比较两个 num.U128 之积。
type u256 [4]uint64

func mul128(x, y num.U128) u256 {
	var r u256
	xs, ys := [2]uint64{x.Lo, x.Hi}, [2]uint64{y.Lo, y.Hi}
	for i, a := range xs {
		var carry uint64
		for j, b := range ys {
			hi, lo := bits.Mul64(a, b)
			var c uint64
			lo, c = bits.Add64(lo, r[i+j], 0)
			hi += c
			lo, c = bits.Add64(lo, carry, 0)
			hi += c
			r[i+j], carry = lo, hi
		}
		r[i+2] = carry
	}
	return r
}

func (x u256) compare(y u256) int {
	for i := 3; i >= 0; i-- {
		if c := cmp.Compare(x[i], y[i]); c != 0 {
			return c
		}
	}
	return 0
}

// pressure 是需求 ÷ 供给（标准工时微秒 × 效率万分比）；需求为正、供给为 0 时为 +∞，两个 +∞ 相等。
type pressure struct{ demand, supply num.U128 }

// greater 是精确的严格大于：交叉相乘比较。
func (p pressure) greater(q pressure) bool {
	switch {
	case p.supply.IsZero():
		return !q.supply.IsZero()
	case q.supply.IsZero():
		return false
	}
	return mul128(p.demand, q.supply).compare(mul128(q.demand, p.supply)) > 0
}
