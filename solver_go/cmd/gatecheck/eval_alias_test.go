package main

import (
	"go/ast"
	"go/types"
	"slices"
	"strings"
	"testing"
)

// aliasCases：类型检查器把别名展开成右侧时按 types.Identical 复用首次实例，同布局匿名 struct 的第二个别名（普通别名、泛型别名的
// 实例、函数内的局部别名、捕获外层类型参数的局部别名）拿到的是首次声明的字段。别名的引用按声明右侧的写法求值，读取落在各自声明的
// 字段上，T4 只报从未被读取的那份（`// want T4` 标在那份声明所在行）。
var aliasCases = []struct {
	name  string
	patch map[string]string
}{
	{"两个同布局的普通别名只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

type X = Box[struct{ B int64 }] // want T4
type Y = Box[struct{ B int64 }]

// Run 汇总。
func Run(n int64) int64 {
	var y Y
	return n + y.V.B
}
`)},
	{"两个同布局泛型别名的实例只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

type GX[T any] = Box[struct{ B T }] // want T4
type GY[T any] = Box[struct{ B T }]

var x GX[int64]
var y GY[int64]

// Run 汇总。
func Run(n int64) int64 { return n + y.V.B }
`)},
	{"函数内的局部别名只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

// Run 汇总。
func Run(n int64) int64 {
	type X = Box[struct{ B int64 }] // want T4
	type Y = Box[struct{ B int64 }]
	var y Y
	return n + y.V.B
}
`)},
	{"捕获外层类型参数的局部别名只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

func local[T any](t T) int64 {
	type X = Box[struct {
		B int64 // want T4
		t T     // want T4
	}]
	type Y = Box[struct {
		B int64
		t T
	}]
	var y Y
	y.V.t = t
	if any(y.V.t) == nil {
		return 0
	}
	return y.V.B
}

// Run 汇总。
func Run(n int64) int64 { return n + local(n) }
`)},
}

func TestAliasesKeepTheirOwnFieldDeclarations(t *testing.T) {
	for _, tc := range aliasCases {
		t.Run(tc.name, func(t *testing.T) {
			if len(checkMarkedHits(t, tc.patch)) == 0 {
				t.Fatal("夹具没有期望命中")
			}
		})
	}
}

// TestAliasUnderKeepsDeclaredFields：类型检查器为 var y Y、var gy GY[int64] 记录的别名展开后是首次实例 Box[X 的 struct]；保真底层
// 按别名声明右侧的写法求值，Box 的 V 字段类型里 B 字段在各自别名的声明行。
func TestAliasUnderKeepsDeclaredFields(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

type X = Box[struct{ B int64 }]
type Y = Box[struct{ B int64 }]

type GY[T any] = Box[struct{ B T }]

var x X
var y Y
var gy GY[int64]
`
	ps := indexedPass(t, map[string]string{"internal/eval/alias.go": src})
	want := map[string]int{"x": lineOf(t, src, "type X", 0), "y": lineOf(t, src, "type Y", 0), "gy": lineOf(t, src, "type GY", 0)}
	got := map[string]int{}
	for _, u := range ps.units {
		spec, ok := u.node.(*ast.ValueSpec)
		if !ok || u.pkg.rel != "internal/eval" {
			continue
		}
		rec := u.pkg.info.TypeOf(spec.Type)
		if _, ok := rec.(*types.Alias); !ok {
			t.Fatalf("var %s 记录的类型 %s 不是别名", spec.Names[0].Name, rec)
		}
		v := ps.under(rec).(*types.Struct).Field(0)
		b := ps.under(v.Type()).(*types.Struct).Field(0)
		got[spec.Names[0].Name] = ps.prog.fset.Position(b.Pos()).Line
	}
	if len(got) != len(want) {
		t.Fatalf("核对了 %v，期望 x、y、gy 三个变量", got)
	}
	for name, line := range want {
		if got[name] != line {
			t.Errorf("var %s 的 B 字段在第 %d 行，期望在第 %d 行", name, got[name], line)
		}
	}
}

// TestSubstitutedAliasKeepsDeclaredFields：类型检查器给 pick 的形参 y GY[T] 记录的别名右侧复用了 x GX[T] 的 Box 实例；在 T 代入 int64
// 的实例里代入后的类型保真底层里 B 字段在 GY 的声明行。
func TestSubstitutedAliasKeepsDeclaredFields(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

type GX[T any] = Box[struct{ B T }]
type GY[T any] = Box[struct{ B T }]

func pick[T any](x GX[T], y GY[T]) T { return y.V.B }

var p = pick(GX[int64]{}, GY[int64]{})
`
	ps := indexedPass(t, map[string]string{"internal/eval/alias.go": src})
	checked := 0
	for _, u := range ps.units {
		if u.name == nil || u.name.Name != "pick" {
			continue
		}
		e := u.instances[0].env
		y := e.apply(declSig(e.info(), u.node).Params().At(1).Type())
		v := ps.under(y).(*types.Struct).Field(0)
		b := ps.under(v.Type()).(*types.Struct).Field(0)
		if line := ps.prog.fset.Position(b.Pos()).Line; line != lineOf(t, src, "type GY", 0) {
			t.Fatalf("形参 y 的 B 字段在第 %d 行，期望在 GY 的声明行", line)
		}
		checked++
	}
	if checked != 1 {
		t.Fatalf("核对了 %d 个 pick 实例，期望 1 个", checked)
	}
}

// TestAliasSignatureLabelKeepsWrittenForm：领域签名里的别名 Y 按声明右侧求值后展开成 Box[Y 的 struct]，与写法 types.Identical 且写法
// 不含类型参数，签名 T3 的报错只保留源码写法，不注明“实例化为”。
func TestAliasSignatureLabelKeepsWrittenForm(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

type X = Box[struct{ E error }]
type Y = Box[struct{ E error }]

func check(y Y) bool { return y.V.E == nil }

// Run 汇总。
func Run(n int64) int64 {
	var x X
	if x.V.E != nil || check(Y{}) {
		return 0
	}
	return n
}
`
	_, static := staticDiags(t, writeModule(t, cleanFixture, evalPatch(src)))
	got := factsAt(static.diags, "T3", "internal/eval/eval.go", lineOf(t, src, "func check", 0))
	want := slices.Repeat([]string{"internal/eval 的函数签名含 error 接口：func(y eval.Y) bool"}, len(static.targets))
	if len(want) == 0 || strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("check 处签名 T3 的报错多重集不符\n期望：\n%s\n实际：\n%s", strings.Join(want, "\n"), strings.Join(got, "\n"))
	}
}
