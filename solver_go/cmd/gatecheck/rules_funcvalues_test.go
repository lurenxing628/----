package main

import (
	"strings"
	"testing"
)

// funcValuePatch 是 internal/eval 里只含 decls 与 Run 函数体 body 的 T3 函数值夹具，Run 返回 n。
func funcValuePatch(decls, body string) map[string]string {
	return map[string]string{
		"internal/eval/eval.go": "package eval\n" + decls + `
// Run 汇总。
func Run(x int64) int64 {
	var n int64
` + body + `
	return n
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// funcValueCases 每组只覆盖一处函数值存活规则，注释里的 `want T3` 标出必须恰好报出的位置。
var funcValueCases = []struct {
	name  string
	patch map[string]string
}{
	{"嵌入的函数类型字段是候选：从未调用的 Idle.CB 与流进它的 g 报 T3；被调用的 Hook.CB 与带方法的嵌入 Runner 不报", funcValuePatch(`
type CB func() int64

type Hook struct{ CB }

type Idle struct{ CB } // want T3

type Runner func() int64

func (r Runner) Run() int64 { return r() }

type Carrier struct{ Runner }
`, `	f := func() int64 { return x }
	g := func() int64 { return x } // want T3
	k := func() int64 { return x }
	h := Hook{CB: f}
	i := Idle{g}
	c := Carrier{Runner: k}
	n += h.CB() + c.Run()
	if i.CB != nil {
		n++
	}`)},
	{"不同类型实例的同一字段各成值节点：Hook[func() int64] 的 b.Fn() 不保活写进 Hook[func()] 的 f 与 store[func()] 实例的形参", funcValuePatch(`
type Hook[T any] struct{ Fn T }

func store[T any](h *Hook[T], v T) { h.Fn = v }
`, `	f := func() {} // want T3
	g := func() int64 { return x }
	a := Hook[func()]{Fn: f}
	b := Hook[func() int64]{Fn: g}
	f2 := func() {} // want T3
	g2 := func() int64 { return x + 1 }
	var a2 Hook[func()]
	var b2 Hook[func() int64]
	store(&a2, f2)
	store(&b2, g2)
	n += b.Fn() + b2.Fn()
	if a.Fn != nil && a2.Fn != nil {
		n++
	}`)},
	{"结构体整体转换 B(a) 让 b.Fn 的存活回到 a.Fn 与写进它的 k；只比较 nil 的 D(c) 一路全报 T3", funcValuePatch(`
type A struct{ Fn func() int64 }

type B struct{ Fn func() int64 }

type C struct{ Fn func() int64 } // want T3

type D struct{ Fn func() int64 } // want T3
`, `	k := func() int64 { return x }
	b := B(A{Fn: k})
	m := func() int64 { return x } // want T3
	d := D(C{Fn: m})
	n += b.Fn()
	if d.Fn != nil {
		n++
	}`)},
	{"switch p { case nil: } 与 p == nil 一样只是比较，不保活 p；之后被调用的 q 存活", funcValuePatch("", `	p := func() int64 { return x } // want T3
	q := func() int64 { return x }
	switch p {
	case nil:
		n++
	}
	switch q {
	case nil:
		n--
	}
	n += q()`)},
	{"显式函数类型转换 CB(r) 按转换的去向继续跟踪：只比较 nil 的 cb 与 r 报 T3，被调用的 cw 保活 w", funcValuePatch(`
type CB func() int64
`, `	r := func() int64 { return x } // want T3
	cb := CB(r) // want T3
	w := func() int64 { return x }
	cw := CB((w))
	if cb != nil {
		n++
	}
	n += cw()`)},
	{"经指针转换共享存储的两端互相保活：写进 (*B)(&a).Fn 的 f 随 a.Fn() 存活；按值转换 B2(a2) 得到副本，写进副本的 g 与 B2.Fn 报 T3", funcValuePatch(`
type A struct{ Fn func() int64 }

type B struct{ Fn func() int64 }

type A2 struct{ Fn func() int64 }

type B2 struct{ Fn func() int64 } // want T3
`, `	f := func() int64 { return x }
	var a A
	pb := (*B)(&a)
	pb.Fn = f
	g := func() int64 { return x } // want T3
	a2 := A2{Fn: func() int64 { return x + 1 }}
	b2 := B2(a2)
	b2.Fn = g
	n += a.Fn() + a2.Fn()
	if b2.Fn != nil {
		n++
	}`)},
	{"明确丢弃不保活：只交给 _ 形参、无名形参、赋给 _、作 _ 或无名接收者的 a～e 报 T3；交给具名形参并被调用的 f 存活", funcValuePatch(`
type CB func() int64

func (CB) Off() bool { return true }

func (_ CB) Mute() bool { return false }

func drop(_ func() int64) int64 { return 1 }

func skip(func() int64) int64 { return 2 }

func keep(cb func() int64) int64 { return cb() }
`, `	a := func() int64 { return x } // want T3
	b := func() int64 { return x } // want T3
	c := func() int64 { return x } // want T3
	d := CB(func() int64 { return x }) // want T3
	e := CB(func() int64 { return x }) // want T3
	f := func() int64 { return x }
	var _ = c
	n += drop(a) + skip(b) + keep(f)
	if d.Off() || CB.Mute(e) {
		n++
	}`)},
	{"方法接收者统一：f.Disabled() 与 CB.Disabled(g) 同样经接收者 c 判定；m := h.Do 让 h 随 Do 的 c 存活而 m 未调用报 T3，被调用的 p := k.Disabled 不保活 k", funcValuePatch(`
type CB func() int64

func (c CB) Disabled() bool { return c == nil } // want T3

func (c CB) Do() int64 { return c() }
`, `	f := CB(func() int64 { return x }) // want T3
	g := CB(func() int64 { return x }) // want T3
	if f.Disabled() || CB.Disabled(g) {
		n++
	}
	q := CB(func() int64 { return x })
	r := CB(func() int64 { return x })
	n += q.Do() + CB.Do(r)
	h := CB(func() int64 { return x })
	m := h.Do // want T3
	k := CB(func() int64 { return x }) // want T3
	p := k.Disabled
	if p() && m != nil {
		n++
	}`)},
	{"实例级去向：装箱进 Box[any]、Any（type Any Box[any]）与 check[any] 的 f、f2、f3 存活；只与 nil 比较的 Box[func() int64] 的 Fn、g 与从不使用 v 的 check[func() int64] 的 v、g2 报 T3", funcValuePatch(`
type Box[T any] struct{ Fn T } // want T3

type Any Box[any]

func check[T any](v T) int64 { return 1 } // want T3
`, `	f := func() int64 { return x }
	g := func() int64 { return x } // want T3
	a := Box[any]{Fn: f}
	b := Box[func() int64]{Fn: g}
	f2 := func() int64 { return x }
	o := Any{Fn: f2}
	f3 := func() int64 { return x }
	g2 := func() int64 { return x } // want T3
	n += check[any](f3) + check[func() int64](g2)
	if a.Fn != nil && b.Fn != nil && o.Fn != nil {
		n++
	}`)},
}

func TestFuncValueLivenessReportsExactlyTheMarkedPositions(t *testing.T) {
	for _, tc := range funcValueCases {
		t.Run(tc.name, func(t *testing.T) {
			want := wantedHits(t, tc.patch)
			if len(want) == 0 {
				t.Fatal("用例没有任何期望标记")
			}
			ds, static := staticDiags(t, writeModule(t, cleanFixture, tc.patch))
			if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
				t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
					strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
			}
			if len(static.facts.liveVars) == 0 || len(static.facts.liveVars) == len(static.facts.funcVars) {
				t.Fatalf("夹具应同时有存活与未存活的候选：存活 %d 个，候选 %d 个", len(static.facts.liveVars), len(static.facts.funcVars))
			}
		})
	}
}
