package main

import (
	"fmt"
	"strings"
	"testing"
)

// platformReadPatch：windows 上的 step 把 src 转成 dst 存进 kept（dst.n 被读取蕴含 src.n 被读取），peek 在 readOn 平台读 kept.n。
// readOn 是 windows 时转换与读取同在一个平台，蕴含成立，src.n 不报；readOn 是宿主平台时 dst.n 只在宿主上被读，那里没有这次转换，
// windows 上有转换却没有读取，两个平台的事实不得拼成一条假读取链，src.n 报 T4。
func platformReadPatch(readOn string) map[string]string {
	mark := ""
	if readOn != windowsTarget.goos {
		mark = " // want T4"
	}
	peek := map[bool]string{true: "kept.n", false: "0"}
	return map[string]string{
		"internal/eval/eval.go": `package eval

type src struct {
	n int64` + mark + `
}

type dst struct {
	n int64
}

var kept dst

// Run 汇总。
func Run(x int64) int64 { return step(src{n: x}) + peek() }
`,
		"internal/eval/step_windows.go":                 "package eval\n\nfunc step(s src) int64 {\n\tkept = dst(s)\n\treturn 1\n}\n",
		"internal/eval/step_" + hostTarget.goos + ".go": "package eval\n\nfunc step(s src) int64 { return int64(len([]src{s})) }\n",
		"internal/eval/peek_windows.go":                 "package eval\n\nfunc peek() int64 { return " + peek[readOn == windowsTarget.goos] + " }\n",
		"internal/eval/peek_" + hostTarget.goos + ".go": "package eval\n\nfunc peek() int64 { return " + peek[readOn == hostTarget.goos] + " }\n",
		"cmd/aps-solver/main.go":                        mainCalling("eval.Run(total)"),
	}
}

// TestFieldReadImplicationsStayWithinOnePlatform：读取蕴含在每个平台各自求闭包，跨平台只合并结论。
func TestFieldReadImplicationsStayWithinOnePlatform(t *testing.T) {
	if hostTarget == windowsTarget {
		t.Skip("宿主就是 windows/amd64，只有一个目标平台")
	}
	for _, readOn := range []string{windowsTarget.goos, hostTarget.goos} {
		patch := platformReadPatch(readOn)
		ds, static := staticDiags(t, writeModule(t, cleanFixture, patch))
		if got, want := hitSet(ds), wantedHits(t, patch); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
			t.Fatalf("读取在 %s 上：命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v", readOn,
				strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
		}
		dstN := fmt.Sprintf("internal/eval/eval.go:%d:2", lineOf(t, patch["internal/eval/eval.go"], "type dst struct", 1))
		if !static.facts.readFields[dstN] {
			t.Fatalf("读取在 %s 上：dst.n（%s）应被读取，读取事实 %v", readOn, dstN, sortedSet(static.facts.readFields))
		}
	}
}

// silentBlockPatch：对封闭枚举 phase 穷举后，代码块包着的只返回零值的 default、空代码块 default、循环里悄悄跳过未知值的
// default: continue 与 default: { continue } 都是静默 default 报 T4；返回非零拒绝码与累加拒绝计数的 default 是显式失败信号，不报。
var silentBlockPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type phase uint8

const (
	phaseA phase = 0
	phaseB phase = 1
)

func zero(p phase) int64 {
	switch p {
	case phaseA:
		return 1
	case phaseB:
		return 2
	default: // want T4
		{
			return 0
		}
	}
}

func empty(p phase) int64 {
	n := int64(0)
	switch p {
	case phaseA:
		n = 1
	case phaseB:
		n = 2
	default: // want T4
		{
		}
	}
	return n
}

func signal(p phase) int64 {
	switch p {
	case phaseA:
		return 1
	case phaseB:
		return 2
	default:
		{
			return 7
		}
	}
}

func skip(ps []phase) int64 {
	n := int64(0)
	for _, p := range ps {
		switch p {
		case phaseA:
			n++
		case phaseB:
			n += 2
		default: // want T4
			continue
		}
	}
	for _, p := range ps {
		switch p {
		case phaseA:
			n++
		case phaseB:
			n += 2
		default: // want T4
			{
				continue
			}
		}
	}
	return n
}

func reject(ps []phase) int64 {
	n := int64(0)
	for _, p := range ps {
		switch p {
		case phaseA:
			n++
		case phaseB:
			n += 2
		default:
			n -= 7
			continue
		}
	}
	return n
}

// Run 汇总。
func Run(x int64) int64 {
	p := phase(x)
	ps := []phase{p}
	return zero(p) + empty(p) + signal(p) + skip(ps) + reject(ps)
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

func TestSilentDefaultBlocksAndContinueAreReported(t *testing.T) {
	want := wantedHits(t, silentBlockPatch)
	if len(want) != 4 {
		t.Fatalf("夹具应标四处 T4，得到 %v", sortedSet(want))
	}
	ds, _ := staticDiags(t, writeModule(t, cleanFixture, silentBlockPatch))
	if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
			strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
	}
}
