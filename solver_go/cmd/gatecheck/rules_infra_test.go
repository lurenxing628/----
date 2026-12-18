package main

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

// TestCheckModuleFollowsSymlinkedModuleRoot：模块根本身是符号链接时，门禁入口先解析出物理路径：分层与注释遍历照样进入模块（屏蔽
// 标记报 C1），金丝雀副本照样复制到整个模块并全部符合期望，链接与静态规则在干净夹具上 0 报错。
func TestCheckModuleFollowsSymlinkedModuleRoot(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows 上创建符号链接需要额外权限")
	}
	patch := map[string]string{"internal/project/note.go": "package project\n\n// TODO 补齐区间校验 // want C1\n"}
	module := writeModule(t, cleanFixture, patch)
	alias := filepath.Join(t.TempDir(), "alias")
	if err := os.Symlink(module, alias); err != nil {
		t.Fatal(err)
	}
	var log bytes.Buffer
	ds, err := checkModule(alias, goBinary(t), false, &log)
	if err != nil {
		t.Fatalf("经符号链接的模块根应照常执行门禁：%v\n%s", err, log.String())
	}
	want := wantedHits(t, patch)
	if len(want) != 1 {
		t.Fatalf("夹具应恰好标一处 C1，得到 %v", sortedSet(want))
	}
	if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n%s", strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), log.String())
	}
	canary := fmt.Sprintf("[gatecheck] 金丝雀：注入 %d 个文件、核对 %d 项期望，不符 0 项", len(canaryFiles), len(canaryProbes))
	if len(canaryProbes) == 0 || !strings.Contains(log.String(), canary) {
		t.Fatalf("金丝雀应全部符合期望（%s）：\n%s", canary, log.String())
	}
}

// initPatch：internal/project 的两个文件共声明 4 个 func init()，编译器按文件顺序与声明顺序编为 init.0～init.3；其中 init.1 与
// init.2 的函数体为空，链接结果里没有它们的符号，L3 恰好在这两处报出；有函数体的 init.0 与 init.3 以精确序号存活，不报。
var initPatch = map[string]string{
	"internal/project/init_a.go": `package project

var ready int64

func init() { ready++ }

func init() {} // want L3
`,
	"internal/project/init_b.go": `package project

func init() {} // want L3

func init() { ready += 2 }

// Ready 报告初始化次数。
func Ready() int64 { return ready }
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
	if !ok || total < project.Ready() {
		os.Exit(1)
	}
}
`,
}

func TestLinkReportsEachEmptyInitByExactOrdinal(t *testing.T) {
	dir := writeModule(t, cleanFixture, initPatch)
	ds, static := staticDiags(t, dir)
	if len(ds) != 0 {
		t.Fatalf("init 是可达性的根，静态规则不应报：%v", ds)
	}
	symbols := map[string]bool{}
	for _, fn := range static.facts.funcs {
		symbols[fn.symbol] = true
	}
	for i := range 4 {
		if symbol := fmt.Sprintf("%s/internal/project.init.%d", modulePath, i); !symbols[symbol] {
			t.Fatalf("静态事实里缺少链接符号 %s：%v", symbol, sortedSet(symbols))
		}
	}
	link, _, err := checkLinkAndABI(dir, goBinary(t), static)
	if err != nil {
		t.Fatal(err)
	}
	got, want := hitSet(link), wantedHits(t, initPatch)
	if len(want) != 2 || strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("L3 命中 = %v，期望 %v；原文 %v", sortedSet(got), sortedSet(want), link)
	}
	for _, d := range link {
		if !strings.Contains(d.fact, "链接器未保留符号 "+modulePath+"/internal/project.init.") {
			t.Fatalf("L3 应写出被裁掉的 init 的精确符号：%s", d)
		}
	}
}

// platformInitPatch：init_windows.go 与 init_darwin.go 只在各自平台参与编号，两个平台的 init_z.go 序号不同（windows 是 init.2，
// darwin 是 init.3）；init 全部非空，按目标平台 windows 的编号核对时 L3 一条不报。
var platformInitPatch = map[string]string{
	"internal/project/init_a.go": `package project

var ready int64

func init() { ready++ }

// Ready 报告初始化次数。
func Ready() int64 { return ready }
`,
	"internal/project/init_windows.go": `package project

func init() { ready += 2 }
`,
	"internal/project/init_darwin.go": `package project

func init() { ready += 3 }

func init() { ready += 4 }
`,
	"internal/project/init_z.go": `package project

func init() { ready += 5 }
`,
	"cmd/aps-solver/main.go": initPatch["cmd/aps-solver/main.go"],
}

func TestLinkNumbersInitsOnTheWindowsTarget(t *testing.T) {
	dir := writeModule(t, cleanFixture, platformInitPatch)
	ds, static := staticDiags(t, dir)
	if len(ds) != 0 {
		t.Fatalf("init 是可达性的根，静态规则不应报：%v", ds)
	}
	prefix := modulePath + "/internal/project.init."
	symbols := map[string]bool{}
	for _, fn := range static.facts.funcs {
		if strings.HasPrefix(fn.symbol, prefix) {
			symbols[fn.symbol] = true
		}
	}
	want := []string{prefix + "0", prefix + "1", prefix + "2"}
	if got := sortedSet(symbols); strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("init 链接符号 = %v，期望按 windows 编号 %v", got, want)
	}
	link, _, err := checkLinkAndABI(dir, goBinary(t), static)
	if err != nil {
		t.Fatal(err)
	}
	if len(link) != 0 {
		t.Fatalf("windows 目标平台的 init 全部非空，L3 不应报：%v", link)
	}
}

// unicodeRefPatch：不变量注释引用同包真实存在的 [Test区间] 不报 C3；引用不存在的 [Test不存在] 照报 C3。
var unicodeRefPatch = map[string]string{
	"internal/project/span.go": `package project

// 不变量：区间左端不大于右端，见 [Test区间]。
func clampSpan(lo, hi int64) int64 {
	if hi < lo {
		return 0
	}
	return hi - lo
}

// 不变量：长度非负，见 [Test不存在]。 // want C3
func spanLen(lo, hi int64) int64 { return clampSpan(lo, hi) }
`,
	"internal/project/span_test.go": `package project

import "testing"

func Test区间(t *testing.T) {
	if clampSpan(3, 1) != 0 || spanLen(1, 3) != 2 {
		t.Fatal("区间")
	}
}
`,
}

func TestInvariantCommentsResolveUnicodeTestNames(t *testing.T) {
	dir := writeModule(t, cleanFixture, unicodeRefPatch)
	files, err := goFilesByDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	ds, err := checkComments(dir, files)
	if err != nil {
		t.Fatal(err)
	}
	got, want := hitSet(ds), wantedHits(t, unicodeRefPatch)
	if len(want) != 1 || strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("C3 命中 = %v，期望 %v；原文 %v", sortedSet(got), sortedSet(want), ds)
	}
	if len(ds) != 1 || !strings.Contains(ds[0].fact, "[Test不存在]") {
		t.Fatalf("C3 应写出引用的 Unicode 测试名：%v", ds)
	}
}

// TestRunPackageTestsReturnsErrorWhenGoCannotStart：编译测试的 go 命令根本没能启动时返回 error 中止门禁，不当成测试编译失败或没有
// 测试文件。
func TestRunPackageTestsReturnsErrorWhenGoCannotStart(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "no-such-go")
	if _, result, _, err := runPackageTests(t.TempDir(), missing, "internal/project", time.Minute); err == nil {
		t.Fatalf("go 命令无法启动时应返回 error，得到结果 %d", result)
	}
}
