package main

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

// depGraph 是链接器 -dumpdep 输出的依赖图：节点名已去掉泛型实参与尖括号属性；reflectMethod 是带 <ReflectMethod> 的本模块符号，
// 按首次出现的次序各登记一次（同一符号出现在多条边上也只算一个）。
type depGraph struct {
	nodes         map[string]bool
	reflectMethod []string
	hasMainRoot   bool
}

// parseDumpdep 解析形如 `from [<属性>] -> to [<属性>]` 的依赖边；`# <包>` 是 go build 的标题行。
func parseDumpdep(out []byte) depGraph {
	g := depGraph{nodes: map[string]bool{}}
	for _, line := range strings.Split(string(out), "\n") {
		from, to, ok := strings.Cut(strings.TrimRight(line, "\r"), " -> ")
		if !ok {
			continue
		}
		for i, side := range []string{from, to} {
			name, attrs := splitAttributes(side)
			if name == "" {
				continue
			}
			g.nodes[name] = true
			if i == 0 && name == "main.main" {
				g.hasMainRoot = true
			}
			if attrs["ReflectMethod"] && isOwnSymbol(name) && !slices.Contains(g.reflectMethod, name) {
				g.reflectMethod = append(g.reflectMethod, name)
			}
		}
	}
	return g
}

// splitAttributes 拆出节点名末尾的 ` <ReflectMethod>`、` <UsedInIface>` 等属性，并去掉泛型实参 `[...]`。
func splitAttributes(side string) (string, map[string]bool) {
	attrs := map[string]bool{}
	side = strings.TrimSpace(side)
	for strings.HasSuffix(side, ">") {
		i := strings.LastIndex(side, " <")
		if i < 0 {
			break
		}
		attrs[side[i+2:len(side)-1]] = true
		side = strings.TrimSpace(side[:i])
	}
	return stripTypeArgs(side), attrs
}

func stripTypeArgs(name string) string {
	var b strings.Builder
	depth := 0
	for _, r := range name {
		switch {
		case r == '[':
			depth++
		case r == ']' && depth > 0:
			depth--
		case depth == 0:
			b.WriteRune(r)
		}
	}
	return b.String()
}

func isOwnSymbol(name string) bool {
	return strings.HasPrefix(name, "main.") || inModule(name)
}

// checkLinkAndABI 在临时目录按 Win7 交付参数编译 aps-solver.exe，核对 L1～L3 与 PE ABI。
func checkLinkAndABI(dir, goBin string, static *staticResult) ([]diag, string, error) {
	tmp, err := os.MkdirTemp("", "gatecheck-link-")
	if err != nil {
		return nil, "", err
	}
	defer os.RemoveAll(tmp)
	exe := filepath.Join(tmp, "aps-solver.exe")
	cmd := goCommand(dir, goBin, windowsTarget.env(), "build",
		"-gcflags="+modulePath+"/...=-l", "-ldflags=-dumpdep", "-o", exe, "./cmd/aps-solver")
	var output bytes.Buffer
	cmd.Stdout, cmd.Stderr = &output, &output
	if err := cmd.Run(); err != nil {
		return []diag{place{file: "cmd/aps-solver", line: 1, col: 1}.diag("L1",
			fmt.Sprintf("windows/amd64 编译 aps-solver.exe 失败：%v\n%s", err, tail(output.String(), 40)),
			"修正编译错误后重跑", "禁止跳过链接核对或改用其他构建参数绕过")}, "[gatecheck] 链接：编译失败", nil
	}
	g := parseDumpdep(output.Bytes())
	out, checked := linkDiags(g, static)
	abiDiags, abiSummary, err := checkPE(exe)
	if err != nil {
		return nil, "", err
	}
	out = append(out, abiDiags...)
	summary := fmt.Sprintf("[gatecheck] 链接：依赖图节点 %d 个，核对可达函数 %d 个，ReflectMethod 命中 %d 个；%s",
		len(g.nodes), checked, len(g.reflectMethod), abiSummary)
	return out, summary, nil
}

// linkDiags：L1 依赖图必须以 main.main 为根；L2 本模块符号不得带 ReflectMethod；
// L3 T3 判为可达的每个函数都必须以它的链接符号（linkerSymbol）精确存活在链接结果里。第二个结果是 L3 实际核对的可达函数个数：
// 类型检查没通过（static.typed 为假）时没有可信的可达集，不核对 L3，个数为 0。
func linkDiags(g depGraph, static *staticResult) ([]diag, int) {
	var out []diag
	at := place{file: "cmd/aps-solver", line: 1, col: 1}
	if !g.hasMainRoot {
		out = append(out, at.diag("L1", "-dumpdep 输出里没有 `main.main ->` 根边（输出为空或格式变化）",
			"确认链接参数含 -dumpdep 且 cmd/aps-solver 是 main 包", "禁止在依赖图为空时放行"))
	}
	for _, name := range g.reflectMethod {
		out = append(out, at.diag("L2", "链接依赖图中本模块符号 "+name+" 带 <ReflectMethod>",
			"去掉经反射按名调用方法的代码路径", "禁止用 unsafe 或 linkname 隐藏反射调用"))
	}
	if !static.typed {
		return out, 0
	}
	reached := static.facts.reachedOn(windowsTarget)
	for _, key := range sortedKeys(reached) {
		fn := static.facts.funcs[key]
		if !g.nodes[fn.symbol] {
			out = append(out, fn.at.diag("L3", "函数 "+fn.display+" 被静态分析判为可达，但链接器未保留符号 "+fn.symbol,
				"删除这段被编译器证明执行不到的代码（如常量假条件分支里的调用）",
				"禁止加假调用让符号存活"))
		}
	}
	return out, len(reached)
}

func tail(s string, lines int) string {
	parts := strings.Split(strings.TrimRight(s, "\n"), "\n")
	if len(parts) > lines {
		parts = parts[len(parts)-lines:]
	}
	return strings.Join(parts, "\n")
}
