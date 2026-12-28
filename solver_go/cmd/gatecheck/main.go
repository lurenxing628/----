// Command gatecheck 是 solver_go 的零基线门禁，在 solver_go 目录运行：
//
//	go run ./cmd/gatecheck [-mutate] -go <go 可执行文件>
//	go run ./cmd/gatecheck -check-pe <exe 路径>
//
// -go 模式依次执行：go.mod 与包分层登记、注释纪律（C1～C3）、宿主平台与 windows/amd64 两次类型检查上的
// 静态规则（T1～T5）、windows/amd64 链接依赖图核对（L1～L3）与 PE 头/导入表（ABI）、金丝雀自检，
// 以及 -mutate 时全部领域包（internal 下除 internal/wire 外）的单点变异；-check-pe 模式只对指定
// Windows PE 产物执行 Win7 x64 ABI（PE 头与导入表）核对，与 -go、-mutate 互斥。全部通过退出 0，
// 否则逐条打印处方式报错并退出 1；参数或环境不可用退出 2。Go 可执行文件只由调用方传入；子进程不继承
// 外层的 GOFLAGS、GOENV、GOWORK 与目标平台变量，统一 GOTOOLCHAIN=local、CGO_ENABLED=0、
// GOENV=off、GOWORK=off，目标平台只由各检查显式给出。
package main

import (
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"
)

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet("gatecheck", flag.ContinueOnError)
	flags.SetOutput(stderr)
	goBin := flags.String("go", "", "Go 工具链可执行文件路径（与 -check-pe 互斥）")
	mutate := flags.Bool("mutate", false, "对全部领域包逐包做单点变异并要求全部被测试击杀（仅与 -go 同用）")
	checkPEPath := flags.String("check-pe", "", "只核对指定 Windows PE 可执行文件的 Win7 x64 ABI（与 -go、-mutate 互斥）")
	if err := flags.Parse(args); err != nil {
		return 2
	}
	hasPE := *checkPEPath != ""
	hasGo := *goBin != ""
	if hasPE == hasGo || (hasPE && *mutate) || flags.NArg() != 0 {
		fmt.Fprintln(stderr, "用法：go run ./cmd/gatecheck [-mutate] -go <go 可执行文件>")
		fmt.Fprintln(stderr, "  或：go run ./cmd/gatecheck -check-pe <exe 路径>")
		return 2
	}
	var report []diag
	if hasPE {
		diags, summary, err := checkPE(*checkPEPath)
		if err != nil {
			fmt.Fprintln(stderr, "[gatecheck] 无法核对 PE：", err)
			return 2
		}
		if len(diags) == 0 {
			fmt.Fprintln(stdout, summary)
		}
		report = sortDiags(diags)
	} else {
		dir, err := os.Getwd()
		if err != nil {
			fmt.Fprintln(stderr, "[gatecheck] 读取工作目录失败：", err)
			return 2
		}
		report, err = checkModule(dir, *goBin, *mutate, stdout)
		if err != nil {
			fmt.Fprintln(stderr, "[gatecheck] 无法执行：", err)
			return 2
		}
	}
	for _, d := range report {
		fmt.Fprintln(stdout, d.String())
	}
	if len(report) > 0 {
		fmt.Fprintf(stdout, "[gatecheck] 失败：%d 条\n", len(report))
		return 1
	}
	fmt.Fprintln(stdout, "[gatecheck] 通过")
	return 0
}

// checkModule 跑完整门禁并返回排序去重后的全部报错；error 只表示门禁本身无法执行（go.mod 缺失、go 命令不可用）。模块根先解析成
// 物理路径（physicalPath）再交给全部步骤：模块根本身或它的祖先是符号链接时，遍历照样进入模块、报错位置照样相对模块根。goBin
// 含路径分隔符（如相对路径 ../sdk/go）时先按当前工作目录解析成绝对路径：go 子进程在模块根或金丝雀、变异的临时副本里启动，
// 相对路径会改按子进程的工作目录解析；不含分隔符的命令名照常由 exec 在 PATH 里查找。分层登记与注释纪律共用同一次目录遍历。
func checkModule(dir, goBin string, mutate bool, log io.Writer) ([]diag, error) {
	started := time.Now()
	if filepath.Base(goBin) != goBin {
		abs, err := filepath.Abs(goBin)
		if err != nil {
			return nil, err
		}
		goBin = abs
	}
	dir, err := physicalPath(dir)
	if err != nil {
		return nil, err
	}
	mod, err := readGoMod(dir)
	if err != nil {
		return nil, err
	}
	var all []diag
	all = append(all, mod.diags...)
	files, err := goFilesByDir(dir)
	if err != nil {
		return nil, err
	}
	all = append(all, checkPackageLayout(dir, files)...)
	comments, err := checkComments(dir, files)
	if err != nil {
		return nil, err
	}
	all = append(all, comments...)

	static, err := analyzeStatic(dir, goBin, mod.goVersion)
	if err != nil {
		return nil, err
	}
	all = append(all, static.diags...)
	fmt.Fprintf(log, "[gatecheck] 静态规则：%d 个目标平台，运行时函数 %d 个（可达 %d），struct 字段 %d 个\n",
		len(static.targets), len(static.facts.funcs), len(static.facts.reached), len(static.facts.fields))

	linkDiags, linkSummary, err := checkLinkAndABI(dir, goBin, static)
	if err != nil {
		return nil, err
	}
	all = append(all, linkDiags...)
	fmt.Fprintln(log, linkSummary)

	canaryDiags, err := runCanaryFiles(canaryFiles, goBin, mod.goVersion)
	if err != nil {
		return nil, err
	}
	all = append(all, canaryDiags...)
	fmt.Fprintf(log, "[gatecheck] 金丝雀：注入 %d 个文件、核对 %d 项期望，不符 %d 项\n", len(canaryFiles), len(canaryProbes), len(canaryDiags))

	if mutate {
		mutDiags, mutSummary, err := runMutation(dir, goBin, static)
		if err != nil {
			return nil, err
		}
		all = append(all, mutDiags...)
		fmt.Fprintln(log, mutSummary)
	}
	fmt.Fprintf(log, "[gatecheck] 总耗时 %.1fs\n", time.Since(started).Seconds())
	return sortDiags(all), nil
}
