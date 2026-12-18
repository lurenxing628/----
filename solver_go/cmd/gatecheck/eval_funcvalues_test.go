package main

import "testing"

// genericValuePatch：最先声明的类型 early 的字段 B 与 Run 里的 q 各写一份 Box[struct{ A int64 }]，两者的 A 都写过。类型声明先于
// 其余声明检查，early 里的 Box 实例最先建立，此后同布局的 Box 实例（含 decls 里写出的签名、字段与类型）都复用它，类型检查器把作为值
// 的 getter 也推断成 early 的那份。use 经泛型函数值读 q 的 A（readQ），期望只报 early 的 A 与只被写入的 B（p.B.V.A 写进 B 的按值
// 存储）未读；对照组读 p.B，只报 q 的 A。B 与 A 分行声明，各自的报错不在同一行合并。
func genericValuePatch(decls, use string, readQ bool) map[string]string {
	p, q := " // want T4", ""
	if !readQ {
		p, q = "", " // want T4"
	}
	return evalPatch(`package eval

type Box[T any] struct{ V T }

type early struct {
	B Box[struct {` + p + `
		A int64` + p + `
	}]
}

var p early

func getter[T any](b Box[T]) T { return b.V }
` + decls + `
// Run 汇总。
func Run(x int64) int64 {
	var q Box[struct{ A int64 }]` + q + `
	p.B.V.A, q.V.A = x, x
	_ = q
` + use + `
}
`)
}

// TestGenericFuncValuesInferFromContext：不被调用的泛型函数值 getter 按所在语境期望的函数类型改写推断出的类型实参。外层泛型调用
// （含泛型接收者上的泛型方法，形参带接收者的类型参数）先用其余实参改写、再按形参在这份部分结论下的类型解出 getter；赋值、显式类型的
// 变量声明（含包级）、return（含多值的第 i 个）、复合字面量的字段与元素（含映射的值）、发送、类型转换、非泛型调用的形参、部分写出
// 类型实参的实例化与方法表达式按语境写出的类型。结果字段落在 q（或语境写出的类型）上，只报 p 的 A；对照组直接调用、或外层传 p 时
// 与类型检查器的推断一致。
func TestGenericFuncValuesInferFromContext(t *testing.T) {
	const apply = `
func apply[T, R any](b T, f func(T) R) R { return f(b) }
`
	for _, tc := range []struct {
		name, decls, use string
		readQ            bool
	}{
		{"外层泛型调用的实参", apply, "\treturn apply(q, getter).A", true},
		{"泛型接收者上泛型方法的实参", `
type wrapper[T any] struct{ v T }

func (w wrapper[T]) Map[R any](f func(T) R) R { return f(w.v) }
`, "\treturn wrapper[Box[struct{ A int64 }]]{q}.Map(getter).A", true},
		{"对照：直接调用", "", "\treturn getter(q).A", true},
		{"对照：外层传先声明的 p.B", apply, "\treturn apply(p.B, getter).A", false},
		{"赋值", "", "\tvar f func(Box[struct{ A int64 }]) struct{ A int64 }\n\tf = getter\n\treturn f(q).A", true},
		{"显式类型的变量声明", "", "\tvar f func(Box[struct{ A int64 }]) struct{ A int64 } = getter\n\treturn f(q).A", true},
		{"包级显式类型的变量声明", `
var pf func(Box[struct{ A int64 }]) struct{ A int64 } = getter
`, "\treturn pf(q).A", true},
		{"返回值", `
func pick() func(Box[struct{ A int64 }]) struct{ A int64 } { return getter }
`, "\treturn pick()(q).A", true},
		{"多值返回的第二个结果", `
func pick2() (int64, func(Box[struct{ A int64 }]) struct{ A int64 }) { return 0, getter }
`, "\t_, f := pick2()\n\treturn f(q).A", true},
		{"结构体字面量的字段", `
type holder struct{ F func(Box[struct{ A int64 }]) struct{ A int64 } }
`, "\th := holder{F: getter}\n\treturn h.F(q).A", true},
		{"切片字面量的元素", "", "\tfs := []func(Box[struct{ A int64 }]) struct{ A int64 }{getter}\n\treturn fs[0](q).A", true},
		{"映射字面量的值", "", "\tm := map[int]func(Box[struct{ A int64 }]) struct{ A int64 }{0: getter}\n\treturn m[0](q).A", true},
		{"发送", "", "\tch := make(chan func(Box[struct{ A int64 }]) struct{ A int64 }, 1)\n\tch <- getter\n\treturn (<-ch)(q).A", true},
		{"类型转换", `
type fn func(Box[struct{ A int64 }]) struct{ A int64 }
`, "\treturn fn(getter)(q).A", true},
		{"非泛型调用的形参", `
func call(f func(Box[struct{ A int64 }]) struct{ A int64 }, b Box[struct{ A int64 }]) int64 { return f(b).A }
`, "\treturn call(getter, q)", true},
		{"部分写出类型实参", `
func keyed[K, T any](k K, b Box[T]) T { return b.V }
`, "\tvar f func(int64, Box[struct{ A int64 }]) struct{ A int64 } = keyed[int64]\n\treturn f(x, q).A + getter(q).A", true},
		{"方法表达式", `
type reader struct{}

func (reader) Get[T any](b Box[T]) T { return b.V }
`, "\tvar f func(reader, Box[struct{ A int64 }]) struct{ A int64 } = reader.Get\n\treturn f(reader{}, q).A + getter(q).A", true},
	} {
		t.Run(tc.name, func(t *testing.T) { checkMarkedHits(t, genericValuePatch(tc.decls, tc.use, tc.readQ)) })
	}
}

// TestGenericFuncValueKeepsArgumentFieldsAcrossPackages：getter 先以 wire.Seed 的结果调用，类型检查器此后把 getter 的同布局实例
// 都推断成 wire 的匿名 struct；apply(q, getter) 按 q 自己写出的类型解出 getter，读的是本包 q 的 MachineIdx：不报 T1，wire 里两个
// 只写的 MachineIdx 照常报 T4。对照组直接调用 getter(q)。
func TestGenericFuncValueKeepsArgumentFieldsAcrossPackages(t *testing.T) {
	for _, tc := range []struct{ name, decls, read string }{
		{"外层泛型调用的实参", "\nfunc apply[T, R any](b T, f func(T) R) R { return f(b) }\n", "apply(q, getter)"},
		{"对照：直接调用", "", "getter(q)"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			patch := evalPatch(`package eval

import "aps/solver_go/internal/wire"

func getter[T any](b wire.Box[T]) T { return b.V }
` + tc.decls + `
// Run 汇总。
func Run(x int64) int64 {
	_ = getter(wire.Seed(uint32(x)))
	var q wire.Box[struct{ MachineIdx uint32 }]
	q.V.MachineIdx = uint32(x)
	return x + int64(` + tc.read + `.MachineIdx)
}
`)
			patch["internal/wire/box.go"] = `package wire

type Box[T any] struct{ V T }

func Seed(n uint32) Box[struct{ MachineIdx uint32 }] { // want T4
	var b Box[struct{ MachineIdx uint32 }] // want T4
	b.V.MachineIdx = n
	return b
}
`
			checkMarkedHits(t, patch)
		})
	}
}
