package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"go/ast"
	"go/token"
	"go/types"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"runtime"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"
)

// 抽样上限与有效变异下限按领域包各自计算。
const (
	maxMutants           = 25
	minEffectiveMutants  = 8
	maxMutationWorkers   = 8
	mutantTimeoutFloor   = 5 * time.Second
	mutantTimeoutCap     = 15 * time.Second
	mutantTimeoutPerBase = 5
)

// mutationSwaps 是单点变异的算子对：比较的边界与方向、等与不等、加与减。
var mutationSwaps = map[token.Token]token.Token{
	token.LSS: token.LEQ, token.LEQ: token.LSS, token.GTR: token.GEQ, token.GEQ: token.GTR,
	token.EQL: token.NEQ, token.NEQ: token.EQL, token.ADD: token.SUB, token.SUB: token.ADD,
}

// mutationPoint 是一处可变异的运算符；at 是它的模块根相对位置，offset 是运算符在源文件里的字节偏移。
type mutationPoint struct {
	at     place
	offset int
	from   string
	to     string
}

// testRun 是一次编译并运行某个领域包测试的结果；对变异体而言通过即存活、失败即击杀。
type testRun int

const (
	testsPassed testRun = iota
	testsFailed
	testsDidNotBuild
	// testsAbsent：包没有测试文件，go test -c 成功但不产出二进制。
	testsAbsent
)

// mutationSuite 是一个领域包的变异核验：候选点、等距抽样、未变异基线与各变异体的结果（下标与 sample 对齐）。
type mutationSuite struct {
	rel      string
	points   []mutationPoint
	sample   []mutationPoint
	baseline time.Duration
	baseRun  testRun
	baseLog  string
	outcomes []testRun
}

// runMutation 对每个领域包（按包路径排序）非测试代码的二元运算逐点变异：各包独立收集与等距抽样、独立预跑基线，
// 每个变异体在独立模块副本里编译并运行所在包的测试，存活即测试漏检。副本在全部包之间复用，结果与并发调度无关。
func runMutation(dir, goBin string, static *staticResult) ([]diag, string, error) {
	started := time.Now()
	root := place{file: "internal", line: 1, col: 1}
	if !static.typed {
		return []diag{root.diag("MUTATE", "类型检查未通过，无法定位变异点",
			"先修正 T1 报出的编译错误", "禁止在类型错误下跳过变异核验")}, "[gatecheck] 变异：未执行", nil
	}
	var suites []*mutationSuite
	sampled := 0
	for _, p := range domainPackages(static.host.prog) {
		points := static.host.mutationPoints(p)
		s := &mutationSuite{rel: p.rel, points: points, sample: samplePoints(points)}
		suites = append(suites, s)
		sampled += len(s.sample)
	}
	if len(suites) == 0 {
		return []diag{root.diag("MUTATE", "没有领域包（internal 下除 internal/wire 外的包）可做变异核验",
			"核心算法放进 internal 下的领域包并配齐测试", "禁止把算法挪进 internal/wire 或 cmd 逃避变异核验")}, "[gatecheck] 变异：无领域包", nil
	}
	workers := min(runtime.NumCPU(), maxMutationWorkers, max(sampled, len(suites)))
	copies := make([]string, workers)
	for i := range copies {
		tmp, err := os.MkdirTemp("", "gatecheck-mutant-")
		if err != nil {
			return nil, "", err
		}
		defer os.RemoveAll(tmp)
		if err := copyModule(dir, tmp); err != nil {
			return nil, "", err
		}
		copies[i] = tmp
	}
	baseErrs := make([]error, len(suites))
	inCopies(copies, len(suites), func(copyDir string, i int) {
		s := suites[i]
		s.baseline, s.baseRun, s.baseLog, baseErrs[i] = runPackageTests(copyDir, goBin, s.rel, time.Hour)
	})
	if err := errors.Join(baseErrs...); err != nil {
		return nil, "", err
	}
	type mutant struct {
		suite *mutationSuite
		index int
	}
	var mutants []mutant
	for _, s := range suites {
		if s.baseRun != testsPassed {
			continue
		}
		s.outcomes = make([]testRun, len(s.sample))
		for i := range s.sample {
			mutants = append(mutants, mutant{suite: s, index: i})
		}
	}
	mutantErrs := make([]error, len(mutants))
	inCopies(copies, len(mutants), func(copyDir string, i int) {
		m := mutants[i]
		timeout := mutantTimeout(m.suite.baseline)
		m.suite.outcomes[m.index], mutantErrs[i] = runMutant(copyDir, goBin, m.suite.rel, m.suite.sample[m.index], timeout)
	})
	if err := errors.Join(mutantErrs...); err != nil {
		return nil, "", err
	}
	var out []diag
	lines := []string{fmt.Sprintf("[gatecheck] 变异：领域包 %d 个，抽样共 %d 个，并发 %d，耗时 %.1fs",
		len(suites), sampled, workers, time.Since(started).Seconds())}
	for _, s := range suites {
		ds, line := s.verdict()
		out = append(out, ds...)
		lines = append(lines, line)
	}
	return out, strings.Join(lines, "\n"), nil
}

// verdict 判定一个领域包并给出它的摘要行：没有测试文件或基线不通过直接报错；否则逐个报存活变异体，
// 有效变异（击杀 + 存活，编译失败不计）少于下限也报错。
func (s *mutationSuite) verdict() ([]diag, string) {
	at := place{file: s.rel, line: 1, col: 1}
	head := fmt.Sprintf("  %s：候选 %d 个，抽样 %d 个", s.rel, len(s.points), len(s.sample))
	switch s.baseRun {
	case testsAbsent:
		return []diag{at.diag("MUTATE", "领域包 "+s.rel+" 没有测试文件，变异体无从击杀",
			"为它补 Expect 黄金表或属性测试，让每条核心谓词的两侧都被命中",
			"禁止把包挪出 internal 或并进 internal/wire 逃避变异核验")}, head + "，没有测试文件"
	case testsFailed, testsDidNotBuild:
		return []diag{at.diag("MUTATE", "未变异的 "+s.rel+" 测试本身不通过：\n"+tail(s.baseLog, 30),
			"先让 go test ./"+s.rel+" 通过", "禁止在测试失败时把变异结果算作击杀")}, head + "，基线失败"
	}
	var out []diag
	var notes []string
	killed, survived, compileFailed := 0, 0, 0
	for i, p := range s.sample {
		switch s.outcomes[i] {
		case testsFailed:
			killed++
		case testsPassed:
			survived++
			out = append(out, p.at.diag("MUTATE",
				fmt.Sprintf("%s 把 `%s` 改成 `%s` 后 go test ./%s 仍全绿：变异存活，测试存在假绿漏检", p.at, p.from, p.to, s.rel),
				"补一条能区分该边界的测试（Expect 黄金表或属性测试命中这条谓词的两侧）",
				"禁止删掉被测谓词、把运算挪出本包，也禁止写只断言不崩溃的空测试"))
		case testsDidNotBuild:
			compileFailed++
			notes = append(notes, fmt.Sprintf("    编译失败不计入：%s `%s`→`%s`", p.at, p.from, p.to))
		}
	}
	effective := killed + survived
	if effective < minEffectiveMutants {
		out = append(out, at.diag("MUTATE",
			fmt.Sprintf("%s 的有效变异数 %d 少于 %d，变异核验近乎空跑", s.rel, effective, minEffectiveMutants),
			"让核心谓词与算术留在 "+s.rel+" 并保持可编译的变异点", "禁止调低下限或缩小变异范围"))
	}
	line := head + fmt.Sprintf("，有效 %d 个（编译失败 %d 个），击杀 %d 个，存活 %d 个", effective, compileFailed, killed, survived)
	if len(notes) > 0 {
		line += "\n" + strings.Join(notes, "\n")
	}
	return out, line
}

// domainPackages 是宿主平台程序里的全部领域包，按包路径排序（程序本身按依赖在前排列）。
func domainPackages(prog *program) []*pkg {
	var out []*pkg
	for _, p := range prog.pkgs {
		if isDomain(p.rel) {
			out = append(out, p)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].rel < out[j].rel })
	return out
}

// mutationPoints 收集领域包 p 非测试代码里可变异的二元运算，按 文件、偏移 排序：经声明单元遍历，每个语法位置恰好一次（泛型函数
// 的多个实例共用同一处运算）；跳过常量表达式与非数值的加减（numeric）。
func (ps *pass) mutationPoints(p *pkg) []mutationPoint {
	var points []mutationPoint
	for _, u := range ps.units {
		if u.pkg != p {
			continue
		}
		ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
			be, ok := n.(*ast.BinaryExpr)
			if !ok {
				return true
			}
			to, ok := mutationSwaps[be.Op]
			if !ok || p.info.Types[be].Value != nil {
				return true
			}
			if (be.Op == token.ADD || be.Op == token.SUB) && !ps.numeric(p.info.TypeOf(be)) {
				return true
			}
			points = append(points, mutationPoint{
				at: ps.prog.place(be.OpPos), offset: ps.prog.fset.PositionFor(be.OpPos, false).Offset,
				from: be.Op.String(), to: to.String(),
			})
			return true
		})
	}
	sort.Slice(points, func(i, j int) bool {
		if points[i].at.file != points[j].at.file {
			return points[i].at.file < points[j].at.file
		}
		return points[i].offset < points[j].offset
	})
	return points
}

// numeric 判断 t 只取数值：基本数值类型，或类型集非空且每一项都是数值的类型参数（~string、~string | ~int 上的加法换成减法
// 不能编译）。
func (ps *pass) numeric(t types.Type) bool {
	if tp, ok := types.Unalias(t).(*types.TypeParam); ok {
		terms := ps.termsOf(tp).terms
		return len(terms) > 0 && !slices.ContainsFunc(terms, func(term *types.Term) bool { return !ps.numeric(term.Type()) })
	}
	basic, ok := t.Underlying().(*types.Basic)
	return ok && basic.Info()&types.IsNumeric != 0
}

func samplePoints(points []mutationPoint) []mutationPoint {
	if len(points) <= maxMutants {
		return points
	}
	sample := make([]mutationPoint, maxMutants)
	for i := range sample {
		sample[i] = points[i*len(points)/maxMutants]
	}
	return sample
}

// inCopies 为每个模块副本开一个工人，依次领取 0..n-1 号任务；同一副本同一时刻只执行一个任务。
func inCopies(copies []string, n int, job func(copyDir string, i int)) {
	jobs := make(chan int)
	var wg sync.WaitGroup
	for _, copyDir := range copies {
		wg.Go(func() {
			for i := range jobs {
				job(copyDir, i)
			}
		})
	}
	for i := range n {
		jobs <- i
	}
	close(jobs)
	wg.Wait()
}

// runMutant 在副本里施加一处变异、编译并运行所在领域包 rel 的测试，再还原文件。
func runMutant(copyDir, goBin, rel string, p mutationPoint, timeout time.Duration) (testRun, error) {
	file := filepath.Join(copyDir, filepath.FromSlash(p.at.file))
	original, err := os.ReadFile(file)
	if err != nil {
		return 0, err
	}
	if string(original[p.offset:p.offset+len(p.from)]) != p.from {
		return 0, fmt.Errorf("变异点 %s 处不是运算符 %s", p.at, p.from)
	}
	mutated := append(append(append([]byte(nil), original[:p.offset]...), p.to...), original[p.offset+len(p.from):]...)
	if err := os.WriteFile(file, mutated, 0o644); err != nil {
		return 0, err
	}
	_, result, _, runErr := runPackageTests(copyDir, goBin, rel, timeout)
	if err := os.WriteFile(file, original, 0o644); err != nil {
		return 0, err
	}
	return result, runErr
}

// runPackageTests 先 go test -c 把领域包 rel 的测试编译成 <包名>.test，再在包目录运行它。返回运行耗时、结果与合并输出。编译命令
// 以非 0 退出是测试编译失败，成功却没产出二进制是包没有测试文件；go 命令没能启动或读不了产物返回 error 中止门禁。
func runPackageTests(copyDir, goBin, rel string, timeout time.Duration) (time.Duration, testRun, string, error) {
	bin := filepath.Join(copyDir, path.Base(rel)+".test")
	if runtime.GOOS == "windows" {
		bin += ".exe"
	}
	var output bytes.Buffer
	// 已按副本并行，单次编译只占一个 Go 执行线程，测试程序仍按原环境运行。临时程序省去 DWARF 调试数据。
	build := goCommand(copyDir, goBin, []string{"GOMAXPROCS=1"}, "test", "-c", "-trimpath", "-ldflags=-w", "-o", bin, "./"+rel)
	build.Stdout, build.Stderr = &output, &output
	var exit *exec.ExitError
	switch err := build.Run(); {
	case errors.As(err, &exit):
		return 0, testsDidNotBuild, output.String(), nil
	case err != nil:
		return 0, 0, "", fmt.Errorf("编译领域包 %s 的测试失败：%w", rel, err)
	}
	switch _, err := os.Stat(bin); {
	case errors.Is(err, fs.ErrNotExist):
		return 0, testsAbsent, output.String(), nil
	case err != nil:
		return 0, 0, "", fmt.Errorf("读取领域包 %s 的测试二进制失败：%w", rel, err)
	}
	defer os.Remove(bin)
	elapsed, result, err := runTestBinary(bin, filepath.Join(copyDir, filepath.FromSlash(rel)), timeout, &output)
	return elapsed, result, output.String(), err
}

func mutantTimeout(baseline time.Duration) time.Duration {
	return max(min(baseline*mutantTimeoutPerBase+mutantTimeoutFloor, mutantTimeoutCap), baseline*2+mutantTimeoutFloor)
}

// runTestBinary 在 dir 里运行测试二进制：进程启动后以非 0 退出或超时算测试失败；
// 进程没能启动（文件不可执行、目录不存在等）返回 error 中止门禁，不能当成变异被击杀。
func runTestBinary(bin, dir string, timeout time.Duration, output io.Writer) (time.Duration, testRun, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout+5*time.Second)
	defer cancel()
	test := exec.CommandContext(ctx, bin, "-test.count=1", "-test.failfast", "-test.timeout="+timeout.String())
	test.Dir = dir
	test.Stdout, test.Stderr = output, output
	started := time.Now()
	err := test.Run()
	elapsed := time.Since(started)
	var exit *exec.ExitError
	switch {
	case err == nil:
		return elapsed, testsPassed, nil
	case ctx.Err() != nil || errors.As(err, &exit):
		return elapsed, testsFailed, nil
	}
	return 0, 0, fmt.Errorf("运行测试二进制 %s 失败：%w", bin, err)
}

// copyModule 仅复制变异检查所需的模块定义与 internal 子树（go.mod、可选 go.sum 与 internal/），避免带入 cmd 与根部本机产物。
func copyModule(src, dst string) error {
	if err := copyFile(filepath.Join(src, "go.mod"), filepath.Join(dst, "go.mod")); err != nil {
		return err
	}
	if err := copyFile(filepath.Join(src, "go.sum"), filepath.Join(dst, "go.sum")); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	internalSrc := filepath.Join(src, "internal")
	internalDst := filepath.Join(dst, "internal")
	return filepath.WalkDir(internalSrc, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(internalSrc, p)
		if err != nil {
			return err
		}
		target := filepath.Join(internalDst, rel)
		if d.IsDir() {
			if rel != "." && strings.HasPrefix(d.Name(), ".") {
				return filepath.SkipDir
			}
			return os.MkdirAll(target, 0o755)
		}
		if !d.Type().IsRegular() {
			return nil
		}
		return copyFile(p, target)
	})
}

func copyFile(src, dst string) error {
	data, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	return os.WriteFile(dst, data, 0o644)
}
