package main

import (
	"fmt"
	"go/ast"
	"go/token"
	"go/types"
	"slices"
	"strconv"
	"strings"
)

// reflectBinaryFuncs 是 encoding/binary 中按反射编解码任意值的包级函数。
var reflectBinaryFuncs = map[string]bool{"Read": true, "Write": true, "Size": true, "Encode": true, "Decode": true, "Append": true}

// checkImports 核对每个已登记运行时包的导入是否在该层允许清单内（未登记的目录由分层登记检查报出）。
func (ps *pass) checkImports() {
	for _, imp := range ps.imports {
		p := imp.pkg
		l, ok := layers[p.rel]
		if !ok {
			continue
		}
		path, _ := strconv.Unquote(imp.spec.Path.Value) // 解析器已保证导入路径是合法字符串字面量
		if slices.Contains(l.allowed, path) {
			continue
		}
		at := ps.prog.place(imp.spec.Pos())
		switch {
		case permanentlyBanned[path]:
			ps.report(at.diag("T1", "运行时包 "+p.rel+" 导入永久禁用的 "+path,
				"整数微秒与 encoding/binary 定长方法逐字段编解码，内部数据按具体类型直接传递",
				"禁止把它登记进分层允许清单，也禁止换用其他反射或文本序列化库"))
		case path == "time" && isInternal(p.rel):
			ps.report(at.diag("T1", "核心包 "+p.rel+" 导入 time",
				"耗时采样只放 cmd/aps-solver 外壳层，核心包只收整数微秒入参",
				"禁止在核心包读取挂钟时间或把 time.Duration 混进计算"))
		default:
			ps.report(at.diag("T1",
				fmt.Sprintf("%s 导入 %s，不在该层允许清单 [%s] 内", p.rel, path, strings.Join(l.allowed, " ")),
				"把这项依赖放到允许它的层；确属本层职责就在 cmd/gatecheck/layers.go 登记",
				"禁止经其他包中转导入或复制标准库代码绕过分层"))
		}
	}
}

// checkBannedCalls 禁止运行时包引用反射版 encoding/binary 函数与内置 recover（按单元语法先序逐个标识符核对）。
func (ps *pass) checkBannedCalls() {
	for _, u := range ps.units {
		info := u.pkg.info
		ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
			id, ok := n.(*ast.Ident)
			if !ok {
				return true
			}
			switch obj := info.Uses[id].(type) {
			case *types.Func:
				if obj.Pkg() != nil && obj.Pkg().Path() == "encoding/binary" && obj.Signature().Recv() == nil && reflectBinaryFuncs[obj.Name()] {
					ps.report(ps.prog.place(id.Pos()).diag("T1", "调用反射版 encoding/binary."+obj.Name(),
						"用 binary.LittleEndian.Uint32、AppendUint64 等定长方法逐字段编解码",
						"禁止改用 unsafe 指针强转或自写反射遍历"))
				}
			case *types.Builtin:
				if obj.Name() == "recover" {
					ps.report(ps.prog.place(id.Pos()).diag("T1", "调用内置 recover",
						"让 panic 直接终止进程，宿主按非零退出码处理；可预期的失败在准入处返回拒绝码",
						"禁止用 recover 把内部缺陷降级成默认结果继续服务"))
				}
			}
			return true
		})
	}
}

// checkCoreDeterminism 禁止核心包出现浮点/复数类型与常量，以及 range 遍历 map：每个核心包声明单元在它的每个层 1 实例下按语法
// 先序核对（没有实例的泛型声明按约束投影；外壳以浮点实参实例化核心包泛型时，在泛型声明里报出），浮点同一行只报第一处。
func (ps *pass) checkCoreDeterminism() {
	floatLines := map[string]bool{}
	reportFloat := func(pos token.Pos, what string) {
		at := ps.prog.place(pos)
		line := fmt.Sprintf("%s:%d", at.file, at.line)
		if floatLines[line] {
			return
		}
		floatLines[line] = true
		ps.report(at.diag("T1", "核心包出现浮点："+what,
			"全程用 int64 微秒或整数比例运算；展示用的小数在 Python 出口换算一次",
			"禁止经 float 中转再取整，也禁止把浮点运算挪到其他 internal 包"))
	}
	for _, u := range ps.units {
		if !isInternal(u.pkg.rel) {
			continue
		}
		for _, e := range ps.envs(u) {
			info := e.info()
			ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
				switch n := n.(type) {
				case *ast.BasicLit:
					if n.Kind == token.FLOAT || n.Kind == token.IMAG {
						reportFloat(n.Pos(), "字面量 "+n.Value)
					}
				case *ast.RangeStmt:
					if slices.ContainsFunc(e.concrete(e.eval(n.X)), isMapType) {
						ps.report(ps.prog.place(n.Pos()).diag("T1", "核心包 range 遍历 map，迭代顺序不确定",
							"改用按下标组织的切片，或遍历先排好序的键切片",
							"禁止依赖 map 遍历顺序，也禁止遍历后再对结果排序来掩盖"))
					}
				}
				if x, ok := n.(ast.Expr); ok {
					if _, recorded := info.Types[x]; recorded {
						if t := e.eval(x); isFloatType(t) {
							reportFloat(x.Pos(), "表达式类型 "+t.String())
						}
					}
				}
				return true
			})
		}
	}
}

func isMapType(t types.Type) bool {
	_, ok := t.Underlying().(*types.Map)
	return ok
}

func isFloatType(t types.Type) bool {
	if t == nil {
		return false
	}
	b, ok := t.Underlying().(*types.Basic)
	return ok && b.Info()&(types.IsFloat|types.IsComplex) != 0
}

// checkInterfaceDecls 禁止核心包声明接口类型：类型声明在所属单元的任一层 1 实例下（没有实例的泛型声明按约束投影）底层是接口就报，
// 含泛型接口与别名（泛型体内 type X = T 以接口实例化时）；interface 字面量也报。只作类型参数约束的写法（ps.constraints：类型参数
// 列表里的约束，与带类型集、只能当约束用的纯约束接口声明）不经 walk，放行。
func (ps *pass) checkInterfaceDecls() {
	for _, u := range ps.units {
		if !isInternal(u.pkg.rel) {
			continue
		}
		envs := ps.envs(u)
		ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
			switch n := n.(type) {
			case *ast.TypeSpec:
				tn := u.pkg.info.Defs[n.Name].(*types.TypeName)
				if slices.ContainsFunc(envs, func(e *env) bool { return isInterface(e.apply(tn.Type())) }) {
					ps.reportInterfaceDecl(n.Pos(), n.Name.Name)
					return false
				}
			case *ast.InterfaceType:
				ps.reportInterfaceDecl(n.Pos(), "interface 字面量")
				return false
			}
			return true
		})
	}
}

func (ps *pass) reportInterfaceDecl(pos token.Pos, name string) {
	ps.report(ps.prog.place(pos).diag("T2", "核心包声明了接口类型 "+name,
		"只有一种实现就直接用具体类型；需要分派就用具名枚举加穷举 switch",
		"禁止为测试替身或预留扩展点保留单实现接口"))
}

// checkInterfaceConversions 禁止运行时包把 internal 具名类型（或含它的切片、结构体包装）装进任何接口：每个声明单元在它的每个
// 层 1 实例下核对（没有实例的泛型声明按约束投影），同一转换位置与结果序号只报第一个违规的实例；多返回值来源的各个结果分别成条。
func (ps *pass) checkInterfaceConversions() {
	type at struct {
		pos    token.Pos
		result int
	}
	for _, u := range ps.units {
		reported := map[at]bool{}
		for _, e := range ps.envs(u) {
			e.conversions(func(c conversion) {
				key := at{c.at, c.result}
				if !c.boxes() || reported[key] || !typeContains(c.src.typ, isInternalNamed, valueParts) {
					return
				}
				reported[key] = true
				which := ""
				if c.result >= 0 {
					which = fmt.Sprintf("（第 %d 个结果）", c.result+1)
				}
				ps.report(ps.prog.place(c.at).diag("T2",
					"把含内部类型的值 "+typeLabel(c.src.shape)+which+" 转成接口类型 "+typeLabel(c.dst.shape),
					"按具体类型直接传递；准入失败返回 (T, wire.AdmissionRejection, bool)",
					"禁止用 any、error、fmt.Stringer 承载内部类型，也禁止改走反射或字符串化绕过"))
			})
		}
	}
}

func isInternalNamed(t types.Type) bool {
	named, ok := t.(*types.Named)
	return ok && named.Obj().Pkg() != nil && strings.HasPrefix(named.Obj().Pkg().Path(), modulePath+"/internal/")
}
