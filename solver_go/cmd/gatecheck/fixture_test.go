package main

import (
	"bufio"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strings"
	"testing"
)

// goBinary 是运行本测试的同一套工具链：go test 会把它的 GOROOT/bin 放在子进程 PATH 最前面。
func goBinary(t *testing.T) string {
	t.Helper()
	path, err := exec.LookPath("go")
	if err != nil {
		t.Fatalf("找不到 go 命令：%v", err)
	}
	return path
}

const fixtureGoMod = "module aps/solver_go\n\ngo 1.27\n"

// cleanFixture 是一个满足全部静态规则的最小运行时模块：每个函数从 main 可达，每个字段被读取。
var cleanFixture = map[string]string{
	"internal/wire/wire.go": `// Package wire 是夹具的协议层。
package wire

import "encoding/binary"

type Mode uint8

const (
	ModeA Mode = 0
	ModeB Mode = 1
)

type Row struct {
	Start int64
	End   int64
}

type Request struct {
	Mode Mode
	Rows []Row
}

func Decode(b []byte) Request {
	n := int(binary.LittleEndian.Uint32(b))
	req := Request{Mode: Mode(b[4])}
	for i := 0; i < n; i++ {
		off := 5 + i*16
		req.Rows = append(req.Rows, Row{Start: int64(binary.LittleEndian.Uint64(b[off:])), End: int64(binary.LittleEndian.Uint64(b[off+8:]))})
	}
	return req
}
`,
	"internal/project/project.go": `// Package project 是夹具的计算层。
package project

import "aps/solver_go/internal/wire"

type span struct {
	lo, hi int64
}

// Total 返回全部行的总时长；模式非法时第二个返回值为 false。
func Total(req wire.Request) (int64, bool) {
	var total int64
	for _, r := range req.Rows {
		total += length(span{lo: r.Start, hi: r.End})
	}
	switch req.Mode {
	case wire.ModeA:
		return total, true
	case wire.ModeB:
		return -total, true
	}
	return 0, false
}

func length(s span) int64 {
	if s.hi < s.lo {
		return 0
	}
	return s.hi - s.lo
}
`,
	"internal/project/project_test.go": `package project

import (
	"testing"

	"aps/solver_go/internal/wire"
)

func TestTotalCases(t *testing.T) {
	got, ok := Total(wire.Request{Mode: wire.ModeA, Rows: []wire.Row{{Start: 1, End: 4}}})
	if !ok || got != 3 {
		t.Fatalf("Total = %d, %v", got, ok)
	}
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	if !ok || total < 0 {
		os.Exit(1)
	}
}
`,
}

// writeModule 在临时目录写出夹具模块：先写 base，再用 patch 覆盖或追加文件。返回模块根的物理路径，与门禁入口 checkModule 交给
// 各步骤的口径相同。
func writeModule(t *testing.T, base, patch map[string]string) string {
	t.Helper()
	dir, err := physicalPath(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	files := map[string]string{"go.mod": fixtureGoMod}
	for name, src := range base {
		files[name] = src
	}
	for name, src := range patch {
		files[name] = src
	}
	for name, src := range files {
		path := filepath.Join(dir, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(src), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// staticDiags 跑全部不需要链接的检查：分层登记、注释纪律与两平台 T1～T5。
func staticDiags(t *testing.T, dir string) ([]diag, *staticResult) {
	t.Helper()
	files, err := goFilesByDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	comments, err := checkComments(dir, files)
	if err != nil {
		t.Fatal(err)
	}
	static, err := analyzeStatic(dir, goBinary(t), "go1.27")
	if err != nil {
		t.Fatal(err)
	}
	return sortDiags(append(append(checkPackageLayout(dir, files), comments...), static.diags...)), static
}

// wantMarker 匹配夹具注释里的期望标记，如 `// want T1 T3`。
var wantMarker = regexp.MustCompile(`\bwant((?:\s+[A-Z][A-Z0-9]*)+)\s*$`)

// wantedHits 从 patch 文件的注释里读出期望命中集合，元素形如 "T1 internal/project/x.go:3"。
func wantedHits(t *testing.T, patch map[string]string) map[string]bool {
	t.Helper()
	want := map[string]bool{}
	for name, src := range patch {
		scanner := bufio.NewScanner(strings.NewReader(src))
		for line := 1; scanner.Scan(); line++ {
			text := scanner.Text()
			i := strings.Index(text, "//")
			if i < 0 {
				continue
			}
			if m := wantMarker.FindStringSubmatch(text[i:]); m != nil {
				for _, rule := range strings.Fields(m[1]) {
					want[fmt.Sprintf("%s %s:%d", rule, name, line)] = true
				}
			}
		}
	}
	return want
}

func hitSet(ds []diag) map[string]bool {
	got := map[string]bool{}
	for _, d := range ds {
		got[fmt.Sprintf("%s %s:%d", d.rule, d.file, d.line)] = true
	}
	return got
}

func sortedSet(set map[string]bool) []string {
	out := make([]string, 0, len(set))
	for k := range set {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// lineOf 是 src 里首个含 anchor 的行的行号（从 1 起）再加 offset。
func lineOf(t *testing.T, src, anchor string, offset int) int {
	t.Helper()
	for i, line := range strings.Split(src, "\n") {
		if strings.Contains(line, anchor) {
			return i + 1 + offset
		}
	}
	t.Fatalf("夹具里找不到「%s」", anchor)
	return 0
}

// factsAt 是 ds 里规则为 rule、位于 file:line 的全部报错事实（保留重复，已排序）。
func factsAt(ds []diag, rule, file string, line int) []string {
	var out []string
	for _, d := range ds {
		if d.rule == rule && d.file == file && d.line == line {
			out = append(out, d.fact)
		}
	}
	slices.Sort(out)
	return out
}

// hookHolderPatch：Hook[func() int64] 只经普通类型 Plan 的字段（alias 时经普通别名 Alias）进入可达代码，可达代码里从不写出
// Hook[...]；Fn 只被赋值、与 nil 比较，报 T3。
func hookHolderPatch(alias bool) map[string]string {
	holder := "type Plan struct {\n\tH Hook[func() int64]\n}\n"
	body := "\tvar p Plan\n\tp.H.Fn = func() int64 { return x }\n\tif p.H.Fn != nil {\n"
	if alias {
		holder = "type Alias = Hook[func() int64]\n"
		body = "\tvar a Alias\n\ta.Fn = func() int64 { return x }\n\tif a.Fn != nil {\n"
	}
	return map[string]string{
		"internal/eval/eval.go": `package eval

type Hook[T any] struct {
	Fn T // want T3
}

` + holder + `
// Run 汇总。
func Run(x int64) int64 {
` + body + `		return x
	}
	return 0
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// assertPatch：metric 装进 x 后只经逗号 ok 类型断言的 interface{ M() int } 调用 M，gauge 装进 z 后只经类型 switch 的
// interface{ G() int } 分支调用 G，probe 装进 box 的字段后经接口方法 source.Get 的结果断言调用 P：metric.M、gauge.G、box.Get、
// probe.P 可达，它们读的字段都被读取；other 装进 y，y 从不被断言，other.M 不可达。
var assertPatch = map[string]string{
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

type metric struct{ n int }

func (m metric) M() int { return m.n }

type gauge struct{ n int }

func (g gauge) G() int { return g.n }

type other struct{}

func (other) M() int { return 2 } // want T3

type source interface{ Get() any }

type box struct{ v any }

func (b box) Get() any { return b.v }

type probe struct{ n int }

func (p probe) P() int { return p.n }

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	var x any = metric{n: int(total)}
	var z any = gauge{n: int(total)}
	var y any = other{}
	n := 0
	if m, is := x.(interface{ M() int }); is {
		n += m.M()
	}
	switch v := z.(type) {
	case nil:
		n--
	case interface{ G() int }:
		n += v.G()
	}
	var src source = box{v: probe{n: n}}
	if p, is := src.Get().(interface{ P() int }); is {
		n += p.P()
	}
	if !ok || y == nil || n < 0 {
		os.Exit(1)
	}
}
`,
}
