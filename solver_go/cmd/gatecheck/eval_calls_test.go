package main

import "testing"

// resPatch：wire.Res 的方法 Get 返回 wire 声明的匿名 struct；run 是 internal/eval 里读取 Get() 结果字段 MachineIdx 的一种写法。
func resPatch(run string) map[string]string {
	patch := evalPatch(`package eval

import "aps/solver_go/internal/wire"

` + run)
	patch["internal/wire/res.go"] = `package wire

type Res struct{ N uint32 }

func (r Res) Get() struct{ MachineIdx uint32 } { return struct{ MachineIdx uint32 }{r.N} }
`
	return patch
}

// TestConstraintMethodCallTakesActualSignature：约束方法 v.Get() 在 v 代入 wire.Res 的实例里执行的是 Res.Get，结果类型取 Res.Get 的
// 声明签名（wire 的 MachineIdx），与直接调用 wire.Res{}.Get() 一致：读取处报 T1，wire 里的 MachineIdx 算读到、不报 T4。
func TestConstraintMethodCallTakesActualSignature(t *testing.T) {
	for _, tc := range []struct{ name, run string }{
		{"约束方法", `func read[T interface{ Get() struct{ MachineIdx uint32 } }](v T) uint32 { return v.Get().MachineIdx } // want T1

// Run 汇总。
func Run(n int64) int64 { return n + int64(read(wire.Res{N: 1})) }
`},
		{"直接调用", `// Run 汇总。
func Run(n int64) int64 { return n + int64(wire.Res{N: 1}.Get().MachineIdx) } // want T1
`},
	} {
		t.Run(tc.name, func(t *testing.T) { checkMarkedHits(t, resPatch(tc.run)) })
	}
}

// TestInferredTypeArgumentsKeepArgumentFields：泛型调用推断出的类型实参按实参的保真底层改写——First 与 Rows 各写一份
// []Box[struct{ A int64 }]，head(r) 与 range slices.Values(r) 读到的是 Rows 自己的 A，与直接读 r[0].V.A 一致，只报 First 的 A。
func TestInferredTypeArgumentsKeepArgumentFields(t *testing.T) {
	const decls = `type Box[T any] struct{ V T }

type First []Box[struct{ A int64 }] // want T4

type Rows []Box[struct{ A int64 }]
`
	for _, tc := range []struct{ name, imports, body string }{
		{"切片形参", "", `func head[T any](xs []T) T { return xs[0] }

// Run 汇总。
func Run(n int64) int64 { var f First; r := Rows{{}}; return n + int64(len(f)) + head(r).V.A }
`},
		{"近似约束传播", "", `func head[S ~[]E, E any](xs S) E { return xs[0] }

// Run 汇总。
func Run(n int64) int64 { var f First; r := Rows{{}}; return n + int64(len(f)) + head(r).V.A }
`},
		{"标准库迭代", "import \"slices\"\n\n", `// Run 汇总。
func Run(n int64) int64 {
	var f First
	r := Rows{{}}
	for b := range slices.Values(r) {
		n += b.V.A
	}
	return n + int64(len(f))
}
`},
		{"直接下标", "", `// Run 汇总。
func Run(n int64) int64 { var f First; r := Rows{{}}; return n + int64(len(f)) + r[0].V.A }
`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			checkMarkedHits(t, evalPatch("package eval\n\n"+tc.imports+decls+"\n"+tc.body))
		})
	}
}

// TestNamedFuncTypeCallsTakeDeclaredSignature：同布局的具名函数类型（A、B 由 Fn 实例化，CB1、CB2、Mk1、Mk2 各写一份）经后一个调用时，
// 实参承接的形参、结果端口与调用结果的类型都取被调类型自己声明的签名：只报前一个类型从未被读取的那份字段。
func TestNamedFuncTypeCallsTakeDeclaredSignature(t *testing.T) {
	for _, tc := range []struct{ name, src string }{
		{"泛型函数类型的具名实例", `package eval

type Fn[T any] func(v T) int64

type A Fn[struct{ X int64 }] // want T4

type B Fn[struct{ X int64 }]

// Run 汇总。
func Run(n int64) int64 {
	var b B = func(v struct{ X int64 }) int64 { return v.X }
	return b(struct{ X int64 }{n})
}
`},
		{"同布局的形参", `package eval

type Box[T any] struct{ V T }

type CB1 func(b Box[struct{ A int64 }]) int64 // want T4

type CB2 func(b Box[struct{ A int64 }]) int64

// Run 汇总。
func Run(n int64) int64 {
	var f CB2 = func(b Box[struct{ A int64 }]) int64 { return b.V.A }
	return n + f(Box[struct{ A int64 }]{})
}
`},
		{"结果端口装箱后断言回具体类型", `package eval

type Box[T any] struct{ V T }

type Mk1 func() Box[struct{ A int64 }] // want T4

type Mk2 func() Box[struct{ A int64 }]

// Run 汇总。
func Run(n int64) int64 {
	var mk Mk2 = func() Box[struct{ A int64 }] { return Box[struct{ A int64 }]{} }
	var x any = mk() // want T2
	return n + x.(Box[struct{ A int64 }]).V.A
}
`},
		{"直接读调用结果的字段", `package eval

type Box[T any] struct{ V T }

type Mk1 func() Box[struct{ A int64 }] // want T4

type Mk2 func() Box[struct{ A int64 }]

// Run 汇总。
func Run(n int64) int64 {
	var mk Mk2 = func() Box[struct{ A int64 }] { return Box[struct{ A int64 }]{} }
	return n + mk().V.A
}
`},
	} {
		t.Run(tc.name, func(t *testing.T) { checkMarkedHits(t, evalPatch(tc.src)) })
	}
}

// TestBlankFieldsKeepTheirPositions：按位置写的结构体字面量里，第二个空白字段 _ any 承接第 4 个元素（不是同名的第一个空白字段
// _ interface{ M() }）；pad 经 slices.Clone 的类型池与同类型的 B 互通，断言 B 到 interface{ N() int64 } 让 metric.N 可达，不报 T3
// （T2 是核心包的接口字面量与装箱）。
func TestBlankFieldsKeepTheirPositions(t *testing.T) {
	checkMarkedHits(t, evalPatch(`package eval

import "slices"

type metric int64

func (m metric) N() int64 { return int64(m) }

type pad struct {
	A int64
	_ interface{ M() } // want T2
	B any
	_ any
}

// Run 汇总。
func Run(n int64) int64 {
	xs := slices.Clone([]pad{{n, nil, nil, any(metric(n))}}) // want T2
	if v, ok := xs[0].B.(interface{ N() int64 }); ok {      // want T2
		return v.N() + xs[0].A
	}
	return xs[0].A
}
`))
}
