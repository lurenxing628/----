package main

import (
	"strings"
	"testing"
)

// varSourcesPatch：每个变量只按自己的唯一来源求值——包级与局部的 var low, high = 10, low（high 的来源是另一个变量 low，不得把整组
// 右值连同 high 自己一起求值），多返回值调用与逗号 ok 的各项、写出的类型（含可变形参 ...T 与具名结果）、range 的键值与类型 switch
// 各分支的变量；切片无类型字符串常量得到 string。
var varSourcesPatch = map[string]string{
	"internal/eval/vars.go": `package eval

var low, high = 10, low // eval high: int

type cell struct{ a, b int64 }

func two() (int64, string) { return 1, "" }

func vars(lim int64, rest ...cell) (out []cell) { // eval rest: []eval.cell
	low, high := int64(10), low // eval high: int
	n, s := two()               // eval s: string
	v, ok := any(lim).(cell)    // eval ok: bool
	m := map[int64]cell{}
	e, found := m[lim]        // eval e: eval.cell
	var typed any = cell{}    // eval typed: any
	var whole, part = m, e.a  // eval part: int64
	tail := "abc"[1:]         // eval tail: string
	for i, r := range rest {  // eval r: eval.cell
		out = append(out, r) // eval out: []eval.cell
		_ = i
	}
	switch w := any(lim).(type) {
	case cell:
		_ = w.a // eval w: eval.cell
	case int64, string:
		_ = w // eval w: any
	case nil:
		_ = w // eval w: any
	}
	_ = []any{low, high, n, s, v, ok, e, found, typed, whole, part, tail}
	return out
}
`,
}

// TestEvalVarSources：每个变量按登记时配平到的唯一来源求值（varDef），求值不经同一声明里别的变量。
func TestEvalVarSources(t *testing.T) {
	ps := indexedPass(t, varSourcesPatch)
	got, want := evalMarks(t, ps, "internal/eval/vars.go", varSourcesPatch["internal/eval/vars.go"])
	checkMarks(t, got, want)
}

// TestPackageVarFromSiblingRunsEveryRule：包级 var low, high = 10, low 与局部同形写法经全部静态规则（各规则都经 varType 求值）不崩溃，
// 且一条也不报。
func TestPackageVarFromSiblingRunsEveryRule(t *testing.T) {
	patch := map[string]string{
		"internal/eval/eval.go": `package eval

var low, high = 10, low

// Run 汇总。
func Run(x int64) int64 {
	lo, hi := x, int64(low)
	return lo + hi + int64(high)
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
	ds, _ := staticDiags(t, writeModule(t, cleanFixture, patch))
	if len(ds) != 0 {
		var lines []string
		for _, d := range ds {
			lines = append(lines, d.String())
		}
		t.Fatalf("期望没有报错，实际：\n%s", strings.Join(lines, "\n"))
	}
}
