package num

import (
	"cmp"
	"math/bits"
)

// S128 是有符号 128 位整数（二补码）Hi·2^64 + Lo，承载派工主键里越过 int64 的有符号积与差（CR 的交叉乘积、ATC 的对数打分）。
type S128 struct {
	Hi int64
	Lo uint64
}

// MulU64 是 x×y 模 2^128；调用方保证真积小于 2^128 时即为真积。
func (x U128) MulU64(y uint64) U128 {
	hi, lo := bits.Mul64(x.Lo, y)
	return U128{Hi: x.Hi*y + hi, Lo: lo}
}

// Signed 把小于 2^127 的 x 原值看作 S128。
func (x U128) Signed() S128 { return S128{Hi: int64(x.Hi), Lo: x.Lo} }

// MulSigned 是 a×b（a 有符号、b 无符号）；调用方保证 |a|·b < 2^127。先在 U128 上求 |a|·b，再按 a 的符号位掩码取补：
// mask 为全 0 时原样，为全 1 时 (p XOR mask) − mask 即 −p。
func MulSigned(a int64, b U128) S128 {
	mask := a >> 63
	magnitude := (uint64(a) ^ uint64(mask)) - uint64(mask)
	p := b.MulU64(magnitude).Signed()
	return S128{Hi: p.Hi ^ mask, Lo: p.Lo ^ uint64(mask)}.Sub(S128{Hi: mask, Lo: uint64(mask)})
}

// Sub 是 x−y 模 2^128。
func (x S128) Sub(y S128) S128 {
	lo, borrow := bits.Sub64(x.Lo, y.Lo, 0)
	return S128{Hi: x.Hi - y.Hi - int64(borrow), Lo: lo}
}

// Cmp 是 x 与 y 的三向比较（-1、0、+1）：高半按有符号比，高半相等再按低半无符号比。
func (x S128) Cmp(y S128) int { return cmp.Or(cmp.Compare(x.Hi, y.Hi), cmp.Compare(x.Lo, y.Lo)) }
