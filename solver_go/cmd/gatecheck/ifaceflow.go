package main

import (
	"go/ast"
	"go/types"
)

// 接口值的流向：具体值装进接口时，接口值槽得到装箱事实 {动态类型, 载荷值槽}，并分派目标接口的全部方法；接口之间的承接原样复制
// 事实。类型断言与类型 switch 按动态类型筛选：断言到接口时实现它的事实原样流进结果并分派该接口的方法，断言到具体类型时
// types.Identical 的事实把载荷按值承接进结果（两端的结构体字段读取互相登记蕴含）。经接口值的方法调用对每个流进接收者的事实由它的
// 动态类型执行（deliver），接收者就是载荷。标准库交出的池接口事实以它的接口类型作动态类型参与筛选：断言到它实现的接口时原样流过，
// 不匹配任何具体类型；经它的方法调用在交出它的池里执行。

// dispatchAll：具体类型 t 装进接口 iface（或断言为它）时，t 实现 iface 的每个方法在运行时都可能经接口值执行，选中的方法记进
// pass.dynamic；池接口事实的接口类型上选中的都是抽象方法，不记。经接口值的调用（callOn）执行的方法都已在这里登记过：接口值槽里的
// 装箱事实只来自装箱与断言到接口，接口之间的承接只流向方法集是来源子集的接口，池接口事实只执行标准库调用。
func (f *flow) dispatchAll(t types.Type, iface *types.Interface) {
	for m := range iface.Methods() {
		k := methodKey{t, m}
		f.dispatch(k)
		if fn := f.selectMethod(k).fn; !abstract(fn) {
			f.ps.dynamic[fn.Origin()] = true
		}
	}
}

// assertMode 是断言对接口值里事实的处理：断言到接口时实现者原样流过并分派接口方法；断言到具体类型时同一类型的载荷按值承接进结果；
// 多项 case 里的具体类型项只筛选，匹配的事实原样流进分支变量（它的类型仍是被断言的接口）。
type assertMode uint8

const (
	ifaceAssert assertMode = iota
	unboxAssert
	matchAssert
)

// assertion 是一处类型断言或类型 switch 分支：流进被断言值槽的每个事实按 mode 与目标类型 target 核对，结果进值槽 result（-1 表示
// 分支没有绑定变量，接口项照常分派方法）。
type assertion struct {
	target types.Type
	result int
	mode   assertMode
	env    *env
}

func (a assertion) on(f *flow, x fact) {
	switch a.mode {
	case ifaceAssert:
		iface := a.target.Underlying().(*types.Interface)
		if !types.Implements(x.typ, iface) {
			return
		}
		f.dispatchAll(x.typ, iface)
		if a.result >= 0 {
			f.add(a.result, x)
		}
	case unboxAssert:
		if types.Identical(x.typ, a.target) {
			f.ps.linkReads(x.typ, a.target, a.env)
			f.copyValue(x.at, a.result)
		}
	case matchAssert:
		if types.Identical(x.typ, a.target) {
			f.add(a.result, x)
		}
	}
}

// assertTo 登记类型断言 n 的结果值槽 c：c 的类型是断言目标。
func (f *flow) assertTo(e *env, n *ast.TypeAssertExpr, c int) {
	target, mode := f.cells[c].typ, unboxAssert
	if f.kindOf(target) == ifaceKind {
		mode = ifaceAssert
	}
	f.react(f.val(e, n.X), assertion{target: target, result: c, mode: mode, env: e})
}

// typeSwitch 登记类型 switch 的每个分支：单项 case 与同一目标的类型断言一致（分支变量是该项类型的值）；多项 case 逐项核对，接口项
// 实现即分派、具体项同一类型即匹配，匹配任一项的事实原样流进分支变量；nil 项不匹配任何事实；default 流进全部事实。同一 switch
// 各分支的隐式变量位置相同，分支变量按各自的 *types.Var 区分值槽。
func (f *flow) typeSwitch(e *env, n *ast.TypeSwitchStmt) {
	info := e.info()
	x, bound := typeSwitchOperand(n)
	from := f.val(e, x)
	for _, stmt := range n.Body.List {
		clause := stmt.(*ast.CaseClause)
		result := -1
		if bound {
			result = f.varCell(e, info.Implicits[clause].(*types.Var))
		}
		if clause.List == nil {
			if result >= 0 {
				f.react(from, copyTo{result})
			}
			continue
		}
		for _, item := range clause.List {
			if info.Types[item].IsNil() {
				continue
			}
			target := e.evalType(item)
			mode := ifaceAssert
			switch {
			case f.kindOf(target) == ifaceKind:
			case len(clause.List) == 1:
				mode = unboxAssert
			default:
				mode = matchAssert
			}
			if result >= 0 || mode == ifaceAssert {
				f.react(from, assertion{target: target, result: result, mode: mode, env: e})
			}
		}
	}
}

// typeSwitchOperand 是类型 switch 被断言的表达式，以及分支是否绑定了变量（switch v := x.(type)）。
func typeSwitchOperand(n *ast.TypeSwitchStmt) (ast.Expr, bool) {
	if assign, ok := n.Assign.(*ast.AssignStmt); ok {
		return assign.Rhs[0].(*ast.TypeAssertExpr).X, true
	}
	return n.Assign.(*ast.ExprStmt).X.(*ast.TypeAssertExpr).X, false
}

// ifaceCall 是经接口值执行方法 m 的调用 inv：流进接收者值槽的每个事实各自执行（callOn）。
type ifaceCall struct {
	m   *types.Func
	inv int
}

func (r ifaceCall) on(f *flow, x fact) { f.callOn(x, r.m, r.inv) }

// callOn 让接口值里的事实 x 执行方法 m 的调用 inv：装箱事实由动态类型执行（deliver），接收者是载荷；池接口事实在交出它的池里按 m 的
// 签名执行标准库调用。
func (f *flow) callOn(x fact, m *types.Func, inv int) {
	if f.kindOf(x.typ) == ifaceKind {
		f.callStd(x.at, m.Signature(), m.Origin().Signature(), inv)
		return
	}
	f.deliver(static(x.at), deliveryKey{recv: x.typ, m: m, inv: inv, value: -1})
}

// deliveryKey 是一次方法执行：位置上类型为 recv 的接收者执行方法 m。target 是调用处静态确定的实例（已代入方法自身的类型实参），
// 为空时按选中的方法与实际接收者确定；inv ≥ 0 时按调用 inv 连通实参与结果，否则把执行的函数作为方法值放进值槽 value。
type deliveryKey struct {
	recv   types.Type
	m      *types.Func
	target *instance
	inv    int
	value  int
}

// delivery 是一次方法执行：选中的方法、途经的嵌入字段在各层结构体里的下标（取自 recv 上 m 的选择，selectMethod）与执行的实例
// （选中抽象方法或标准库方法时为空）。
type delivery struct {
	deliveryKey
	fn    *types.Func
	index []int
	inst  *instance
}

// deliver 从位置 at 出发执行 key：沿选中方法途经的嵌入字段走到实际接收者（途经指针时对每个目标继续走），再由 finish 执行。没有静态
// 实例时经 dispatch 记下途经字段的读取与执行的实例。
func (f *flow) deliver(at loc, key deliveryKey) {
	d, ok := f.deliveryOf[key]
	if !ok {
		k := methodKey{key.recv, key.m}
		s, inst := f.selectMethod(k), key.target
		if inst == nil {
			inst = f.dispatch(k)
		}
		d = len(f.deliveries)
		f.deliveries = append(f.deliveries, delivery{key, s.fn, s.index, inst})
		f.deliveryOf[key] = d
	}
	if at.via < 0 {
		f.toReceiver(d, 0, at.at)
		return
	}
	f.react(at.via, receiverFrom{d, at.path})
}

// toReceiver 在值槽 c 上走执行 d 途经的第 k 个嵌入字段及之后的字段。
func (f *flow) toReceiver(d, k, c int) {
	dl := f.deliveries[d]
	if k == len(dl.index) {
		f.finish(dl, c)
		return
	}
	if f.kindOf(f.cells[c].typ) == pointerKind {
		f.react(c, receiverStep{d, k})
		return
	}
	f.toReceiver(d, k+1, f.child(c, dl.index[k]))
}

type receiverFrom struct{ d, path int }

func (r receiverFrom) on(f *flow, x fact) { f.toReceiver(r.d, 0, f.follow(x.at, r.path)) }

// receiverStep：途经的第 k 个字段在指针指向的每个目标上取。
type receiverStep struct{ d, k int }

func (r receiverStep) on(f *flow, x fact) {
	f.toReceiver(r.d, r.k+1, f.child(x.at, f.deliveries[r.d].index[r.k]))
}

// finish 在实际接收者值槽 c 上执行：选中的是内嵌接口字段的方法时，由这个接口值的动态类型继续执行（方法值则是接口方法值）；标准库
// 方法带着接收者值槽按标准库调用执行；本模块的方法让接收者承接进它的接收者变量，再连通调用或成为方法值。
func (f *flow) finish(dl delivery, c int) {
	var fn callable
	switch {
	case abstract(dl.fn):
		if dl.inv >= 0 {
			f.react(c, ifaceCall{m: dl.fn, inv: dl.inv})
			return
		}
		fn = callable{kind: ifaceMethodValue, cell: c, m: dl.fn}
	case dl.inst == nil:
		fn = callable{kind: stdMethodValue, cell: c, m: dl.fn.Origin(), sig: dl.fn.Signature()}
	default:
		f.bindReceiver(c, dl.inst)
		fn = callable{kind: fnValue, inst: dl.inst}
	}
	if dl.inv >= 0 {
		f.invoke(fn, dl.inv)
		return
	}
	f.add(dl.value, fact{fn: fn})
}

// bindReceiver：值槽 c 里的值作为方法实例 in 的接收者——指针接收者作用于可寻址的值时取它的地址，值接收者作用于指针时取指向的值。
func (f *flow) bindReceiver(c int, in *instance) {
	recv := declSig(in.info(), in.unit.node).Recv()
	param := f.varCell(in.env, recv)
	_, byPointer := receiverNamed(recv.Type())
	switch pointer := f.kindOf(f.cells[c].typ) == pointerKind; {
	case byPointer && !pointer:
		f.add(param, fact{at: c})
	case !byPointer && pointer:
		f.react(c, loadThrough{to: param})
	default:
		f.copyValue(c, param)
	}
}
