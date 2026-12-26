package main

import (
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

// canaryFile 是注入模块副本的一个完整源文件；目录不存在时新建。
type canaryFile struct {
	dir    string
	source string
}

// canaryFiles 是自包含最小金丝雀模块的四个源文件：① internal/wire 里一个没人调用的函数、同文件里只写不读的字段（由 cmd/aps-solver 的 init
// 调用探针函数，使写入发生在可达代码中），以及供下游探针使用的枚举与真实协议结构（OccSubjectInputRow 含受控资源字段 ResourceIdx 与非资源字段 SourceIdx，
// WindowInputRow 不含资源字段）；② cmd/aps-solver 的真实 main 与 init；③ internal/project 里的 float64 变量声明；④ 未登记 wireResources 的
// internal 包里未穷举与穷举的 wire 枚举 switch、未穷举的函数内局部枚举 switch、对 wire 资源字段与非资源字段的读取，以及把含与不含资源字段的
// 真实 wire 结构体转换为本包镜像结构。
var canaryFiles = []canaryFile{
	{dir: "internal/wire", source: canaryWireSource},
	{dir: "cmd/aps-solver", source: "package main\n\nimport \"aps/solver_go/internal/wire\"\n\nfunc init() { wire.GatecheckCanaryProbe() }\n\nfunc main() {}\n"},
	{dir: "internal/project", source: "package project\n\nvar _ float64 = 1.0\n"},
	{dir: "internal/gatecheckcanary", source: canaryDownstreamSource},
}

const canaryFileName = "gatecheck_canary.go"

// canaryExpectation 要求静态规则在注入文件的某行报出（want=true）或不报（want=false，证明规则没有把正常代码一并判死）。
type canaryExpectation struct {
	name string
	dir  string
	rule string
	line int
	want bool
}

var canaryProbes = []canaryExpectation{
	{name: "未调用函数触发 T3", dir: "internal/wire", rule: "T3", line: 14, want: true},
	{name: "只写不读字段触发 T4", dir: "internal/wire", rule: "T4", line: 5, want: true},
	{name: "核心包浮点变量触发 T1", dir: "internal/project", rule: "T1", line: 3, want: true},
	{name: "经 init 调用的探针函数判为可达", dir: "internal/wire", rule: "T3", line: 8, want: false},
	{name: "被读取的字段不报 T4", dir: "internal/wire", rule: "T4", line: 4, want: false},
	{name: "漏掉枚举常量的 switch 触发 T5", dir: "internal/gatecheckcanary", rule: "T5", line: 6, want: true},
	{name: "穷举枚举常量的 switch 不报 T5", dir: "internal/gatecheckcanary", rule: "T5", line: 14, want: false},
	{name: "下游读取 wire 资源字段触发 T1", dir: "internal/gatecheckcanary", rule: "T1", line: 23, want: true},
	{name: "下游读取 wire 非资源字段不报 T1", dir: "internal/gatecheckcanary", rule: "T1", line: 25, want: false},
	{name: "含资源字段的 wire 结构体转成本包镜像触发 T1", dir: "internal/gatecheckcanary", rule: "T1", line: 33, want: true},
	{name: "不含资源字段的 wire 结构体转成本包镜像不报 T1", dir: "internal/gatecheckcanary", rule: "T1", line: 40, want: false},
	{name: "漏掉局部枚举常量的 switch 触发 T5", dir: "internal/gatecheckcanary", rule: "T5", line: 48, want: true},
}

const canaryWireSource = `package wire

type gatecheckCanaryRow struct {
	Read    int64
	Written int64
}

func GatecheckCanaryProbe() int64 {
	var r gatecheckCanaryRow
	r.Written = 1
	return r.Read
}

func gatecheckCanaryUnreachable() int64 { return 2 }

type GatecheckCanaryKind uint8

const (
	GatecheckCanaryKindA GatecheckCanaryKind = 0
	GatecheckCanaryKindB GatecheckCanaryKind = 1
)

type OccSubjectInputRow struct {
	SourceIdx   uint32
	IsOperator  bool
	ResourceIdx uint32
}

type WindowInputRow struct {
	StartUs   int64
	EndExclUs int64
}
`

const canaryDownstreamSource = `package gatecheckcanary

import "aps/solver_go/internal/wire"

func partialSwitch(partial wire.GatecheckCanaryKind) int64 {
	switch partial {
	case wire.GatecheckCanaryKindA:
		return 1
	}
	return 2
}

func exhaustiveSwitch(all wire.GatecheckCanaryKind) int64 {
	switch all {
	case wire.GatecheckCanaryKindA:
		return 1
	case wire.GatecheckCanaryKindB:
		return 2
	}
	return 3
}

func resourceOf(r wire.OccSubjectInputRow) uint32 { return r.ResourceIdx }

func sourceOf(r wire.OccSubjectInputRow) uint32 { return r.SourceIdx }

type mirrorSubject struct {
	SourceIdx   uint32
	IsOperator  bool
	ResourceIdx uint32
}

func mirrorOf(r wire.OccSubjectInputRow) mirrorSubject { return mirrorSubject(r) }

type mirrorWindow struct {
	StartUs   int64
	EndExclUs int64
}

func windowOf(w wire.WindowInputRow) mirrorWindow { return mirrorWindow(w) }

func localSwitch(n int64) int64 {
	type phase uint8
	const (
		phaseA phase = 0
		phaseB phase = 1
	)
	switch phase(n) {
	case phaseA:
		return 1
	}
	return 2
}
`

// runCanaryFiles 用自包含最小金丝雀模块跑同一套静态规则（不再复制整棵 solver_go）；类型检查失败、缺少 main 可达根或任一组漏报/误报都让门禁失败。
func runCanaryFiles(files []canaryFile, goBin, goVersion string) ([]diag, error) {
	tmp, err := os.MkdirTemp("", "gatecheck-canary-")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(tmp)
	root, err := physicalPath(tmp)
	if err != nil {
		return nil, err
	}
	goMod := fmt.Sprintf("module %s\n\ngo %s\n", modulePath, strings.TrimPrefix(goVersion, "go"))
	if err := os.WriteFile(filepath.Join(root, "go.mod"), []byte(goMod), 0o644); err != nil {
		return nil, err
	}
	for _, f := range files {
		if err := os.MkdirAll(filepath.Join(root, f.dir), 0o755); err != nil {
			return nil, err
		}
		if err := os.WriteFile(filepath.Join(root, f.dir, canaryFileName), []byte(f.source), 0o644); err != nil {
			return nil, err
		}
	}
	static, err := analyzeStatic(root, goBin, goVersion)
	if err != nil {
		return nil, err
	}
	if !static.typed {
		return []diag{place{file: "cmd/gatecheck/canary.go", line: 1, col: 1}.diag("CANARY",
			"最小金丝雀模块类型检查失败，无法证明静态规则在正常编译下成立",
			"修正金丝雀夹具源码使其在宿主与 windows/amd64 上均通过类型检查", "禁止在类型错误下继续核对金丝雀")}, nil
	}
	if !static.facts.hasMain {
		return []diag{place{file: "cmd/gatecheck/canary.go", line: 1, col: 1}.diag("CANARY",
			"最小金丝雀模块缺少 cmd/aps-solver 的 func main 可达根",
			"在金丝雀 cmd/aps-solver 夹具保留真实 func main 与 init 根", "禁止省略 main 让可达性检查空跑")}, nil
	}
	return canaryMismatches(static.diags), nil
}

// canaryMismatches 按注入副本上的静态诊断 static 逐项核对 canaryProbes：期望报出却没有对应诊断是漏报，期望不报却有诊断是误报，
// 每项不符产出一条 CANARY 诊断。
func canaryMismatches(static []diag) []diag {
	hits := map[string]bool{}
	for _, d := range static {
		hits[fmt.Sprintf("%s|%s|%d", d.rule, d.file, d.line)] = true
	}
	var out []diag
	for _, probe := range canaryProbes {
		file := probe.dir + "/" + canaryFileName
		if hits[fmt.Sprintf("%s|%s|%d", probe.rule, file, probe.line)] == probe.want {
			continue
		}
		verdict := "漏报"
		if !probe.want {
			verdict = "误报"
		}
		out = append(out, place{file: "cmd/gatecheck/canary.go", line: 1, col: 1}.diag("CANARY",
			fmt.Sprintf("金丝雀“%s”%s（%s 于 %s:%d）", probe.name, verdict, probe.rule, file, probe.line),
			"修正 gatecheck 对应规则的实现，让它在注入副本上如实报出", "禁止删减金丝雀或放宽期望"))
	}
	return out
}

// copyModule 把模块源码复制到 dst（跳过点号目录），供变异检查在副本上改写。
func copyModule(src, dst string) error {
	return filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		if d.IsDir() {
			if rel != "." && strings.HasPrefix(d.Name(), ".") {
				return filepath.SkipDir
			}
			return os.MkdirAll(filepath.Join(dst, rel), 0o755)
		}
		if !d.Type().IsRegular() {
			return nil
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		return os.WriteFile(filepath.Join(dst, rel), data, 0o644)
	})
}
