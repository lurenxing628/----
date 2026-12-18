package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"go/ast"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
)

// target 是一次类型检查的目标平台。
type target struct {
	goos, goarch string
}

func (t target) String() string { return t.goos + "/" + t.goarch }

func (t target) env() []string {
	env := []string{"GOOS=" + t.goos, "GOARCH=" + t.goarch}
	if t.goarch == "amd64" {
		env = append(env, "GOAMD64=v1")
	}
	return env
}

var (
	hostTarget    = target{goos: runtime.GOOS, goarch: runtime.GOARCH}
	windowsTarget = target{goos: "windows", goarch: "amd64"}
)

// runtimePatterns 是 aps-solver 及其全部 internal 依赖。
var runtimePatterns = []string{"./cmd/aps-solver", "./internal/..."}

// droppedGoEnv 是不从外层环境继承的变量：go 的构建标志、配置文件与工作区来源、目标平台，以及逻辑工作目录 PWD——go 命令在
// PWD 指向它的当前目录时按 PWD 报告路径，去掉后 go list 报出的目录是物理路径，与 loadProgram 的模块根同一口径。
var droppedGoEnv = []string{"GOFLAGS=", "GOENV=", "GOWORK=", "GOOS=", "GOARCH=", "GOARM=", "GOAMD64=", "GO386=", "PWD="}

// goCommand 组装一条 go 子命令：继承当前环境但去掉 droppedGoEnv，固定本地工具链、纯 Go 构建、
// 不读 go env 配置文件与 go.work，目标平台只由 extraEnv 给出（为空即宿主平台）。
func goCommand(dir, goBin string, extraEnv []string, args ...string) *exec.Cmd {
	cmd := exec.Command(goBin, args...)
	cmd.Dir = dir
	var env []string
	for _, kv := range os.Environ() {
		if !hasAnyPrefix(kv, droppedGoEnv) {
			env = append(env, kv)
		}
	}
	cmd.Env = append(append(env, "GOTOOLCHAIN=local", "CGO_ENABLED=0", "GOENV=off", "GOWORK=off"), extraEnv...)
	return cmd
}

func hasAnyPrefix(s string, prefixes []string) bool {
	for _, prefix := range prefixes {
		if strings.HasPrefix(s, prefix) {
			return true
		}
	}
	return false
}

type listedPackage struct {
	ImportPath string
	Dir        string
	Export     string
	GoFiles    []string
	Imports    []string
	Error      *struct{ Err string }
}

// listPackages 用 go list 取得目标平台下的源文件清单与标准库导出数据（-e：包自身出错也照常列出）。
func listPackages(dir, goBin string, t target) (map[string]*listedPackage, error) {
	args := append([]string{"list", "-e", "-export", "-deps",
		"-json=ImportPath,Dir,Export,GoFiles,Imports,Error"}, runtimePatterns...)
	cmd := goCommand(dir, goBin, t.env(), args...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("go list（%s）失败：%v\n%s", t, err, stderr.String())
	}
	listed := map[string]*listedPackage{}
	dec := json.NewDecoder(&stdout)
	for dec.More() {
		var p listedPackage
		if err := dec.Decode(&p); err != nil {
			return nil, fmt.Errorf("解析 go list 输出失败：%w", err)
		}
		listed[p.ImportPath] = &p
	}
	return listed, nil
}

// pkg 是一个运行时包在某个目标平台下的生产源码与类型信息。
type pkg struct {
	path  string
	rel   string
	files []*ast.File
	types *types.Package
	info  *types.Info
}

// program 是一个目标平台下全部运行时包的类型检查结果，依赖在前。
type program struct {
	dir    string
	fset   *token.FileSet
	target target
	pkgs   []*pkg
	errs   []diag
}

func (p *program) place(pos token.Pos) place { return placeOf(p.fset, p.dir, pos) }

// loadProgram 从源码类型检查模块根 dir（物理路径，见 physicalPath）下的全部运行时包；标准库走 go list 给出的导出数据。go list 不继承
// PWD，按物理工作目录报出的包目录与 dir 同一口径。
func loadProgram(dir, goBin, goVersion string, t target) (*program, error) {
	listed, err := listPackages(dir, goBin, t)
	if err != nil {
		return nil, err
	}
	prog := &program{dir: dir, fset: token.NewFileSet(), target: t}
	lookup := func(path string) (io.ReadCloser, error) {
		lp := listed[path]
		if lp == nil || lp.Export == "" {
			return nil, fmt.Errorf("缺少 %s 的导出数据", path)
		}
		return os.Open(lp.Export)
	}
	imp := &moduleImporter{std: importer.ForCompiler(prog.fset, "gc", lookup), module: map[string]*types.Package{}}
	conf := types.Config{
		Importer:  imp,
		GoVersion: goVersion,
		Sizes:     types.SizesFor("gc", t.goarch),
	}
	for _, lp := range moduleOrder(listed) {
		rel := strings.TrimPrefix(lp.ImportPath, modulePath+"/")
		at := place{file: rel, line: 1, col: 1}
		if lp.Error != nil {
			prog.errs = append(prog.errs, at.diag("T1",
				fmt.Sprintf("go list（%s）报告包 %s 不可构建：%s", t, rel, strings.TrimSpace(lp.Error.Err)),
				"修正该包的源文件使其在该平台可构建", "禁止用构建标签把该包排除出目标平台"))
			continue
		}
		p := &pkg{path: lp.ImportPath, rel: rel, info: newInfo()}
		for _, name := range lp.GoFiles {
			f, err := parser.ParseFile(prog.fset, filepath.Join(lp.Dir, name), nil, parser.ParseComments|parser.SkipObjectResolution)
			if err != nil {
				return nil, err
			}
			p.files = append(p.files, f)
		}
		// 类型错误全部经 Error 回调逐条记录；Check 的返回值只是其中第一条。
		conf.Error = func(err error) {
			where, msg := at, err.Error()
			var te types.Error
			if errors.As(err, &te) {
				where, msg = prog.place(te.Pos), te.Msg
			}
			prog.errs = append(prog.errs, where.diag("T1",
				fmt.Sprintf("类型检查（%s）失败：%s", t, msg),
				"修正该编译错误", "禁止用构建标签或桩文件让出错代码在某个平台消失"))
		}
		p.types, _ = conf.Check(lp.ImportPath, prog.fset, p.files, p.info)
		imp.module[lp.ImportPath] = p.types
		prog.pkgs = append(prog.pkgs, p)
	}
	return prog, nil
}

// physicalPath 是 path 的绝对物理路径（解析全部符号链接，macOS 的 /var 实为 /private/var）。模块根在进入门禁处各解析一次：checkModule
// 的工作目录与金丝雀新建的副本。
func physicalPath(path string) (string, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	return filepath.EvalSymlinks(abs)
}

func newInfo() *types.Info {
	return &types.Info{
		Types:      map[ast.Expr]types.TypeAndValue{},
		Defs:       map[*ast.Ident]types.Object{},
		Uses:       map[*ast.Ident]types.Object{},
		Implicits:  map[ast.Node]types.Object{},
		Selections: map[*ast.SelectorExpr]*types.Selection{},
		Instances:  map[*ast.Ident]types.Instance{},
	}
}

// moduleOrder 返回本模块的包，依赖在前；同层按导入路径排序，保证结果确定。
func moduleOrder(listed map[string]*listedPackage) []*listedPackage {
	var order []*listedPackage
	done := map[string]bool{}
	var visit func(path string)
	visit = func(path string) {
		lp := listed[path]
		if lp == nil || done[path] || !inModule(path) {
			return
		}
		done[path] = true
		imports := append([]string(nil), lp.Imports...)
		sort.Strings(imports)
		for _, imp := range imports {
			visit(imp)
		}
		order = append(order, lp)
	}
	for _, path := range sortedKeys(listed) {
		visit(path)
	}
	return order
}

// moduleImporter 让模块内导入拿到本次从源码检查出的同一个 *types.Package，标准库交给导出数据。
type moduleImporter struct {
	std    types.Importer
	module map[string]*types.Package
}

func (m *moduleImporter) Import(path string) (*types.Package, error) {
	if p, ok := m.module[path]; ok {
		return p, nil
	}
	return m.std.Import(path)
}
