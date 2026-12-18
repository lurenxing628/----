package main

import (
	"go/ast"
	"go/types"
	"testing"
)

// refsNamed 是单元 name 在它第一个环境下对名为 ref 的每个函数引用的解析（funcRef），按引用所在行。
func refsNamed(t *testing.T, ps *pass, name, ref string) map[int]funcRef {
	t.Helper()
	out := map[int]funcRef{}
	for _, u := range ps.units {
		if u.name == nil || u.name.Name != name {
			continue
		}
		e := ps.envs(u)[0]
		ast.Inspect(u.node, func(n ast.Node) bool {
			if id, ok := n.(*ast.Ident); ok && id.Name == ref {
				if _, ok := e.info().Uses[id].(*types.Func); ok {
					out[ps.prog.fset.Position(id.Pos()).Line] = e.funcRef(id)
				}
			}
			return true
		})
	}
	return out
}

// TestPartialInstantiationWithoutTargetInfersFromConstraints：只写出 S 的 first[[]int64] 出现在没有期望函数类型的位置（短变量声明与
// 不写类型的 var 声明的右侧、赋给 _、赋给 any 变量、与 nil 比较、交给内建 panic），E 都沿约束 S ~[]E 由写出的 S 推出 int64，整个门禁
// 照常跑完且不报任何诊断。
func TestPartialInstantiationWithoutTargetInfersFromConstraints(t *testing.T) {
	src := `package eval

func first[S ~[]E, E any](s S) E { return s[0] }

// Run 汇总。
func Run(n int64) int64 {
	f := first[[]int64]
	var g = first[[]int64]
	_ = first[[]int64]
	var h any = first[[]int64]
	if first[[]int64] == nil || h == nil {
		panic(first[[]int64])
	}
	return n + f([]int64{n}) + g([]int64{n})
}
`
	ds, static := staticDiags(t, writeModule(t, cleanFixture, evalPatch(src)))
	if !static.typed || len(ds) != 0 {
		t.Fatalf("夹具应类型检查通过且不报任何诊断，实际：\n%v", ds)
	}
	refs := refsNamed(t, static.host, "Run", "first")
	for _, anchor := range []string{"f := first", "var g = first", "_ = first", "var h any = first", "if first", "panic(first"} {
		r, ok := refs[lineOf(t, src, anchor, 0)]
		if !ok {
			t.Fatalf("「%s」所在行没有解析到 first 的引用", anchor)
		}
		e := r.fn.Signature().TypeParams().At(1)
		if got := typeText(r.b[e]); got != "int64" {
			t.Errorf("「%s」处 first 的 E 推断为 %s，期望 int64", anchor, got)
		}
	}
}

// TestRedeclaredVariableInShortDeclarationGivesInferSite：混合短声明 less, y := pick, x 里重声明的 less 是 pick 的赋值语境，T 按 less
// 声明的类型改写：类型检查器把 less 写的 Box[struct{ A int64 }] 复用成包级变量 first 的实例，改写后的 A 字段在 less 的声明行。
func TestRedeclaredVariableInShortDeclarationGivesInferSite(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

func pick[T any](b Box[T]) int64 { return 0 }

var first Box[struct{ A int64 }]

func use(x int64) int64 {
	var less func(Box[struct{ A int64 }]) int64
	less, y := pick, x
	return less(Box[struct{ A int64 }]{}) + y
}
`
	ps := indexedPass(t, map[string]string{"internal/eval/pick.go": src})
	refs := refsNamed(t, ps, "use", "pick")
	r, ok := refs[lineOf(t, src, "less, y := pick", 0)]
	if !ok || len(refs) != 1 {
		t.Fatalf("use 里 pick 的引用解析为 %v，期望恰好一处", refs)
	}
	st, ok := r.b[r.fn.Signature().TypeParams().At(0)].(*types.Struct)
	if !ok {
		t.Fatalf("pick 的 T 推断为 %s，期望匿名 struct", r.b[r.fn.Signature().TypeParams().At(0)])
	}
	if line := ps.prog.fset.Position(st.Field(0).Pos()).Line; line != lineOf(t, src, "var less", 0) {
		t.Fatalf("pick 的 T 的 A 字段在第 %d 行，期望在 less 的声明行", line)
	}
}

// TestTypeParamContextPropagatesConstraints：first[[]Box[struct{ A int64 }]] 交给形参类型是类型参数 F 的 apply，期望类型无从合一，
// E 仍沿约束 S ~[]E 由写出的 S 推出：Box 的 A 字段在 use 自己写的那一行，不是类型检查器复用的包级变量 x 的实例。
func TestTypeParamContextPropagatesConstraints(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

func first[S ~[]E, E any](s S) E { return s[0] }

func apply[F any](f F) int64 { return 0 }

var x Box[struct{ A int64 }]

func use() int64 { return apply(first[[]Box[struct{ A int64 }]]) }
`
	ps := indexedPass(t, map[string]string{"internal/eval/apply.go": src})
	refs := refsNamed(t, ps, "use", "first")
	r, ok := refs[lineOf(t, src, "func use", 0)]
	if !ok || len(refs) != 1 {
		t.Fatalf("use 里 first 的引用解析为 %v，期望恰好一处", refs)
	}
	box, ok := r.b[r.fn.Signature().TypeParams().At(1)].(*types.Named)
	if !ok {
		t.Fatalf("first 的 E 推断为 %s，期望 Box 的实例", r.b[r.fn.Signature().TypeParams().At(1)])
	}
	a := box.TypeArgs().At(0).(*types.Struct).Field(0)
	if line := ps.prog.fset.Position(a.Pos()).Line; line != lineOf(t, src, "func use", 0) {
		t.Fatalf("first 的 E 里 A 字段在第 %d 行，期望在 use 的那一行", line)
	}
}
