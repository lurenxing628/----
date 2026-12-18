package main

import (
	"go/ast"
	"go/types"
)

// 调用的流向：每次调用有独立的入参端口与出参端口（invocation），实参经承接进入参端口，结果从出参端口流出。被调表达式和其他表达式
// 一样有值槽：引用的本模块或标准库函数、函数字面量、方法值（接收者沿选择路径走到实际接收者，经接口值时按流进的动态类型）与方法
// 表达式在值槽首次建立时登记为可能执行的函数（callable），沿值槽传来的函数值也在这里；到达被调表达式值槽的每个 callable 各自连通
// 这次调用的端口，直接调用与经函数值调用是同一条路。函数值沿值槽传播：赋值、字段与转换、容器、指针、闭包捕获、返回、装箱与断言
// 都经同一套承接。

// callableKind 是可能执行的函数的种类。
type callableKind uint8

const (
	fnValue          callableKind = iota // 本模块函数或方法的实例 inst（方法值的接收者已在取值时承接进接收者变量）
	closureValue                         // 环境 env 里的函数字面量 node：形参、结果与捕获的变量都在 env 里
	ifaceMethodValue                     // 接口方法值：值槽 cell 里接口值的动态类型执行方法 m
	methodExprValue                      // 方法表达式：第 0 个实参是类型为 recv 的接收者，执行 m（具体方法的实例为 inst）
	stdValue                             // 标准库函数原型 m，实例化签名 sig
	stdMethodValue                       // 标准库方法原型 m：接收者是值槽 cell 里的值，实例化签名 sig
	poolValue                            // 标准库调用池 pool 交出的签名为 sig 的函数（如 slices.Values 的结果）
	yieldValue                           // range 迭代函数 node 时交给它的 yield：实参依次承接进循环变量
)

type callable struct {
	kind callableKind
	inst *instance
	env  *env
	node ast.Node
	cell int
	pool int
	recv types.Type
	m    *types.Func
	sig  *types.Signature
}

// invocation 是一次调用的端口：ins 依次承接实参（可变形参是切片），outs 依次交出结果；pool ≥ 0 表示它是标准库池 pool 回调函数时
// 的调用，端口就是池里的值槽。
type invocation struct {
	ins, outs []int
	pool      int
}

// invKey 区分调用：调用表达式或 range 语句（node），去掉第 0 个入参的同一调用（base ≥ 0，方法表达式的接收者），或池 pool 以签名
// sig 的回调。
type invKey struct {
	env  *env
	node ast.Node
	base int
	pool int
	sig  *types.Signature
}

func (f *flow) intern(k invKey, build func() invocation) int {
	if id, ok := f.invOf[k]; ok {
		return id
	}
	f.invs = append(f.invs, build())
	f.invOf[k] = len(f.invs) - 1
	return len(f.invs) - 1
}

// calleeSig 是调用在本环境下的被调签名（sigOf；方法表达式的接收者是第 0 个形参）。
func calleeSig(e *env, call *ast.CallExpr) *types.Signature { return e.ps.sigOf(e.eval(call.Fun)) }

// inPort 是调用的第 i 个入参端口；不带 ... 的可变实参打包进元素存储，可变形参的端口指向它。
func (f *flow) inPort(e *env, call *ast.CallExpr, i int) int {
	sig := calleeSig(e, call)
	c, fresh := f.cellOf(root{env: e, node: call, kind: inRoot, n: i}, sig.Params().At(i).Type())
	if fresh && packed(sig, i, call.Ellipsis.IsValid()) {
		f.add(c, fact{at: f.pack(e, call, sig)})
	}
	return c
}

func (f *flow) pack(e *env, call *ast.CallExpr, sig *types.Signature) int {
	c, _ := f.cellOf(root{env: e, node: call, kind: packRoot}, f.referent(sig.Params().At(sig.Params().Len()-1).Type()))
	return c
}

func (f *flow) outPort(e *env, call *ast.CallExpr, j int) int {
	c, _ := f.cellOf(root{env: e, node: call, kind: outRoot, n: j}, calleeSig(e, call).Results().At(j).Type())
	return c
}

// argLoc 是调用第 i 个实参承接进的位置：入参端口，不带 ... 的可变实参是打包的元素存储。
func (f *flow) argLoc(e *env, call *ast.CallExpr, i int) loc {
	sig := calleeSig(e, call)
	if packed(sig, i, call.Ellipsis.IsValid()) {
		return static(f.pack(e, call, sig))
	}
	return static(f.inPort(e, call, i))
}

func (f *flow) invocation(e *env, call *ast.CallExpr) int {
	return f.intern(invKey{env: e, node: call, base: -1, pool: -1}, func() invocation {
		sig := calleeSig(e, call)
		in := invocation{ins: make([]int, sig.Params().Len()), outs: make([]int, sig.Results().Len()), pool: -1}
		for i := range in.ins {
			in.ins[i] = f.inPort(e, call, i)
		}
		for j := range in.outs {
			in.outs[j] = f.outPort(e, call, j)
		}
		return in
	})
}

// shift 是调用 inv 去掉第 0 个入参（方法表达式的接收者）后的端口。
func (f *flow) shift(inv int) int {
	return f.intern(invKey{base: inv, pool: -1}, func() invocation {
		in := f.invs[inv]
		return invocation{ins: in.ins[1:], outs: in.outs, pool: in.pool}
	})
}

// call 连通调用：显式类型转换与内建函数只有承接；其余被调都是被调表达式的值（val），到达它的每个可能执行的函数各自执行这次调用。
func (f *flow) call(e *env, call *ast.CallExpr) {
	info := e.info()
	if _, ok := builtinOf(info, call.Fun); ok || info.Types[call.Fun].IsType() {
		return
	}
	f.react(f.val(e, call.Fun), callThrough{f.invocation(e, call)})
}

// funcValue 是标识符 id 引用的声明函数作为函数值：原型（funcRef）没有本模块声明单元的是标准库函数，取原型与 id 在本环境下的实例化
// 签名（显式实例化的下标已由 val 剥掉，写出与推断的类型实参都在 id 的 funcRef 里）；本模块函数取 instanceRef 给出的实例。
func (e *env) funcValue(id *ast.Ident) callable {
	if fn := e.funcRef(id).fn; e.ps.unitOf[fn] == nil {
		return callable{kind: stdValue, m: fn, sig: e.ps.sigOf(e.eval(id))}
	}
	return callable{kind: fnValue, inst: e.instanceRef(id)}
}

// methodExpr 是方法表达式 sel（T.M、(*T).M 或 I.M）作为函数：第 0 个实参是接收者，具体方法的实例取 instanceRef。
func (e *env) methodExpr(sel *ast.SelectorExpr) callable {
	m := e.info().Uses[sel.Sel].(*types.Func)
	return callable{kind: methodExprValue, recv: e.evalType(sel.X), m: m, inst: e.instanceRef(sel.Sel)}
}

type callThrough struct{ inv int }

func (r callThrough) on(f *flow, x fact) { f.invoke(x.fn, r.inv) }

// invoke 让函数 c 执行调用 inv。
func (f *flow) invoke(c callable, inv int) {
	switch c.kind {
	case fnValue:
		f.connect(c.inst.env, c.inst.unit.node, inv)
	case closureValue:
		f.connect(c.env, c.node, inv)
	case ifaceMethodValue:
		f.react(c.cell, ifaceCall{m: c.m, inv: inv})
	case methodExprValue:
		key := deliveryKey{recv: c.recv, m: c.m, target: c.inst, inv: f.shift(inv), value: -1}
		f.deliver(static(f.invs[inv].ins[0]), key)
	case stdValue:
		f.callStd(f.poolFor(inv, c.m), c.sig, c.m.Signature(), inv)
	case stdMethodValue:
		f.callStdMethod(c, inv)
	case poolValue:
		f.callStd(c.pool, c.sig, c.sig, inv)
	case yieldValue:
		rng := c.node.(*ast.RangeStmt)
		for k, lhs := range [2]ast.Expr{rng.Key, rng.Value} {
			if lhs != nil && !isBlank(lhs) {
				f.assign(f.invs[inv].ins[k], f.loc(c.env, lhs))
			}
		}
	}
}

// connect 让环境 env 里的函数声明或函数字面量 fn 执行调用 inv：入参承接进形参，结果变量承接进出参。
func (f *flow) connect(env *env, fn ast.Node, inv int) {
	sig := declSig(env.info(), fn)
	in := f.invs[inv]
	for i, x := range in.ins {
		f.carryPort(env, x, f.varCell(env, sig.Params().At(i)))
	}
	for j, y := range in.outs {
		f.carryPort(env, f.varCell(env, sig.Results().At(j)), y)
	}
}

// carryPort 让值槽 s 的值经调用端口承接进值槽 d。端口的类型取调用处所见的签名（经约束方法或接口值分派时是约束或接口里写的方法
// 签名，与被调形参、结果的声明不是同一份），两端按值槽的类型登记字段读取蕴含（linkReads）。
func (f *flow) carryPort(env *env, s, d int) {
	f.ps.linkReads(f.cells[s].typ, f.cells[d].typ, env)
	f.copyValue(s, d)
}

// rangeCall：range 迭代函数就是以 yield 为实参调用它，yield 的实参依次承接进循环变量。
func (f *flow) rangeCall(e *env, n *ast.RangeStmt) {
	t := e.eval(n.X)
	if f.kindOf(t) != funcKind {
		return
	}
	y, _ := f.cellOf(root{env: e, node: n, kind: yieldRoot}, f.ps.sigOf(t).Params().At(0).Type())
	f.add(y, fact{fn: callable{kind: yieldValue, env: e, node: n}})
	inv := f.intern(invKey{env: e, node: n, base: -1, pool: -1}, func() invocation { return invocation{ins: []int{y}, pool: -1} })
	f.react(f.val(e, n.X), callThrough{inv})
}
