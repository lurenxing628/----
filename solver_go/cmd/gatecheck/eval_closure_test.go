package main

import (
	"go/token"
	"go/types"
	"testing"
)

// TestBindingClosureKeepsCycles：closed 把引用同组类型参数的实参换成闭包后的实参（A -> []B、B -> []C、C -> int64 得 A = [][]int64），
// 成环的引用不展开（T -> []T 仍是 []T；A -> []B、B -> []A 原样），引出环外的类型参数照常闭合（D -> map[int64]T 的 T 在环上，保留）；
// 结果与遍历次序无关（重复求值一致）。
func TestBindingClosureKeepsCycles(t *testing.T) {
	param := func(name string) *types.TypeParam {
		return types.NewTypeParam(types.NewTypeName(token.NoPos, nil, name, nil), types.NewInterfaceType(nil, nil))
	}
	a, b, c, d, self := param("A"), param("B"), param("C"), param("D"), param("T")
	i64 := types.Typ[types.Int64]
	chain := binding{a: types.NewSlice(b), b: types.NewSlice(c), c: i64}
	loop := binding{self: types.NewSlice(self), d: types.NewMap(i64, self)}
	mutual := binding{a: types.NewSlice(b), b: types.NewSlice(a)}
	want := []struct {
		b    binding
		tp   *types.TypeParam
		text string
	}{
		{chain, a, "[][]int64"}, {chain, b, "[]int64"}, {chain, c, "int64"},
		{loop, self, "[]T"}, {loop, d, "map[int64]T"},
		{mutual, a, "[]B"}, {mutual, b, "[]A"},
	}
	for round := 0; round < 8; round++ {
		for _, w := range want {
			if got := types.TypeString(w.b.closed()[w.tp], nil); got != w.text {
				t.Fatalf("第 %d 轮：%s 的闭包为 %s，期望 %s", round, w.tp, got, w.text)
			}
		}
	}
}
