package main

import (
	"strings"
	"testing"
)

// TestComparableKeepsEmptyTypeSetEmpty：interface{ comparable; ~[]wire.Row } 的类型集为空（切片不可比较），未实例化的 box 没有约束
// 投影，不报装箱 T2；同形的 ~[2]wire.Row 可比较，boxed 按投影照报 T2。两个泛型声明都不可达（T3）。
func TestComparableKeepsEmptyTypeSetEmpty(t *testing.T) {
	checkMarkedHits(t, evalPatch(`package eval

import "aps/solver_go/internal/wire"

func box[T interface{ comparable; ~[]wire.Row }](v T) any { return v } // want T3

func boxed[T interface{ comparable; ~[2]wire.Row }](v T) any { return v } // want T2 T3

// Run 汇总。
func Run(x int64) int64 { return x }
`))
}

// pointerFieldCounts 是每个字段名的指针 T4 条数（每个目标平台各一条）。
func pointerFieldCounts(t *testing.T, patch map[string]string, names ...string) (map[string]int, int) {
	t.Helper()
	_, static := staticDiags(t, writeModule(t, cleanFixture, patch))
	if !static.typed {
		t.Fatalf("夹具类型检查未通过：%v", static.diags)
	}
	counts := map[string]int{}
	for _, name := range names {
		for _, d := range static.diags {
			if d.rule == "T4" && strings.HasPrefix(d.fact, "核心包 struct 字段 "+name+" 是指针类型") {
				counts[name]++
			}
		}
	}
	return counts, len(static.targets)
}

// batchPatch：Batch 的 P 约束为 *T（withReset 时再要求 Reset）。T 取精确项 *Count 时 P = **Count，不带 Reset，这一组合不可能实例化，
// 投影须剔除它，v 不因此成为指针字段；不要求 Reset 时 T = *Count 合法，v 照报指针 T4。p 总是指针。
func batchPatch(withReset bool) map[string]string {
	constraint := "*T"
	if withReset {
		constraint = "*T; Reset()"
	}
	return evalPatch(`package eval

type Count int64

func (c *Count) Reset() { *c = 0 }

type Batch[T Count | *Count, P interface{ ` + constraint + ` }] struct {
	v T
	p P
}

// Run 汇总。
func Run(x int64) int64 {
	c := Count(x)
	c.Reset()
	return x + int64(c)
}
`)
}

func TestProjectionsDropContradictedAssociatedConstraints(t *testing.T) {
	for _, tc := range []struct {
		withReset bool
		v         int
	}{{true, 0}, {false, 1}} {
		counts, targets := pointerFieldCounts(t, batchPatch(tc.withReset), "v", "p")
		if counts["v"] != tc.v*targets || counts["p"] != targets {
			t.Errorf("要求 Reset=%v：指针 T4 v %d 条、p %d 条，期望 v %d 条、p %d 条", tc.withReset, counts["v"], counts["p"],
				tc.v*targets, targets)
		}
	}
}

// TestProjectionsKeepApproximateTerms：~int64 投影里的 int64 只代表底层为 int64 的全部类型（具名的 Count 可以给 *Count 带上 Reset），
// 由它推出的 P = *int64 缺 Reset 不能据以剔除，tilde.p 照报指针 T4；精确项 int64 推出的 P = *int64 确定缺 Reset，exact 没有可能的
// 实例，exact.q 不报。
func TestProjectionsKeepApproximateTerms(t *testing.T) {
	counts, targets := pointerFieldCounts(t, evalPatch(`package eval

type tilde[T ~int64, P interface{ *T; Reset() }] struct{ p P }

type exact[T int64, P interface{ *T; Reset() }] struct{ q P }

// Run 汇总。
func Run(x int64) int64 { return x }
`), "p", "q")
	if counts["p"] != targets || counts["q"] != 0 {
		t.Fatalf("指针 T4 p %d 条、q %d 条，期望 p %d 条、q 0 条", counts["p"], counts["q"], targets)
	}
}

// openBatchPatch：Batch 的 U 只约束 any，投影不代入它，P 的约束代入 T 后仍含 U。T 取精确项 *Count 时 P = **Count，没有任何方法。
func openBatchPatch(methods, constraint string) map[string]string {
	return evalPatch(`package eval

type Count int64

` + methods + `

type Batch[T Count | *Count, U any, P interface{ ` + constraint + ` }] struct {
	v T
	p P
	u U
}

// Run 汇总。
func Run(x int64) int64 { return x + int64(Count(x)) }
`)
}

// TestProjectionsCheckDeterminedPartsOfOpenConstraints：约束还含未代入的 U 时照样核对已确定的部分。P 的方法须在实参的方法集里且
// 签名合得上（签名里的接口按方法逐个合一），合一推出的 U 在各方法间须一致；P 的实参须可能属于每个类型集元素（~[]U 合不上 *Count）。
// 每格是每个平台的指针 T4 条数：T = *Count 被剔除时 v 不报；P = []U 的组合实参不闭合、不核对，T = *Count 时 v 照报。
func TestProjectionsCheckDeterminedPartsOfOpenConstraints(t *testing.T) {
	const set = "func (c *Count) Set(v int64) { *c = Count(v) }"
	for _, tc := range []struct {
		name, methods, constraint string
		v, p                      int
	}{
		{"方法推出 U", set, "*T; Set(U)", 0, 1},
		{"方法签名含接口", "func (c *Count) Visit(e interface{ Each(int64) }) { e.Each(int64(*c)) }", "*T; Visit(interface{ Each(U) })", 0, 1},
		{"推出的 U 与另一方法矛盾", set + "\n\nfunc (c *Count) Get() string { return \"\" }", "*T; Set(U); Get() U", 0, 0},
		{"类型集元素合不上", "", "*T; ~[]U", 1, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			counts, targets := pointerFieldCounts(t, openBatchPatch(tc.methods, tc.constraint), "v", "p")
			if counts["v"] != tc.v*targets || counts["p"] != tc.p*targets {
				t.Errorf("指针 T4 v %d 条、p %d 条，期望 v %d 条、p %d 条", counts["v"], counts["p"], tc.v*targets, tc.p*targets)
			}
		})
	}
}

// TestProjectionsDropDuplicateTerms：interface{ ~int64; ~int64 | ~string } 的两个 ~int64 代入出同一个环境，dup 只有一个投影；twin 的
// 两个 ~struct{ A int64 } 是两处字段声明（sameType 不同），各是一个投影。
func TestProjectionsDropDuplicateTerms(t *testing.T) {
	ps := indexedPass(t, map[string]string{"internal/eval/dup.go": `package eval

type dup[T interface{ ~int64; ~int64 | ~string }] struct{ v T }

type twin[T interface{ ~struct{ A int64 }; ~struct{ A int64 } | ~string }] struct{ v T }
`})
	got := map[string]int{}
	for _, u := range ps.units {
		if u.name != nil && (u.name.Name == "dup" || u.name.Name == "twin") {
			got[u.name.Name] = len(ps.envs(u))
		}
	}
	if got["dup"] != 1 || got["twin"] != 2 {
		t.Fatalf("投影个数 %v，期望 dup 1 个、twin 2 个", got)
	}
}

// uint32SetterPatch：stamp 的 S 约束项触及资源字段名形状，T 没有类型项，U 约束 Set(T)。writer 的方法名为 Set 时 T = uint32、U = writer
// 是合法见证——uint32 只出现在 writer.Set 的签名里，须由签名扫描补进候选——只报 stamp 不可达；方法名为 Put 时没有类型能满足 U，
// 照报 Fail-Closed。
func uint32SetterPatch(method string) map[string]string {
	mark := " // want T3"
	if method != "Set" {
		mark = " // want T1 T3"
	}
	return evalPatch(`package eval

type writer struct{ sink []int64 }

func (w writer) ` + method + `(k uint32) { w.sink[0] = int64(k) }

func stamp[S ~struct{ MachineIdx uint32 }, T any, U interface{ Set(T) }](s S, t T, u U) S {` + mark + `
	u.Set(t)
	return s
}

// Run 汇总。
func Run(x int64) int64 {
	w := writer{sink: []int64{0}}
	w.` + method + `(uint32(x))
	return w.sink[0]
}
`)
}

func TestHypothesesFillFromSignatureTypes(t *testing.T) {
	for _, method := range []string{"Set", "Put"} {
		t.Run(method, func(t *testing.T) { checkMarkedHits(t, uint32SetterPatch(method)) })
	}
}
