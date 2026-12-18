package main

import (
	"slices"
	"strings"
	"testing"
)

// domainErrorPatch：领域包 internal/eval 的签名经接口方法、内嵌 error 的接口（实例 Forward[Failure]）、类型参数的约束与另一个类型
// 参数约束里的并集项带进 error，都报签名 T3——约束含 error 的按类型参数表报（consume 的 T、probe 的 U；probe 的 T 只经 U 引用，不算）
// （Reader、Failure、Wrapped 自身是核心包接口声明，另报 T2）；自引用的接口 Node 与自引用约束 Less(T) 有限终止且不含 error，不报
// 签名 T3。cmd/aps-solver 把字段是 getter 接口的 holder 装进 any：T2 只看值结构，接口方法签名里的 wire.Row 不算装进接口的内部类型。
var domainErrorPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type Reader interface{ Read() error } // want T2

type Failure interface{ Cause() error } // want T2

type Wrapped interface{ error } // want T2

type Node interface{ Next() Node } // want T2

func consume[T Reader](r T) int64 { return 1 } // want T3

func probe[T interface{ Next() U }, U ~[]error | ~int64](t T) int64 { return 2 } // want T3

func less[T interface{ Less(T) bool }](a, b T) bool { return a.Less(b) } // want T3

func Forward[T any](x T) T { // want T3
	return x
}

func Keep[T any](x T) T { return x }

// Run 汇总。
func Run(x int64) int64 {
	if Forward[Failure](nil) != nil || Forward[Wrapped](nil) != nil || Keep[Node](nil) != nil {
		return 0
	}
	return x
}
`,
	"cmd/aps-solver/main.go": solverMain(`
	"aps/solver_go/internal/eval"`, `
type getter interface{ Get() wire.Row }

type holder struct{ g getter }

var sink any
`, `	sink = holder{}
	h, boxed := sink.(holder)`, "!boxed || h.g != nil || eval.Run(total) < 0"),
}

func TestDomainSignaturesSeeErrorThroughInterfacesAndConstraints(t *testing.T) {
	want := wantedHits(t, domainErrorPatch)
	ds, static := staticDiags(t, writeModule(t, cleanFixture, domainErrorPatch))
	if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
			strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
	}
	src := domainErrorPatch["internal/eval/eval.go"]
	// 签名 T3 每个目标平台各报一条；不可达 T3 在两个平台的事实合并后报一次。
	for _, tc := range []struct {
		anchor      string
		signature   string
		unreachable bool
	}{
		{"func consume", "类型参数 T 的约束 eval.Reader", true},
		{"func probe", "类型参数 U 的约束 ~[]error | ~int64", true},
		{"func less", "", true},
		{"func Forward", "func[T any](x T) T（实例化为 func(x eval.Failure) eval.Failure）", false},
	} {
		var want []string
		if tc.signature != "" {
			want = slices.Repeat([]string{"internal/eval 的函数签名含 error 接口：" + tc.signature}, len(static.targets))
		}
		if tc.unreachable {
			name := strings.Fields(tc.anchor)[1]
			want = append(want, "函数 internal/eval."+name+" 从 aps-solver 的 main 出发不可达（含只被测试调用）")
		}
		slices.Sort(want)
		got := factsAt(static.diags, "T3", "internal/eval/eval.go", lineOf(t, src, tc.anchor, 0))
		if strings.Join(got, "\n") != strings.Join(want, "\n") {
			t.Fatalf("%s 处 T3 的报错多重集不符\n期望：\n%s\n实际：\n%s", tc.anchor, strings.Join(want, "\n"), strings.Join(got, "\n"))
		}
	}
}

// promotedMethodPatch：wire.Lanes 嵌入资源字段 Machine 与非资源字段 Span，各带一个提升方法；use 是 internal/eval 里一种选择写法，
// 经 Machine 提升的那一行报 T1，经 Span 提升的那一行不报。
func promotedMethodPatch(decls, uses string) map[string]string {
	return map[string]string{
		"internal/wire/lane.go": `package wire

type Machine struct{ Idx uint32 }

func (m Machine) Cost() int64 { return int64(m.Idx) }

type Span struct{ Lo int64 }

func (s Span) Width() int64 { return s.Lo }

type Lanes struct {
	Machine
	Span
}
`,
		"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"
` + decls + `
// Run 汇总。
func Run(l wire.Lanes) int64 {
	var n int64
` + uses + `
	return n
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(wire.Lanes{})"),
	}
}

// promotedMethodCases 覆盖经嵌入字段提升的方法的四种选择写法；约束方法 v.Cost() 要等 fieldPath 在 v 代入 wire.Lanes 后按
// types.LookupSelection 走出嵌入路径。
var promotedMethodCases = []struct {
	name  string
	patch map[string]string
}{
	{"方法调用", promotedMethodPatch("", "\tn += l.Cost() // want T1\n\tn += l.Width()")},
	{"方法值", promotedMethodPatch("", "\tcost := l.Cost // want T1\n\twidth := l.Width\n\tn += cost() + width()")},
	{"方法表达式", promotedMethodPatch("", "\tn += wire.Lanes.Cost(l) // want T1\n\tn += wire.Lanes.Width(l)")},
	{"约束方法", promotedMethodPatch(`
func cost[T interface{ Cost() int64 }](v T) int64 {
	return v.Cost() // want T1
}

func width[T interface{ Width() int64 }](v T) int64 {
	return v.Width()
}
`, "\tn += cost(l) + width(l)")},
}

func TestPromotedMethodSelectionsThroughWireResourceReportT1(t *testing.T) {
	for _, tc := range promotedMethodCases {
		t.Run(tc.name, func(t *testing.T) {
			want := wantedHits(t, tc.patch)
			if len(want) != 1 {
				t.Fatalf("用例应恰好标一处 T1，得到 %v", sortedSet(want))
			}
			ds, _ := staticDiags(t, writeModule(t, cleanFixture, tc.patch))
			if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
				t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
					strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
			}
			for _, d := range ds {
				if d.fact != "internal/eval 直接读写 wire 资源字段 Machine" {
					t.Fatalf("T1 应写出途经的资源字段 Machine：%s", d)
				}
			}
		})
	}
}

// constraintPatch：wire.Src 带 Read() error、wire.Fail 带 Error() string（wire 不是领域包）；decl 是 internal/eval 的一个泛型声明，
// run 是 Run 的返回表达式。
func constraintPatch(decl, run string) map[string]string {
	return map[string]string{
		"internal/wire/src.go": `package wire

type Src struct{ N int64 }

func (s Src) Read() error { return nil }

func (s Src) Count() int64 { return s.N }

type Fail struct{ Code int64 }

func (f Fail) Error() string { return "" }

func (f Fail) Num() int64 { return f.Code }
`,
		"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

var _ wire.Src

` + decl + `

// Run 汇总。
func Run(x int64) int64 { return ` + run + ` }
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// TestDomainConstraintsRejectError：领域声明的类型参数约束含 error 时，不论类型参数被实例代入、被约束投影代入类型项，还是不出现在
// 形参与结果里，都在声明处报签名 T3（每个目标平台一条），事实写明是哪个类型参数的约束；对照组的约束不含 error，只剩不可达 T3（或
// 一条也不报）。
func TestDomainConstraintsRejectError(t *testing.T) {
	for _, tc := range []struct {
		name, decl, run string
		constraint      string
		unreachable     bool
	}{
		{"实例代入", "func consume[T interface{ Read() error }](r T) int64 { _ = r.Read(); return 1 }", "x + consume(wire.Src{N: x})",
			"类型参数 T 的约束 interface{Read() error}", false},
		{"对照：实例代入", "func consume[T interface{ Count() int64 }](r T) int64 { return r.Count() }", "consume(wire.Src{N: x})", "", false},
		{"约束是 error", "func code[E error](e E) int64 { return int64(len(e.Error())) }", "x + code(wire.Fail{Code: x})",
			"类型参数 E 的约束 error", false},
		{"对照：约束是普通方法", "func code[E interface{ Num() int64 }](e E) int64 { return e.Num() }", "code(wire.Fail{Code: x})", "", false},
		{"投影代入类型项", "func probe[T interface{ ~int64; Read() error }](n T) int64 { return int64(n) }", "x",
			"类型参数 T 的约束 interface{Read() error; ~int64}", true},
		{"对照：投影代入类型项", "func probe[T interface{ ~int64; Count() int64 }](n T) int64 { return int64(n) }", "x", "", true},
		{"只在类型参数表里", "func probe[T interface{ Read() error }](n int64) int64 { return n }", "x",
			"类型参数 T 的约束 interface{Read() error}", true},
		{"对照：只在类型参数表里", "func probe[T interface{ Count() int64 }](n int64) int64 { return n }", "x", "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			patch := constraintPatch(tc.decl, tc.run)
			_, static := staticDiags(t, writeModule(t, cleanFixture, patch))
			if !static.typed {
				t.Fatalf("夹具类型检查未通过：%v", static.diags)
			}
			var want []string
			if tc.constraint != "" {
				want = slices.Repeat([]string{"internal/eval 的函数签名含 error 接口：" + tc.constraint}, len(static.targets))
			}
			if tc.unreachable {
				name, _, _ := strings.Cut(strings.Fields(tc.decl)[1], "[")
				want = append(want, "函数 internal/eval."+name+" 从 aps-solver 的 main 出发不可达（含只被测试调用）")
			}
			slices.Sort(want)
			src := patch["internal/eval/eval.go"]
			got := factsAt(static.diags, "T3", "internal/eval/eval.go", lineOf(t, src, tc.decl, 0))
			if strings.Join(got, "\n") != strings.Join(want, "\n") {
				t.Fatalf("T3 的报错多重集不符\n期望：\n%s\n实际：\n%s\n全部报错：\n%v", strings.Join(want, "\n"), strings.Join(got, "\n"), static.diags)
			}
		})
	}
}
