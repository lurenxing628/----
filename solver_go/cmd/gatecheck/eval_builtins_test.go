package main

import "testing"

// builtinsPatch 调用 Go 1.27.5 全部 26 个内建函数（含 new 的两种形态与多返回值实参），每行标出调用在本环境下的结果类型。
var builtinsPatch = map[string]string{
	"internal/eval/builtins.go": `package eval

import "unsafe"

type plan struct{ After struct{ V int64 } }

func pair() ([]int64, int64)            { return nil, 1 }
func two() (int64, int64)               { return 1, 2 }
func floats() (float64, float64)        { return 1, 2 }
func data() (*int64, int)               { return nil, 1 }
func entry() (map[int64]int64, int64)   { return nil, 1 }
func copies() ([]int64, []int64)        { return nil, nil }

const c = 1

func probe(xs []int64, p *int64, pl plan, x any, m map[int64]int64, ch chan int64, s string) {
	_ = new(int)                               // eval: *int
	_ = new(any)                               // eval: *any
	_ = new(1)                                 // eval: *int
	_ = new(c)                                 // eval: *int
	_ = new(1 << 3)                            // eval: *int
	_ = new('x')                               // eval: *rune
	_ = new("s")                               // eval: *string
	_ = new(1 + 2.0)                           // eval: *float64
	_ = new(true)                              // eval: *bool
	_ = new(xs[0])                             // eval: *int64
	_ = new(*p)                                // eval: *int64
	_ = new(pl.After.V)                        // eval: *int64
	_ = new(x)                                 // eval: *any
	_ = append(pair())                         // eval: []int64
	_ = append(xs, 1)                          // eval: []int64
	_ = make(map[int64]plan)                   // eval: map[int64]eval.plan
	_ = len(xs)                                // eval: int
	_ = len([3]int64{})                        // eval: int
	_ = cap(xs)                                // eval: int
	_ = copy(copies())                         // eval: int
	_ = min(two())                             // eval: int64
	_ = max(two())                             // eval: int64
	_ = complex(floats())                      // eval: complex128
	_ = real(complex(1, 2))                    // eval: float64
	_ = imag(complex(floats()))                // eval: float64
	_ = recover()                              // eval: interface{}
	clear(m)                                   // eval: <nil>
	close(ch)                                  // eval: <nil>
	delete(entry())                            // eval: <nil>
	print(two())                               // eval: <nil>
	println(two())                             // eval: <nil>
	_ = unsafe.Sizeof(xs)                      // eval: uintptr
	_ = unsafe.Alignof(xs)                     // eval: uintptr
	_ = unsafe.Offsetof(pl.After)              // eval: uintptr
	_ = unsafe.Add(unsafe.Pointer(p), 1)       // eval: unsafe.Pointer
	_ = unsafe.Slice(data())                   // eval: []int64
	_ = unsafe.SliceData(xs)                   // eval: *int64
	_ = unsafe.String(unsafe.StringData(s), 1) // eval: string
	_ = unsafe.StringData(s)                   // eval: *byte
	panic(x)                                   // eval: <nil>
}
`,
}

// TestEvalBuiltinResults：每个内建函数调用在本环境下的结果类型——new(T) 指向类型、new(expr) 指向表达式的类型（无类型常量实参由类型
// 检查器按默认类型记录，不另取默认类型），append 取
// 第一个逻辑值的切片类型（append(pair()) 不把元组当切片），常量折叠的 len 与 unsafe.Sizeof 等没有被调签名也有确定结果，没有结果的
// 内建函数为 nil。
func TestEvalBuiltinResults(t *testing.T) {
	ps := indexedPass(t, builtinsPatch)
	got, want := evalMarks(t, ps, "internal/eval/builtins.go", builtinsPatch["internal/eval/builtins.go"])
	checkMarks(t, got, want)
}

// TestBuiltinCallsRunEveryRule：内建函数的多返回值实参（append(pair())、copy(pair())、delete(entry())、min/max(two())、
// unsafe.Slice(data())）、Go 1.27 的 new(expr) 与常量折叠的 unsafe.Sizeof 在可达代码里经全部静态规则不崩溃，只报 unsafe 导入。
func TestBuiltinCallsRunEveryRule(t *testing.T) {
	checkMarkedHits(t, evalPatch(`package eval

import "unsafe" // want T1

func pair() ([]int64, int64)          { return []int64{1}, 2 }
func two() (int64, int64)             { return 1, 2 }
func entry() (map[int64]int64, int64) { return map[int64]int64{}, 1 }
func copies() ([]int64, []int64)      { return []int64{1}, []int64{2} }
func data() (*int64, int)             { v := int64(1); return &v, 1 }

// Run 汇总。
func Run(x int64) int64 {
	xs := append(pair())
	n := copy(copies())
	delete(entry())
	lo, hi := min(two()), max(two())
	p, q := new(xs[0]), new(x)
	s := unsafe.Slice(data())
	return lo + hi + int64(n) + *p + *q + s[0] + int64(unsafe.Sizeof(x)) + int64(len(xs))
}
`))
}
