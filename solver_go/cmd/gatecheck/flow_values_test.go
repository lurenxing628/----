package main

import (
	"strings"
	"testing"
)

// flowMarker 是值流向夹具共用的包级声明：use 把收到的值断言为 marker 再调用 mark，流进 use 的动态类型的 mark 才可达。
const flowMarker = `
type marker interface{ mark() int }

func use(v any) int {
	if m, ok := v.(marker); ok {
		return m.mark()
	}
	return 0
}
`

// builtinFlowPatch：copy(pair(dst)) 把源切片元素复制进 dst 的存储；append(two(nil)) 的第二个结果进结果元素；append 展开 nil、
// 字符串与切片；new(x) 的初值进被指向的值；delete(keyedMap(...)) 的键装进 marker 键时分派 mark。只装进 other、从未流进断言的
// notNew.mark 报 T3。
var builtinFlowPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", flowMarker+`
type (
	copied   struct{}
	appended struct{}
	spread   struct{}
	viaNew   struct{}
	keyed    struct{}
	notNew   struct{}
)

func (copied) mark() int   { return 1 }
func (appended) mark() int { return 2 }
func (spread) mark() int   { return 3 }
func (viaNew) mark() int   { return 4 }
func (keyed) mark() int    { return 5 }
func (notNew) mark() int   { return 6 } // want T3

func pair(d []any) ([]any, []any) { return d, []any{copied{}} }

func two(xs []any) ([]any, any) { return xs, appended{} }

func keyedMap(m map[marker]int) (map[marker]int, keyed) { return m, keyed{} }
`, `	dst := make([]any, 1)
	n := copy(pair(dst))
	n += use(dst[0])
	ys := append(two(nil))
	n += use(ys[0])
	zs := append([]any{}, nil...)
	bs := append([]byte{}, "abc"...)
	ws := append(zs, []any{spread{}}...)
	n += use(ws[0]) + len(bs)
	x := any(viaNew{})
	p := new(x)
	n += (*p).(marker).mark()
	var other any = notNew{}
	q := new(1)
	delete(keyedMap(map[marker]int{}))`, "n+*q < 0 || other == nil")}

// spreadFieldPatch：append(dst, src...) 把 src 的元素按值复制进 dst：spread 只读 src[0].A，dst 的 A 从未被读报 T4；gather 只读
// dst[0].B，按值复制让来源 src 的 B 一并算读取。
var spreadFieldPatch = map[string]string{
	"internal/eval/eval.go": `package eval

func spread(dst []struct {
	A int64 // want T4
}, src []struct{ A int64 }) int64 {
	dst = append(dst, src...)
	return src[0].A + int64(len(dst))
}

func gather(dst []struct{ B int64 }, src []struct {
	B int64
}) int64 {
	dst = append(dst, src...)
	return dst[0].B + int64(len(src))
}

// Run 汇总。
func Run(x int64) int64 {
	return spread(nil, nil) + gather(nil, nil) + x
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// valueSlotPatch：同签名的函数变量 f、g 各自只连自己的调用；box 的两个实例各有值槽，relay[marker] 与 relay[other] 的形参各自只收
// 本实例的实参；bag 装箱后断言为 getter 仍带着元素；B(a) 逐字段承接接口字段；经函数值调用的两个结果各进各的出参；多项 type switch
// 对接口项分派（不绑定变量也分派），case nil 不流进具体类型。
// fromG、boxedO、relayO、second、viaNil 的 mark 与 unmatched 的 alt 从未流进 use 或断言，报 T3。
var valueSlotPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", flowMarker+`
type getter interface{ Get() any }

type bag []any

func (b bag) Get() any { return b[0] }

type A struct{ V any }

type B A

func box[T any](v T) any { return v }

type other interface{ alt() int }

func relay[T any](v T) T { return v }

type (
	fromF     struct{}
	fromG     struct{}
	boxedM    struct{}
	boxedO    struct{}
	inBag     struct{}
	viaConv   struct{}
	first     struct{}
	second    struct{}
	switched  struct{}
	viaNil    struct{}
	unmatched struct{}
	relayM    struct{}
	relayO    struct{}
)

func (fromF) mark() int     { return 1 }
func (fromG) mark() int     { return 2 } // want T3
func (boxedM) mark() int    { return 3 }
func (boxedO) mark() int    { return 4 } // want T3
func (inBag) mark() int     { return 5 }
func (viaConv) mark() int   { return 6 }
func (first) mark() int     { return 7 }
func (second) mark() int    { return 8 } // want T3
func (switched) mark() int  { return 9 }
func (viaNil) mark() int    { return 10 } // want T3
func (unmatched) alt() int  { return 11 } // want T3
func (relayM) mark() int    { return 12 }
func (relayO) mark() int    { return 13 } // want T3
func (relayO) alt() int     { return 14 }

func pairOut() (any, any) { return first{}, second{} }
`, `	f := func(v any) int { return use(v) }
	g := func(v any) int { return 0 }
	n := f(fromF{}) + g(fromG{})
	x := box(boxedM{})
	y := box(boxedO{})
	n += x.(marker).mark()
	rm := relay[marker](relayM{})
	ro := relay[other](relayO{})
	n += rm.mark()
	bx := any(bag{inBag{}})
	n += bx.(getter).Get().(marker).mark()
	av := A{V: viaConv{}}
	bv := B(av)
	n += bv.V.(marker).mark()
	pf := pairOut
	r1, r2 := pf()
	n += use(r1)
	var sw any = switched{}
	switch sw.(type) {
	case marker, getter:
		n++
	}
	var nv any = viaNil{}
	switch v := nv.(type) {
	case nil:
		n += use(v)
	}
	var um any = unmatched{}
	switch v := um.(type) {
	case marker, getter:
		n += use(v)
	}`, "y == nil || ro == nil || r2 == nil || n < 0")}

// carrierPatch：函数值经 map 值、闭包捕获、指针、显式函数类型转换 cb(fv)、结构体字段、通道、defer 与 go 传给实际执行的 use，
// 流进去的类型的 mark 都可达。
var carrierPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", flowMarker+`
type cb func(any) int

type holder struct{ fn func(any) int }

type (
	viaTable   struct{}
	viaCapture struct{}
	viaPtr     struct{}
	viaCB      struct{}
	viaField   struct{}
	viaChan    struct{}
	viaDefer   struct{}
	viaGo      struct{}
)

func (viaTable) mark() int   { return 1 }
func (viaCapture) mark() int { return 2 }
func (viaPtr) mark() int     { return 3 }
func (viaCB) mark() int      { return 4 }
func (viaField) mark() int   { return 5 }
func (viaChan) mark() int    { return 6 }
func (viaDefer) mark() int   { return 7 }
func (viaGo) mark() int      { return 8 }
`, `	table := map[string]func(any) int{"a": use}
	n := table["a"](viaTable{})
	var captured any = viaCapture{}
	cl := func() int { return use(captured) }
	n += cl()
	fv := use
	pf := &fv
	n += (*pf)(viaPtr{})
	c := cb(fv)
	n += c(viaCB{})
	h := holder{fn: fv}
	n += h.fn(viaField{})
	ch := make(chan any, 1)
	ch <- viaChan{}
	n += use(<-ch)
	defer use(viaDefer{})
	done := make(chan int, 1)
	go func(v any) { done <- use(v) }(viaGo{})`, "n < 0")}

// recursivePatch：Node、Bag、Loop 把自身装进自身，值流向照常终止：Bag 与 Loop 两层断言后取到的 inBag、inLoop 的 mark 可达。
var recursivePatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", flowMarker+`
type Node []Node

type Bag []any

type Loop struct{ V any }

type ring struct {
	next *ring
	v    any
}

type (
	inBag  struct{}
	inLoop struct{}
	inRing struct{}
)

func (inBag) mark() int  { return 1 }
func (inLoop) mark() int { return 2 }
func (inRing) mark() int { return 3 }

func depth(n Node) int {
	d := 0
	for _, c := range n {
		d += depth(c) + 1
	}
	return d
}
`, `	nd := Node{Node{}}
	nd = append(nd, nd)
	nd[0] = append(nd[0], nd...)
	n := depth(nd)
	bg := Bag{inBag{}}
	bg = append(bg, bg)
	bg[0] = bg
	var bx any = bg
	if outer, ok := bx.(Bag); ok {
		if inner, ok := outer[1].(Bag); ok {
			n += use(inner[0])
		}
	}
	lp := Loop{V: inLoop{}}
	lp.V = lp
	var lx any = lp
	if l1, ok := lx.(Loop); ok {
		if l2, ok := l1.V.(Loop); ok {
			n += use(l2.V)
		}
	}
	r := &ring{v: inRing{}}
	r.next = r
	r.next.next.v = r
	if rr, ok := r.next.next.v.(*ring); ok {
		n += use(rr.next.v)
	}`, "n < 0")}

// holderPatch：bind[viaHolder] 只经普通类型 Holder 的字段、bind[viaAlias] 只经普通别名 HAlias 进入可达代码，与直接声明一样派发约束
// 方法 Step；不在约束里的 idle 不保活。
var holderPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", `
type stepper interface{ Step() int }

type bind[T stepper] struct{ v T }

type viaHolder struct{ k int }

func (s viaHolder) Step() int { return s.k }

func (viaHolder) idle() int { return 0 } // want T3

type viaAlias struct{ k int }

func (s viaAlias) Step() int { return s.k }

type Holder struct{ B bind[viaHolder] }

type HAlias = bind[viaAlias]
`, `	var h Holder
	var ha HAlias
	n := h.B.v.k + ha.v.k`, "n < 0")}

// anonAssertPatch：any 装着匿名 struct，断言回同布局匿名 struct 后读 At：两份 At 声明互相承接，字面量里的 At 不报 T4；只断言、
// 从不读取的 Bt 两份都报 T4。
var anonAssertPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", "", `	var anon any = struct{ At int }{At: int(total)}
	n := anon.(struct{ At int }).At
	var anon2 any = struct{ Bt int }{Bt: 1} // want T4
	if _, ok := anon2.(struct{ Bt int }); ok { // want T4
		n++
	}`, "n < 0")}

// stdPoolPatch：显式实例化的 slices.IndexFunc 作为函数值调用，回调 test 拿到切片元素；slices.Insert 的元素类型是数据——hook 的函数
// 字段与 []func(){} 里的 f 只进出池、不被库调用，hook.v 里的 notCalled 不流进 hook.fn 的闭包；slices.Values 交出的迭代函数经 range
// 与 slices.Collect 交出元素。
var stdPoolPatch = map[string]string{"cmd/aps-solver/main.go": solverMain(`	"slices" // want T1
`, flowMarker+`
type hook struct {
	fn func(any) int
	v  any
}

type (
	viaIdx     struct{}
	viaValues  struct{}
	viaCollect struct{}
	notCalled  struct{}
)

func (viaIdx) mark() int     { return 1 }
func (viaValues) mark() int  { return 2 }
func (viaCollect) mark() int { return 3 }
func (notCalled) mark() int  { return 4 } // want T3
`, `	idx := slices.IndexFunc[[]any, any]
	n := idx([]any{viaIdx{}}, func(v any) bool { return use(v) > 0 })
	hs := slices.Insert([]hook{}, 0, hook{fn: func(v any) int { return use(v) }, v: notCalled{}})
	if hs[0].v == nil {
		n += hs[0].fn(nil)
	}
	fs := slices.Insert([]func(){}, 0, func() {})
	for v := range slices.Values([]any{viaValues{}}) {
		n += use(v)
	}
	n += use(slices.Collect(slices.Values([]any{viaCollect{}}))[0])`, "n+len(fs) < 0")}

var flowCases = []struct {
	name    string
	patch   map[string]string
	reached []string
}{
	{"内建函数承接：copy/append 多返回值展开、append 展开 nil/字符串/切片、new(x) 初值、delete 的键", builtinFlowPatch,
		[]string{"copied.mark", "appended.mark", "spread.mark", "viaNew.mark", "keyed.mark"}},
	{"append(dst, src...) 按值复制：只读来源不蕴含去向，读去向蕴含来源", spreadFieldPatch, nil},
	{"函数值不按签名广播、泛型实例各有值槽、装箱留住元素、B(a) 逐字段、多返回值分槽、多项 type switch", valueSlotPatch,
		[]string{"fromF.mark", "boxedM.mark", "relayM.mark", "relayO.alt", "inBag.mark", "viaConv.mark", "first.mark", "switched.mark"}},
	{"函数值经 map、闭包、指针、cb(fv)、字段、通道、defer 与 go 传播", carrierPatch,
		[]string{"viaTable.mark", "viaCapture.mark", "viaPtr.mark", "viaCB.mark", "viaField.mark", "viaChan.mark", "viaDefer.mark", "viaGo.mark"}},
	{"递归类型 Node、Bag、Loop 与指针环终止且连通", recursivePatch, []string{"inBag.mark", "inLoop.mark", "inRing.mark"}},
	{"经普通字段与别名持有的泛型实例派发约束方法", holderPatch, []string{"viaHolder.Step", "viaAlias.Step"}},
	{"匿名装箱断言回同布局匿名 struct 登记字段读取蕴含", anonAssertPatch, nil},
	{"标准库池：函数值调用的回调、实例化出的函数类型是数据、返回的迭代函数", stdPoolPatch,
		[]string{"viaIdx.mark", "viaValues.mark", "viaCollect.mark"}},
	{"append 追加的元素写进第一个实参原有的存储", appendAliasPatch, []string{"viaPlain.mark", "viaSpread.mark", "viaFill.mark"}},
	{"经约束方法与接口值分派的调用登记两份方法签名之间的字段读取蕴含", dispatchReadsPatch, nil},
	{"标准库方法以接收者为池的输入，接收者指向池分配的存储时沿用分配它的池", stdStatePatch,
		[]string{"readErr.Code", "fullErr.Code", "writeErr.Code", "resetErr.Code", "copyErr.Code", "lostErr.Error"}},
	{"下标、切片表达式与 range 经同一个元素位置读容器", elemPatch,
		[]string{"ixArr.mark", "ixPtr.mark", "ixSlice.mark", "ixMap.mark", "slArr.mark", "slPtr.mark", "slSlice.mark", "rgSlice.mark",
			"rgArr.mark", "rgPtr.mark", "rgKey.mark", "rgVal.mark", "rgChan.mark"}},
	{"直接调用的各种被调与当值调用走同一条连通", directCallPatch,
		[]string{"viaMethodExpr.mark", "viaPtrExpr.mark", "viaRecv.mark", "viaAddr.mark", "viaIface.mark", "viaEmbedIface.mark",
			"viaPromoted.mark", "viaInst.mark", "viaStdInst.mark", "viaLit.mark", "viaRange.mark", "viaDefer.mark", "viaGo.mark",
			"viaPacked.mark", "viaSpread.mark"}},
	{"标准库交出的带方法接口值经方法调用在交出它的池里执行，不匹配具体类型", stdIfacePatch,
		[]string{"nopErr.Code", "teeWErr.Code", "directErr.Code", "rLost.Read", "lostErr.Error", "rCase.Read", "caseErr.Error"}},
}

// TestFlowReportsExactlyTheMarkedPositions：每个值流向夹具的命中集合恰好是标记位置，且列出的方法在可达集合里（命中非空）。
func TestFlowReportsExactlyTheMarkedPositions(t *testing.T) {
	for _, tc := range flowCases {
		t.Run(tc.name, func(t *testing.T) {
			ds, static := staticDiags(t, writeModule(t, cleanFixture, tc.patch))
			want := wantedHits(t, tc.patch)
			if len(want) == 0 && len(tc.reached) == 0 {
				t.Fatal("用例既没有期望标记也没有期望可达的方法")
			}
			if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
				t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
					strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
			}
			requireReached(t, static, tc.reached)
		})
	}
}

// requireReached 核对 names（写作 类型.方法，cmd/aps-solver 包内）里的每个方法都已登记且可达。
func requireReached(t *testing.T, static *staticResult, names []string) {
	t.Helper()
	reached := map[string]bool{}
	for key, fn := range static.facts.funcs {
		reached[fn.display] = static.facts.reached[key]
	}
	for _, name := range names {
		if r, ok := reached["cmd/aps-solver."+name]; !ok || !r {
			t.Errorf("%s 登记 = %v、可达 = %v，期望登记且可达", name, ok, r)
		}
	}
}
