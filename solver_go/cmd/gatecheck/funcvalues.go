package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"slices"
)

// funcValueFlow 求函数类型变量/字段的存活。候选声明在每个具体实例里各是一个值节点（valueNode），值节点按值的去向连成反向存活图：
// 直接调用即存活；值流向另一个值节点时随它存活；去向按目标实例判成三态（sink）：可追踪的值节点连边，明确丢弃（赋给 _，交给 _ 或
// 无名的形参与接收者）不连边也不保活，交给外部函数、函数值或可变形参、放进切片/数组/map/通道、装箱进接口、作为返回值等无法跟踪的
// 去向保守算存活。与 nil 比较（含作 switch 的标签）、被覆写都不算使用。声明在它的任一值节点存活时存活。
type funcValueFlow struct {
	ps     *pass
	cands  map[token.Pos]*types.Var
	owners []types.Type
	live   map[valueNode]bool
	rev    map[valueNode][]valueNode // rev[w] 是值流向 w 的值节点：w 存活则它们存活
}

// valueNode 是候选声明 pos 在一个具体实例里的值：变量的 scope 是它所在的函数实例（包级变量是它的 var 单元实例，homeEnv）；字段的
// owner 是直接持有它的结构体所在的类型实例在 owners 里的序号（按 sameType 判同，scope 为空），同一字段声明在 Hook[func()] 与
// Hook[func() int] 上是两个值节点。候选只在本实例下是函数类型时才有值节点（sink 判定）。
type valueNode struct {
	pos   token.Pos
	scope *env
	owner int
}

// sink 是变量或字段在一个具体实例里作为值的承载者（varSink、fieldSink 判定），引用它的值与流向它的值共用这一份判定：tracked 是
// 可追踪的值节点 node（候选声明，且在本实例下是函数类型）；discarded 是明确丢弃（名字是 _ 或没有名字的形参与接收者），流向它的值
// 不连边也不保活；escaped 是无法跟踪的去向（标准库的变量与字段、不作候选的结果与带方法的嵌入字段，以及本实例下不是函数类型的
// 候选，如 Box[any] 的 Fn 与 check[any] 的形参：函数值在这里装箱进接口），流向它的值保守存活。
type sink struct {
	node valueNode
	fate fate
}

type fate uint8

const (
	escaped fate = iota
	tracked
	discarded
)

// collectFuncValueFacts 求可达范围内函数类型变量/字段的存活性。候选按声明角色登记：函数声明的接收者与形参、函数字面量的形参、
// struct 字段（含嵌入的函数类型字段）、var 声明、短变量声明与 range 子句新声明的变量（不含结果、函数类型写法里的形参名与接口方法），
// 且它的声明类型在所属单元的某个层 2 可达实例下是函数类型；包级类型声明不论是否可达都登记，没有可达实例时按不代入实参的写法。
// 登记按原始声明位置汇总，值节点则逐实例判定（sink）：引用与去向在每个可达的函数与包级 var 实例里按本实例的求值扫描（本实例下
// 不是函数值的引用，如 Hook[int64] 的 Fn，不算值节点），承接两端配对的函数类型字段（pass.funcLinks：结构体整体转换 B(a)、同布局
// 匿名 struct 的承接等）按所属类型实例连边。
func (ps *pass) collectFuncValueFacts() {
	fv := &funcValueFlow{ps: ps, cands: map[token.Pos]*types.Var{}, live: map[valueNode]bool{}, rev: map[valueNode][]valueNode{}}
	for _, u := range ps.units {
		if _, isType := u.node.(*ast.TypeSpec); isType && !u.local && !ps.hasReached(u) {
			fv.register(ps.bareEnv(u))
			continue
		}
		for _, in := range u.instances {
			if ps.reached[in] {
				fv.register(in.env)
			}
		}
	}
	ps.forEachReachedInstance(func(in *instance) { fv.scan(in.env) })
	for _, l := range ps.funcLinks {
		// 来源一端不是值节点（标准库字段、带方法的嵌入字段）时没有要随去向存活的值。
		from, to := fv.fieldSink(l.from, l.fromOwner), fv.fieldSink(l.to, l.toOwner)
		if from.fate == tracked {
			fv.addFlow(from.node, to)
		}
		if l.shared && to.fate == tracked {
			fv.addFlow(to.node, from)
		}
	}
	fv.propagate()
	live := map[token.Pos]bool{}
	for n := range fv.live {
		live[n.pos] = true
	}
	for pos, v := range fv.cands {
		at := ps.prog.place(pos)
		key := at.String()
		ps.facts.funcVars[key] = varFact{at: at, display: v.Name()}
		if live[pos] {
			ps.facts.liveVars[key] = true
		}
	}
}

// register 登记环境 e 里声明类型是函数类型的候选。嵌入的函数类型带方法时，它的值经方法提升隐式成为接收者（选择或接口分派），
// 去向无法跟踪，不作候选：流进它的值算存活。
func (fv *funcValueFlow) register(e *env) {
	info := e.info()
	declare := func(v *types.Var) {
		if v.Name() != "_" && signatureOf(e.apply(v.Type())) != nil {
			fv.cands[v.Pos()] = v
		}
	}
	// 短变量声明里重复声明的左值是使用，不在 Defs。
	ident := func(id ast.Expr) {
		if name, ok := id.(*ast.Ident); ok {
			if v, ok := info.Defs[name].(*types.Var); ok {
				declare(v)
			}
		}
	}
	params := func(list *ast.FieldList) {
		if list != nil {
			for _, field := range list.List {
				for _, name := range field.Names {
					ident(name)
				}
			}
		}
	}
	fv.ps.walk(e.unit, func(n ast.Node, _ []ast.Node) bool {
		switch n := n.(type) {
		case *ast.InterfaceType:
			return false
		case *ast.FuncDecl:
			params(n.Recv)
			params(n.Type.Params)
		case *ast.FuncLit:
			params(n.Type.Params)
		case *ast.StructType:
			for field := range info.TypeOf(n).(*types.Struct).Fields() {
				if !field.Embedded() || types.NewMethodSet(types.NewPointer(field.Type())).Len() == 0 {
					declare(field)
				}
			}
		case *ast.ValueSpec:
			for _, name := range n.Names {
				ident(name)
			}
		case *ast.AssignStmt:
			if n.Tok == token.DEFINE {
				for _, lhs := range n.Lhs {
					ident(lhs)
				}
			}
		case *ast.RangeStmt:
			if n.Tok == token.DEFINE {
				ident(n.Key)
				ident(n.Value)
			}
		}
		return true
	})
}

// scan 在可达实例 e 里找出每处引用值节点的表达式（sink 判定为 tracked：候选，且在本实例下是函数值）：变量标识符、字段选择（取本
// 实例下实际选中字段的原始声明，所属类型实例是途经路径上持有它的那一层）与包限定的包级变量。
func (fv *funcValueFlow) scan(e *env) {
	info := e.info()
	fv.ps.walk(e.unit, func(n ast.Node, stack []ast.Node) bool {
		var at sink
		descend := true
		switch n := n.(type) {
		case *ast.Ident:
			v, ok := info.Uses[n].(*types.Var)
			if !ok || v.IsField() {
				return true
			}
			at = fv.varSink(e, v)
		case *ast.SelectorExpr:
			s, ok := info.Selections[n]
			switch {
			case !ok:
				v, isVar := info.Uses[n.Sel].(*types.Var)
				if !isVar {
					return false
				}
				at, descend = fv.varSink(e, v), false
			case s.Kind() == types.FieldVal:
				at = fv.pathSink(e.eval(n.X), e.fieldPath(n))
			default:
				return true
			}
		default:
			return true
		}
		if at.fate == tracked {
			fv.classify(e, at.node, n.(ast.Expr), stack)
		}
		return descend
	})
}

// classify 按函数值 node（值节点 at）在语法父节点里的角色登记它的去向。函数值是单值表达式，出现在赋值与变量声明的右侧时左右
// 一一对应；只能与 nil 比较（==、!=，或作 switch 的标签）。显式类型转换 CB(f) 把值原样交给转换表达式，按转换表达式的去向继续。
// 函数类型没有字段，函数值作选择的运算对象只能是方法值或方法调用（f.Disabled()、m := f.Do）：值成为方法的接收者（flowToRecv）。
func (fv *funcValueFlow) classify(e *env, at valueNode, node ast.Expr, stack []ast.Node) {
	c, parent, rest := parentOf(node, stack)
	child := c.(ast.Expr)
	switch par := parent.(type) {
	case *ast.CallExpr:
		switch {
		case par.Fun == child:
			fv.live[at] = true
		case e.info().Types[par.Fun].IsType():
			fv.classify(e, at, par, rest)
		default:
			fv.flowToParam(e, at, par, slices.Index(par.Args, child))
		}
	case *ast.SelectorExpr:
		fv.flowToRecv(e, at, par.Sel)
	case *ast.AssignStmt:
		if i := slices.Index(par.Rhs, child); i >= 0 {
			fv.flowTo(e, at, par.Lhs[i])
		}
	case *ast.ValueSpec:
		fv.flowTo(e, at, par.Names[slices.Index(par.Values, child)])
	case *ast.RangeStmt:
		if par.Key != child && par.Value != child {
			fv.live[at] = true // range 一个迭代函数就是调用它
		}
	case *ast.KeyValueExpr:
		if par.Value == child {
			lit := rest[len(rest)-1].(*ast.CompositeLit)
			fv.flowToElement(e, at, lit, slices.Index(lit.Elts, ast.Expr(par)))
		}
	case *ast.CompositeLit:
		fv.flowToElement(e, at, par, slices.Index(par.Elts, child))
	case *ast.BinaryExpr, *ast.SwitchStmt:
		// 与 nil 比较不是使用
	default:
		fv.live[at] = true
	}
}

// flowToParam：第 i 个实参流向被调的形参（方法表达式的第 0 个实参流向接收者）——被调是立即调用的函数字面量（在本环境里执行），或
// 本模块声明的函数与方法（含接收者已代入具体类型的约束方法），形参在 instanceRef 给出的被调实例里按 varSink 判定；落进可变形参或
// 交给其他被调（内建函数、标准库函数、函数值、经接口值或字典分派的方法）都算存活。
func (fv *funcValueFlow) flowToParam(e *env, at valueNode, call *ast.CallExpr, i int) {
	scope, body := e, ast.Node(nil)
	if lit, ok := ast.Unparen(call.Fun).(*ast.FuncLit); ok {
		body = lit
	} else if id := calleeIdent(call); id != nil {
		if _, ok := e.info().Uses[id].(*types.Func); ok {
			if in := e.instanceRef(id); in != nil {
				scope, body = in.env, in.unit.node
			}
			if fv.ps.isMethodExpr(e.info(), id) {
				i--
			}
		}
	}
	if body == nil {
		fv.live[at] = true
		return
	}
	sig := declSig(scope.info(), body)
	switch {
	case packed(sig, i, call.Ellipsis.IsValid()):
		fv.live[at] = true
	case i < 0:
		fv.addFlow(at, fv.varSink(scope, sig.Recv()))
	default:
		fv.addFlow(at, fv.varSink(scope, sig.Params().At(i)))
	}
}

// flowToRecv：方法值或方法调用的运算对象流向选择子 sel 选中的方法的接收者，与方法表达式 CB.M(f) 的第 0 个实参同一个去向——本模块
// 方法的接收者在 instanceRef 给出的方法实例里按 varSink 判定；标准库方法与经接口值或字典分派的方法算存活。m := f.Do 只让 f 流向
// Do 的接收者，m 是独立的值节点。
func (fv *funcValueFlow) flowToRecv(e *env, at valueNode, sel *ast.Ident) {
	if in := e.instanceRef(sel); in != nil {
		fv.addFlow(at, fv.varSink(in.env, declSig(in.info(), in.unit.node).Recv()))
		return
	}
	fv.live[at] = true
}

// flowToElement：复合字面量第 i 个元素流向它写入的结构体字段（字面量的每种形态分别核对）；切片、数组与 map 的元素算存活。
func (fv *funcValueFlow) flowToElement(e *env, at valueNode, lit *ast.CompositeLit, i int) {
	for _, s := range e.shapes(lit) {
		st, ok := fv.ps.under(s.typ).(*types.Struct)
		if !ok {
			fv.live[at] = true
			continue
		}
		fv.addFlow(at, fv.pathSink(s.typ, e.elementPath(st, i, lit.Elts[i], e.subst())))
	}
}

// flowTo：值赋给左值 lhs。_ 丢弃；变量、字段选择与包限定变量（可赋值的选择表达式只有这两种）按 sink 判定；下标、解引用等无法跟踪的
// 去向算存活。
func (fv *funcValueFlow) flowTo(e *env, at valueNode, lhs ast.Expr) {
	if isBlank(lhs) {
		return
	}
	info := e.info()
	switch x := ast.Unparen(lhs).(type) {
	case *ast.Ident:
		fv.addFlow(at, fv.varSink(e, info.ObjectOf(x).(*types.Var)))
		return
	case *ast.SelectorExpr:
		if _, ok := info.Selections[x]; !ok {
			fv.addFlow(at, fv.varSink(e, info.Uses[x.Sel].(*types.Var)))
		} else {
			fv.addFlow(at, fv.pathSink(e.eval(x.X), e.fieldPath(x)))
		}
		return
	}
	fv.live[at] = true
}

// varSink 是变量、形参或接收者 v 在环境 e 引用它的实例里的 sink：名字是 _ 或没有名字时明确丢弃；候选且在承载它的实例（homeEnv）
// 下是函数类型时是那里的值节点；其余无法跟踪（标准库的包级变量、不作候选的结果，以及 check[any] 这类实例下装箱进接口的形参）。
func (fv *funcValueFlow) varSink(e *env, v *types.Var) sink {
	switch {
	case v.Name() == "" || v.Name() == "_":
		return sink{fate: discarded}
	case fv.cands[v.Origin().Pos()] == nil || signatureOf(e.varType(v)) == nil:
		return sink{fate: escaped}
	}
	return sink{node: valueNode{pos: v.Origin().Pos(), scope: fv.ps.homeEnv(v, e)}, fate: tracked}
}

// pathSink 是从类型 base 起沿字段路径 path 选中的最后一个字段的 sink：持有它的是路径上的前一层（只有一层时是 base）。
func (fv *funcValueFlow) pathSink(base types.Type, path []*types.Var) sink {
	if len(path) > 1 {
		base = path[len(path)-2].Type()
	}
	return fv.fieldSink(path[len(path)-1], base)
}

// fieldSink 是字段 field 在持有它的类型 owner（经指针持有时取指向的类型）上的 sink。field 由 owner 的保真底层给出（fieldPath、
// elementPath 与 pairFields 都经 ps.under 取），它的类型就是在 owner 上的实际类型：候选且是函数类型时是 owner 上的值节点，否则
// 无法跟踪——Box[any] 与 Box[func() int64] 的 Fn 是同一个候选，前者装箱进接口；标准库字段与带方法的嵌入字段不是候选。
func (fv *funcValueFlow) fieldSink(field *types.Var, owner types.Type) sink {
	if fv.cands[field.Origin().Pos()] == nil || signatureOf(field.Type()) == nil {
		return sink{fate: escaped}
	}
	owner = types.Unalias(owner)
	if ptr, ok := fv.ps.under(owner).(*types.Pointer); ok {
		owner = types.Unalias(ptr.Elem())
	}
	i := slices.IndexFunc(fv.owners, func(o types.Type) bool { return sameType(o, owner) })
	if i < 0 {
		i = len(fv.owners)
		fv.owners = append(fv.owners, owner)
	}
	return sink{node: valueNode{pos: field.Origin().Pos(), owner: i}, fate: tracked}
}

// addFlow：值节点 v 的值流向 w：w 是值节点时随它存活，无法跟踪时 v 存活，明确丢弃时不连边也不保活。
func (fv *funcValueFlow) addFlow(v valueNode, w sink) {
	switch w.fate {
	case tracked:
		fv.rev[w.node] = append(fv.rev[w.node], v)
	case escaped:
		fv.live[v] = true
	}
}

// propagate 从已存活的值节点出发沿 rev 求闭包，每个值节点只入队一次。
func (fv *funcValueFlow) propagate() {
	var queue []valueNode
	for v := range fv.live {
		queue = append(queue, v)
	}
	for len(queue) > 0 {
		w := queue[0]
		queue = queue[1:]
		for _, v := range fv.rev[w] {
			if !fv.live[v] {
				fv.live[v] = true
				queue = append(queue, v)
			}
		}
	}
}
