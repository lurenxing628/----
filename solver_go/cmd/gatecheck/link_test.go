package main

import (
	"bytes"
	"encoding/binary"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestParseDumpdepKeepsRootStripsTypeArgsAndFindsReflectMethod(t *testing.T) {
	g := parseDumpdep([]byte(strings.Join([]string{
		"# aps/solver_go/cmd/aps-solver",
		"_ -> _rt0_amd64_windows",
		"main.main -> aps/solver_go/internal/project.(*tree[go.shape.int64]).query",
		"main.main -> main.helper <ReflectMethod>",
		"main.helper <ReflectMethod> -> reflect.Value.MethodByName",
		"type:reflect.Value <UsedInIface> -> reflect.(*Value).Method <ReflectMethod>",
	}, "\n")))
	if !g.hasMainRoot {
		t.Fatal("应识别 main.main 根边")
	}
	for _, name := range []string{"aps/solver_go/internal/project.(*tree).query", "main.helper", "reflect.Value.MethodByName"} {
		if !g.nodes[name] {
			t.Fatalf("缺少节点 %s", name)
		}
	}
	if strings.Join(g.reflectMethod, ",") != "main.helper" {
		t.Fatalf("ReflectMethod 只应命中本模块符号且同一符号只登记一次，得到 %v", g.reflectMethod)
	}
	// 类型检查没通过时不核对 L3：只剩 main.helper 的一条 L2，核对的可达函数为 0 个。
	if ds, checked := linkDiags(g, &staticResult{}); len(ds) != 1 || ds[0].rule != "L2" || !strings.Contains(ds[0].fact, "main.helper") || checked != 0 {
		t.Fatalf("main.helper 出现在两条边上也只应报一条 L2、不核对 L3，得到 %v（核对 %d 个）", ds, checked)
	}
	if empty := parseDumpdep(nil); empty.hasMainRoot || len(empty.nodes) != 0 {
		t.Fatal("空输出不能有根")
	}
}

func TestLinkAndABIPassOnCleanFixture(t *testing.T) {
	dir := writeModule(t, cleanFixture, nil)
	ds, static := staticDiags(t, dir)
	if len(ds) != 0 {
		t.Fatalf("静态报错：%v", ds)
	}
	link, summary, err := checkLinkAndABI(dir, goBinary(t), static)
	if err != nil {
		t.Fatal(err)
	}
	if len(link) != 0 {
		t.Fatalf("干净夹具链接/ABI 报错：%v", link)
	}
	if !strings.Contains(summary, "核对可达函数 4 个") || !strings.Contains(summary, "kernel32.dll") {
		t.Fatalf("摘要未体现真实核对：%s", summary)
	}
}

func TestLinkReportsFunctionTheCompilerProvedDead(t *testing.T) {
	patch := map[string]string{
		"internal/project/never.go": `package project

func Never() int64 { return 9 } // want L3
`,
		"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

const debug = false

func main() {
	b, _ := io.ReadAll(os.Stdin)
	total, ok := project.Total(wire.Decode(b))
	if debug {
		total += project.Never()
	}
	if !ok || total < 0 {
		os.Exit(1)
	}
}
`,
	}
	dir := writeModule(t, cleanFixture, patch)
	ds, static := staticDiags(t, dir)
	if len(ds) != 0 {
		t.Fatalf("常量假分支里的调用在类型层面可达，静态规则不应报：%v", ds)
	}
	link, _, err := checkLinkAndABI(dir, goBinary(t), static)
	if err != nil {
		t.Fatal(err)
	}
	got, want := hitSet(link), wantedHits(t, patch)
	if strings.Join(sortedSet(got), ",") != strings.Join(sortedSet(want), ",") {
		t.Fatalf("L3 命中 = %v，期望 %v；原文 %v", sortedSet(got), sortedSet(want), link)
	}
}

// 指针别名接收者（type handle = *buffer）与经嵌入提升的 Go 1.27 泛型方法：展示名与链接符号都按接收者原始声明的类型生成，
// 静态判为可达的每个方法都在 windows/amd64 的 -dumpdep 依赖图里以同名符号存活。
func TestLinkKeepsGenericMethodsOnAliasAndPromotedReceivers(t *testing.T) {
	patch := map[string]string{
		"internal/eval/eval.go": `package eval

type base struct{ n int64 }

func (b base) Add[U ~int64](u U) int64 { return b.n + int64(u) }

type gbase[T any] struct{ v T }

func (b gbase[T]) Get[U ~int64](u U) T { return b.v }

type frame[T any] struct {
	base
	gbase[[]T]
}

type buffer struct{ n int64 }

type handle = *buffer

func (h handle) Sum[T ~int64](t T) int64 { return h.n + int64(t) }

// Run 汇总。
func Run(x int64) int64 {
	var f frame[int64]
	return f.Add[int64](x) + int64(len(f.Get[int64](x))) + (&buffer{n: x}).Sum[int64](x)
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
	dir := writeModule(t, cleanFixture, patch)
	ds, static := staticDiags(t, dir)
	if len(ds) != 0 {
		t.Fatalf("静态报错：%v", ds)
	}
	want := map[string]string{
		"internal/eval.base.Add":      modulePath + "/internal/eval.base.Add",
		"internal/eval.gbase.Get":     modulePath + "/internal/eval.gbase.Get",
		"internal/eval.(*buffer).Sum": modulePath + "/internal/eval.(*buffer).Sum",
	}
	reached := static.facts.reachedOn(windowsTarget)
	for key, fn := range static.facts.funcs {
		if symbol, ok := want[fn.display]; ok {
			if fn.symbol != symbol || !reached[key] {
				t.Fatalf("%s 的链接符号 = %s、可达 = %v，期望 %s 且可达", fn.display, fn.symbol, reached[key], symbol)
			}
			delete(want, fn.display)
		}
	}
	if len(want) != 0 {
		t.Fatalf("静态事实里缺少函数 %v", want)
	}
	link, _, err := checkLinkAndABI(dir, goBinary(t), static)
	if err != nil {
		t.Fatal(err)
	}
	if len(link) != 0 {
		t.Fatalf("静态判为可达的泛型方法应在链接结果里以同名符号存活：%v", link)
	}
}

// buildWindowsExe 按交付参数编译干净夹具，返回 exe 路径。
func buildWindowsExe(t *testing.T) string {
	t.Helper()
	dir := writeModule(t, cleanFixture, nil)
	exe := filepath.Join(t.TempDir(), "aps-solver.exe")
	out, err := goCommand(dir, goBinary(t), windowsTarget.env(), "build", "-o", exe, "./cmd/aps-solver").CombinedOutput()
	if err != nil {
		t.Fatalf("编译失败：%v\n%s", err, out)
	}
	return exe
}

func TestCheckPERejectsEachNonWin7HeaderField(t *testing.T) {
	exe := buildWindowsExe(t)
	ok, summary, err := checkPE(exe)
	if err != nil {
		t.Fatal(err)
	}
	if len(ok) != 0 || !strings.Contains(summary, "kernel32.dll") {
		t.Fatalf("真实 Win7 交付 exe 应通过：%v %s", ok, summary)
	}
	original, err := os.ReadFile(exe)
	if err != nil {
		t.Fatal(err)
	}
	peOffset := int(binary.LittleEndian.Uint32(original[0x3c:]))
	optional := peOffset + 24
	type write struct {
		offset int
		value  uint16
	}
	// 每组只改坏一个头字段（版本号连同次版本一起写定），要求恰好报出对应的一条 ABI。
	cases := []struct {
		name   string
		writes []write
		fact   string
	}{
		{"Machine", []write{{peOffset + 4, 0xaa64}}, "不是 AMD64"},
		{"OperatingSystemVersion 主版本", []write{{optional + 40, 10}, {optional + 42, 0}}, "OperatingSystemVersion 为 10.0"},
		{"OperatingSystemVersion 次版本", []write{{optional + 40, 6}, {optional + 42, 2}}, "OperatingSystemVersion 为 6.2"},
		{"SubsystemVersion", []write{{optional + 48, 10}, {optional + 50, 0}}, "SubsystemVersion 为 10.0"},
		{"Subsystem", []write{{optional + 68, 2}}, "不是控制台程序"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			data := append([]byte(nil), original...)
			for _, w := range tc.writes {
				binary.LittleEndian.PutUint16(data[w.offset:], w.value)
			}
			path := filepath.Join(t.TempDir(), "patched.exe")
			if err := os.WriteFile(path, data, 0o644); err != nil {
				t.Fatal(err)
			}
			ds, _, err := checkPE(path)
			if err != nil {
				t.Fatal(err)
			}
			if len(ds) != 1 || ds[0].rule != "ABI" || !strings.Contains(ds[0].fact, tc.fact) {
				t.Fatalf("改坏 %s 后应恰好报一条 ABI「%s」，得到 %v", tc.name, tc.fact, ds)
			}
		})
	}
	// 同次编译的 Win7 PE 产物原地等长改写导入表，双轨验证 Win8+ API 与非白名单 DLL 均能精确命中 1 条 ABI。
	importCases := []struct {
		name string
		from string
		to   string
		fact string
	}{
		{"Win8+ API WaitOnAddress", "SwitchToThread", "WaitOnAddress\x00", "导入 Win8+ 系统函数 WaitOnAddress"},
		{"非白名单 DLL dxgi.dll", "kernel32.dll", "dxgi.dll\x00\x00\x00\x00", "导入 Win7 系统 DLL 白名单之外的库 dxgi.dll"},
	}
	for _, tc := range importCases {
		t.Run(tc.name, func(t *testing.T) {
			if len(tc.from) != len(tc.to) {
				t.Fatalf("等长改写长度不符：%d != %d", len(tc.from), len(tc.to))
			}
			data := append([]byte(nil), original...)
			lower := make([]byte, len(data))
			for i, b := range data {
				if b >= 'A' && b <= 'Z' {
					b += 'a' - 'A'
				}
				lower[i] = b
			}
			needle := []byte(strings.ToLower(tc.from))
			replaced := 0
			for off := 0; ; {
				idx := bytes.Index(lower[off:], needle)
				if idx < 0 {
					break
				}
				pos := off + idx
				copy(data[pos:pos+len(tc.to)], tc.to)
				replaced++
				off = pos + len(tc.to)
			}
			if replaced == 0 {
				t.Fatalf("原始 Win7 PE 产物里找不到导入表串 %q", tc.from)
			}
			path := filepath.Join(t.TempDir(), "patched-import.exe")
			if err := os.WriteFile(path, data, 0o644); err != nil {
				t.Fatal(err)
			}
			ds, _, err := checkPE(path)
			if err != nil {
				t.Fatal(err)
			}
			if len(ds) != 1 || ds[0].rule != "ABI" || !strings.Contains(ds[0].fact, tc.fact) {
				t.Fatalf("改写 %s 后应恰好报一条 ABI「%s」，得到 %v", tc.name, tc.fact, ds)
			}
		})
	}
}

// TestAssertedInterfaceMethodsSurviveLink：经逗号 ok 断言的 metric.M、经类型 switch 的 gauge.G 与经接口方法结果断言的 probe.P
// 在 windows/amd64 上静态可达、other.M 不可达，且静态判为可达的每个函数都在链接结果里以同名符号存活。
func TestAssertedInterfaceMethodsSurviveLink(t *testing.T) {
	dir := writeModule(t, cleanFixture, assertPatch)
	ds, static := staticDiags(t, dir)
	if got, want := hitSet(ds), wantedHits(t, assertPatch); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s", strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"))
	}
	reached := static.facts.reachedOn(windowsTarget)
	seen := map[string]bool{}
	for key, fn := range static.facts.funcs {
		switch fn.display {
		case "cmd/aps-solver.metric.M":
			seen[fn.display] = true
			if !reached[key] || fn.symbol != "main.metric.M" {
				t.Fatalf("metric.M 可达 = %v、链接符号 = %s，期望可达且为 main.metric.M", reached[key], fn.symbol)
			}
		case "cmd/aps-solver.gauge.G":
			seen[fn.display] = true
			if !reached[key] || fn.symbol != "main.gauge.G" {
				t.Fatalf("gauge.G 可达 = %v、链接符号 = %s，期望可达且为 main.gauge.G", reached[key], fn.symbol)
			}
		case "cmd/aps-solver.probe.P":
			seen[fn.display] = true
			if !reached[key] || fn.symbol != "main.probe.P" {
				t.Fatalf("probe.P 可达 = %v、链接符号 = %s，期望可达且为 main.probe.P", reached[key], fn.symbol)
			}
		case "cmd/aps-solver.other.M":
			seen[fn.display] = true
			if reached[key] {
				t.Fatal("other.M 从未流入被断言的变量，不应可达")
			}
		}
	}
	if len(seen) != 4 {
		t.Fatalf("静态事实里缺少 metric.M、gauge.G、probe.P 或 other.M：%v", seen)
	}
	link, _, err := checkLinkAndABI(dir, goBinary(t), static)
	if err != nil {
		t.Fatal(err)
	}
	if len(link) != 0 {
		t.Fatalf("链接核对应为 0 条报错：%v", link)
	}
}

// TestInstanceHoldersPassLink：Hook[func() int64] 只经普通类型 Plan 的字段或普通别名 Alias 进入可达代码时，静态可达的每个函数都在
// 链接结果里以同名符号存活（链接核对 0 条），Fn 只报 T3。
func TestInstanceHoldersPassLink(t *testing.T) {
	for _, alias := range []bool{false, true} {
		patch := hookHolderPatch(alias)
		dir := writeModule(t, cleanFixture, patch)
		ds, static := staticDiags(t, dir)
		if got, want := hitSet(ds), wantedHits(t, patch); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
			t.Fatalf("alias=%v 命中集合不符\n期望：\n%s\n实际：\n%s", alias, strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"))
		}
		link, _, err := checkLinkAndABI(dir, goBinary(t), static)
		if err != nil {
			t.Fatal(err)
		}
		if len(link) != 0 {
			t.Fatalf("alias=%v 链接核对应为 0 条报错：%v", alias, link)
		}
	}
}
