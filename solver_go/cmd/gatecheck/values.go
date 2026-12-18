package main

import (
	"go/ast"
	"go/token"
	"go/types"
)

// 表达式在层 2 的值与位置：loc 是表达式指代的存储（变量、字段、元素、经指针与通道读写的值，其余表达式就是它的值所在的值槽），
// val 是装着表达式的值的值槽。表达式的值槽首次建立时登记它的来源（引用的函数、取地址、切片、复合字面量的存储、类型断言、内建调用
// 的结果），之后只按静态根取回；值从一处流到另一处只经承接（carry）与调用（callflow）连通。

// varCell 是变量 v 在环境 e 下的值槽：静态根是 v 的 homeEnv 与 v，类型取 varType。
func (f *flow) varCell(e *env, v *types.Var) int {
	c, _ := f.cellOf(root{env: f.ps.homeEnv(v, e), v: v, kind: varRoot}, e.varType(v))
	return c
}

// loc 是表达式 x 指代的位置；不可寻址的表达式是它的值所在的值槽。
func (f *flow) loc(e *env, x ast.Expr) loc {
	if l, ok := f.place(e, x); ok {
		return l
	}
	return static(f.val(e, x))
}

// val 是装着表达式 x 的值的值槽；无类型 nil 没有值（-1）。
func (f *flow) val(e *env, x ast.Expr) int {
	x = ast.Unparen(x)
	r := root{env: e, node: x, kind: exprRoot}
	if l, ok := f.place(e, x); ok {
		return f.materialize(l, r, e.eval(x))
	}
	info := e.info()
	if info.Types[x].IsNil() {
		return -1
	}
	switch x := x.(type) {
	case *ast.CallExpr:
		if !info.Types[x.Fun].IsType() {
			if b, ok := builtinOf(info, x.Fun); ok {
				return f.builtinValue(e, x, b, r)
			}
			return f.outPort(e, x, 0)
		}
	case *ast.IndexExpr:
		if _, ok := instantiated(info, x.X); ok {
			return f.val(e, x.X)
		}
	case *ast.IndexListExpr:
		return f.val(e, x.X)
	}
	c, fresh := f.cellOf(r, e.eval(x))
	if fresh {
		f.define(e, x, c)
	}
	return c
}

// place 是可寻址表达式（变量、字段选择、数组下标）与经引用读写的表达式（切片与 map 的下标、解引用、通道接收）指代的位置。
func (f *flow) place(e *env, x ast.Expr) (loc, bool) {
	info := e.info()
	switch x := x.(type) {
	case *ast.ParenExpr:
		return f.place(e, x.X)
	case *ast.Ident:
		if v, ok := info.ObjectOf(x).(*types.Var); ok {
			return static(f.varCell(e, v)), true
		}
	case *ast.SelectorExpr:
		s, ok := info.Selections[x]
		if !ok {
			if v, ok := info.Uses[x.Sel].(*types.Var); ok {
				return static(f.varCell(e, v)), true
			}
		} else if s.Kind() == types.FieldVal {
			return f.fieldLoc(e, x), true
		}
	case *ast.IndexExpr:
		if isValueIndex(info, x) {
			return f.elemLoc(e, x.X, false)
		}
	case *ast.StarExpr:
		return deref(f.val(e, x.X)), true
	case *ast.UnaryExpr:
		if x.Op == token.ARROW {
			return deref(f.val(e, x.X)), true
		}
	}
	return loc{}, false
}

// fieldLoc 是字段选择途经的位置：从 X 起按选择的逐层下标（selection.index）取字段，途经指针时先读出指针值再取它指向的值。
func (f *flow) fieldLoc(e *env, sel *ast.SelectorExpr) loc {
	cur, t, s := f.loc(e, sel.X), e.eval(sel.X), e.selection(sel)
	for k, field := range s.path {
		if f.kindOf(t) == pointerKind {
			cur = deref(f.materialize(cur, root{env: e, node: sel, kind: loadRoot, n: k}, t))
		}
		cur = f.step(cur, s.index[k])
		t = field.Type()
	}
	return cur
}

// elemLoc 是容器 x 的元素位置，下标、切片表达式与 range 共用：数组取元素子槽，指向数组的指针、切片与通道经引用取元素，map 经引用取
// 存储的值（key 为真时取键）；字符串的字节与其余值没有元素位置。
func (f *flow) elemLoc(e *env, x ast.Expr, key bool) (loc, bool) {
	switch f.kindOf(e.eval(x)) {
	case arrayKind:
		return f.step(f.loc(e, x), elemStep), true
	case pointerKind:
		return f.step(deref(f.val(e, x)), elemStep), true
	case sliceKind, chanKind:
		return deref(f.val(e, x)), true
	case mapKind:
		if key {
			return f.step(deref(f.val(e, x)), keyStep), true
		}
		return f.step(deref(f.val(e, x)), valueStep), true
	}
	return loc{}, false
}

// define 登记表达式值槽 c 的来源：函数引用、方法值与方法表达式是可能执行的函数；函数字面量捕获本环境；取地址指向被取的位置；
// 切片表达式指向被切的元素；复合字面量带它的存储；类型断言按 assertion 承接被断言的值。
func (f *flow) define(e *env, x ast.Expr, c int) {
	info := e.info()
	switch x := x.(type) {
	case *ast.Ident:
		if _, ok := info.Uses[x].(*types.Func); ok {
			f.add(c, fact{fn: e.funcValue(x)})
		}
	case *ast.SelectorExpr:
		s, ok := info.Selections[x]
		switch {
		case !ok:
			if _, ok := info.Uses[x.Sel].(*types.Func); ok {
				f.add(c, fact{fn: e.funcValue(x.Sel)})
			}
		case s.Kind() == types.MethodVal:
			key := deliveryKey{recv: e.eval(x.X), m: info.Uses[x.Sel].(*types.Func), target: e.instanceRef(x.Sel), inv: -1, value: c}
			f.deliver(f.loc(e, x.X), key)
		case s.Kind() == types.MethodExpr:
			f.add(c, fact{fn: e.methodExpr(x)})
		}
	case *ast.FuncLit:
		f.add(c, fact{fn: callable{kind: closureValue, env: e, node: x}})
	case *ast.UnaryExpr:
		if x.Op == token.AND {
			f.addrOf(f.loc(e, x.X), c)
		}
	case *ast.SliceExpr:
		if l, ok := f.elemLoc(e, x.X, false); ok {
			f.addrOf(l, c)
		}
	case *ast.CompositeLit:
		f.literalStorage(e, x, c)
	case *ast.TypeAssertExpr:
		f.assertTo(e, x, c)
	}
}

// builtinValue 是内建调用的结果值槽：append 的结果指向第一个实参的存储与本次新分配的元素存储，new 与 make 指向新分配的存储，
// unsafe.Slice 与 unsafe.SliceData 指向实参指向的元素；其余内建函数的结果不带事实。
func (f *flow) builtinValue(e *env, call *ast.CallExpr, b *types.Builtin, r root) int {
	t := e.eval(call)
	c, fresh := f.cellOf(r, t)
	if !fresh {
		return c
	}
	switch b.Name() {
	case "append":
		f.copyValue(f.operandValue(e, e.args(call)[0]), c)
		f.add(c, fact{at: f.alloc(e, call, t, 0)})
	case "new", "make":
		f.add(c, fact{at: f.alloc(e, call, t, 0)})
	case "Slice", "SliceData":
		f.react(f.operandValue(e, e.args(call)[0]), copyTo{c})
	}
	return c
}

// alloc 是语法节点 x 在环境 e 下第 n 个分配点：类型为 t 的引用值指向的存储。
func (f *flow) alloc(e *env, x ast.Expr, t types.Type, n int) int {
	c, _ := f.cellOf(root{env: e, node: x, kind: allocRoot, n: n}, f.referent(t))
	return c
}

// literalStorage：复合字面量 lit 的值槽 c；省略写法的指针元素（[]*T{{...}}）指向它的容器，切片与 map 字面量的容器指向它的存储。
func (f *flow) literalStorage(e *env, lit *ast.CompositeLit, c int) {
	container := f.literalContainer(e, lit, c)
	if container != c {
		f.add(c, fact{at: container})
	}
	switch t := f.cells[container].typ; f.kindOf(t) {
	case sliceKind, mapKind:
		f.add(container, fact{at: f.alloc(e, lit, t, 1)})
	}
}

// literalContainer 是值槽为 c 的复合字面量 lit 的容器（元素写在它里面）：省略写法的指针元素是新分配的被指向值，其余就是 c。
func (f *flow) literalContainer(e *env, lit *ast.CompositeLit, c int) int {
	if t := f.cells[c].typ; f.kindOf(t) == pointerKind {
		return f.alloc(e, lit, t, 0)
	}
	return c
}

// literalLoc 是复合字面量元素写入的位置：结构体字段（按 elementIndex 的逐层下标取子槽）、数组元素、切片的元素存储与 map 存储的键
// 与值。
func (f *flow) literalLoc(e *env, lit *ast.CompositeLit, r valueRef) loc {
	container := f.literalContainer(e, lit, f.val(e, lit))
	t := f.cells[container].typ
	switch u := f.ps.under(t).(type) {
	case *types.Struct:
		c := container
		for _, k := range e.elementIndex(u, r.n, lit.Elts[r.n]) {
			c = f.child(c, k)
		}
		return static(c)
	case *types.Array:
		return static(f.child(container, elemStep))
	case *types.Slice:
		return static(f.alloc(e, lit, t, 1))
	}
	if r.kind == keyValue {
		return static(f.child(f.alloc(e, lit, t, 1), keyStep))
	}
	return static(f.child(f.alloc(e, lit, t, 1), valueStep))
}

// operandValue 是逻辑值（x 的第 n 个结果，n < 0 时是 x 自己）的值槽。
func (f *flow) operandValue(e *env, o operand) int {
	if o.result < 0 {
		return f.val(e, o.x)
	}
	return f.outPort(e, ast.Unparen(o.x).(*ast.CallExpr), o.result)
}

// srcCell 是承接来源一端 r 的值槽（没有来源的值时为 -1）。
func (f *flow) srcCell(e *env, r valueRef) int {
	switch r.kind {
	case exprValue:
		return f.operandValue(e, r.o)
	case rangeValue:
		return f.rangeSource(e, r.x, r.n)
	case elemsValue:
		from := f.operandValue(e, r.o)
		return f.materialize(deref(from), root{env: e, node: r.o.x, kind: elemsRoot, n: r.o.result}, f.referent(f.cells[from].typ))
	}
	return -1
}

// dstLoc 是承接去向一端 r 的位置。
func (f *flow) dstLoc(e *env, r valueRef) loc {
	switch r.kind {
	case exprValue:
		return f.loc(e, r.o.x)
	case varValue:
		return static(f.varCell(e, r.v))
	case argValue:
		return f.argLoc(e, r.x.(*ast.CallExpr), r.n)
	case elemsValue:
		return deref(f.operandValue(e, r.o))
	case mapKeyValue:
		return f.step(deref(f.operandValue(e, r.o)), keyStep)
	}
	return f.literalLoc(e, r.x.(*ast.CompositeLit), r)
}

// carry 在层 2 执行一次承接：两端类型登记字段读取蕴含（linkReads），来源的值承接进去向；去向为 noValue 的承接（比较、panic）没有
// 去向位置，只在装箱时分派接口方法，panic 交给 any 也配不出字段。
func (f *flow) carry(e *env, c conversion) {
	if c.dst.value.kind == noValue {
		if c.boxes() {
			f.dispatchAll(types.Default(c.src.typ), c.dst.typ.Underlying().(*types.Interface))
		}
		return
	}
	f.ps.linkReads(c.src.typ, c.dst.typ, e)
	f.assign(f.srcCell(e, c.src.value), f.dstLoc(e, c.dst.value))
}

// rangeSource 是 range 表达式 x 第 k 个迭代变量的来源：map 的键与值、通道的元素（只有 k=0）与其余容器的元素（k=1）来自元素位置
// （elemLoc）；下标、字符串与整数的迭代值不带事实；迭代函数由 yield 连通（rangeCall），没有这里的来源。
func (f *flow) rangeSource(e *env, x ast.Expr, k int) int {
	t := e.eval(x)
	kind := f.kindOf(t)
	if kind == funcKind {
		return -1
	}
	c, fresh := f.cellOf(root{env: e, node: x, kind: rangeRoot, n: k}, e.rangeTypes(t, e.subst())[0][k])
	if !fresh || k == 0 && kind != mapKind && kind != chanKind {
		return c
	}
	if l, ok := f.elemLoc(e, x, kind == mapKind && k == 0); ok {
		f.load(l, c)
	}
	return c
}
