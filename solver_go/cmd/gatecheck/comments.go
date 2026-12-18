package main

import (
	"go/ast"
	"go/parser"
	"go/token"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

// 词表写在字符串里而不是注释里，门禁扫描自己的源码时不会自我命中。
var (
	// suppressionWords：屏蔽检查器的指令与留待以后的标记。
	suppressionWords = regexp.MustCompile(`(?i)\b(nolint|noqa|lint:ignore|todo|fixme|hack|xxx)\b`)
	// excuseWords：替绕路实现开脱的说法。
	excuseWords = regexp.MustCompile(`(?i)(为了兼容|兜底|防御性|临时绕过|workaround|just in case)`)
	// invariantMarker：声明结构无法表达的不变量。
	invariantMarker = regexp.MustCompile(`(Invariant:|不变量[:：])`)
	// testRef：注释里引用的测试或模糊测试，形如 [TestXxx]、[FuzzXxx]；名字与 Go 标识符同口径，可含 Unicode 字母与数字。
	testRef = regexp.MustCompile(`\[((?:Test|Fuzz)[\p{L}\p{Nd}_]*)\]`)
)

// checkComments 对 byDir（goFilesByDir 列出的模块根 dir 下全部 .go 文件，含测试与生成代码）执行注释纪律：
// C1 禁屏蔽指令与待办标记，C2 禁开脱说法，C3 不变量注释必须引用同包测试里真实存在的 [TestXxx]/[FuzzXxx]。
func checkComments(dir string, byDir map[string][]string) ([]diag, error) {
	var out []diag
	for _, pkgDir := range sortedKeys(byDir) {
		fset := token.NewFileSet()
		var files []*ast.File
		tests := map[string]bool{}
		for _, path := range byDir[pkgDir] {
			f, err := parser.ParseFile(fset, path, nil, parser.ParseComments|parser.SkipObjectResolution)
			if err != nil {
				return nil, err
			}
			files = append(files, f)
			if strings.HasSuffix(path, "_test.go") {
				addTestEntries(f, tests)
			}
		}
		for _, f := range files {
			for _, group := range f.Comments {
				out = append(out, checkCommentGroup(fset, dir, filepath.Base(pkgDir), group, tests)...)
			}
		}
	}
	return out, nil
}

// addTestEntries 登记同包 *_test.go 中符合 go test 签名规则的测试与模糊测试入口（checkComments 只把同一目录下的 *_test.go
// 交给它，含外部测试包 xxx_test）：TestXxx(t *testing.T) 与 FuzzXxx(f *testing.F)，即无接收者、恰好一个参数、没有返回值、
// 前缀后不紧跟小写字母；参数类型同 go test 一样只认 *T 或 *<包>.T 的写法，所以 TestMain(m *testing.M) 与无参 helper 都不算。
func addTestEntries(f *ast.File, tests map[string]bool) {
	for _, d := range f.Decls {
		fd, ok := d.(*ast.FuncDecl)
		if !ok || fd.Recv != nil || fd.Type.Params.NumFields() != 1 || fd.Type.Results.NumFields() != 0 {
			continue
		}
		name, arg := fd.Name.Name, ""
		switch {
		case hasTestPrefix(name, "Test"):
			arg = "T"
		case hasTestPrefix(name, "Fuzz"):
			arg = "F"
		default:
			continue
		}
		if isPointerTo(fd.Type.Params.List[0].Type, arg) {
			tests[name] = true
		}
	}
}

// hasTestPrefix 判断入口名以 prefix 开头，且其后为空或不是小写字母。
func hasTestPrefix(name, prefix string) bool {
	if !strings.HasPrefix(name, prefix) {
		return false
	}
	rest := name[len(prefix):]
	r, _ := utf8.DecodeRuneInString(rest)
	return rest == "" || !unicode.IsLower(r)
}

// isPointerTo 判断类型表达式是否写作 *name 或 *<包>.name。
func isPointerTo(e ast.Expr, name string) bool {
	star, ok := e.(*ast.StarExpr)
	if !ok {
		return false
	}
	switch x := star.X.(type) {
	case *ast.Ident:
		return x.Name == name
	case *ast.SelectorExpr:
		return x.Sel.Name == name
	}
	return false
}

func checkCommentGroup(fset *token.FileSet, dir, pkgName string, group *ast.CommentGroup, tests map[string]bool) []diag {
	var out []diag
	var marker *ast.Comment
	var refs []string
	for _, c := range group.List {
		at := placeOf(fset, dir, c.Pos())
		if m := suppressionWords.FindString(c.Text); m != "" {
			out = append(out, at.diag("C1", "注释含屏蔽指令或待办标记 "+m,
				"现在就修好这处问题，或删掉这条注释",
				"禁止用屏蔽指令压掉检查，也禁止换个写法继续留待办"))
		}
		if m := excuseWords.FindString(c.Text); m != "" {
			out = append(out, at.diag("C2", "注释含开脱说法“"+m+"”",
				"按共同机制在源头改正这段实现，注释只留结构表达不了的不变量",
				"禁止换同义词继续替绕路实现辩护"))
		}
		if marker == nil && invariantMarker.MatchString(c.Text) {
			marker = c
		}
		for _, m := range testRef.FindAllStringSubmatch(c.Text, -1) {
			refs = append(refs, m[1])
		}
	}
	if marker == nil {
		return out
	}
	at := placeOf(fset, dir, marker.Pos())
	if len(refs) == 0 {
		out = append(out, at.diag("C3", "不变量注释没有引用同包测试",
			"在同一段注释里写明锁住它的测试，如 [TestXxx] 或 [FuzzXxx]",
			"禁止删掉不变量说明来规避，也禁止引用不存在的测试名"))
	}
	for _, ref := range refs {
		if !tests[ref] {
			out = append(out, at.diag("C3", "不变量注释引用的 ["+ref+"] 不在包 "+pkgName+" 的 *_test.go 里",
				"补上真实锁住该不变量的同名测试，或改为引用已有测试",
				"禁止写空测试凑名字"))
		}
	}
	return out
}
