package main

// appendAliasPatch：容量够时 append 把追加的元素直接写进第一个实参原有的底层数组，经原切片（含复用调用方缓冲的 fill）读出的
// viaPlain、viaSpread、viaFill 的 mark 可达；notShared 只追加进另一份新存储，从未流进 zs，报 T3。
var appendAliasPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", flowMarker+`
type (
	viaPlain  struct{}
	viaSpread struct{}
	viaFill   struct{}
	notShared struct{}
)

func (viaPlain) mark() int  { return 1 }
func (viaSpread) mark() int { return 2 }
func (viaFill) mark() int   { return 3 }
func (notShared) mark() int { return 4 } // want T3

func fill(buf []any) int {
	buf = append(buf[:0], viaFill{})
	return len(buf)
}
`, `	xs := make([]any, 0, 4)
	_ = append(xs, viaPlain{})
	n := use(xs[:1][0])
	ys := make([]any, 0, 4)
	_ = append(ys, []any{viaSpread{}}...)
	n += use(ys[:1][0])
	buf := make([]any, 0, 4)
	k := fill(buf)
	n += use(buf[:k][0])
	zs := make([]any, 1)
	_ = append(make([]any, 0, 1), notShared{})
	n += use(zs[0])`, "n < 0")}

// dispatchReadsPatch：经约束方法（核心包）与接口值（外壳层）分派的调用，实参与结果流进具体方法的形参与结果；两端是同布局的两份
// 匿名 struct 时，具体方法读的 A、调用方读的 B 一并算调用处与返回处字面量的读取。具体方法与调用方都没读的 Z、Y 照报 T4。
var dispatchReadsPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type impl struct{ v int64 }

func (impl) put(s struct {
	A int64
	Z int64 // want T4
}) int64 {
	return s.A
}

func (i impl) get() struct {
	B int64
	Y int64 // want T4
} {
	return struct {
		B int64
		Y int64 // want T4
	}{B: i.v, Y: i.v}
}

func viaPut[T interface{ put(struct{ A, Z int64 }) int64 }](t T, x int64) int64 {
	return t.put(struct {
		A int64
		Z int64 // want T4
	}{A: x, Z: x})
}

func viaGet[T interface{ get() struct{ B, Y int64 } }](t T) int64 { return t.get().B }

// Run 汇总。
func Run(x int64) int64 { return viaPut(impl{}, x) + viaGet(impl{v: x}) }
`,
	"cmd/aps-solver/main.go": solverMain(`	"aps/solver_go/internal/eval"
`, `
type sink interface{ put(struct{ A, Z int64 }) int64 }

type impl struct{}

func (impl) put(s struct {
	A int64
	Z int64 // want T4
}) int64 {
	return s.A
}
`, `	var s sink = impl{}
	n := s.put(struct {
		A int64
		Z int64 // want T4
	}{A: total, Z: total}) + eval.Run(total)`, "n < 0")}

// stdStatePatch：标准库对象跨调用保存用户值——bufio.NewReader 收下的 Reader 的错误经之后的 ReadByte 交回，经 io.ReadFull 把
// bufio.Reader 当 io.Reader 读同样交回；Reset 换上的 Reader 的错误经之后的 ReadByte 交回（只有构造、Reset 与 ReadByte 在同一个池
// 里执行才连得上）；按值复制出的 bufio.Reader 作为接收者把它带着的状态交给这次调用的池；bufio.NewWriter 收下的 Writer 的错误经
// Flush 交回。idle 只调 Buffered，lostErr 从未经标准库流回用户代码，Code 报 T3。
var stdStatePatch = map[string]string{"cmd/aps-solver/main.go": solverMain(`	"bufio"
`, `
type coder interface{ Code() int }

type (
	readErr  struct{}
	fullErr  struct{}
	writeErr struct{}
	lostErr  struct{}
	resetErr struct{}
	copyErr  struct{}
)

func (readErr) Error() string  { return "read" }
func (fullErr) Error() string  { return "full" }
func (writeErr) Error() string { return "write" }
func (lostErr) Error() string  { return "lost" }
func (resetErr) Error() string { return "reset" }
func (copyErr) Error() string  { return "copy" }

func (readErr) Code() int  { return 1 }
func (fullErr) Code() int  { return 2 }
func (writeErr) Code() int { return 3 }
func (lostErr) Code() int  { return 4 } // want T3
func (resetErr) Code() int { return 5 }
func (copyErr) Code() int  { return 6 }

type (
	readSrc  struct{}
	fullSrc  struct{}
	lostSrc  struct{}
	resetSrc struct{}
	copySrc  struct{}
	sinkW    struct{}
)

func (readSrc) Read(p []byte) (int, error)  { return 0, readErr{} }
func (fullSrc) Read(p []byte) (int, error)  { return 0, fullErr{} }
func (lostSrc) Read(p []byte) (int, error)  { return 0, lostErr{} }
func (resetSrc) Read(p []byte) (int, error) { return 0, resetErr{} }
func (copySrc) Read(p []byte) (int, error)  { return 0, copyErr{} }
func (sinkW) Write(p []byte) (int, error)   { return len(p), writeErr{} }

func code(err error) int {
	if c, ok := err.(coder); ok {
		return c.Code()
	}
	return 0
}
`, `	br := bufio.NewReader(readSrc{})
	_, rerr := br.ReadByte()
	n := code(rerr)
	_, ferr := io.ReadFull(bufio.NewReader(fullSrc{}), make([]byte, 1))
	n += code(ferr)
	bw := bufio.NewWriter(sinkW{})
	bw.WriteByte(1)
	n += code(bw.Flush())
	rr := bufio.NewReader(readSrc{})
	rr.Reset(resetSrc{})
	_, xerr := rr.ReadByte()
	n += code(xerr)
	cp := *bufio.NewReader(copySrc{})
	_, cerr := cp.ReadByte()
	n += code(cerr)
	idle := bufio.NewReader(lostSrc{})
	n += idle.Buffered()`, "n < 0")}

// stdIfacePatch：标准库交出的带方法接口值（io.NopCloser 的 io.ReadCloser、io.TeeReader 的 io.Reader）经它的方法调用在交出它的池里
// 执行——io.ReadAll 读 NopCloser(rNop{}) 交回 rNop.Read 的 nopErr，读 TeeReader(rTee{}, wTee{}) 交回 wTee.Write 的 teeWErr，直接调
// NopCloser(rDirect{}) 的 rc.Read 交回 rDirect.Read 的 directErr（两条 NopCloser 路各用自己的 Reader 与错误类型，互不遮蔽）。
// lostErr 只进 NopCloser 的池、从未经标准库流回用户代码；池接口值不匹配具体类型的 case，只经那个分支读出的 caseErr 同样不可达：
// 两者的 Code 报 T3。
var stdIfacePatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", `
type coder interface{ Code() int }

type (
	nopErr    struct{}
	teeWErr   struct{}
	directErr struct{}
	lostErr   struct{}
	caseErr   struct{}
)

func (nopErr) Error() string    { return "nop" }
func (teeWErr) Error() string   { return "tee" }
func (directErr) Error() string { return "direct" }
func (lostErr) Error() string   { return "lost" }
func (caseErr) Error() string   { return "case" }

func (nopErr) Code() int    { return 1 }
func (teeWErr) Code() int   { return 2 }
func (directErr) Code() int { return 3 }
func (lostErr) Code() int   { return 4 } // want T3
func (caseErr) Code() int   { return 5 } // want T3

type (
	rNop    struct{}
	rTee    struct{}
	wTee    struct{}
	rDirect struct{}
	rLost   struct{}
	rCase   struct{}
)

func (rNop) Read(p []byte) (int, error)    { return 0, nopErr{} }
func (rTee) Read(p []byte) (int, error)    { return 1, nil }
func (wTee) Write(p []byte) (int, error)   { return 0, teeWErr{} }
func (rDirect) Read(p []byte) (int, error) { return 0, directErr{} }
func (rLost) Read(p []byte) (int, error)   { return 0, lostErr{} }
func (rCase) Read(p []byte) (int, error)   { return 0, caseErr{} }

func code(err error) int {
	if c, ok := err.(coder); ok {
		return c.Code()
	}
	return 0
}
`, `	_, e1 := io.ReadAll(io.NopCloser(rNop{}))
	n := code(e1)
	_, e2 := io.ReadAll(io.TeeReader(rTee{}, wTee{}))
	n += code(e2)
	rc := io.NopCloser(rDirect{})
	_, e3 := rc.Read(nil)
	n += code(e3)
	lost := io.NopCloser(rLost{})
	var cr any = io.NopCloser(rCase{})
	switch v := cr.(type) {
	case rCase, int:
		_, err := v.(io.Reader).Read(nil)
		n += code(err)
	}`, "lost == nil || n < 0")}
