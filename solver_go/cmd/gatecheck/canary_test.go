package main

import (
	"fmt"
	"strings"
	"testing"
)

// TestRunCanaryReportsMissWhenProbeBecomesReachable：最小金丝雀的 GatecheckCanaryProbe（从 init 可达）调用
// gatecheckCanaryUnreachable 后，副本照常通过类型检查，那个函数却成了可达函数，“未调用函数触发 T3”必然漏报：runCanaryFiles
// 恰好返回一条 CANARY，写明该探针与漏报。
func TestRunCanaryReportsMissWhenProbeBecomesReachable(t *testing.T) {
	const anchor = "return r.Read\n"
	files := append([]canaryFile(nil), canaryFiles...)
	replaced := false
	for i := range files {
		if files[i].dir == "internal/wire" {
			if !strings.Contains(files[i].source, anchor) {
				t.Fatalf("金丝雀 internal/wire 源码里找不到 %q", anchor)
			}
			files[i].source = strings.Replace(files[i].source, anchor, "return r.Read + gatecheckCanaryUnreachable()\n", 1)
			replaced = true
		}
	}
	if !replaced {
		t.Fatal("canaryFiles 缺少 internal/wire")
	}
	ds, err := runCanaryFiles(files, goBinary(t), "go1.27")
	if err != nil {
		t.Fatal(err)
	}
	if len(ds) != 1 || ds[0].rule != "CANARY" || !strings.Contains(ds[0].fact, "“未调用函数触发 T3”漏报") {
		t.Fatalf("探针函数被 init 可达代码调用后应恰好报一条 CANARY「未调用函数触发 T3」漏报，得到 %v", ds)
	}
}

// TestRunCanaryRejectsTypeErrorAndMissingMain：最小金丝雀类型检查失败或缺少 main 可达根时直接判失败，不得放过。
func TestRunCanaryRejectsTypeErrorAndMissingMain(t *testing.T) {
	t.Run("类型检查失败", func(t *testing.T) {
		files := append([]canaryFile(nil), canaryFiles...)
		for i := range files {
			if files[i].dir == "internal/project" {
				files[i].source = "package project\n\nvar _ float64 = \"bad\"\n"
			}
		}
		ds, err := runCanaryFiles(files, goBinary(t), "go1.27")
		if err != nil {
			t.Fatal(err)
		}
		if len(ds) != 1 || ds[0].rule != "CANARY" || !strings.Contains(ds[0].fact, "类型检查失败") {
			t.Fatalf("金丝雀类型检查失败应直接报 CANARY，得到 %v", ds)
		}
	})
	t.Run("缺少 main 根", func(t *testing.T) {
		files := append([]canaryFile(nil), canaryFiles...)
		for i := range files {
			if files[i].dir == "cmd/aps-solver" {
				files[i].source = "package main\n\nimport \"aps/solver_go/internal/wire\"\n\nfunc init() { wire.GatecheckCanaryProbe() }\n"
			}
		}
		ds, err := runCanaryFiles(files, goBinary(t), "go1.27")
		if err != nil {
			t.Fatal(err)
		}
		if len(ds) != 1 || ds[0].rule != "CANARY" || !strings.Contains(ds[0].fact, "缺少 cmd/aps-solver 的 func main") {
			t.Fatalf("金丝雀缺少 main 可达根应直接报 CANARY，得到 %v", ds)
		}
	})
}

// TestCanaryMismatchesReportEachMissAndFalseAlarm：静态诊断恰好命中全部期望报出的探针时核对出口不报；逐个翻转一个探针（期望报出的
// 去掉它的诊断、期望不报的补上一条诊断）时恰好报出一条 CANARY，事实写明该探针名、漏报或误报与探针位置。
func TestCanaryMismatchesReportEachMissAndFalseAlarm(t *testing.T) {
	hitOf := func(p canaryExpectation) diag {
		return diag{rule: p.rule, file: p.dir + "/" + canaryFileName, line: p.line, col: 1}
	}
	var expected []diag
	misses, alarms := 0, 0
	for _, p := range canaryProbes {
		if p.want {
			expected = append(expected, hitOf(p))
			misses++
		} else {
			alarms++
		}
	}
	if misses == 0 || alarms == 0 {
		t.Fatalf("金丝雀应同时含期望报出与期望不报的探针：报出 %d 项、不报 %d 项", misses, alarms)
	}
	if ds := canaryMismatches(expected); len(ds) != 0 {
		t.Fatalf("静态诊断与期望逐项相符时不应报 CANARY：%v", ds)
	}
	for _, p := range canaryProbes {
		hit, verdict := hitOf(p), "误报"
		var static []diag
		for _, d := range expected {
			if d != hit {
				static = append(static, d)
			}
		}
		if p.want {
			verdict = "漏报"
		} else {
			static = append(static, hit)
		}
		ds := canaryMismatches(static)
		where := fmt.Sprintf("%s 于 %s:%d", p.rule, hit.file, p.line)
		if len(ds) != 1 || ds[0].rule != "CANARY" || !strings.Contains(ds[0].fact, "“"+p.name+"”"+verdict) || !strings.Contains(ds[0].fact, where) {
			t.Errorf("翻转探针「%s」后应恰好报一条 CANARY「%s」（%s），得到 %v", p.name, verdict, where, ds)
		}
	}
}
