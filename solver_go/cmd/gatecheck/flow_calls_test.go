package main

// directCallPatch：直接调用的各种被调与当值调用走同一条连通：方法表达式的第 0 个实参是接收者（值与指针接收者）、值接收者与指针
// 接收者的方法调用绑定接收者、经接口值与内嵌接口字段的抽象方法、经嵌入字段提升的方法、显式实例化的本模块与标准库泛型函数、立即
// 调用的函数字面量、range 函数字面量、可变形参的打包与 ... 展开，以及 defer 与 go 的方法调用，实参与接收者带着的值都流进实际
// 执行的函数。skip 不使用实参，只交给它的 notPassed 的 mark 报 T3。
var directCallPatch = map[string]string{"cmd/aps-solver/main.go": solverMain(`	"slices" // want T1
`, flowMarker+`
type taker interface{ take(v any) int }

type holder struct{ v any }

func (holder) take(v any) int { return use(v) }
func (holder) skip(v any) int { return 0 }
func (h holder) own() int     { return use(h.v) }
func (h *holder) ptrOwn() int { return use(h.v) }

type (
	inner  struct{ holder }
	outerI struct{ taker }
)

func relay[T any](v T) int { return use(v) }

func useAll(vs ...any) int {
	n := 0
	for _, v := range vs {
		n += use(v)
	}
	return n
}

type (
	viaMethodExpr struct{}
	viaPtrExpr    struct{}
	viaRecv       struct{}
	viaAddr       struct{}
	viaIface      struct{}
	viaEmbedIface struct{}
	viaPromoted   struct{}
	viaInst       struct{}
	viaStdInst    struct{}
	viaLit        struct{}
	viaRange      struct{}
	viaDefer      struct{}
	viaGo         struct{}
	viaPacked     struct{}
	viaSpread     struct{}
	notPassed     struct{}
)

func (viaMethodExpr) mark() int { return 1 }
func (viaPtrExpr) mark() int    { return 2 }
func (viaRecv) mark() int       { return 3 }
func (viaAddr) mark() int       { return 4 }
func (viaIface) mark() int      { return 5 }
func (viaEmbedIface) mark() int { return 6 }
func (viaPromoted) mark() int   { return 7 }
func (viaInst) mark() int       { return 8 }
func (viaStdInst) mark() int    { return 9 }
func (viaLit) mark() int        { return 10 }
func (viaRange) mark() int      { return 11 }
func (viaDefer) mark() int      { return 12 }
func (viaGo) mark() int         { return 13 }
func (viaPacked) mark() int     { return 14 }
func (viaSpread) mark() int     { return 15 }
func (notPassed) mark() int     { return 16 } // want T3
`, `	var h holder
	n := holder.take(h, viaMethodExpr{})
	n += (*holder).ptrOwn(&holder{v: viaPtrExpr{}})
	n += holder{v: viaRecv{}}.own()
	hp := holder{v: viaAddr{}}
	n += hp.ptrOwn()
	var t taker = holder{}
	n += t.take(viaIface{})
	n += outerI{holder{}}.take(viaEmbedIface{})
	n += inner{holder{v: viaPromoted{}}}.own()
	n += relay[any](viaInst{})
	n += slices.IndexFunc[[]any, any]([]any{viaStdInst{}}, func(v any) bool { return use(v) > 0 })
	n += func(v any) int { return use(v) }(viaLit{})
	for v := range func(yield func(any) bool) { yield(viaRange{}) } {
		n += use(v)
	}
	n += useAll(viaPacked{}) + useAll([]any{viaSpread{}}...)
	n += h.skip(notPassed{})
	defer h.take(viaDefer{})
	go h.take(viaGo{})`, "n < 0")}
