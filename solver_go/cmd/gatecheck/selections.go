package main

import (
	"go/ast"
	"go/types"
)

// selection 是一次选择在本环境下的解析，字段读取、方法分派、接收者绑定、层 2 的位置与 T1 的资源字段核对共用这一份结论：path 是
// 途经的字段（字段选择以选中的实际字段结尾；方法值、方法调用与方法表达式只有途经的嵌入字段），index 是 path 每一层在所在结构体里
// 的下标；fn 是选中的方法（字段选择为 nil）——接口与约束里的抽象方法在接收者已代入具体类型时按实际接收者重新查找（promoted），代入
// 的类型项不带这个方法时（约束投影）为 nil；recv 是方法实际作用的接收者类型：途经的最后一个嵌入字段的类型，没有途经字段时是 X 的
// 类型（方法表达式的 X 是类型）。
type selection struct {
	path  []*types.Var
	index []int
	fn    *types.Func
	recv  types.Type
}

func (e *env) selection(sel *ast.SelectorExpr) selection {
	if s, ok := e.sels[sel]; ok {
		return s
	}
	s := e.info().Selections[sel]
	x := e.eval(sel.X) // 方法表达式的 X 是类型，eval 按类型写法求值
	var out selection
	switch m, method := s.Obj().(*types.Func); {
	case !method:
		out = selectAlong(x, s.Index(), nil, e.subst())
	case abstract(m) && !isInterface(x) && !isTypeParam(x):
		out = e.ps.promoted(x, m)
	default:
		index := s.Index()
		out = selectAlong(x, index[:len(index)-1], m, e.subst())
	}
	e.sels[sel] = out
	return out
}

// selectAlong 是从类型 t 起按字段下标 index 途经各层字段、选中方法 fn（字段选择为 nil）的选择，字段经 s 的视角取（embeddedPath）。
func selectAlong(t types.Type, index []int, fn *types.Func, s subst) selection {
	out := selection{path: embeddedPath(t, index, s), index: index, fn: fn, recv: t}
	if n := len(out.path); n > 0 {
		out.recv = out.path[n-1].Type()
	}
	return out
}

// fieldPath 是选择表达式 sel 在本环境下途经的字段（selection.path）：泛型实例的字段取实例上的那个，约束核心类型里的匿名 struct
// 字段还原成实参自己的；约束方法在接收者代入具体类型后经嵌入提升时含途经的嵌入字段。
func (e *env) fieldPath(sel *ast.SelectorExpr) []*types.Var { return e.selection(sel).path }

// readPath 是选择 sel（祖先栈为 stack）在本环境下读出的途经字段：sel 所在的按值存储投影的顶层（storedUse）处在只写位置时，只有为
// 途中指针解引用读出的前缀 path[:lastDeref]，其后按值途经的字段只被写入；否则途经字段全部读出。
func (e *env) readPath(sel *ast.SelectorExpr, stack []ast.Node) []*types.Var {
	path := e.fieldPath(sel)
	if use, useStack := e.storedUse(sel, stack); isWritePosition(use, useStack) {
		return path[:max(e.lastDeref(sel), 0)]
	}
	return path
}

// lastDeref 是选择 sel 在本环境下沿途经字段逐层取字段时最后一次经指针解引用的那一步，全程按值时为 -1：第 0 步解引用读出的是 sel.X
// 的值，第 k 步（k ≥ 1）读出的是第 k 个途经字段 path[k-1] 的值，所以为解引用读出的途经字段恰是 path[:lastDeref]（-1 与 0 都为空）。
func (e *env) lastDeref(sel *ast.SelectorExpr) int {
	last := -1
	t := e.eval(sel.X)
	for k, field := range e.fieldPath(sel) {
		if _, ok := e.ps.under(t).(*types.Pointer); ok {
			last = k
		}
		t = field.Type()
	}
	return last
}

// storedUse 是选择 sel 所在的按值存储投影的顶层表达式及其祖先栈：从 sel 作为值出现处（selectorUse）沿语法父节点上溯，父节点取的
// 仍是同一份按值存储里的子位置（storedPart）就继续。
func (e *env) storedUse(sel *ast.SelectorExpr, stack []ast.Node) (ast.Node, []ast.Node) {
	use, useStack := selectorUse(e.info(), sel, stack)
	for {
		child, parent, rest := parentOf(use, useStack)
		if !e.storedPart(parent, child) {
			return use, useStack
		}
		use, useStack = parent, rest
	}
}

// storedPart 判断父节点 parent 是否取子表达式 child 那份按值存储里的子位置：以 child 为 X、途中不经指针解引用的字段选择，或以
// child 为 X 对数组取值下标（数组指针、切片与 map 的元素在别处的存储里）。child 作下标、取地址、解引用、切片表达式与方法选择都在
// 此截断，child 照常按右值读出。
func (e *env) storedPart(parent, child ast.Node) bool {
	info := e.info()
	switch par := parent.(type) {
	case *ast.SelectorExpr:
		s, ok := info.Selections[par]
		return par.X == child && ok && s.Kind() == types.FieldVal && e.lastDeref(par) < 0
	case *ast.IndexExpr:
		if par.X != child || !isValueIndex(info, par) {
			return false
		}
		_, array := e.ps.under(e.eval(par.X)).(*types.Array)
		return array
	}
	return false
}

// selectorUse 是选择器 sel 作为值出现的那个表达式及其祖先栈：选择器用于泛型方法实例化（x.M[int64]、T.M[int64, uint32]）时
// 是外层的实例化表达式；普通的切片、数组与 map 下标（x.f[i]）不剥。
func selectorUse(info *types.Info, sel *ast.SelectorExpr, stack []ast.Node) (ast.Node, []ast.Node) {
	if _, generic := info.Instances[sel.Sel]; !generic {
		return sel, stack
	}
	child, parent, rest := parentOf(sel, stack)
	switch ix := parent.(type) {
	case *ast.IndexExpr:
		if ix.X == child {
			return ix, rest
		}
	case *ast.IndexListExpr:
		if ix.X == child {
			return ix, rest
		}
	}
	return sel, stack
}

// isWritePosition 判断表达式 use（祖先栈为 stack）是否处在只写位置：赋值左侧、range 的键值、自增自减，或作为赋给 _ 的右侧。
func isWritePosition(use ast.Node, stack []ast.Node) bool {
	child, parent, _ := parentOf(use, stack)
	switch par := parent.(type) {
	case *ast.AssignStmt:
		for _, lhs := range par.Lhs {
			if lhs == child {
				return true
			}
		}
		for i, rhs := range par.Rhs {
			if rhs == child && len(par.Lhs) == len(par.Rhs) && isBlank(par.Lhs[i]) {
				return true
			}
		}
	case *ast.ValueSpec:
		for i, value := range par.Values {
			if value == child && len(par.Names) == len(par.Values) && par.Names[i].Name == "_" {
				return true
			}
		}
	case *ast.IncDecStmt:
		return true
	case *ast.RangeStmt:
		return par.Key == child || par.Value == child
	}
	return false
}

// receiverOf 是选择子 id 选中的方法实际作用的接收者类型（selection.recv）：泛型接收者的实参（declared）与抽象方法所属的接口
// （declaring）都取它。方法只能经选择表达式引用。
func (e *env) receiverOf(id *ast.Ident) types.Type { return e.selection(e.ps.selOf[id]).recv }

// resolve 是标识符 id 引用的函数或方法在本环境下静态确定的原型：接口与约束里的抽象方法取选择解析出的方法——接收者已代入具体类型时
// 是实际方法；接收者是接口或类型参数、选中的是内嵌接口字段的方法时仍是抽象方法（运行时经接口值或字典分派）；约束投影代入的类型项
// 不带这个方法时是被引用的抽象方法本身。
func (e *env) resolve(id *ast.Ident) *types.Func {
	f := e.info().Uses[id].(*types.Func)
	if !abstract(f) {
		return f.Origin()
	}
	if fn := e.selection(e.ps.selOf[id]).fn; fn != nil {
		return fn.Origin()
	}
	return f
}

// promoted 是类型 t 上方法 m 的选择：选中的方法与途经的嵌入字段（字段类型是 t 里保真的实际类型）；t 不带 m 时（约束投影代入的类型项）
// fn 为 nil。
func (ps *pass) promoted(t types.Type, m *types.Func) selection {
	sel, ok := types.LookupSelection(t, true, m.Pkg(), m.Name())
	if !ok {
		return selection{recv: t}
	}
	index := sel.Index()
	return selectAlong(t, index[:len(index)-1], sel.Obj().(*types.Func), subst{ps: ps})
}

// embeddedPath 从类型 t 起按字段下标 index 逐层取结构体字段（穿过指针），返回途经的每个字段：底层经 s.under 取（实际视角是保真底层，
// 字段类型已是本环境下的实际类型；写法视角是类型检查器的）。
func embeddedPath(t types.Type, index []int, s subst) []*types.Var {
	fields := make([]*types.Var, len(index))
	for i, k := range index {
		if ptr, ok := s.under(t).(*types.Pointer); ok {
			t = ptr.Elem()
		}
		fields[i] = s.under(t).(*types.Struct).Field(k)
		t = fields[i].Type()
	}
	return fields
}

// elementPath 是结构体字面量第 i 个元素写入的字段路径（elementIndex 的逐层下标途经的每个字段），字段经 s 的视角取。
func (e *env) elementPath(st *types.Struct, i int, elt ast.Expr, s subst) []*types.Var {
	return embeddedPath(st, e.elementIndex(st, i, elt), s)
}

// elementIndex 是结构体字面量第 i 个元素写入的字段的逐层下标：按位置是第 i 个字段；带键按名查找（含 Go 1.27 允许作键的非指针嵌入
// 提升字段），列出途经的每个嵌入字段与目标字段。查找所用的包取类型检查器为该键解析出的字段所在包——未导出的键只可能是书写字面量的
// 包自己的字段。
func (e *env) elementIndex(st *types.Struct, i int, elt ast.Expr) []int {
	kv, ok := elt.(*ast.KeyValueExpr)
	if !ok {
		return []int{i}
	}
	key := kv.Key.(*ast.Ident)
	_, index, _ := types.LookupFieldOrMethod(st, false, e.info().Uses[key].Pkg(), key.Name)
	return index
}
