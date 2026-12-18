package main

import (
	"go/ast"
	"go/types"
	"slices"
)

// 写出的类型的保真求值。类型检查器按 types.Identical 复用泛型实例：同布局匿名 struct 实参的第二处写法（分两行的 var x/y
// Box[struct{ A int }]、Plan 的 Before/After 两个字段、type X/Y Box[...]、分写的两个形参、Nest[Box[...]] 的嵌套实参、接口方法的
// 结果）拿到的是首次实例的类型，字段位置也是首次的；别名展开成的右侧（type X = Box[...]、泛型别名的实例、函数内的局部别名）同样。
// 这里从类型写法出发求值：结构体、函数与接口类型逐个字段、形参与结果、方法求值，泛型实例化按写出的实参重新实例化；本模块的类型
// 声明（具名类型的底层、别名的引用与泛型别名的实例化）一律按声明右侧的写法在声明单元里求值（declType），类型参数的底层是它约束的
// 写法。求出的类型与类型检查器记录的一致（sameType：连字段原始位置都相同）时沿用记录的对象。

// evalType 是类型表达式 x 在本环境下表示的类型。
func (e *env) evalType(x ast.Expr) types.Type {
	if t, ok := e.cache[x]; ok {
		return t
	}
	var t types.Type
	switch x := x.(type) {
	case *ast.ParenExpr:
		t = e.evalType(x.X)
	case *ast.IndexExpr:
		t = e.instantiate(x, x.X, []ast.Expr{x.Index})
	case *ast.IndexListExpr:
		t = e.instantiate(x, x.X, x.Indices)
	case *ast.StarExpr:
		t = types.NewPointer(e.evalType(x.X))
	case *ast.Ellipsis:
		t = types.NewSlice(e.evalType(x.Elt)) // 可变形参的写法 ...T
	case *ast.ArrayType:
		if x.Len == nil {
			t = types.NewSlice(e.evalType(x.Elt))
		} else {
			t = types.NewArray(e.evalType(x.Elt), e.info().TypeOf(x).(*types.Array).Len())
		}
	case *ast.MapType:
		t = types.NewMap(e.evalType(x.Key), e.evalType(x.Value))
	case *ast.ChanType:
		t = types.NewChan(e.info().TypeOf(x).(*types.Chan).Dir(), e.evalType(x.Value))
	case *ast.StructType:
		t = e.structType(x)
	case *ast.FuncType:
		t = e.signature(x, e.info().TypeOf(x).(*types.Signature))
	case *ast.InterfaceType:
		t = e.interfaceType(x)
	case *ast.Ident, *ast.SelectorExpr:
		if d, ok := e.aliasDecl(refIdent(x)); ok {
			t = e.aliasRef(x, refIdent(x), d)
		} else {
			t = e.recorded(x)
		}
	default:
		t = e.recorded(x)
	}
	e.cache[x] = t
	return t
}

// aliasDecl 判断类型名的引用 id 指向本模块的别名，是则给出它的声明。
func (e *env) aliasDecl(id *ast.Ident) (typeDecl, bool) {
	tn, ok := e.info().Uses[id].(*types.TypeName)
	if !ok || !tn.IsAlias() {
		return typeDecl{}, false
	}
	d, ok := e.ps.typeDecls[tn]
	return d, ok
}

// aliasRef 是本模块别名 d 的引用 x（id 是引用的标识符，泛型别名的实例化在 x 处写出实参）在本环境下的类型：声明右侧的写法按本处
// 代入的实参（typeArgs：局部别名先承接本环境里外层声明的实参）求值，保留右侧的具名层次；与类型检查器记录的 sameType 时沿用记录的。
func (e *env) aliasRef(x ast.Expr, id *ast.Ident, d typeDecl) types.Type {
	rec := e.recorded(x)
	if t := e.ps.declType(d, e.typeArgs(id, d.unit)); !sameType(t, rec) {
		return t
	}
	return rec
}

// declType 是本模块类型声明 d 的右侧写法在声明单元里按绑定 b 的求值（envOf 按实参判重，结果随环境缓存）：具名类型的保真底层、别名的
// 引用、泛型别名的实例化与局部类型的实例都经它。
func (ps *pass) declType(d typeDecl, b binding) types.Type {
	return ps.envOf(d.unit, b).evalType(d.spec.Type)
}

// own 是按类型实参 args 代入 d 自己类型参数的绑定（不承接外层声明的类型参数）；非泛型声明为空。
func (d typeDecl) own(args *types.TypeList) binding {
	b := binding{}
	for i := range args.Len() {
		b[d.unit.params[d.unit.inherited+i]] = args.At(i)
	}
	return b
}

// structType 是结构体类型写法在本环境下的类型：各字段组的类型写法逐个求值，字段保留记录的原始位置、包、名字、嵌入标志与 tag
// （同一组 Before, After T 共用一份写法，求出的是同一个类型）。
func (e *env) structType(x *ast.StructType) types.Type {
	rec := e.info().TypeOf(x).(*types.Struct)
	if fields := e.retyped(rec.Field, x.Fields); fields != nil {
		return withFields(rec, fields)
	}
	return rec
}

// signature 是函数类型写法 x 在本环境下的签名，rec 是类型检查器为它记录的签名：形参与结果按写出的类型求值，保留记录的位置、包与
// 名字；都没有变化时就是 rec。
func (e *env) signature(x *ast.FuncType, rec *types.Signature) *types.Signature {
	params := e.retyped(rec.Params().At, x.Params)
	results := e.retyped(rec.Results().At, x.Results)
	if params == nil && results == nil {
		return rec
	}
	if params == nil {
		params = slices.Collect(rec.Params().Variables())
	}
	if results == nil {
		results = slices.Collect(rec.Results().Variables())
	}
	return types.NewSignatureType(nil, nil, nil, types.NewTuple(params...), types.NewTuple(results...), rec.Variadic())
}

// interfaceType 是接口类型写法 x 在本环境下的类型：显式方法的签名按写法求值（保留记录的位置、包与名字），内嵌的接口按写法求值，
// 类型项与并集等约束元素沿用记录的（代入本环境绑定），方法集与类型集不变；都没有变化时就是记录的接口。
func (e *env) interfaceType(x *ast.InterfaceType) types.Type {
	info := e.info()
	rec := info.TypeOf(x).(*types.Interface)
	written := map[*types.Func]*ast.FuncType{} // 记录的显式方法按 Id 排序，按对象认回各自的写法
	var embedded []ast.Expr
	for _, field := range x.Methods.List {
		if len(field.Names) == 0 {
			embedded = append(embedded, field.Type)
		} else {
			written[info.Defs[field.Names[0]].(*types.Func)] = field.Type.(*ast.FuncType)
		}
	}
	methods := changed(rec.NumExplicitMethods(), rec.ExplicitMethod, func(_ int, m *types.Func) *types.Func {
		if sig := e.signature(written[m], m.Signature()); sig != m.Signature() {
			return types.NewFunc(m.Pos(), m.Pkg(), m.Name(), sig)
		}
		return m
	})
	embeddeds := changed(rec.NumEmbeddeds(), rec.EmbeddedType, func(i int, t types.Type) types.Type {
		if types.IsInterface(t) {
			return e.evalType(embedded[i])
		}
		return e.apply(t)
	})
	return withMembers(rec, methods, embeddeds)
}

// withMembers 是接口 iface 换上显式方法 methods 与内嵌类型 embeddeds 后的接口（为 nil 的一侧沿用 iface 的）；两侧都为 nil 时就是
// iface。
func withMembers(iface *types.Interface, methods []*types.Func, embeddeds []types.Type) types.Type {
	if methods == nil && embeddeds == nil {
		return iface
	}
	if methods == nil {
		methods = slices.Collect(iface.ExplicitMethods())
	}
	if embeddeds == nil {
		embeddeds = slices.Collect(iface.EmbeddedTypes())
	}
	return types.NewInterfaceType(methods, embeddeds).Complete()
}

// funcSig 是函数声明或函数字面量 fn 在本环境下的声明签名：形参与结果按写出的类型求值；类型都没有变化时是记录的签名（declSig，函数
// 声明的带接收者与类型参数）。作为函数值的签名见 refSig。
func (e *env) funcSig(fn ast.Node) *types.Signature {
	if lit, ok := fn.(*ast.FuncLit); ok {
		return e.evalType(lit.Type).(*types.Signature)
	}
	decl := fn.(*ast.FuncDecl) // 函数声明的 FuncType 不在类型检查器的记录里，签名取声明的对象
	if t, ok := e.cache[decl.Type]; ok {
		return t.(*types.Signature)
	}
	sig := e.signature(decl.Type, declSig(e.info(), decl))
	e.cache[decl.Type] = sig
	return sig
}

// declSig 是函数声明或函数字面量 fn 的类型检查器记录的签名（函数声明的带接收者与类型参数）：形参、结果与接收者变量的身份都取它。
func declSig(info *types.Info, fn ast.Node) *types.Signature {
	if lit, ok := fn.(*ast.FuncLit); ok {
		return info.TypeOf(lit).(*types.Signature)
	}
	return info.Defs[fn.(*ast.FuncDecl).Name].Type().(*types.Signature)
}

// retyped 按字段表 list 写出的类型（fieldTypes）逐个求值它声明的变量（at(i) 是记录的第 i 个）：求出的类型与记录的 sameType 时沿用
// 原变量，否则换成新类型（retype）；全部沿用时为 nil。
func (e *env) retyped(at func(int) *types.Var, list *ast.FieldList) []*types.Var {
	written := fieldTypes(list)
	return changed(len(written), at, func(i int, v *types.Var) *types.Var {
		if t := e.evalType(written[i]); !sameType(t, v.Type()) {
			return retype(v, t)
		}
		return v
	})
}

// retype 是变量 v 换成类型 t 的副本：保留位置、包、名字，字段另保留嵌入标志（T4 与字段配对按原始位置认同一个声明）。
func retype(v *types.Var, t types.Type) *types.Var {
	if v.IsField() {
		return types.NewField(v.Pos(), v.Pkg(), v.Name(), t, v.Embedded())
	}
	return types.NewParam(v.Pos(), v.Pkg(), v.Name(), t)
}

// withFields 是结构体 st 逐个换成 fields 里对应字段后的结构体（tag 原样保留）。
func withFields(st *types.Struct, fields []*types.Var) *types.Struct {
	tags := make([]string, st.NumFields())
	for i := range tags {
		tags[i] = st.Tag(i)
	}
	return types.NewStruct(fields, tags)
}

// instantiate 是泛型类型或别名 generic 按写出的实参 indices 的实例化 x 在本环境下的类型。本模块的泛型别名按声明右侧的写法求值
// （aliasRef）：类型检查器记录的别名实例实参相同，右侧却可能是同布局的另一个实例。其余的实参逐个按写法求值；与类型检查器为 x 记录
// 的实例的实参 sameType 时沿用记录的（代入本环境绑定），否则按求出的实参重新实例化——不经 types.Context 判重，同布局匿名 struct
// 实参各得一个实例，Origin() 仍是同一个泛型声明。
func (e *env) instantiate(x, generic ast.Expr, indices []ast.Expr) types.Type {
	id := refIdent(generic)
	if d, ok := e.aliasDecl(id); ok {
		return e.aliasRef(x, id, d)
	}
	args := make([]types.Type, len(indices))
	for i, ix := range indices {
		args[i] = e.evalType(ix)
	}
	rec := e.info().TypeOf(x)
	if sameTypes(args, slices.Collect(typeArgsOf(rec).Types())) {
		return e.apply(rec)
	}
	t, _ := types.Instantiate(nil, e.info().Uses[id].Type(), args, false) // 不校验时不会返回错误
	return e.apply(t)
}

// typeArgsOf 是泛型具名类型或泛型别名的实例 t 的类型实参。
func typeArgsOf(t types.Type) *types.TypeList {
	if alias, ok := t.(*types.Alias); ok {
		return alias.TypeArgs()
	}
	return t.(*types.Named).TypeArgs()
}

// under 是类型 t 的保真底层，沿类型结构取结构体字段、元素、键、签名与接口方法时一律经它：本模块声明的具名类型与别名取声明右侧的
// 类型写法在声明单元里按 t 的类型实参求值（declType）——右侧仍是具名类型（type Y Box[...]、type Y = Box[...]）时再取它的保真底层；
// 右侧引用类型自身（type Node []Node、type L struct{ next *L }）只得到具名类型本身，不展开。别名先于 types.Unalias 按自己的声明求值：
// 类型检查器给别名记录的右侧是按 types.Identical 复用的首次实例。捕获了外层类型参数的局部别名的外层实参不在别名类型上，只按引用处
// 的环境求值（aliasRef）。本模块声明的类型参数取它约束写法的保真接口（constraintOf）。标准库的类型与类型参数、合成的局部实例
// （localType 已按声明求值）与其余类型取 t.Underlying()。
func (ps *pass) under(t types.Type) types.Type {
	if al, ok := t.(*types.Alias); ok {
		if d, ok := ps.typeDecls[al.Origin().Obj()]; ok && d.unit.inherited == 0 {
			return ps.under(ps.declType(d, d.own(al.TypeArgs())))
		}
	}
	switch n := types.Unalias(t).(type) {
	case *types.TypeParam:
		if bd, ok := ps.bounds[n]; ok {
			return ps.constraintOf(n, bd)
		}
	case *types.Named:
		if d, ok := ps.typeDecls[n.Origin().Obj()]; ok {
			return ps.under(ps.declType(d, d.own(n.TypeArgs())))
		}
	}
	return t.Underlying()
}

// paramBound 是本模块一个类型参数约束的写法：expr 在单元 unit 按 args 代入的环境里求值（函数与类型自己的类型参数不代入）。
type paramBound struct {
	expr ast.Expr
	unit *unit
	args binding
}

// constraintOf 是类型参数 tp 的约束写法 bd 求出的保真接口：写的是接口（具名接口取它的保真底层）时方法签名按写法求值；只写类型项或
// 并集的约束是隐式接口，类型集沿用记录的。
func (ps *pass) constraintOf(tp *types.TypeParam, bd paramBound) types.Type {
	c := ps.envOf(bd.unit, bd.args).evalType(bd.expr)
	if !types.IsInterface(c) {
		return tp.Underlying()
	}
	return ps.under(c)
}

// receiverBounds 登记方法 u 的接收者类型参数的约束写法：沿用接收者类型声明里对应类型参数的约束，声明的类型参数代入成方法的
// 接收者类型参数。
func (ps *pass) receiverBounds(u *unit, fd *ast.FuncDecl) {
	named, _ := receiverNamed(declSig(u.pkg.info, fd).Recv().Type())
	origin := named.Origin().TypeParams()
	args := binding{}
	for i, tp := range u.params[:u.inherited] {
		args[origin.At(i)] = tp
	}
	for i, tp := range u.params[:u.inherited] {
		decl := ps.bounds[origin.At(i)]
		ps.bounds[tp] = paramBound{expr: decl.expr, unit: decl.unit, args: args}
	}
}
