package main

import (
	"bufio"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

const modulePath = "aps/solver_go"

// layer 登记一个包目录的职责。运行时层（runtimePatterns 覆盖的 aps-solver 及其 internal 依赖）受 T1～T5 约束
// 并只许导入 allowed；工具层（构建期生成器与门禁本身）登记为空值，只受注释纪律约束。
// wireResources 标出可以直接读写 wire 结构体机台/人员/资质/停机字段的 internal 包；其余 internal 包（含未登记的）只能消费
// internal/model 准入翻译后的 model.ResourceID 与判定结果。
type layer struct {
	allowed       []string
	wireResources bool
}

// layers 是 solver_go 全部包目录的唯一登记表；新增目录必须先在这里定层。
var layers = map[string]layer{
	"internal/wire": {allowed: []string{"encoding/binary"}, wireResources: true},
	"internal/num":  {allowed: []string{"cmp", "math/bits"}},
	"internal/calendar": {
		allowed:       []string{modulePath + "/internal/num", modulePath + "/internal/wire", "cmp", "slices", "sort"},
		wireResources: true,
	},
	"internal/model": {
		allowed: []string{
			modulePath + "/internal/calendar", modulePath + "/internal/num", modulePath + "/internal/wire",
			"cmp", "slices", "sort",
		},
		wireResources: true,
	},
	"internal/project": {
		allowed: []string{
			modulePath + "/internal/calendar", modulePath + "/internal/wire", "cmp", "math", "slices", "sort",
		},
		wireResources: true,
	},
	"internal/eval": {allowed: []string{
		modulePath + "/internal/calendar", modulePath + "/internal/model", modulePath + "/internal/wire",
		"cmp", "slices", "sort",
	}},
	"internal/preflight": {allowed: []string{
		modulePath + "/internal/calendar", modulePath + "/internal/model", modulePath + "/internal/num",
		modulePath + "/internal/wire", "cmp", "math/bits", "slices", "sort",
	}},
	"internal/slot": {allowed: []string{
		modulePath + "/internal/calendar", modulePath + "/internal/model", "cmp", "slices", "sort",
	}},
	"internal/decode": {allowed: []string{
		modulePath + "/internal/calendar", modulePath + "/internal/model", modulePath + "/internal/num",
		modulePath + "/internal/slot", modulePath + "/internal/wire", "cmp", "math/bits", "slices", "sort",
	}},
	"internal/search": {allowed: []string{
		modulePath + "/internal/decode", modulePath + "/internal/model", modulePath + "/internal/num",
		modulePath + "/internal/wire", "cmp", "math/bits", "runtime", "slices", "sort", "sync",
	}},
	"cmd/aps-solver": {allowed: []string{
		modulePath + "/internal/wire", modulePath + "/internal/project", modulePath + "/internal/eval",
		modulePath + "/internal/preflight", modulePath + "/internal/search", "bufio", "encoding/binary", "io", "os",
		"time",
	}},
	"cmd/gatecheck": {},
	"cmd/wiregen":   {},
}

// permanentlyBanned 是运行时层永远不能登记进 allowed 的包：反射、unsafe、文本序列化与任意精度数。
var permanentlyBanned = map[string]bool{
	"reflect": true, "unsafe": true, "encoding/json": true, "encoding/gob": true, "encoding/xml": true,
	"text/template": true, "html/template": true, "math/big": true,
}

// openIndexTypes 按包级类型身份（导入路径.类型名）登记带哨兵常量的开放整数索引：取值是运行时下标，哨兵常量不构成
// 封闭枚举，switch 可以混用哨兵与变量 case，不受 T5 穷举与枚举 default 检查。只认登记的包级类型，函数内同名局部类型不借用；
// 新增同类句柄类型在这里登记。
var openIndexTypes = map[string]bool{modulePath + "/internal/model.ResourceID": true}

func isInternal(rel string) bool { return strings.HasPrefix(rel, "internal/") }

// inModule 判断导入路径（或以它开头的链接符号）属于本模块。
func inModule(path string) bool { return strings.HasPrefix(path, modulePath+"/") }

// isDomain 判断 rel 是否是领域计算包：internal 下除协议层 internal/wire 外的包。
// T3 的签名禁 error 与 -mutate 的变异核验都按它自动覆盖新增的领域包。
func isDomain(rel string) bool { return isInternal(rel) && rel != "internal/wire" }

type goMod struct {
	goVersion string
	diags     []diag
}

// readGoMod 核对 module 路径、读出 go 版本，并对每条 require 报 T1。
func readGoMod(dir string) (goMod, error) {
	f, err := os.Open(filepath.Join(dir, "go.mod"))
	if err != nil {
		return goMod{}, err
	}
	defer f.Close()
	var mod goMod
	module := ""
	scanner := bufio.NewScanner(f)
	for line := 1; scanner.Scan(); line++ {
		text := scanner.Text()
		if i := strings.Index(text, "//"); i >= 0 {
			text = text[:i]
		}
		fields := strings.Fields(text)
		if len(fields) == 0 {
			continue
		}
		switch fields[0] {
		case "module":
			if len(fields) == 2 {
				module = fields[1]
			}
		case "go":
			if len(fields) == 2 {
				mod.goVersion = "go" + fields[1]
			}
		case "require":
			mod.diags = append(mod.diags, place{file: "go.mod", line: line, col: 1}.diag("T1",
				"go.mod 出现 require 指令："+strings.TrimSpace(text),
				"用标准库实现所需能力，删除该 require",
				"禁止 vendor、replace 或复制第三方源码进仓绕过零依赖约束"))
		}
	}
	if err := scanner.Err(); err != nil {
		return goMod{}, err
	}
	if module != modulePath {
		return goMod{}, fmt.Errorf("go.mod 的 module 是 %q，期望 %q", module, modulePath)
	}
	if mod.goVersion == "" {
		return goMod{}, fmt.Errorf("go.mod 缺少 go 版本指令")
	}
	return mod, nil
}

// checkPackageLayout 要求 files（goFilesByDir 列出的模块根 dir 下的 .go 文件）里每个含 .go 文件的目录都在分层表里登记。
func checkPackageLayout(dir string, files map[string][]string) []diag {
	var out []diag
	for _, pkgDir := range sortedKeys(files) {
		rel := relPath(dir, pkgDir)
		if _, ok := layers[rel]; ok {
			continue
		}
		out = append(out, place{file: relPath(dir, files[pkgDir][0]), line: 1, col: 1}.diag("T1",
			"包目录 "+rel+" 未在 gatecheck 分层表登记",
			"在 cmd/gatecheck/layers.go 的 layers 中为它定层（运行时层写明允许导入的包）",
			"禁止把代码放进未登记目录、testdata 或下划线目录逃避分层检查"))
	}
	return out
}

// goFilesByDir 按目录列出模块内全部 .go 文件（含测试，目录内按名排序），
// 跳过 go 命令同样忽略的 testdata、点号与下划线目录。
func goFilesByDir(dir string) (map[string][]string, error) {
	files := map[string][]string{}
	err := filepath.WalkDir(dir, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			name := d.Name()
			if path != dir && (name == "testdata" || strings.HasPrefix(name, ".") || strings.HasPrefix(name, "_")) {
				return filepath.SkipDir
			}
			return nil
		}
		if strings.HasSuffix(d.Name(), ".go") {
			files[filepath.Dir(path)] = append(files[filepath.Dir(path)], path)
		}
		return nil
	})
	return files, err
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}
