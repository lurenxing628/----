package main

import (
	"bytes"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"
)

// mutationShell 是变异夹具里不含领域代码的外壳：空入口，以及带一处可变异比较、却不在变异范围内的协议层。
var mutationShell = map[string]string{
	"cmd/aps-solver/main.go": "package main\n\nfunc main() {}\n",
	"internal/wire/wire.go":  "package wire\n\nfunc Less(a, b int64) bool { return a < b }\n",
}

// boundaryOps 是领域包 internal/<name> 的 8 个可变异点，测试全部打在边界上；常量表达式 width 不算候选。
// weak 时再加一个只用远离边界的值测的 `>=`，它的变异必然存活。
func boundaryOps(name string, weak bool) map[string]string {
	src := "package " + name + `

func Less(a, b int64) bool    { return a < b }
func AtMost(a, b int64) bool  { return a <= b }
func Greater(a, b int64) bool { return a > b }
func AtLeast(a, b int64) bool { return a >= b }
func Same(a, b int64) bool    { return a == b }
func Differ(a, b int64) bool  { return a != b }
func Add(a, b int64) int64    { return a + b }
func Sub(a, b int64) int64    { return a - b }

const width = 4 + 4
`
	test := "package " + name + `

import "testing"

func TestBoundaries(t *testing.T) {
	if Less(1, 1) || !AtMost(1, 1) || Greater(1, 1) || !AtLeast(1, 1) {
		t.Fatal("等值边界")
	}
	if !Same(2, 2) || Differ(2, 2) || Add(2, 3) != 5 || Sub(2, 3) != -1 || width != 8 {
		t.Fatal("相等与加减")
	}
}
`
	if weak {
		src += "\nfunc Weak(x int64) bool { return x >= 10 } // want MUTATE\n"
		test += `
func TestFarFromBoundary(t *testing.T) {
	if Weak(0) || !Weak(20) {
		t.Fatal("远离边界")
	}
}
`
	}
	return map[string]string{"internal/" + name + "/ops.go": src, "internal/" + name + "/ops_test.go": test}
}

func union(parts ...map[string]string) map[string]string {
	out := map[string]string{}
	for _, part := range parts {
		for name, src := range part {
			out[name] = src
		}
	}
	return out
}

// mutate 写出夹具模块、确认类型检查通过并跑变异核验。
func mutate(t *testing.T, files map[string]string) ([]diag, string) {
	t.Helper()
	dir := writeModule(t, nil, files)
	_, static := staticDiags(t, dir)
	if !static.typed {
		t.Fatalf("夹具应能通过类型检查：%v", static.diags)
	}
	ds, summary, err := runMutation(dir, goBinary(t), static)
	if err != nil {
		t.Fatal(err)
	}
	return ds, summary
}

// requireLines 要求摘要按给定顺序含有整行 want。
func requireLines(t *testing.T, summary string, want ...string) {
	t.Helper()
	lines := strings.Split(summary, "\n")
	next := 0
	for _, w := range want {
		i := slices.Index(lines[next:], w)
		if i < 0 {
			t.Fatalf("摘要缺少（或顺序不对）「%s」：\n%s", w, summary)
		}
		next += i + 1
	}
}

func TestMutationReportsSurvivorsInEveryDomainPackage(t *testing.T) {
	calendar, project := boundaryOps("calendar", true), boundaryOps("project", true)
	ds, summary := mutate(t, union(mutationShell, calendar, project))
	want := wantedHits(t, map[string]string{
		"internal/calendar/ops.go": calendar["internal/calendar/ops.go"],
		"internal/project/ops.go":  project["internal/project/ops.go"],
	})
	if len(want) != 2 {
		t.Fatalf("夹具应在两个领域包各标一个存活点，得到 %v", sortedSet(want))
	}
	if got := hitSet(ds); strings.Join(sortedSet(got), ",") != strings.Join(sortedSet(want), ",") {
		t.Fatalf("存活变异 = %v，期望 %v\n%s", sortedSet(got), sortedSet(want), summary)
	}
	for _, d := range ds {
		pkg := path.Dir(d.file)
		if !strings.Contains(d.fact, "`>=` 改成 `>`") || !strings.Contains(d.fact, "go test ./"+pkg+" 仍全绿") {
			t.Fatalf("存活变异的说明不对：%s", d.fact)
		}
	}
	requireLines(t, summary,
		"  internal/calendar：候选 9 个，抽样 9 个，有效 9 个（编译失败 0 个），击杀 8 个，存活 1 个",
		"  internal/project：候选 9 个，抽样 9 个，有效 9 个（编译失败 0 个），击杀 8 个，存活 1 个")
	if !strings.HasPrefix(summary, "[gatecheck] 变异：领域包 2 个，抽样共 18 个") {
		t.Fatalf("摘要首行不对：%s", summary)
	}
}

func TestMutationFailsTheDomainPackageWithTooFewEffectiveMutants(t *testing.T) {
	ds, summary := mutate(t, union(mutationShell, boundaryOps("calendar", false), map[string]string{
		"internal/project/ops.go":      "package project\n\nfunc Less(a, b int64) bool { return a < b }\n",
		"internal/project/ops_test.go": "package project\n\nimport \"testing\"\n\nfunc TestLess(t *testing.T) {\n\tif Less(1, 1) {\n\t\tt.Fatal(\"边界\")\n\t}\n}\n",
	}))
	if len(ds) != 1 || ds[0].rule != "MUTATE" || ds[0].file != "internal/project" ||
		!strings.Contains(ds[0].fact, "internal/project 的有效变异数 1 少于 8") {
		t.Fatalf("应只对 internal/project 报有效变异不足，得到 %v\n%s", ds, summary)
	}
	requireLines(t, summary,
		"  internal/calendar：候选 8 个，抽样 8 个，有效 8 个（编译失败 0 个），击杀 8 个，存活 0 个",
		"  internal/project：候选 1 个，抽样 1 个，有效 1 个（编译失败 0 个），击杀 1 个，存活 0 个")
}

func TestMutationFailsTheDomainPackageWithoutTestFiles(t *testing.T) {
	calendar := boundaryOps("calendar", false)
	delete(calendar, "internal/calendar/ops_test.go")
	ds, summary := mutate(t, union(mutationShell, calendar, boundaryOps("project", false)))
	if len(ds) != 1 || ds[0].rule != "MUTATE" || ds[0].file != "internal/calendar" ||
		!strings.Contains(ds[0].fact, "领域包 internal/calendar 没有测试文件") {
		t.Fatalf("应只对 internal/calendar 报没有测试文件，得到 %v\n%s", ds, summary)
	}
	requireLines(t, summary,
		"  internal/calendar：候选 8 个，抽样 8 个，没有测试文件",
		"  internal/project：候选 8 个，抽样 8 个，有效 8 个（编译失败 0 个），击杀 8 个，存活 0 个")
}

func TestDomainPackagesAreSortedAndExcludeWire(t *testing.T) {
	prog := &program{pkgs: []*pkg{
		{rel: "internal/wire"}, {rel: "internal/project"}, {rel: "cmd/aps-solver"}, {rel: "internal/calendar"},
	}}
	var got []string
	for _, p := range domainPackages(prog) {
		got = append(got, p.rel)
	}
	if strings.Join(got, ",") != "internal/calendar,internal/project" {
		t.Fatalf("领域包 = %v", got)
	}
}

func TestSamplePointsIsDeterministicAndBounded(t *testing.T) {
	points := make([]mutationPoint, 60)
	for i := range points {
		points[i] = mutationPoint{at: place{file: "internal/project/a.go"}, offset: i}
	}
	sample := samplePoints(points)
	if len(sample) != maxMutants || sample[0].offset != 0 || sample[1].offset != 2 || sample[maxMutants-1].offset != 57 {
		t.Fatalf("抽样 = %d 个，首 %d 次 %d 末 %d", len(sample), sample[0].offset, sample[1].offset, sample[maxMutants-1].offset)
	}
	if few := samplePoints(points[:7]); len(few) != 7 {
		t.Fatalf("不足上限时应全取，得到 %d", len(few))
	}
}

func TestMutantTimeoutBounds(t *testing.T) {
	if got := mutantTimeout(0); got != 5*time.Second {
		t.Fatalf("0 基线下限 = %v，期望 5s", got)
	}
	if got := mutantTimeout(time.Second); got != 10*time.Second {
		t.Fatalf("1s 基线 = %v，期望 10s", got)
	}
	if got := mutantTimeout(4 * time.Second); got != 15*time.Second {
		t.Fatalf("4s 基线封顶 = %v，期望 15s", got)
	}
	if got := mutantTimeout(10 * time.Second); got != 25*time.Second {
		t.Fatalf("10s 慢包保底 = %v，期望 25s", got)
	}
}

func TestRunTestBinaryReturnsErrorWhenTheBinaryCannotStart(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, "project.test")
	if err := os.WriteFile(bin, []byte("不是可执行文件"), 0o644); err != nil {
		t.Fatal(err)
	}
	var output bytes.Buffer
	if _, result, err := runTestBinary(bin, dir, time.Minute, &output); err == nil {
		t.Fatalf("测试二进制无法启动时应返回 error，得到结果 %d", result)
	}
}

// genericOpsPatch 给领域包 internal/project 加一处泛型数值加法（经 Offset[int64] 与 Offset[myInt] 两个实例调用，只算一个变异点）
// 与 ~string、~string | ~int 上的加法（换成减法不能编译，不算候选），测试把 Offset 打在能区分加减的值上。
var genericOpsPatch = map[string]string{
	"internal/project/generic.go": `package project

type myInt int64

func Offset[T ~int64](a, b T) T { return a + b }

func Join[T ~string](a, b T) T { return a + b }

func Mixed[T ~string | ~int](a, b T) T { return a + b }

func Shift(a, b int64) (int64, myInt) { return Offset(a, b), Offset(myInt(a), myInt(b)) }
`,
	"internal/project/generic_test.go": `package project

import "testing"

func TestShift(t *testing.T) {
	x, y := Shift(2, 3)
	if x != 5 || y != 5 {
		t.Fatal("偏移")
	}
}
`,
}

func TestGenericNumericOperatorIsOneMutationPoint(t *testing.T) {
	ds, summary := mutate(t, union(mutationShell, boundaryOps("project", false), genericOpsPatch))
	if len(ds) != 0 {
		t.Fatalf("变异应全部被击杀，得到 %v\n%s", ds, summary)
	}
	requireLines(t, summary, "  internal/project：候选 9 个，抽样 9 个，有效 9 个（编译失败 0 个），击杀 9 个，存活 0 个")
}

// TestMutationUnderLogicalWorkingDirectory：模块经祖先目录的符号链接访问，工作目录与 PWD 都是逻辑路径（与在 macOS 的 /tmp 下
// cd 进模块再运行门禁同形）。门禁入口把模块根解析成物理路径：报错位置仍是模块根相对路径，领域包里不可达的每个函数恰好在自己的
// 声明行报 T3，链接与金丝雀照常通过，变异核验照常定位、编译并运行每个变异体。
func TestMutationUnderLogicalWorkingDirectory(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows 不按 PWD 解析工作目录")
	}
	project := boundaryOps("project", true)
	exits := map[string]string{"cmd/aps-solver/main.go": "package main\n\nimport \"os\"\n\nfunc main() { os.Exit(0) }\n"}
	module := writeModule(t, nil, union(mutationShell, project, exits))
	link := filepath.Join(t.TempDir(), "link")
	if err := os.Symlink(filepath.Dir(module), link); err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(link, filepath.Base(module))
	physical, err := filepath.EvalSymlinks(dir)
	if err != nil {
		t.Fatal(err)
	}
	if physical == dir {
		t.Fatalf("逻辑路径 %s 应经符号链接指向别处", dir)
	}
	t.Chdir(dir)
	var log bytes.Buffer
	ds, err := checkModule(dir, goBinary(t), true, &log)
	if err != nil {
		t.Fatal(err)
	}
	if len(ds) == 0 {
		t.Fatal("夹具里不可达的领域函数与存活变异都应报出")
	}
	for _, d := range ds {
		if path.IsAbs(d.file) || strings.HasPrefix(d.file, "..") {
			t.Fatalf("报错位置应是模块根相对路径：%s", d)
		}
	}
	src := project["internal/project/ops.go"]
	want := map[string]bool{"T3 internal/wire/wire.go:3": true}
	for i, line := range strings.Split(src, "\n") {
		if strings.HasPrefix(line, "func ") {
			want[fmt.Sprintf("T3 internal/project/ops.go:%d", i+1)] = true
		}
	}
	for hit := range wantedHits(t, map[string]string{"internal/project/ops.go": src}) {
		want[hit] = true
	}
	if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n%s", strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), log.String())
	}
	requireLines(t, log.String(), "  internal/project：候选 9 个，抽样 9 个，有效 9 个（编译失败 0 个），击杀 8 个，存活 1 个")
	if !strings.Contains(log.String(), "\n[gatecheck] 变异：领域包 1 个，抽样共 9 个") {
		t.Fatalf("变异摘要首行不对：\n%s", log.String())
	}
}
