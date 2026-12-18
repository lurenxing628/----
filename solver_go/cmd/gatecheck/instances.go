package main

import (
	"go/ast"
	"go/types"
	"slices"
)

// env 是一个声明单元在一组绑定下的求值现场：层 1 实例、约束投影、层 3 假设见证、不代入实参的裸环境，以及求被引用函数的签名与
// 具名类型保真底层时的声明环境，每个（单元, 实参）恰有一个（envOf）。全部规则都经它求表达式的实际类型（eval）、函数引用的实例
// （funcRef）与选择的解析（selection），结果按环境缓存。这组实参在层 1 有实例时 inst 就是它（intern）。
type env struct {
	ps    *pass
	unit  *unit
	b     binding
	inst  *instance
	cache map[ast.Expr]types.Type
	refs  map[*ast.Ident]funcRef
	sels  map[*ast.SelectorExpr]selection
}

// envOf 是单元 u 在绑定 b 下唯一的求值环境（按 sameArgs 判重）：同一组实参的实例、投影、见证与声明求值共用一份缓存。
func (ps *pass) envOf(u *unit, b binding) *env {
	for _, e := range u.envs {
		if sameArgs(u.params, e.b, b) {
			return e
		}
	}
	e := &env{ps: ps, unit: u, b: b, cache: map[ast.Expr]types.Type{}, refs: map[*ast.Ident]funcRef{},
		sels: map[*ast.SelectorExpr]selection{}}
	u.envs = append(u.envs, e)
	return e
}

func (e *env) info() *types.Info { return e.unit.pkg.info }

// subst 是本环境的代入：绑定 b，局部类型按外层实参取实例。
func (e *env) subst() subst { return subst{b: e.b, ps: e.ps} }

func (e *env) apply(t types.Type) types.Type { return e.subst().apply(t) }

// intern 返回单元 u 在绑定 b 下的实例：这组实参（envOf 按 sameArgs 判重）的环境已带实例就复用，否则新建并排进待展开队列。
// 判重同时让有限互调的泛型（a[T] 调 b[T]、b[T] 调 a[T]，或交换实参的递归）自然终止。
func (ps *pass) intern(u *unit, b binding) *instance {
	e := ps.envOf(u, b)
	if e.inst != nil {
		return e.inst
	}
	e.inst = &instance{env: e}
	u.instances = append(u.instances, e.inst)
	ps.pending = append(ps.pending, e.inst)
	return e.inst
}

// expand 是层 1 的工作队列：逐个展开待展开的实例，直到闭包。
func (ps *pass) expand() {
	for len(ps.pending) > 0 {
		in := ps.pending[0]
		ps.pending = ps.pending[1:]
		ps.link(in)
	}
}

// link 把实例 in 的语法在它的绑定下引用到的单元实例登记成出边并实例化目标；没有自己类型参数的局部单元不论是否被引用都随外层
// 实例按同一组实参实例化（局部类型声明本身也接受核对）；泛型具名类型的实例还带出它不带自己类型参数的方法按同一组实参的实例。
func (ps *pass) link(in *instance) {
	ps.references(in.env, func(t *unit, b binding, isType bool) {
		target := ps.intern(t, b)
		if isType {
			in.types = append(in.types, target)
		} else {
			in.calls = append(in.calls, target)
		}
	})
	u := in.unit
	for _, l := range u.locals {
		if len(l.params) == l.inherited {
			in.types = append(in.types, ps.intern(l, in.typeArgs(nil, l)))
		}
	}
	for _, m := range u.methods {
		mb := make(binding, len(m.params))
		for i, tp := range m.params {
			mb[tp] = in.b[u.params[i]]
		}
		ps.intern(m, mb)
	}
}

// seed 把泛型单元 u 语法里不依赖它自己类型参数的闭合引用（实参全部具体的函数、方法与类型实例）登记进层 1：即使 u 从未被实例化，
// 这些实例也真实写在源码里，照常接受 T1、T2 与 T4 的核对。它们不是任何实例的出边，不进层 2。
func (ps *pass) seed(u *unit) {
	ps.references(ps.bareEnv(u), func(t *unit, b binding, _ bool) {
		if closedBinding(b) {
			ps.intern(t, b)
		}
	})
}

// references 在环境 e 下解析单元语法里的每处引用，给出目标单元与代入它的实参：本模块的函数与方法（funcRef：接收者实参取实际
// 接收者，自身实参按本次调用的实参求值改写），以及本模块的类型与别名（普通类型的唯一实例、泛型实例化、承接外层实参的局部类型）。
func (ps *pass) references(e *env, visit func(t *unit, b binding, isType bool)) {
	info := e.info()
	ps.walk(e.unit, func(n ast.Node, _ []ast.Node) bool {
		id, ok := n.(*ast.Ident)
		if !ok {
			return true
		}
		switch obj := info.Uses[id].(type) {
		case *types.Func:
			if t := ps.unitOf[obj.Origin()]; t != nil {
				visit(t, e.funcRef(id).b, false)
			}
		case *types.TypeName:
			if t := ps.unitOf[obj]; t != nil {
				visit(t, e.typeArgs(id, t), true)
			}
		}
		return true
	})
}

// typeArgs 是引用 id 对类型或别名单元 t（别名求值时是声明所在的单元 typeDecl.unit，不成单元的局部别名所在的单元没有类型参数）代入
// 的实参：局部类型先承接本环境里外层声明的实参，再是本处实例化写出的类型实参在本环境下的求值（类型的实例化总是写全实参；类型检查器
// 记录的实参会把同布局的匿名 struct 串到首次实例化的那个，嵌套的 Nest[Box[...]] 也一样）。
func (e *env) typeArgs(id *ast.Ident, t *unit) binding {
	b := make(binding, len(t.params))
	for _, tp := range t.params[:t.inherited] {
		b[tp] = e.apply(tp)
	}
	for i, x := range e.ps.indices[id] {
		b[t.params[t.inherited+i]] = e.evalType(x)
	}
	return b
}

// recvBinding 是方法 fn（原型）作用于实际接收者类型 recv 时代入接收者类型参数的实参；接收者不是泛型时为空。
func recvBinding(fn *types.Func, recv types.Type) binding {
	b := binding{}
	params := fn.Signature().RecvTypeParams()
	if params.Len() > 0 {
		named, _ := receiverNamed(recv)
		for i := 0; i < params.Len(); i++ {
			b[params.At(i)] = named.TypeArgs().At(i)
		}
	}
	return b
}

func envsOf(ins []*instance) []*env {
	out := make([]*env, len(ins))
	for i, in := range ins {
		out[i] = in.env
	}
	return out
}

// envs 是逐实例核对单元 u 的环境：层 1 的全部具体实例；没有实例的泛型声明按约束投影（projections）核对，只构造一次（可以为空）。
func (ps *pass) envs(u *unit) []*env {
	if len(u.instances) > 0 {
		return envsOf(u.instances)
	}
	if !u.projectedDone {
		u.projected, u.projectedDone = ps.envsAt(u, ps.projections(u)), true
	}
	return u.projected
}

// envsAt 是单元 u 依次在绑定 bs 下的求值环境。
func (ps *pass) envsAt(u *unit, bs []binding) []*env {
	out := make([]*env, len(bs))
	for i, b := range bs {
		out[i] = ps.envOf(u, b)
	}
	return out
}

// bareEnv 是不代入任何实参的环境：播种闭合引用与 T1 的 Fail-Closed 核对（非泛型单元就是它唯一实例的环境）。
func (ps *pass) bareEnv(u *unit) *env { return ps.envOf(u, binding{}) }

// hasReached 判断单元 u 在层 2 里有可达的实例。
func (ps *pass) hasReached(u *unit) bool {
	return slices.ContainsFunc(u.instances, func(in *instance) bool { return ps.reached[in] })
}
