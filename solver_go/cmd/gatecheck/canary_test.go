package main

import (
	"fmt"
	"strings"
	"testing"
)

// TestRunCanaryReportsMissWhenProbeBecomesReachable：夹具的 wire.Decode（从 main 可达）调用只由金丝雀注入文件声明的
// gatecheckCanaryUnreachable，注入后的副本照常通过类型检查，那个函数却成了可达函数，“未调用函数触发 T3”必然漏报：runCanary
// 恰好返回一条 CANARY，写明该探针与漏报。
func TestRunCanaryReportsMissWhenProbeBecomesReachable(t *testing.T) {
	const body = "func Decode(b []byte) Request {\n"
	src := cleanFixture["internal/wire/wire.go"]
	if !strings.Contains(src, body) {
		t.Fatalf("干净夹具的 internal/wire 里找不到 %q", body)
	}
	patch := map[string]string{"internal/wire/wire.go": strings.Replace(src, body, body+"\t_ = gatecheckCanaryUnreachable()\n", 1)}
	ds, err := runCanary(writeModule(t, cleanFixture, patch), goBinary(t), "go1.27")
	if err != nil {
		t.Fatal(err)
	}
	if len(ds) != 1 || ds[0].rule != "CANARY" || !strings.Contains(ds[0].fact, "“未调用函数触发 T3”漏报") {
		t.Fatalf("探针函数被 main 可达代码调用后应恰好报一条 CANARY「未调用函数触发 T3」漏报，得到 %v", ds)
	}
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
