package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"strconv"
	"strings"
)

// recordFuncFacts 把本平台的函数声明与可达性写进跨平台事实：函数的任一实例可达即可达。链接符号只取 windows/amd64 上的（L3 只在
// 那张依赖图里核对，init 的序号随平台的源文件集变化）。
func (ps *pass) recordFuncFacts() {
	for _, n := range ps.nodes {
		at := ps.prog.place(n.decl.Name.Pos())
		key := at.String()
		fact := ps.facts.funcs[key]
		fact.at, fact.display = at, funcDisplay(n)
		if ps.prog.target == windowsTarget {
			fact.symbol = linkerSymbol(n)
		}
		ps.facts.funcs[key] = fact
		if ps.hasReached(n.unit) {
			ps.facts.reached[key] = true
			ps.facts.reachedOn(ps.prog.target)[key] = true
		}
	}
}

func funcDisplay(n *funcNode) string { return n.pkg.rel + "." + qualifiedName(n) }

// linkerSymbol 是函数在 -dumpdep 依赖图中的名字（泛型实参已去掉）。顶层 func init() 是 <包>.init.<序号>：编译器按本平台源文件顺序与
// 声明顺序从 0 编号（funcNode.init），函数体为空的 init 照样占号却不生成符号；包级 var 的动态初始化另成无序号的 <包>.init。
func linkerSymbol(n *funcNode) string {
	pkgSym := n.pkg.path
	if n.pkg.types.Name() == "main" {
		pkgSym = "main"
	}
	if n.init >= 0 {
		return pkgSym + ".init." + strconv.Itoa(n.init)
	}
	return pkgSym + "." + qualifiedName(n)
}

// qualifiedName 是函数名；方法前加接收者原始声明的类型名（receiverNamed：经别名声明的接收者按它指向的类型，泛型接收者
// 不带类型参数），指针接收者写作 (*T)，与链接器的符号同形。
func qualifiedName(n *funcNode) string {
	recv := n.obj.Signature().Recv()
	if recv == nil {
		return n.decl.Name.Name
	}
	named, ptr := receiverNamed(recv.Type())
	if ptr {
		return "(*" + named.Obj().Name() + ")." + n.decl.Name.Name
	}
	return named.Obj().Name() + "." + n.decl.Name.Name
}

var errorType = types.Universe.Lookup("error").Type()

// isErrorType：t 是预声明的 error 接口。
func isErrorType(t types.Type) bool { return types.Identical(t, errorType) }

// checkDomainSignatures 要求每个领域包（isDomain）的函数、方法与函数字面量签名按 withMethods 口径递归不含 error（接口方法签名与
// 内嵌类型里的 error 一并算在签名里）：形参与结果在每个声明单元的每个层 1 实例下核对（没有实例的泛型声明按约束投影），同一签名
// 位置只报一次，报错保留源码写法并注明违规的实例；类型参数表另由 checkConstraints 与实例无关地核对。
func (ps *pass) checkDomainSignatures() {
	reported := map[token.Pos]bool{}
	for _, u := range ps.units {
		if !isDomain(u.pkg.rel) {
			continue
		}
		if fd, ok := u.node.(*ast.FuncDecl); ok {
			ps.checkConstraints(u, fd)
		}
		for _, e := range ps.envs(u) {
			info := e.info()
			ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
				var pos token.Pos
				switch fn := n.(type) {
				case *ast.FuncDecl:
					pos = fn.Name.Pos()
				case *ast.FuncLit:
					pos = fn.Pos()
				default:
					return true
				}
				if s := (shape{e.funcSig(n), declSig(info, n)}); !reported[pos] && typeContains(s.typ, isErrorType, withMethods) {
					reported[pos] = true
					ps.report(ps.prog.place(pos).diag("T3",
						u.pkg.rel+" 的函数签名含 error 接口："+typeLabel(s),
						"准入失败返回 (T, wire.AdmissionRejection, bool)，可预期的计算结局用具名枚举结果码表达，计算本身保持全函数",
						"禁止返回 error 再由调用方吞掉或降级成默认结果"))
				}
				return true
			})
		}
	}
}

// checkConstraints 要求领域函数或方法 fd（单元 u）的类型参数表不含 error：接收者的与自己的每个类型参数（u.params）的约束按
// withMethods 口径核对，与实例无关（类型参数被代入、或不出现在形参与结果里时，约束照样是签名的一部分），每个声明报一次，列出约束
// 含 error 的全部类型参数。
func (ps *pass) checkConstraints(u *unit, fd *ast.FuncDecl) {
	var bad []string
	for _, tp := range u.params {
		if typeContains(tp.Constraint(), isErrorType, withMethods) {
			bad = append(bad, "类型参数 "+tp.Obj().Name()+" 的约束 "+types.TypeString(tp.Constraint(), qualifier))
		}
	}
	if len(bad) > 0 {
		ps.report(ps.prog.place(fd.Name.Pos()).diag("T3",
			u.pkg.rel+" 的函数签名含 error 接口："+strings.Join(bad, "、"),
			"准入失败返回 (T, wire.AdmissionRejection, bool)，可预期的计算结局用具名枚举结果码表达，计算本身保持全函数",
			"禁止返回 error 再由调用方吞掉或降级成默认结果"))
	}
}

// typeReach 是 typeContains 递归穿过的类型结构。valueParts 穿过指针、容器、结构体字段、签名、具名类型的类型实参，以及本模块具名
// 类型的底层（标准库具名类型的内部不展开），供 T1 的 wire 形状与 T2 的内部类型核对；withMethods 另外进入接口的方法签名与内嵌类型、
// 并集的各项，供领域签名禁 error 看到经接口方法或约束（checkConstraints）传进签名的 error。类型参数不展开：它的约束由声明它的
// 函数的 checkConstraints 核对。
type typeReach uint8

const (
	valueParts typeReach = iota
	withMethods
)

// typeContains 判断 t 是否递归含有满足 match 的类型，按 reach 的口径穿透；每个类型只展开一次，自引用的类型与约束有限终止。
func typeContains(t types.Type, match func(types.Type) bool, reach typeReach) bool {
	seen := map[types.Type]bool{}
	var contains func(t types.Type) bool
	contains = func(t types.Type) bool {
		t = types.Unalias(t)
		if match(t) {
			return true
		}
		if seen[t] {
			return false
		}
		seen[t] = true
		switch t := t.(type) {
		case *types.Named:
			for arg := range t.TypeArgs().Types() {
				if contains(arg) {
					return true
				}
			}
			if t.Obj().Pkg() != nil && inModule(t.Obj().Pkg().Path()) {
				return contains(t.Underlying())
			}
		case *types.Pointer:
			return contains(t.Elem())
		case *types.Slice:
			return contains(t.Elem())
		case *types.Array:
			return contains(t.Elem())
		case *types.Map:
			return contains(t.Key()) || contains(t.Elem())
		case *types.Chan:
			return contains(t.Elem())
		case *types.Struct:
			for field := range t.Fields() {
				if contains(field.Type()) {
					return true
				}
			}
		case *types.Signature:
			return contains(t.Params()) || contains(t.Results())
		case *types.Tuple:
			for v := range t.Variables() {
				if contains(v.Type()) {
					return true
				}
			}
		case *types.Interface:
			if reach == withMethods {
				for m := range t.ExplicitMethods() {
					if contains(m.Type()) {
						return true
					}
				}
				for embedded := range t.EmbeddedTypes() {
					if contains(embedded) {
						return true
					}
				}
			}
		case *types.Union:
			if reach == withMethods {
				for term := range t.Terms() {
					if contains(term.Type()) {
						return true
					}
				}
			}
		}
		return false
	}
	return contains(t)
}

func qualifier(p *types.Package) string { return p.Name() }

// typeLabel 是报错里类型 s 的写法：保留源码里的写法，本环境的绑定把它实例化成别的类型时在后面注明。写法里没有类型参数、实际类型
// 与它 types.Identical 时（别名按声明右侧求值后展开成的同一个类型）不是实例化，不注明。
func typeLabel(s shape) string {
	written := types.TypeString(s.shown, qualifier)
	if !hasTypeParam(s.shown) && types.Identical(s.typ, s.shown) {
		return written
	}
	if actual := types.TypeString(s.typ, qualifier); actual != written {
		return written + "（实例化为 " + actual + "）"
	}
	return written
}
