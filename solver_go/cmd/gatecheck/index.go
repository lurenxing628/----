package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"slices"
)

// unit 是一个声明单元：顶层函数或方法、包级 type/var/const 的每个 spec，以及函数里声明的局部泛型类型与捕获了外层类型参数的
// 局部类型。params 是代入它的绑定所覆盖的类型参数：方法先列接收者的、再列自己的，局部类型先列外层声明的、再列自己的；前 inherited
// 个不由本声明书写约束。instances 是它在层 1 的全部具体实例，按发现顺序排列；非泛型单元恰有一个空绑定实例。
type unit struct {
	pkg       *pkg
	node      ast.Node   // *ast.FuncDecl、*ast.TypeSpec 或 *ast.ValueSpec
	name      *ast.Ident // 函数或类型的名字；ValueSpec 为 nil
	params    []*types.TypeParam
	inherited int
	local     bool
	alias     bool
	methods   []*unit // 泛型具名类型上不带自己类型参数的方法：类型的每个实例都带出它们按同一组实参的实例
	locals    []*unit // 本声明语法里直接声明的局部单元
	instances []*instance
	projected []*env // 没有层 1 实例时的约束投影（惰性构造一次，projectedDone 之后有效）
	envs      []*env // 本单元已建的全部求值环境，每组实参（sameArgs）一个（envOf）

	projectedDone bool
}

// instance 是一个声明单元在一组具体类型实参下的实例（层 1 实例图的节点）；calls 与 types 是它的语法在这组实参下引用到的
// 函数/方法实例与类型/别名实例。
type instance struct {
	*env
	calls []*instance
	types []*instance
}

// funcNode 是一个运行时包里声明的非测试函数或方法（名字不是 _）。init 是顶层 func init() 在本包里按源文件顺序与声明顺序的编号
// （从 0 起，空函数体同样占号），其余函数为 -1。
type funcNode struct {
	*unit
	decl *ast.FuncDecl
	obj  *types.Func
	init int
}

// fileImport 是运行时包源文件里的一条导入。
type fileImport struct {
	pkg  *pkg
	spec *ast.ImportSpec
}

// varDef 是一个变量取类型的唯一来源，求值不经同一声明里别的变量：写出了类型时是类型写法 typ（var 声明的类型，函数声明与函数字面量
// 的接收者、形参与具名结果的类型，可变形参写作 ...T；单类型分支的类型 switch 变量是分支写的类型）；不写类型时是登记时与它配平的
// 那一个右值 value（单值、多返回值调用的一个结果或逗号 ok 的值与 ok 项；多类型分支与 default 的类型 switch 变量是被断言的值），
// 或 range 子句产出的键或值（rng，elem 表示值）。
type varDef struct {
	typ   ast.Expr
	value operand
	rng   *ast.RangeStmt
	elem  bool
}

// typeDecl 是本模块一个类型声明（具名类型或别名）：右侧类型写法在 unit 里求值（declType）——类型声明单元是它自己，不成单元的
// 函数内局部类型与别名是所在的单元（没有类型参数）。
type typeDecl struct {
	spec *ast.TypeSpec
	unit *unit
}

// elidedLit 是省略了类型的元素字面量所在的外层复合字面量，key 表示它是 map 字面量的键。
type elidedLit struct {
	outer *ast.CompositeLit
	key   bool
}

func isInitDecl(fd *ast.FuncDecl) bool { return fd.Recv == nil && fd.Name.Name == "init" }

// typeParamsOf 是类型声明（具名类型或别名）的类型参数。
func typeParamsOf(tn *types.TypeName) []*types.TypeParam {
	if alias, ok := tn.Type().(*types.Alias); ok {
		return slices.Collect(alias.TypeParams().TypeParams())
	}
	return slices.Collect(tn.Type().(*types.Named).TypeParams().TypeParams())
}

// isConstraintDecl：类型声明的底层是只能当约束用的接口（带类型集）；类型参数及其别名不是接口声明。
func isConstraintDecl(tn *types.TypeName) bool {
	if isTypeParam(tn.Type()) {
		return false
	}
	iface, ok := tn.Type().Underlying().(*types.Interface)
	return ok && !iface.IsMethodSet()
}

// buildIndex 一次扫描全部源文件，登记导入、声明单元、约束子树与可达性的根（aps-solver 的 main、各包 init 与包级 var），再展开
// 层 1：全部非泛型单元的空绑定实例与全部泛型单元语法里的闭合引用是种子。
func (ps *pass) buildIndex() {
	type method struct {
		u     *unit
		owner types.Object
	}
	var methods []method
	for _, p := range ps.prog.pkgs {
		inits := 0
		for _, f := range p.files {
			for _, spec := range f.Imports {
				ps.imports = append(ps.imports, fileImport{pkg: p, spec: spec})
			}
			for _, d := range f.Decls {
				switch d := d.(type) {
				case *ast.FuncDecl:
					fn := p.info.Defs[d.Name].(*types.Func)
					sig := fn.Signature()
					u := ps.addUnit(&unit{pkg: p, node: d, name: d.Name, inherited: sig.RecvTypeParams().Len(),
						params: slices.Concat(slices.Collect(sig.RecvTypeParams().TypeParams()), slices.Collect(sig.TypeParams().TypeParams()))}, fn)
					if u.inherited > 0 && len(u.params) == u.inherited {
						named, _ := receiverNamed(sig.Recv().Type())
						methods = append(methods, method{u, named.Origin().Obj()})
					}
					isMain := d.Recv == nil && d.Name.Name == "main" && p.rel == "cmd/aps-solver"
					if isMain {
						ps.facts.hasMain = true
					}
					if isMain || isInitDecl(d) {
						ps.roots = append(ps.roots, u)
					}
					if d.Name.Name != "_" {
						n := &funcNode{unit: u, decl: d, obj: fn, init: -1}
						ps.nodes = append(ps.nodes, n)
						if isInitDecl(d) {
							n.init = inits
							inits++
						} else {
							ps.decls[fn] = n
						}
					}
				case *ast.GenDecl:
					for _, spec := range d.Specs {
						switch s := spec.(type) {
						case *ast.TypeSpec:
							tn := p.info.Defs[s.Name].(*types.TypeName)
							ps.addUnit(&unit{pkg: p, node: s, name: s.Name, params: typeParamsOf(tn), alias: tn.IsAlias()}, tn)
						case *ast.ValueSpec:
							u := ps.addUnit(&unit{pkg: p, node: s}, nil)
							if d.Tok == token.VAR {
								ps.roots = append(ps.roots, u)
								for _, name := range s.Names {
									ps.pkgVars[p.info.Defs[name].(*types.Var)] = u
								}
							}
						}
					}
				}
			}
		}
	}
	for _, m := range methods {
		owner := ps.unitOf[m.owner]
		owner.methods = append(owner.methods, m.u)
	}
	for _, u := range ps.units {
		if fd, ok := u.node.(*ast.FuncDecl); ok && u.inherited > 0 {
			ps.receiverBounds(u, fd)
		}
	}
	for _, u := range ps.units {
		if len(u.params) == 0 {
			ps.intern(u, nil)
		}
	}
	for _, u := range ps.units {
		if len(u.params) > 0 {
			ps.seed(u)
		}
	}
	ps.expand()
}

// addUnit 登记单元 u 及其语法里的约束子树（每个类型参数列表、每个纯约束接口声明）、局部单元（局部泛型类型，以及外层有类型参数时
// 的每个局部类型与别名：它们按外层实例的实参另行实例化），以及表达式求值要用的索引：每个变量的唯一来源（varDef）、类型声明（具名
// 类型与别名，typeDecl）、类型参数的约束写法（paramBound）、泛型引用处写出的类型实参、作为值的泛型函数所在的赋值语境（inferSite）、
// 省略类型的元素字面量所在的外层字面量、被调用的函数标识符所在的调用、选择表达式的选择子。
func (ps *pass) addUnit(u *unit, obj types.Object) *unit {
	ps.units = append(ps.units, u)
	if obj != nil {
		ps.unitOf[obj] = u
	}
	info := u.pkg.info
	define := func(id *ast.Ident, def varDef) {
		if v, ok := info.Defs[id].(*types.Var); ok {
			ps.defs[v] = def
		}
	}
	// typed 登记签名 vars 的变量按字段写出的类型（fieldTypes）。
	typed := func(list *ast.FieldList, vars *types.Tuple) {
		for i, typ := range fieldTypes(list) {
			ps.defs[vars.At(i)] = varDef{typ: typ}
		}
	}
	// bounds 把类型参数表 list 登记为约束子树，并登记其中每个类型参数的约束写法（在本单元里求值）。
	bounds := func(list *ast.FieldList) {
		ps.constraints[list] = true
		for _, field := range list.List {
			for _, name := range field.Names {
				ps.bounds[info.Defs[name].Type().(*types.TypeParam)] = paramBound{expr: field.Type, unit: u}
			}
		}
	}
	// expect 登记作为值使用的泛型函数或方法引用 x 所在的赋值语境（at 的第 i 个位置）。
	expect := func(x ast.Expr, at ast.Node, i int) {
		if id, ok := genericValue(info, x); ok {
			ps.sites[id] = inferSite{at: at, i: i}
		}
	}
	elide := func(outer *ast.CompositeLit, e ast.Expr, key bool) {
		if lit, ok := e.(*ast.CompositeLit); ok && lit.Type == nil {
			ps.elided[lit] = elidedLit{outer: outer, key: key}
		}
	}
	var stack []ast.Node // 祖先栈：return 所在的函数
	ast.Inspect(u.node, func(n ast.Node) bool {
		switch n := n.(type) {
		case nil:
			stack = stack[:len(stack)-1]
			return false
		case *ast.FuncType:
			if n.TypeParams != nil {
				bounds(n.TypeParams)
			}
		case *ast.TypeSpec:
			tn := info.Defs[n.Name].(*types.TypeName)
			if isConstraintDecl(tn) {
				ps.constraints[n] = true
			}
			if n != u.node && (n.TypeParams != nil || len(u.params) > 0) {
				ps.local[n] = true
				u.locals = append(u.locals, ps.addUnit(&unit{pkg: u.pkg, node: n, name: n.Name,
					params: slices.Concat(u.params, typeParamsOf(tn)), inherited: len(u.params), local: true, alias: tn.IsAlias()}, tn))
				return false
			}
			if n.TypeParams != nil {
				bounds(n.TypeParams)
			}
			ps.typeDecls[tn] = typeDecl{spec: n, unit: u}
		case *ast.FuncDecl:
			sig := declSig(info, n)
			typed(n.Recv, types.NewTuple(sig.Recv()))
			typed(n.Type.Params, sig.Params())
			typed(n.Type.Results, sig.Results())
		case *ast.FuncLit:
			sig := declSig(info, n)
			typed(n.Type.Params, sig.Params())
			typed(n.Type.Results, sig.Results())
		case *ast.AssignStmt: // 新声明的变量以右值为来源，其余左侧（含重声明的变量）是赋值语境
			if n.Tok != token.DEFINE && n.Tok != token.ASSIGN {
				break // 复合赋值（+= 等）
			}
			for i, value := range operands(n.Rhs, len(n.Lhs)) {
				lhs := n.Lhs[i]
				if isBlank(lhs) {
					continue
				}
				if id, ok := lhs.(*ast.Ident); ok {
					if v, ok := info.Defs[id].(*types.Var); ok {
						ps.defs[v] = varDef{value: value}
						continue
					}
				}
				if len(n.Lhs) == len(n.Rhs) {
					expect(value.x, n, i)
				}
			}
		case *ast.ValueSpec:
			switch {
			case n.Type != nil:
				for _, name := range n.Names {
					define(name, varDef{typ: n.Type})
				}
				for _, x := range n.Values {
					expect(x, n, 0)
				}
			case len(n.Values) > 0: // 省略写法的常量（iota 续行）没有右值
				for i, value := range operands(n.Values, len(n.Names)) {
					define(n.Names[i], varDef{value: value})
				}
			}
		case *ast.ReturnStmt:
			fn := len(stack) - 1 // 最近的函数字面量或函数声明
			for !isFunc(stack[fn]) {
				fn--
			}
			for i, x := range n.Results {
				expect(x, stack[fn], i)
			}
		case *ast.SendStmt:
			expect(n.Value, n, 0)
		case *ast.RangeStmt:
			if n.Tok == token.DEFINE {
				for i, x := range [2]ast.Expr{n.Key, n.Value} {
					if id, ok := x.(*ast.Ident); ok {
						define(id, varDef{rng: n, elem: i == 1})
					}
				}
			}
		case *ast.TypeSwitchStmt:
			if asserted, bound := typeSwitchOperand(n); bound {
				x := single(asserted)
				for _, stmt := range n.Body.List {
					clause := stmt.(*ast.CaseClause)
					v := info.Implicits[clause].(*types.Var)
					if len(clause.List) == 1 && !info.Types[clause.List[0]].IsNil() {
						ps.defs[v] = varDef{typ: clause.List[0]}
					} else {
						ps.defs[v] = varDef{value: x}
					}
				}
			}
		case *ast.IndexExpr:
			if id, ok := instantiated(info, n.X); ok {
				ps.indices[id] = []ast.Expr{n.Index}
			}
		case *ast.IndexListExpr:
			if id, ok := instantiated(info, n.X); ok {
				ps.indices[id] = n.Indices
			}
		case *ast.CompositeLit:
			for i, elt := range n.Elts {
				if kv, ok := elt.(*ast.KeyValueExpr); ok {
					elide(n, kv.Key, true)
					elt = kv.Value
				}
				elide(n, elt, false)
				expect(elt, n, i)
			}
		case *ast.CallExpr:
			if id := calleeIdent(n); id != nil {
				ps.callOf[id] = n
			}
			for i, x := range n.Args {
				expect(x, n, i)
			}
		case *ast.SelectorExpr:
			ps.selOf[n.Sel] = n
		}
		stack = append(stack, n)
		return true
	})
	return u
}

// isFunc 判断 n 是函数声明或函数字面量。
func isFunc(n ast.Node) bool {
	switch n.(type) {
	case *ast.FuncDecl, *ast.FuncLit:
		return true
	}
	return false
}

// calleeIdent 是调用表达式里被调函数的标识符（instanceIdent）；被调的不是标识符或选择表达式时为 nil。
func calleeIdent(call *ast.CallExpr) *ast.Ident { return instanceIdent(call.Fun) }

// instanceIdent 是表达式 x 越过括号与显式实例化（f[int]、pkg.F[A, B]）后引用的标识符（refIdent）。
func instanceIdent(x ast.Expr) *ast.Ident {
	fun := ast.Unparen(x)
	switch f := fun.(type) {
	case *ast.IndexExpr:
		fun = f.X
	case *ast.IndexListExpr:
		fun = f.X
	}
	return refIdent(fun)
}

// refIdent 是表达式 x（越过括号）引用的标识符：标识符本身，或选择表达式（含包限定的标识符）的选择子；其余表达式为 nil（类型检查器的
// Uses、Instances 里查不到它）。
func refIdent(x ast.Expr) *ast.Ident {
	switch x := ast.Unparen(x).(type) {
	case *ast.Ident:
		return x
	case *ast.SelectorExpr:
		return x.Sel
	}
	return nil
}

// fieldTypes 是字段表 list 声明的每个变量依次对应的类型写法：一组名字共用一份写法，嵌入字段与不写名字的形参、结果（func (T) M()、
// func(int) T）各是一个变量；list 为 nil（没有结果的函数）时为空。
func fieldTypes(list *ast.FieldList) []ast.Expr {
	if list == nil {
		return nil
	}
	var out []ast.Expr
	for _, field := range list.List {
		for range max(len(field.Names), 1) {
			out = append(out, field.Type)
		}
	}
	return out
}

// walk 先序遍历单元 u 的语法，跳过约束子树与嵌套的局部单元（它们按自己的实例另行遍历），回调给出从单元根到当前节点的祖先栈
// （不含当前节点）；回调返回 false 时不进入子节点。全部规则都经它遍历语法，每个语法节点恰好属于一个单元。
func (ps *pass) walk(u *unit, visit func(n ast.Node, stack []ast.Node) bool) {
	var stack []ast.Node
	ast.Inspect(u.node, func(n ast.Node) bool {
		if n == nil {
			stack = stack[:len(stack)-1]
			return false
		}
		if ps.constraints[n] || (n != u.node && ps.local[n]) || !visit(n, stack) {
			return false
		}
		stack = append(stack, n)
		return true
	})
}

// parentOf 越过括号找到 n 的语法父节点，同时返回父节点眼中的那个子表达式（可能是外层括号）与父节点自己的祖先栈。n 不是单元根，
// 单元根是声明而不是括号，所以父节点总在栈里。
func parentOf(n ast.Node, stack []ast.Node) (child, parent ast.Node, rest []ast.Node) {
	child = n
	for i := len(stack) - 1; ; i-- {
		if paren, ok := stack[i].(*ast.ParenExpr); ok {
			child = paren
			continue
		}
		return child, stack[i], stack[:i]
	}
}

func isBlank(e ast.Expr) bool {
	id, ok := ast.Unparen(e).(*ast.Ident)
	return ok && id.Name == "_"
}

// receiverNamed 是接收者类型 t 指向的具名类型（经别名声明的接收者按它指向的类型）与是否为指针接收者。
func receiverNamed(t types.Type) (*types.Named, bool) {
	t = types.Unalias(t)
	ptr, pointer := t.(*types.Pointer)
	if pointer {
		t = types.Unalias(ptr.Elem())
	}
	named, _ := t.(*types.Named)
	return named, pointer
}
