package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"slices"
)

// 表达式求值：全部规则都经 env.eval 取表达式在本环境绑定下的实际类型，不直接信类型检查器记录的类型。类型检查器按
// types.Identical 复用泛型实例，同布局的匿名 struct 实参（同包的两个字段，或分属 internal/wire 与本包）会共用首次实例化留下的
// 签名、结果类型、推断出的类型实参（被调用或当值使用的泛型函数）、接口方法签名与具名实例；泛型体里的表达式又按约束核心类型书写。
// 求值从写出的类型（decltypes，含接口与约束的写法）、变量唯一的来源、选择路径与推断语境重新推出类型，沿类型结构取字段、元素与方法
// 经保真底层（under），结构体字段保留各自的原始声明。记录的类型只在无从按写法推出处直接取用：常量、nil 与内建函数的基本类型结果，
// 运算对象是没有代入的类型参数时按约束核心类型算出的结果（recorded），以及推断语境的类型是没有代入的类型参数时推断出的类型实参。

// eval 是表达式 x 在本环境下的实际类型（多返回值调用是 *types.Tuple，没有结果的调用是 nil）。
func (e *env) eval(x ast.Expr) types.Type {
	if t, ok := e.cache[x]; ok {
		return t
	}
	t := e.compute(x)
	e.cache[x] = t
	return t
}

// recorded 是类型检查器为 x 记录的类型（written）代入本环境绑定。
func (e *env) recorded(x ast.Expr) types.Type { return e.apply(e.written(x)) }

func (e *env) compute(x ast.Expr) types.Type {
	info := e.info()
	if info.Types[x].IsType() {
		return e.evalType(x)
	}
	switch x := x.(type) {
	case *ast.ParenExpr:
		return e.eval(x.X)
	case *ast.Ident:
		return e.identType(x)
	case *ast.SelectorExpr:
		sel, ok := info.Selections[x]
		if !ok {
			return e.identType(x.Sel) // 包限定的标识符
		}
		if sel.Kind() == types.FieldVal {
			path := e.fieldPath(x)
			return path[len(path)-1].Type()
		}
		sig := e.refSig(x.Sel)
		if sel.Kind() == types.MethodVal {
			return sig
		}
		recv := types.NewParam(token.NoPos, nil, "", e.evalType(x.X))
		params := slices.Insert(slices.Collect(sig.Params().Variables()), 0, recv)
		return types.NewSignatureType(nil, nil, nil, types.NewTuple(params...), sig.Results(), sig.Variadic())
	case *ast.IndexExpr:
		if _, ok := instantiated(info, x.X); ok {
			return e.eval(x.X) // 函数与方法的实例化：被实例化的引用按 funcRef 取本处的实例
		}
		return e.access(x, x.X)
	case *ast.IndexListExpr:
		return e.eval(x.X) // 值位置上的 IndexListExpr 只能是泛型函数或方法的实例化
	case *ast.SliceExpr:
		return e.access(x, x.X)
	case *ast.StarExpr:
		return e.access(x, x.X)
	case *ast.UnaryExpr:
		switch x.Op {
		case token.AND:
			return types.NewPointer(e.eval(x.X))
		case token.ARROW:
			return e.access(x, x.X)
		}
	case *ast.CallExpr:
		return e.callType(x)
	case *ast.CompositeLit:
		return e.literalType(x)
	case *ast.FuncLit:
		return e.evalType(x.Type)
	case *ast.TypeAssertExpr:
		return e.evalType(x.Type)
	}
	return e.recorded(x)
}

// access 是取下标、切片、解引用与通道接收 x 的类型：沿运算对象 operand 在本环境下的实际类型的保真底层取元素（下标的运算对象可以是
// 指向数组的指针）；切片保持运算对象的类型，数组与指向数组的指针切出元素的切片，无类型字符串常量切出 string。运算对象是没有代入的
// 类型参数时取类型检查器按约束核心类型记录的类型。
func (e *env) access(x, operand ast.Expr) types.Type {
	t := e.eval(operand)
	if isTypeParam(t) {
		return e.recorded(x)
	}
	u := e.ps.under(t)
	switch x.(type) {
	case *ast.IndexExpr:
		if ptr, ok := u.(*types.Pointer); ok {
			u = e.ps.under(ptr.Elem())
		}
		return e.apply(indexedElem(u))
	case *ast.SliceExpr:
		switch u := u.(type) {
		case *types.Array:
			return types.NewSlice(u.Elem())
		case *types.Pointer:
			return types.NewSlice(e.ps.under(u.Elem()).(*types.Array).Elem())
		}
		return types.Default(t)
	case *ast.StarExpr:
		return e.apply(u.(*types.Pointer).Elem())
	}
	return e.apply(u.(*types.Chan).Elem())
}

// identType：变量取 varType；函数取本次引用的实例签名（refSig）；常量、nil 与内建函数取记录类型。
func (e *env) identType(id *ast.Ident) types.Type {
	switch obj := e.info().ObjectOf(id).(type) {
	case *types.Var:
		return e.varType(obj)
	case *types.Func:
		return e.refSig(id)
	}
	return e.recorded(id)
}

// varType 是变量 v 在本环境里的实际类型：按它唯一的来源（varDef）在它的求值环境（homeEnv：包级变量在自己的 var 单元里）求值——写出
// 的类型求类型写法，不写类型的求登记时配平给它的那一个右值，range 的键值取迭代对象在本环境下产出的键或值（range 对象是没有代入的
// 类型参数时取类型检查器按约束核心类型给出的类型）。没有来源的是标准库的包级变量，取它声明的类型。
func (e *env) varType(v *types.Var) types.Type {
	def, ok := e.ps.defs[v]
	if !ok {
		return v.Type()
	}
	ev := e.ps.homeEnv(v, e)
	switch {
	case def.typ != nil:
		return ev.evalType(def.typ)
	case def.rng == nil:
		return ev.operandType(def.value)
	}
	kvs := ev.rangeTypes(ev.eval(def.rng.X), ev.subst())
	if len(kvs) != 1 {
		return ev.apply(v.Type())
	}
	if def.elem {
		return kvs[0][1]
	}
	return kvs[0][0]
}

// homeEnv 是变量 v 求值与承载值的环境：本模块的包级变量在它自己 var 声明单元的唯一实例里，标准库的包级变量没有环境（nil），
// 其余变量（局部变量、形参、接收者、结果与被闭包捕获的变量）都在引用它的环境 e 里——函数字面量与它捕获的变量属于同一个单元。
func (ps *pass) homeEnv(v *types.Var, e *env) *env {
	if u, ok := ps.pkgVars[v]; ok {
		return u.instances[0].env
	}
	if isPackageLevel(v) {
		return nil
	}
	return e
}

// instantiated 判断 x 是不是被实例化的泛型函数、方法、类型或别名的引用（f[int] 的 f、x.M[int] 的 M），是则返回它的标识符（refIdent）；
// 值下标的 X 不是。
func instantiated(info *types.Info, x ast.Expr) (*ast.Ident, bool) {
	id := refIdent(x)
	_, ok := info.Instances[id]
	return id, ok
}

// isValueIndex 判断下标表达式是取值（map、切片、数组、字符串的下标），而不是泛型类型或函数的实例化。
func isValueIndex(info *types.Info, x *ast.IndexExpr) bool {
	if info.Types[x].IsType() {
		return false
	}
	_, inst := instantiated(info, x.X)
	return !inst
}

// literalType 是复合字面量的类型：写了类型就求类型表达式；省略类型的元素字面量取外层字面量在本环境下的元素（或 map 的键）类型，
// 外层是省略写法的指针元素时先取指向的类型（外层的类型是没有代入的类型参数时取记录类型）。
func (e *env) literalType(lit *ast.CompositeLit) types.Type {
	if lit.Type != nil {
		return e.evalType(lit.Type)
	}
	ref := e.ps.elided[lit]
	outer := e.elementsIn(ref.outer)
	if isTypeParam(outer) {
		return e.recorded(lit)
	}
	u := e.ps.under(outer)
	if m, ok := u.(*types.Map); ok && ref.key {
		return e.apply(m.Key())
	}
	return e.apply(indexedElem(u))
}

// elementsIn 是复合字面量 lit 的元素所在的类型：lit 在本环境下的类型；省略写法的指针元素字面量（[]*T{{...}} 里的 {...}，求值为
// *T）取指向的类型。
func (e *env) elementsIn(lit *ast.CompositeLit) types.Type {
	t := e.eval(lit)
	if ptr, ok := e.ps.under(t).(*types.Pointer); ok {
		return ptr.Elem()
	}
	return t
}

// indexedElem 是对切片、数组、map 或字符串类型 u 的值取下标得到的元素类型：实际视角由调用方先取保真底层（ps.under），指向数组的
// 指针先解引用；写法视角直接传类型检查器的类型。
func indexedElem(u types.Type) types.Type {
	switch u := u.Underlying().(type) {
	case *types.Slice:
		return u.Elem()
	case *types.Array:
		return u.Elem()
	case *types.Map:
		return u.Elem()
	}
	return types.Typ[types.Byte] // 字符串
}

// signatureOf 是 t 在类型检查器写法下的签名，t 不是函数类型时为 nil：只用来判断“是不是函数类型”与取类型检查器记录的写法。实际
// 视角的签名经 sigOf。
func signatureOf(t types.Type) *types.Signature {
	sig, _ := t.Underlying().(*types.Signature)
	return sig
}

// sigOf 是函数类型 t 在实际视角下的签名：经保真底层（ps.under）取，具名函数类型（type B Fn[...]）的形参与结果是它声明右侧按写法
// 求出的类型。调用的被调签名、形参与结果端口、标准库回调都只经它取。
func (ps *pass) sigOf(t types.Type) *types.Signature { return ps.under(t).(*types.Signature) }

func isUntyped(t types.Type) bool {
	b, ok := t.(*types.Basic)
	return ok && b.Info()&types.IsUntyped != 0
}
