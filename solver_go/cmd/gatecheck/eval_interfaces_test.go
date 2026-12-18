package main

import (
	"go/ast"
	"go/types"
	"testing"
)

// interfacePatch：cmd/aps-solver 的 Plan.Cur 与接口方法 Get 的结果各写一份 Box[struct{ A int64 }]，p.Cur.V.A = x 只写进 Plan 的按值
// 存储，Cur 与 Plan 的 A 都只写不读（两者分行声明，各报一行）；decls 在 Box 之后、uses 在 run 里读接口方法结果的 A。类型声明按源码
// 顺序检查，Plan 在前时 Get 的记录签名复用 Plan 的实例。
func interfacePatch(decls, uses string) map[string]string {
	return map[string]string{"cmd/aps-solver/main.go": solverMain("", `
type Box[T any] struct{ V T }
`+decls+`
type impl struct{ n int64 }

func (i impl) Get() Box[struct{ A int64 }] {
	var b Box[struct{ A int64 }]
	b.V.A = i.n
	return b
}

func run(x int64) int64 {
	var p Plan
	p.Cur.V.A = x
	var g Getter = impl{n: x}
`+uses+`
}
`, "", "run(total) < 0")}
}

const planFirst = `
type Plan struct {
	Cur Box[struct { // want T4
		A int64 // want T4
	}]
}

type Getter interface{ Get() Box[struct{ A int64 }] }
`

// TestInterfaceMethodsTakeWrittenSignatures：经接口值调用、取方法值、方法表达式、经内嵌接口提升、经结构体内嵌的接口字段与约束代入
// 接口类型的抽象方法，签名都取它所属接口按写法求值的那份，读到的是 Get 自己结果的 A：只报 Plan 的 A 与 Cur。对照组把 Getter 写在
// Plan 前。
func TestInterfaceMethodsTakeWrittenSignatures(t *testing.T) {
	const use = "\treturn g.Get().V.A + int64(len([]Plan{p}))"
	for _, tc := range []struct{ name, decls, uses string }{
		{"接口值", planFirst, use},
		{"对照：接口写在前", `
type Getter interface{ Get() Box[struct{ A int64 }] }

type Plan struct {
	Cur Box[struct { // want T4
		A int64 // want T4
	}]
}
`, use},
		{"方法值", planFirst, "\tget := g.Get\n\treturn get().V.A + int64(len([]Plan{p}))"},
		{"方法表达式", planFirst, "\treturn Getter.Get(g).V.A + int64(len([]Plan{p}))"},
		{"经内嵌接口提升", `
type Plan struct {
	Cur Box[struct { // want T4
		A int64 // want T4
	}]
}

type Inner interface{ Get() Box[struct{ A int64 }] }

type Getter interface{ Inner }
`, use},
		{"结构体内嵌的接口字段", planFirst + `
type wrap struct{ Getter }
`, "\treturn wrap{g}.Get().V.A + int64(len([]Plan{p}))"},
		{"约束代入接口类型", planFirst + `
func read[T interface{ Get() Box[struct{ A int64 }] }](v T) int64 { return v.Get().V.A }
`, "\treturn read(g) + int64(len([]Plan{p}))"},
	} {
		t.Run(tc.name, func(t *testing.T) { checkMarkedHits(t, interfacePatch(tc.decls, tc.uses)) })
	}
}

// TestTypeParamReceiversTakeConstraintSignatures：没有实例的泛型声明按约束投影求值时，类型参数接收者上的方法签名取约束写法求出的
// 保真接口：函数自己的类型参数、约束带类型项时投影代入的类型项（不带这个方法，签名仍取约束的）与泛型类型方法的接收者类型参数，
// v.Get() 结果里 A 的声明都在约束所在行，不是最先建立同布局实例的 early。
func TestTypeParamReceiversTakeConstraintSignatures(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

type early struct{ B Box[struct{ A int64 }] }

func own[T interface{ Get() Box[struct{ A int64 }] }](v T) int64 { return v.Get().V.A }

func termed[T interface{ ~int64; Get() Box[struct{ A int64 }] }](v T) int64 { return v.Get().V.A }

type Hold[T interface{ Get() Box[struct{ A int64 }] }] struct{ v T }

func (h Hold[T]) Use() int64 { return h.v.Get().V.A }
`
	ps := indexedPass(t, map[string]string{"internal/eval/probe.go": src})
	for _, tc := range []struct{ name, anchor string }{
		{"own", "func own"},
		{"termed", "func termed"},
		{"Use", "type Hold"},
	} {
		got := -1
		for _, u := range ps.units {
			if u.name == nil || u.name.Name != tc.name || u.pkg.rel != "internal/eval" {
				continue
			}
			e := ps.envs(u)[0]
			ast.Inspect(u.node, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				if sel, ok := call.Fun.(*ast.SelectorExpr); ok && sel.Sel.Name == "Get" {
					box := ps.under(e.eval(call)).(*types.Struct)
					field := ps.under(box.Field(0).Type()).(*types.Struct).Field(0)
					got = ps.prog.fset.Position(field.Pos()).Line
				}
				return true
			})
		}
		if want := lineOf(t, src, tc.anchor, 0); got != want {
			t.Errorf("%s 里 v.Get() 结果的 A 声明在第 %d 行，期望在约束所在的第 %d 行", tc.name, got, want)
		}
	}
}
