package main

import (
	"go/ast"
	"go/types"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// indexedPass 在 cleanFixture 加 patch 的夹具模块上建好宿主平台的声明索引与层 1 实例（不跑规则），夹具须类型检查通过。
func indexedPass(t *testing.T, patch map[string]string) *pass {
	t.Helper()
	prog, err := loadProgram(writeModule(t, cleanFixture, patch), goBinary(t), "go1.27", hostTarget)
	if err != nil {
		t.Fatal(err)
	}
	if len(prog.errs) > 0 {
		t.Fatalf("夹具类型检查失败：%v", prog.errs)
	}
	ps := newPass(prog, newFacts())
	ps.buildIndex()
	return ps
}

// evalMarker 匹配夹具行尾的求值期望：`// eval: T` 求该行最外层的调用表达式，`// eval x: T` 求该行第一个名为 x 的变量（声明或使用）。
var evalMarker = regexp.MustCompile(`// eval(?: (\w+))?: (.+)$`)

// evalMarks 逐行核对 rel 文件里标了 evalMarker 的期望：在包含该行的顶层单元的第一个环境下求值，类型按包名限定写出（无结果为
// <nil>）。返回实际与期望（行号到类型写法），期望非空。
func evalMarks(t *testing.T, ps *pass, rel, src string) (got, want map[int]string) {
	t.Helper()
	got, want = map[int]string{}, map[int]string{}
	names := map[int]string{}
	for i, line := range strings.Split(src, "\n") {
		if m := evalMarker.FindStringSubmatch(line); m != nil {
			want[i+1], names[i+1] = strings.TrimSpace(m[2]), m[1]
		}
	}
	if len(want) == 0 {
		t.Fatalf("%s 里没有求值期望", rel)
	}
	for _, u := range ps.units {
		from, to := ps.prog.fset.Position(u.node.Pos()), ps.prog.fset.Position(u.node.End())
		if u.local || !strings.HasSuffix(filepath.ToSlash(from.Filename), rel) || !markedWithin(names, from.Line, to.Line) {
			continue
		}
		e := ps.envs(u)[0]
		ast.Inspect(u.node, func(n ast.Node) bool {
			x, ok := n.(ast.Expr)
			if !ok {
				return true
			}
			line := ps.prog.fset.Position(x.Pos()).Line
			name, marked := names[line]
			if _, done := got[line]; !marked || done {
				return true
			}
			switch x := x.(type) {
			case *ast.CallExpr:
				if name == "" {
					got[line] = typeText(e.eval(x))
				}
			case *ast.Ident:
				if v, ok := e.info().ObjectOf(x).(*types.Var); ok && name == x.Name {
					got[line] = typeText(e.varType(v))
				}
			}
			return true
		})
	}
	return got, want
}

func markedWithin(marks map[int]string, from, to int) bool {
	for line := range marks {
		if from <= line && line <= to {
			return true
		}
	}
	return false
}

func typeText(t types.Type) string {
	if t == nil {
		return "<nil>"
	}
	return types.TypeString(t, qualifier)
}

// checkMarks 要求 evalMarks 的实际与期望逐行一致。
func checkMarks(t *testing.T, got, want map[int]string) {
	t.Helper()
	for line, w := range want {
		if got[line] != w {
			t.Errorf("第 %d 行求值为 %q，期望 %q", line, got[line], w)
		}
	}
}
