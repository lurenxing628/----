package main

import (
	"go/ast"
	"go/types"
	"strings"
)

// constArgs 是一个 internal 函数在全部生产调用点上的实参字面量；任一处把它当值引用（或经方法表达式调用）就不评估。
type constArgs struct {
	params  []place
	names   []string
	display string
	sites   map[string][]string
	escapes bool
}

// collectConstArgFacts 记下 internal 函数每个调用点上各固定形参的字面量（非字面量记空串），跨平台合并后再判定。每个单元在它的
// 每个层 1 实例（没有实例的泛型声明按约束投影）下按语法先序逐个核对引用函数的标识符，被引用的函数取调用解析（resolve）的结论：
// 是一次调用的被调（callOf）就登记调用点，当值引用或经方法表达式调用就不评估。解析不出具体方法的抽象方法引用让本模块同名的方法
// 都不评估；层 2 里经接口值执行的方法（pass.dynamic）也不评估——它们的实参不止来自这些调用点。
func (ps *pass) collectConstArgFacts() {
	keyOf := func(n *funcNode) string { return ps.prog.place(n.decl.Name.Pos()).String() }
	for _, n := range ps.nodes {
		if !isInternal(n.pkg.rel) || ps.facts.constArgs[keyOf(n)] != nil {
			continue
		}
		ca := &constArgs{display: funcDisplay(n), sites: map[string][]string{}}
		sig := n.obj.Signature()
		fixed := sig.Params().Len()
		if sig.Variadic() {
			fixed--
		}
		for i := 0; i < fixed; i++ {
			ca.params = append(ca.params, ps.prog.place(sig.Params().At(i).Pos()))
			ca.names = append(ca.names, sig.Params().At(i).Name())
		}
		ps.facts.constArgs[keyOf(n)] = ca
	}
	unresolved := map[string]bool{}
	for _, u := range ps.units {
		for _, e := range ps.envs(u) {
			info := e.info()
			ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
				id, ok := n.(*ast.Ident)
				if !ok {
					return true
				}
				if _, ok := info.Uses[id].(*types.Func); !ok {
					return true
				}
				fn := e.resolve(id)
				if abstract(fn) {
					unresolved[id.Name] = true
					return true
				}
				node := ps.decls[fn]
				if node == nil || !isInternal(node.pkg.rel) {
					return true
				}
				ca := ps.facts.constArgs[keyOf(node)]
				call, called := ps.callOf[id]
				if !called || ps.isMethodExpr(info, id) {
					ca.escapes = true
					return true
				}
				literals := make([]string, len(ca.params))
				ops := e.args(call)
				for i := range literals {
					literals[i] = literalKey(info, ops[i].x) // 多返回值实参展开出的结果不是字面量
				}
				ca.sites[ps.prog.place(call.Pos()).String()] = literals
				return true
			})
		}
	}
	for _, n := range ps.nodes {
		if isInternal(n.pkg.rel) && n.obj.Signature().Recv() != nil && (ps.dynamic[n.obj] || unresolved[n.obj.Name()]) {
			ps.facts.constArgs[keyOf(n)].escapes = true
		}
	}
}

// isMethodExpr 判断标识符 id 是方法表达式（T.M、(*T).M）选中的方法：经它调用时实参比形参多出在前的接收者。
func (ps *pass) isMethodExpr(info *types.Info, id *ast.Ident) bool {
	s, ok := info.Selections[ps.selOf[id]]
	return ok && s.Kind() == types.MethodExpr
}

// literalKey 是基本字面量或预声明 true/false 的规范写法；其余表达式返回空串。
func literalKey(info *types.Info, e ast.Expr) string {
	switch e := ast.Unparen(e).(type) {
	case *ast.BasicLit:
		return e.Kind.String() + ":" + info.Types[e].Value.ExactString()
	case *ast.Ident:
		if c, ok := info.Uses[e].(*types.Const); ok && c.Parent() == types.Universe && (c.Name() == "true" || c.Name() == "false") {
			return "bool:" + c.Name()
		}
	}
	return ""
}

func (ca *constArgs) diags() []diag {
	if ca.escapes || len(ca.sites) == 0 {
		return nil
	}
	var out []diag
	for i, at := range ca.params {
		first := ""
		same := true
		for _, literals := range ca.sites {
			lit := literals[i]
			if lit == "" || (first != "" && lit != first) {
				same = false
				break
			}
			first = lit
		}
		if same {
			value := first[strings.Index(first, ":")+1:]
			out = append(out, at.diag("T4",
				"函数 "+ca.display+" 的形参 "+ca.names[i]+" 在全部生产调用点都传同一字面量 "+value,
				"删除该形参，在函数体内直接使用这个值，并删掉它控制的死分支",
				"禁止保留恒定开关参数，也禁止改成默认参数结构或包级变量继续分叉"))
		}
	}
	return out
}
