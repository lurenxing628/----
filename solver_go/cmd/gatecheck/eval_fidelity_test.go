package main

import (
	"go/ast"
	"go/types"
	"slices"
	"strings"
	"testing"
)

// evalPatch 是只在 internal/eval 写一个文件、由 eval.Run(total) 驱动的夹具。
func evalPatch(src string) map[string]string {
	return map[string]string{"internal/eval/eval.go": src, "cmd/aps-solver/main.go": mainCalling("eval.Run(total)")}
}

// fidelityCases：类型检查器把同布局匿名 struct 实参的第二处写法串到首次实例上（字段位置也是首次的）；变量、字段、类型声明、形参与
// 嵌套实参都按自己写出的类型求值，T4 只报真正没被读取的那份字段声明（`// want T4` 标在那份声明所在行）。共写一份类型的同组字段
// 共享字段声明，读任一个都算读到。
var fidelityCases = []struct {
	name  string
	patch map[string]string
}{
	{"分两行的包级变量只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

var x Box[struct{ A int64 }] // want T4
var y Box[struct{ A int64 }]

// Run 汇总。
func Run(n int64) int64 { return n + y.V.A }
`)},
	{"分两行的包级变量都读", evalPatch(`package eval

type Box[T any] struct{ V T }

var x Box[struct{ A int64 }]
var y Box[struct{ A int64 }]

// Run 汇总。
func Run(n int64) int64 { return n + x.V.A + y.V.A }
`)},
	{"分两行的结构体字段只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

type Plan struct {
	Before Box[struct{ At int64 }] // want T4
	After  Box[struct{ At int64 }]
}

// Run 汇总。
func Run(n int64) int64 {
	var p Plan
	return n + p.After.V.At
}
`)},
	{"两个具名类型声明只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

type X Box[struct{ B int64 }] // want T4
type Y Box[struct{ B int64 }]

// Run 汇总。
func Run(n int64) int64 {
	var y Y
	return n + y.V.B
}
`)},
	{"分两行的形参只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

func pick(
	a Box[struct{ C int64 }], // want T4
	b Box[struct{ C int64 }],
) int64 {
	return b.V.C
}

// Run 汇总。
func Run(n int64) int64 {
	return n + pick(
		Box[struct{ C int64 }]{}, // want T4
		Box[struct{ C int64 }]{},
	)
}
`)},
	{"捕获外层类型参数的局部类型", evalPatch(`package eval

type Box[T any] struct{ V T }

func local[T any](t T) int64 {
	type pair struct {
		Before Box[struct{ At int64 }] // want T4
		After  Box[struct{ At int64 }]
		t      T
	}
	p := pair{t: t}
	if any(p.t) == nil {
		return 0
	}
	return p.After.V.At
}

// Run 汇总。
func Run(n int64) int64 { return n + local(n) }
`)},
	{"嵌套实参只读后一个", evalPatch(`package eval

type Box[T any] struct{ V T }

type Nest[T any] struct{ N T }

var n1 Nest[Box[struct{ D int64 }]] // want T4
var n2 Nest[Box[struct{ D int64 }]]

// Run 汇总。
func Run(n int64) int64 { return n + n2.N.V.D }
`)},
	{"指针、数组与切片的元素", evalPatch(`package eval

type Box[T any] struct{ V T }

var p1 *Box[struct{ A int64 }] // want T4
var p2 *Box[struct{ A int64 }]

var a1 [1]Box[struct{ B int64 }] // want T4
var a2 [1]Box[struct{ B int64 }]

var s1 []Box[struct{ C int64 }] // want T4
var s2 []Box[struct{ C int64 }]

// Run 汇总。
func Run(n int64) int64 { return n + p2.V.A + a2[0].V.B + s2[0].V.C }
`)},
	{"range 切片的元素", evalPatch(`package eval

type Box[T any] struct{ V T }

var s1 []Box[struct{ C int64 }] // want T4
var s2 []Box[struct{ C int64 }]

// Run 汇总。
func Run(n int64) int64 {
	for _, b := range s2 {
		n += b.V.C
	}
	return n
}
`)},
	{"map 的键与值", evalPatch(`package eval

type Box[T any] struct{ V T }

var m1 map[int64]Box[struct{ A int64 }] // want T4
var m2 map[int64]Box[struct{ A int64 }]

var k1 map[Box[struct{ B int64 }]]int64 // want T4
var k2 map[Box[struct{ B int64 }]]int64

// Run 汇总。
func Run(n int64) int64 {
	for k := range k2 { // want T1
		n += k.V.B
	}
	return n + m2[0].V.A
}
`)},
	{"通道的元素", evalPatch(`package eval

type Box[T any] struct{ V T }

var c1 chan Box[struct{ A int64 }] // want T4
var c2 chan Box[struct{ A int64 }]

// Run 汇总。
func Run(n int64) int64 { return n + (<-c2).V.A }
`)},
	{"函数类型的结果", evalPatch(`package eval

type Box[T any] struct{ V T }

var f1 func() Box[struct{ A int64 }] // want T3 T4
var f2 func() Box[struct{ A int64 }]

// Run 汇总。
func Run(n int64) int64 { return n + f2().V.A }
`)},
	{"显式写出的函数类型实参", evalPatch(`package eval

type Box[T any] struct{ V T }

func zero[T any]() T {
	var t T
	return t
}

var first Box[struct{ A int64 }] // want T4

// Run 汇总。
func Run(n int64) int64 { return n + zero[Box[struct{ A int64 }]]().V.A }
`)},
}

func TestExplicitTypesKeepTheirOwnFieldDeclarations(t *testing.T) {
	for _, tc := range fidelityCases {
		t.Run(tc.name, func(t *testing.T) { checkMarkedHits(t, tc.patch) })
	}
}

// TestGroupedFieldsShareOneDeclaration：同组的 Before, After 共写一份类型，两者的 At 是同一个字段声明，只读 After 的 At 也算读到；
// 这一行只报从未被读取的字段 Before 自己。
func TestGroupedFieldsShareOneDeclaration(t *testing.T) {
	patch := evalPatch(`package eval

type Box[T any] struct{ V T }

type Plan struct {
	Before, After Box[struct{ At int64 }]
}

// Run 汇总。
func Run(n int64) int64 {
	var p Plan
	return n + p.After.V.At
}
`)
	ds, _ := staticDiags(t, writeModule(t, cleanFixture, patch))
	src := patch["internal/eval/eval.go"]
	facts := factsAt(ds, "T4", "internal/eval/eval.go", lineOf(t, src, "Before, After", 0))
	if len(facts) != 1 || !strings.HasPrefix(facts[0], "internal/eval 字段 Before ") || len(ds) != len(facts) {
		t.Fatalf("期望只报字段 Before 未读，实际：\n%v", ds)
	}
}

// checkMarkedHits 要求静态规则的命中集合与夹具里的 `// want` 标记完全一致（对照组可以没有标记，即一条也不报），返回期望命中集合
// 供要求夹具必有命中的调用方核对非空。
func checkMarkedHits(t *testing.T, patch map[string]string) map[string]bool {
	t.Helper()
	want := wantedHits(t, patch)
	ds, _ := staticDiags(t, writeModule(t, cleanFixture, patch))
	got := hitSet(ds)
	if strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
			strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
	}
	return want
}

// TestNestedTypeArgumentsSplitInstances：var n1/n2 Nest[Box[struct{ D int64 }]] 的 Nest 在层 1 是两个实例，各自的 Box 实参里 D 字段
// 位于各自的声明行（类型检查器为 n2 处 Nest 记录的实参是 n1 的 Box 实例）；两个实例的先后不限，D 字段所在行合起来恰是这两行。
func TestNestedTypeArgumentsSplitInstances(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

type Nest[T any] struct{ N T }

var n1 Nest[Box[struct{ D int64 }]]
var n2 Nest[Box[struct{ D int64 }]]
`
	ps := indexedPass(t, map[string]string{"internal/eval/nest.go": src})
	var lines []int
	for _, u := range ps.units {
		if u.name == nil || u.name.Name != "Nest" {
			continue
		}
		for _, in := range u.instances {
			box := in.b[u.params[0]].(*types.Named)
			d := ps.under(box.TypeArgs().At(0)).(*types.Struct).Field(0)
			lines = append(lines, ps.prog.fset.Position(d.Pos()).Line)
		}
	}
	slices.Sort(lines)
	if want := []int{lineOf(t, src, "var n1", 0), lineOf(t, src, "var n2", 0)}; !slices.Equal(lines, want) {
		t.Fatalf("Nest 的层 1 实例里 D 字段所在行为 %v，期望恰是 n1、n2 的声明行 %v（不限先后）", lines, want)
	}
}

// TestPromotedReceiverKeepsItsOwnTypeArguments：Lanes 与 First 各自嵌入 Box[struct{ A int64 }]，约束方法 v.Cost() 在 v 代入 Lanes 时
// 实际接收者是 Lanes 自己写出的 Box 实例（A 字段在 Lanes 的声明行），不是类型检查器复用的 First 那一份。
func TestPromotedReceiverKeepsItsOwnTypeArguments(t *testing.T) {
	src := `package eval

type Box[T any] struct{ V T }

func (b Box[T]) Cost() int64 { return 0 }

type First struct{ Box[struct{ A int64 }] }

type Lanes struct{ Box[struct{ A int64 }] }

func cost[T interface{ Cost() int64 }](v T) int64 { return v.Cost() }

func use() int64 { return cost(Lanes{}) }
`
	ps := indexedPass(t, map[string]string{"internal/eval/cost.go": src})
	checked := 0
	for _, u := range ps.units {
		if u.name == nil || u.name.Name != "cost" {
			continue
		}
		e := u.instances[0].env
		ast.Inspect(u.node, func(n ast.Node) bool {
			if sel, ok := n.(*ast.SelectorExpr); ok {
				checked++
				recv := e.receiverOf(sel.Sel).(*types.Named)
				a := ps.under(recv.TypeArgs().At(0)).(*types.Struct).Field(0)
				if line := ps.prog.fset.Position(a.Pos()).Line; line != lineOf(t, src, "type Lanes", 0) {
					t.Fatalf("v.Cost() 的接收者 %s 的 A 字段在第 %d 行，期望在 Lanes 的声明行", recv, line)
				}
			}
			return true
		})
	}
	if checked != 1 {
		t.Fatalf("核对了 %d 处 v.Cost 选择，期望 1 处", checked)
	}
}

// TestConstraintMethodSelectionWalksEmbeddedPath：约束方法 v.Cost() 与方法值 v.Cost 在 v 代入 Lanes 的实例里，选择途经嵌入字段
// Machine：fieldPath 给出它，实际接收者是 Machine，静态确定的方法是 Machine.Cost。
func TestConstraintMethodSelectionWalksEmbeddedPath(t *testing.T) {
	ps := indexedPass(t, map[string]string{"internal/eval/cost.go": `package eval

type Machine struct{ n int64 }

func (m Machine) Cost() int64 { return m.n }

type Lanes struct {
	Machine
	k int64
}

func cost[T interface{ Cost() int64 }](v T) int64 {
	f := v.Cost
	return v.Cost() + f()
}

func use(x int64) int64 { return cost(Lanes{Machine{x}, x}) }
`})
	checked := 0
	for _, u := range ps.units {
		if u.name == nil || u.name.Name != "cost" {
			continue
		}
		e := u.instances[0].env
		ast.Inspect(u.node, func(n ast.Node) bool {
			sel, ok := n.(*ast.SelectorExpr)
			if !ok || sel.Sel.Name != "Cost" {
				return true
			}
			checked++
			path := e.fieldPath(sel)
			if len(path) != 1 || path[0].Name() != "Machine" {
				t.Errorf("%s 的途经字段为 %v，期望 [Machine]", ps.prog.place(sel.Pos()), path)
			}
			if recv := typeText(e.receiverOf(sel.Sel)); recv != "eval.Machine" {
				t.Errorf("%s 的接收者为 %s，期望 eval.Machine", ps.prog.place(sel.Pos()), recv)
			}
			if fn := e.resolve(sel.Sel); fn == nil || fn.FullName() != "(aps/solver_go/internal/eval.Machine).Cost" {
				t.Errorf("%s 静态确定的方法为 %v，期望 Machine.Cost", ps.prog.place(sel.Pos()), fn)
			}
			return true
		})
	}
	if checked != 2 {
		t.Fatalf("核对了 %d 处 Cost 选择，期望 2 处", checked)
	}
}
