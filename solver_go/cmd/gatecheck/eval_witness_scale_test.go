package main

import (
	"fmt"
	"go/types"
	"strings"
	"testing"
	"time"
)

// kindsPatch：internal/project 放 n 个包级具名类型 kind000、kind001……（三位序号，包作用域按名字排序时就是声明顺序；它们与它们的
// 指针都是没有类型项的类型参数的候选实参），后接 extra；internal/eval 的 three 带类型参数 params，其中 S 的约束包裹 wire 资源字段
// 形状，模块里没有假设见证时报 T1 Fail-Closed。
func kindsPatch(n int, params, mark, extra string) map[string]string {
	var kinds strings.Builder
	kinds.WriteString("package project\n\n")
	for i := range n {
		fmt.Fprintf(&kinds, "type kind%03d int64\n\n", i)
	}
	patch := evalPatch(`package eval

func three[` + params + `](s S, a A, b B, c C) S { return s }` + mark + `

// Run 汇总。
func Run(x int64) int64 { return x }
`)
	patch["internal/project/kinds.go"] = kinds.String() + extra
	return patch
}

// witnessText 是单元 name 的层 3 假设见证，每组按类型参数声明顺序写出实参，组间以分号分隔。
func witnessText(ps *pass, name string) string {
	var groups []string
	for _, u := range ps.units {
		if u.name == nil || u.name.Name != name {
			continue
		}
		for _, b := range ps.hypotheses(u) {
			var args []string
			for _, tp := range u.params {
				args = append(args, tp.Obj().Name()+"="+types.TypeString(b[tp], qualifier))
			}
			groups = append(groups, strings.Join(args, " "))
		}
	}
	return strings.Join(groups, "; ")
}

// TestHypothesesBackjumpAtScale：200 个具名类型下，没有类型项的类型参数逐个挑实参。C 的约束否定了全部候选时，只回到这条约束引用
// 的前参（C interface{ Close() } 不引用前参，直接判定没有见证；Close(A, B) 的候选没有 Close 方法也与 A、B 无关），不把 A、B 的全部
// 组合重试一遍；closer 的 Close 要求 A、B 取最后两个具名类型时，回跳只跳过不含见证的挑法，找到的仍是逐个回溯最先找到的那一组，
// C 写在前面时同样；closer1 要求的 A 没有 Open，B 层候选用尽时冲突集 {C, A} 并入 A 层，A 层用尽再回到 C 改挑 closer2。S 取约束项
// 本身的匿名 struct 时不论 A、B、C 取什么都没有 Reset 方法，不等挑完它们就判定；具名的 slot 合一出 A、B、C 并带 Reset，是见证。
// 每例两个平台的整次静态检查须在 5 秒内完成。
func TestHypothesesBackjumpAtScale(t *testing.T) {
	const n = 200
	const wire = "S ~struct{ MachineIdx uint32 }, "
	const shaped = "S interface{ ~struct{ MachineIdx A; Start B; End C }; Reset() }, A any, B any, C any"
	closer := fmt.Sprintf("type closer int64\n\nfunc (c closer) Close(a kind%03d, b kind%03d) {} // want T3\n", n-1, n-2)
	slot := fmt.Sprintf("type slot struct{ MachineIdx kind%03d; Start kind%03d; End kind%03d } // want T4\n\n"+
		"func (s slot) Reset() {} // want T3\n", n-1, n-2, n-3)
	merge := fmt.Sprintf("type closer1 int64\n\nfunc (c closer1) Close(a kind%03d, b kind%03d) {} // want T3\n\n"+
		"type closer2 int64\n\nfunc (c closer2) Close(a opener, b kind%03d) {} // want T3\n\n"+
		"type opener int64\n\nfunc (o opener) Open() {} // want T3\n", n-1, n-2, n-2)
	lateWitness := fmt.Sprintf("A=project.kind%03d B=project.kind%03d", n-1, n-2)
	for _, tc := range []struct {
		name, params, extra, witness string
	}{
		{"C 只要 Close()，无见证", wire + "A any, B any, C interface{ Close() }", "", ""},
		{"C 要 Close(A, B)，无见证", wire + "A any, B any, C interface{ Close(A, B) }", "", ""},
		{"C 只要 Close()，有见证", wire + "A any, B any, C interface{ Close() }", "type closer int64\n\nfunc (c closer) Close() {} // want T3\n",
			"S=struct{MachineIdx uint32} A=int B=int C=project.closer"},
		{"C 要 Close(A, B)，A、B 取最后两个", wire + "A any, B any, C interface{ Close(A, B) }", closer,
			"S=struct{MachineIdx uint32} " + lateWitness + " C=project.closer"},
		{"C 写在前面", wire + "C interface{ Close(A, B) }, A any, B any", closer,
			"S=struct{MachineIdx uint32} C=project.closer " + lateWitness},
		{"回跳时并入冲突集", wire + "C interface{ Close(A, B) }, A interface{ Open() }, B any", merge,
			fmt.Sprintf("S=struct{MachineIdx uint32} C=project.closer2 A=project.opener B=project.kind%03d", n-2)},
		{"S 的约束项引用 A、B、C，无见证", shaped, "", ""},
		{"S 的约束项引用 A、B、C，有见证", shaped, slot,
			fmt.Sprintf("S=project.slot A=project.kind%03d B=project.kind%03d C=project.kind%03d", n-1, n-2, n-3)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mark := " // want T3"
			if tc.witness == "" {
				mark = " // want T1 T3"
			}
			patch := kindsPatch(n, tc.params, mark, tc.extra)
			start := time.Now()
			ds, static := staticDiags(t, writeModule(t, cleanFixture, patch))
			if elapsed := time.Since(start); elapsed > 5*time.Second {
				t.Errorf("两个平台的静态检查耗时 %v，期望 5 秒内", elapsed)
			}
			want, got := wantedHits(t, patch), hitSet(ds)
			if strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
				t.Errorf("命中集合不符\n期望：\n%s\n实际：\n%s", strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"))
			}
			if w := witnessText(static.host, "three"); w != tc.witness {
				t.Errorf("假设见证 %q，期望 %q", w, tc.witness)
			}
		})
	}
}
