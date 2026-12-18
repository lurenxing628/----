package main

import (
	"go/ast"
	"go/types"
	"maps"
	"slices"
)

// funcRef 是标识符引用的一次声明函数或方法的实例：原型，以及代入它的接收者与自身类型参数的实参。
type funcRef struct {
	fn *types.Func
	b  binding
}

// funcRef 解析标识符 id 引用的函数或方法的实例（id 是一次调用的被调函数时，同一次解析供建图连边、形参承接、结果求值与接收者绑定
// 共用）：原型与类型检查器的结论见 declared；没写出的自身类型实参再按本处的实参改写——被调用时按这次调用的实参（jointInfer），
// 当值使用时按所在赋值语境期望的类型（valueInfer；没有语境或期望的不是函数类型时只从写出的实参沿约束传播）。作为实参的泛型函数值
// 由外层调用的推断一并解出，外层被调不推断时按形参的类型改写。每个引用只解析一次。
func (e *env) funcRef(id *ast.Ident) funcRef {
	if r, ok := e.refs[id]; ok {
		return r
	}
	site := e.ps.sites[id]
	if call, ok := site.at.(*ast.CallExpr); ok && e.infers(id) && e.infers(calleeIdent(call)) {
		e.funcRef(calleeIdent(call))
		return e.refs[id]
	}
	r := e.declared(id)
	var got binding
	if e.infers(id) {
		if call, ok := e.ps.callOf[id]; ok {
			got = e.jointInfer(id, r, call)
		} else {
			got = e.valueInfer(id, r, e.expected(site))
		}
	}
	return e.settle(id, r, got)
}

// declared 是 id 引用的原型与类型检查器的结论：原型取本环境下静态确定的那一个（resolve）；接收者实参取方法实际作用的接收者
// （receiverOf）的类型实参；自身实参中写出的按写法在本环境下求值，其余取类型检查器为本处推断的实参代入本环境绑定。
func (e *env) declared(id *ast.Ident) funcRef {
	r := funcRef{fn: e.resolve(id), b: binding{}}
	sig := r.fn.Signature()
	if sig.RecvTypeParams().Len() > 0 {
		r.b = recvBinding(r.fn, e.receiverOf(id))
	}
	if own := sig.TypeParams(); own.Len() > 0 {
		written := e.ps.indices[id]
		inferred := e.info().Instances[id].TypeArgs
		for i := range own.Len() {
			if i < len(written) {
				r.b[own.At(i)] = e.evalType(written[i])
			} else {
				r.b[own.At(i)] = e.apply(inferred.At(i))
			}
		}
	}
	return r
}

// infers 判断标识符 id 引用的是没有写全类型实参的泛型函数或方法（其余的类型实参由类型检查器推断）。
func (e *env) infers(id *ast.Ident) bool {
	fn, ok := e.info().Uses[id].(*types.Func)
	return ok && fn.Signature().TypeParams().Len() > len(e.ps.indices[id])
}

// settle 把改写的结论 got 里的自身类型实参换进 r（got 没给出的保留类型检查器的结论），登记为 id 的解析。
func (e *env) settle(id *ast.Ident, r funcRef, got binding) funcRef {
	for tp := range r.fn.Signature().TypeParams().TypeParams() {
		if t, ok := got[tp]; ok {
			r.b[tp] = t
		}
	}
	e.refs[id] = r
	return r
}

// explicit 是 r 里源码写出的自身类型实参：合一从它们出发，只核对一致，不改写。
func (e *env) explicit(id *ast.Ident, r funcRef) binding {
	own := r.fn.Signature().TypeParams()
	got := binding{}
	for i := range len(e.ps.indices[id]) {
		got[own.At(i)] = r.b[own.At(i)]
	}
	return got
}

// inferSite 是作为值使用的泛型函数或方法引用所在的赋值语境，没写全的类型实参（infers）Go 按它期望的类型推断（expected）：at 是
// 调用（第 i 个实参的形参；类型转换的目标）、左右一一对应的赋值与短变量声明（第 i 个左侧是既有的变量、字段、下标或解引用，含重声明
// 的变量）、显式类型的变量声明、发送语句（通道的元素）、复合字面量（第 i 个元素写入的字段或元素），或 return 所在的函数（第 i 个
// 结果）。新声明的变量、不写类型的 var 声明、赋给 _ 与比较的运算对象等位置没有赋值语境（零值，at 为 nil）。
type inferSite struct {
	at ast.Node
	i  int
}

// genericValue 判断表达式 x 本身（越过括号与显式实例化，instanceIdent）引用泛型函数或方法，给出引用的标识符；对它的调用不算。
func genericValue(info *types.Info, x ast.Expr) (*ast.Ident, bool) {
	id := instanceIdent(x)
	fn, ok := info.Uses[id].(*types.Func)
	return id, ok && fn.Signature().TypeParams().Len() > 0
}

// pattern 是原型 fn 作为 id 处引用的函数值的签名，推断时与实参或期望类型合一的一侧：方法表达式在前多一个接收者形参。
func (e *env) pattern(id *ast.Ident, fn *types.Func) *types.Signature {
	sig := fn.Signature()
	if !e.ps.isMethodExpr(e.info(), id) {
		return sig
	}
	params := slices.Insert(slices.Collect(sig.Params().Variables()), 0, sig.Recv())
	return types.NewSignatureType(nil, nil, nil, types.NewTuple(params...), sig.Results(), sig.Variadic())
}

// pairing 是推断时逐个合一的一对类型：原型里的写法与本处在本环境下的实际类型。
type pairing struct{ pattern, actual types.Type }

// jointInfer 按调用 call 的实参改写被调 id（r）推断出的类型实参：先用不是泛型函数值的实参改写；再把作为实参的泛型函数值按对应
// 形参在这份部分结论（接收者实参、写出的与已改写的类型实参；其余留作类型参数）下的类型解出并登记；最后用它们的类型接着改写其余
// 的类型实参。顺序单向，外层与实参互不递归。
func (e *env) jointInfer(id *ast.Ident, r funcRef, call *ast.CallExpr) binding {
	pattern := e.pattern(id, r.fn)
	ellipsis := call.Ellipsis.IsValid()
	ops := e.args(call)
	var plain []pairing
	type arg struct {
		i  int
		id *ast.Ident
	}
	var generic []arg // 作为泛型函数值的实参
	for i, o := range ops {
		if gid, ok := genericValue(e.info(), o.x); ok && e.infers(gid) {
			generic = append(generic, arg{i, gid})
		} else {
			plain = append(plain, pairing{paramAt(pattern, i, ellipsis), e.operandType(o)})
		}
	}
	got := e.refine(r, e.explicit(id, r), plain)
	if len(generic) == 0 {
		return got
	}
	partial := maps.Clone(got)
	for tp := range r.fn.Signature().RecvTypeParams().TypeParams() {
		partial[tp] = r.b[tp]
	}
	values := make([]pairing, len(generic))
	for k, g := range generic {
		p := paramAt(pattern, g.i, ellipsis)
		gr := e.declared(g.id)
		e.settle(g.id, gr, e.valueInfer(g.id, gr, partial.apply(p)))
		values[k] = pairing{p, e.operandType(ops[g.i])}
	}
	return e.refine(r, got, values)
}

// valueInfer 按期望类型 want 改写不被调用的泛型函数值 id（r）推断出的类型实参：want 是函数类型时原型（pattern）的形参与结果逐个与
// 它的合一；没有期望类型（nil）、期望的是没有代入的类型参数或不是函数类型（any 等接口）时没有逐对合一。两种情形都从写出的实参出发
// 改写（refine），沿约束传播出其余的类型实参（first[[]int64] 由 S ~[]E 推出 E）。
func (e *env) valueInfer(id *ast.Ident, r funcRef, want types.Type) binding {
	var pairs []pairing
	if want != nil && !isTypeParam(want) {
		if w, ok := e.ps.under(want).(*types.Signature); ok {
			p := e.pattern(id, r.fn)
			for _, side := range [2][2]*types.Tuple{{p.Params(), w.Params()}, {p.Results(), w.Results()}} {
				for i := range side[0].Len() {
					pairs = append(pairs, pairing{side[0].At(i).Type(), side[1].At(i).Type()})
				}
			}
		}
	}
	return e.refine(r, e.explicit(id, r), pairs)
}

// expected 是赋值语境 s 在本环境下期望的类型（见 inferSite）。没有赋值语境（s.at 为 nil），或语境所在的被调、通道、复合字面量的类型
// 是没有代入的类型参数、无从得知期望的类型时为 nil。
func (e *env) expected(s inferSite) types.Type {
	switch n := s.at.(type) {
	case *ast.CallExpr:
		if e.info().Types[n.Fun].IsType() {
			return e.evalType(n.Fun)
		}
		fn := e.eval(n.Fun)
		if isTypeParam(fn) {
			return nil
		}
		return paramAt(e.ps.sigOf(fn), s.i, n.Ellipsis.IsValid())
	case *ast.AssignStmt:
		return e.eval(n.Lhs[s.i])
	case *ast.ValueSpec:
		return e.evalType(n.Type)
	case *ast.SendStmt:
		ch := e.eval(n.Chan)
		if isTypeParam(ch) {
			return nil
		}
		return e.apply(e.ps.under(ch).(*types.Chan).Elem())
	case *ast.CompositeLit:
		t := e.elementsIn(n)
		if isTypeParam(t) {
			return nil
		}
		u := e.ps.under(t)
		if st, ok := u.(*types.Struct); ok {
			path := e.elementPath(st, s.i, n.Elts[s.i], e.subst())
			return path[len(path)-1].Type()
		}
		return e.apply(indexedElem(u))
	case *ast.FuncDecl, *ast.FuncLit: // return 所在的函数
		return e.funcSig(n).Results().At(s.i).Type()
	}
	return nil // s.at 为 nil：没有赋值语境
}

// refine 按逐对的类型 pairs 从 got 出发改写 r 里推断出的自身类型实参：类型检查器按 types.Identical 复用实例，泛型体里的实参类型又
// 按约束核心类型书写，推断出的实参会丢掉实参自己的匿名 struct 字段身份。改写只恢复这份身份，不改推断结论：一次合一得出的每个实参
// 都与类型检查器推断的 types.Identical 才采用（同一类型参数既遇到具名类型又遇到字面量类型时检查器取具名类型）。got 里已有的
// （写出的、先前改写的）参与合一的一致性核对；原型写法与本处的实际类型逐对结构合一（实际类型是无类型常量、仍含类型参数或合一不成
// 时不改；原型写法不是具名类型与类型参数时按实际类型的保真底层合一），再沿只有一个类型项的约束把已合一的实参传给其余类型参数
// （S ~[]E 由 S 推出 E；近似项取实参的保真底层）。底层都经 ps.under：类型检查器的 Underlying() 是首次实例化的那份，字段身份会串到
// 同布局的另一个声明上。
func (e *env) refine(r funcRef, got binding, pairs []pairing) binding {
	own := r.fn.Signature().TypeParams()
	inferred := func(trial binding) bool {
		for tp, t := range trial {
			if !types.Identical(t, r.b[tp]) {
				return false
			}
		}
		return true
	}
	for _, pr := range pairs {
		p, a := pr.pattern, pr.actual
		if isUntyped(a) || hasTypeParam(a) {
			continue
		}
		if _, named := types.Unalias(p).(*types.Named); !named && !isTypeParam(p) {
			a = e.ps.under(a)
		}
		if trial := maps.Clone(got); unify(p, a, trial) && inferred(trial) {
			got = trial
		}
	}
	for grew := true; grew; {
		grew = false
		for tp := range own.TypeParams() {
			terms := e.ps.termsOf(tp).terms
			t, ok := got[tp]
			if !ok || len(terms) != 1 || !hasTypeParam(terms[0].Type()) {
				continue
			}
			if terms[0].Tilde() {
				t = e.ps.under(t)
			}
			if trial := maps.Clone(got); unify(terms[0].Type(), t, trial) && len(trial) > len(got) && inferred(trial) {
				got, grew = trial, true
			}
		}
	}
	return got
}

// refSig 是标识符 id 引用的函数或方法在本环境下作为函数值的签名（不含接收者）：本模块声明的函数与方法取 funcRef 的原型在它的实参下
// 按写出的类型求值的声明签名（funcSig）；没有解析出具体方法的抽象方法取它所属接口（declaring）的保真底层里同名方法的签名代入本环境
// 绑定；标准库函数取原型签名代入 funcRef 的实参。
func (e *env) refSig(id *ast.Ident) *types.Signature {
	r := e.funcRef(id)
	var sig *types.Signature
	switch u := e.ps.unitOf[r.fn]; {
	case u != nil:
		sig = e.ps.envOf(u, r.b).funcSig(u.node)
	case abstract(r.fn):
		sig = e.apply(e.ps.method(e.declaring(id), r.fn.Id()).Type()).(*types.Signature)
	default:
		sig = r.b.apply(r.fn.Type()).(*types.Signature)
	}
	if sig.Recv() == nil {
		return sig
	}
	return types.NewSignatureType(nil, nil, nil, sig.Params(), sig.Results(), sig.Variadic())
}

// declaring 是抽象方法引用 id 所属的接口类型：方法实际作用的接收者（receiverOf：接口值、类型参数，或经嵌入提升时内嵌的接口字段）；
// 约束投影代入的类型项不带这个方法时，是被代入的类型参数本身（选择记录的接收者）。
func (e *env) declaring(id *ast.Ident) types.Type {
	if recv := e.receiverOf(id); types.IsInterface(recv) {
		return recv
	}
	return e.info().Selections[e.ps.selOf[id]].Recv()
}

// method 是接口 t 的保真底层里 Id 为 id 的方法：t 自己声明的，或经内嵌的接口（逐层取保真底层）提升的；找不到时为 nil。
func (ps *pass) method(t types.Type, id string) *types.Func {
	iface := ps.under(t).(*types.Interface)
	for m := range iface.ExplicitMethods() {
		if m.Id() == id {
			return m
		}
	}
	for embedded := range iface.EmbeddedTypes() {
		if !types.IsInterface(embedded) {
			continue
		}
		if m := ps.method(embedded, id); m != nil {
			return m
		}
	}
	return nil
}

// instanceRef 是标识符 id 静态确定引用的本模块函数或方法的实例（funcRef 的原型与绑定，约束方法在接收者已代入具体类型时是实际方法
// 的实例）；引用的是标准库函数，或经接口值、字典分派的抽象方法时为 nil。层 2 与 T3 只经它取被调实例：实例已由层 1 的引用或层 2 的
// 约束分派建好（intern），按绑定取到的环境就带着它，不新建。
func (e *env) instanceRef(id *ast.Ident) *instance {
	r := e.funcRef(id)
	u := e.ps.unitOf[r.fn]
	if u == nil {
		return nil
	}
	return e.ps.envOf(u, r.b).inst
}

// abstract 判断 f 是接口或约束里声明的方法（没有函数体）。
func abstract(f *types.Func) bool {
	recv := f.Signature().Recv()
	return recv != nil && types.IsInterface(recv.Type())
}

// callType 是调用在本环境下的结果类型：显式类型转换取目标类型；内建函数按 builtinResults；其余调用取被调签名（保真底层）的结果
// （被调是没有代入的类型参数时取记录类型）。
func (e *env) callType(call *ast.CallExpr) types.Type {
	info := e.info()
	if info.Types[call.Fun].IsType() {
		return e.evalType(call.Fun)
	}
	if b, ok := builtinOf(info, call.Fun); ok {
		return builtinResults[b](e, call)
	}
	fn := e.eval(call.Fun)
	if isTypeParam(fn) {
		return e.recorded(call)
	}
	switch results := e.ps.sigOf(fn).Results(); results.Len() {
	case 0:
		return nil
	case 1:
		return results.At(0).Type()
	default:
		return results
	}
}

// builtinOf 判断被调表达式是不是内建函数（按 *types.Builtin 对象识别，含 unsafe.Sizeof 这类包限定的内建函数）。
func builtinOf(info *types.Info, fun ast.Expr) (*types.Builtin, bool) {
	b, ok := info.Uses[refIdent(fun)].(*types.Builtin)
	return b, ok
}

// paramAt 是签名 sig 第 i 个实参对应的形参类型：落进可变形参的实参（packed）对应可变形参的元素类型。
func paramAt(sig *types.Signature, i int, ellipsis bool) types.Type {
	if packed(sig, i, ellipsis) {
		return sig.Params().At(sig.Params().Len() - 1).Type().(*types.Slice).Elem()
	}
	return sig.Params().At(i).Type()
}

// packed 判断签名 sig 的第 i 个实参落进可变形参：调用不带 ...（ellipsis 为假）时，末尾及之后的实参打包成可变形参的切片。
func packed(sig *types.Signature, i int, ellipsis bool) bool {
	return sig.Variadic() && !ellipsis && i >= sig.Params().Len()-1
}
