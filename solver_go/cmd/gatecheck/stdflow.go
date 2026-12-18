package main

import (
	"go/types"
)

// 标准库调用没有可连的函数体，按标准库公开签名连通实参、接收者与结果：一次标准库调用（同一调用处的同一个标准库函数或方法）一个
// 池，池里每种类型（types.Identical）一个值槽。实参与方法的接收者按类型入池，并沿类型结构把它指向的元素、map 的键与值、结构体字段
// 与数组元素按各自的类型入池；结果按类型出池——池给每种引用类型各分配一份存储，元素从池里对应类型的值槽取，函数类型的值另有池交出
// 的合成函数（被调用时按同一个池执行，如 slices.Values 返回的迭代函数），带方法的接口类型的值另有池接口事实（经它调用方法时在同一个
// 池里按方法签名执行，如 io.NopCloser 返回的 io.ReadCloser）。方法的接收者指向某个池分配的存储时，这次调用也在分配它的
// 池里执行，构造调用（bufio.NewReader）与之后的方法调用（ReadByte）由此共享池里的状态。只有标准库原型里本身是函数签名或接口的
// 形参是回调：池以池里对应类型的值为实参调用到达该实参的每个函数（接口实参则执行接口的每个方法），结果回到池里；类型参数实例化
// 出的函数类型是数据，只进出池，不被库调用（slices.Insert([]func(){}, 0, f) 里的 f）。池在回调里再调用标准库函数时沿用同一个池，
// 池的个数因此有限；池里的类型只来自实参、接收者与结果的类型结构，递归类型回到已有的值槽。

type pool struct {
	types []types.Type
	cells []int
}

type poolKey struct {
	inv int
	fn  *types.Func
}

// poolFor 是调用 inv 执行标准库函数 fn 的池：池回调里的调用沿用回调它的池。
func (f *flow) poolFor(inv int, fn *types.Func) int {
	if p := f.invs[inv].pool; p >= 0 {
		return p
	}
	k := poolKey{inv, fn}
	if p, ok := f.poolOf[k]; ok {
		return p
	}
	f.pools = append(f.pools, &pool{})
	f.poolOf[k] = len(f.pools) - 1
	return len(f.pools) - 1
}

// poolCell 是池 p 里类型 t 的值槽；新建时先登记类型再沿类型结构连通它的组成部分。
func (f *flow) poolCell(p int, t types.Type) int {
	pl := f.pools[p]
	for i, u := range pl.types {
		if types.Identical(u, t) {
			return pl.cells[i]
		}
	}
	k := len(pl.types)
	c, _ := f.cellOf(root{kind: poolRoot, n: p, k: k}, t)
	pl.types = append(pl.types, t)
	pl.cells = append(pl.cells, c)
	switch u := f.ps.under(t).(type) {
	case *types.Pointer, *types.Slice, *types.Chan:
		fresh := f.poolAlloc(p, k, f.referent(t))
		f.add(c, fact{at: fresh})
		comp := f.poolCell(p, f.referent(t))
		f.copyValue(comp, fresh)
		f.react(c, loadThrough{to: comp})
	case *types.Map:
		fresh := f.poolAlloc(p, k, t)
		f.add(c, fact{at: fresh})
		for _, s := range [2]int{keyStep, valueStep} {
			part := f.child(fresh, s)
			comp := f.poolCell(p, f.cells[part].typ)
			f.copyValue(comp, part)
			f.react(c, loadThrough{path: f.extend(0, s), to: comp})
		}
	case *types.Struct:
		for i := range u.NumFields() {
			f.mirror(p, f.child(c, i))
		}
	case *types.Array:
		f.mirror(p, f.child(c, elemStep))
	case *types.Signature:
		f.add(c, fact{fn: callable{kind: poolValue, pool: p, sig: u}})
	case *types.Interface:
		if u.NumMethods() > 0 {
			f.add(c, fact{at: p, typ: t})
		}
	}
	return c
}

// poolAlloc 是池 p 为第 k 种类型新分配的存储（类型 t），并登记它由池 p 分配。
func (f *flow) poolAlloc(p, k int, t types.Type) int {
	c, _ := f.cellOf(root{kind: poolAllocRoot, n: p, k: k}, t)
	f.allocator[c] = p
	return c
}

// mirror：按值组成部分的子槽 part 与池里同类型的值槽互通。
func (f *flow) mirror(p, part int) {
	comp := f.poolCell(p, f.cells[part].typ)
	f.copyValue(part, comp)
	f.copyValue(comp, part)
}

// callStd 让池 p 执行调用 inv：sig 是实例化签名，origin 是判定回调的原型签名。
func (f *flow) callStd(p int, sig, origin *types.Signature, inv int) {
	in := f.invs[inv]
	for i, x := range in.ins {
		t := sig.Params().At(i).Type()
		f.copyValue(x, f.poolCell(p, t))
		switch o := origin.Params().At(i).Type(); {
		case signatureOf(o) != nil:
			f.react(x, poolCall{p, f.ps.sigOf(t)})
		case isInterface(o):
			f.react(x, poolMethods{p, t.Underlying().(*types.Interface)})
		}
	}
	for j, y := range in.outs {
		f.copyValue(f.poolCell(p, sig.Results().At(j).Type()), y)
	}
}

// callStdMethod 让标准库方法 c 执行调用 inv：接收者作为输入在本次调用的池里执行；接收者是指向某个池分配的存储的指针时，这次调用
// 也在分配它的池里执行，接收者一并连进那个池。
func (f *flow) callStdMethod(c callable, inv int) {
	f.callStdOn(f.poolFor(inv, c.m), c, inv)
	if f.kindOf(f.cells[c.cell].typ) == pointerKind {
		f.react(c.cell, stdReceiver{c, inv})
	}
}

// callStdOn 让池 p 以接收者为输入执行标准库方法 c 的调用 inv。
func (f *flow) callStdOn(p int, c callable, inv int) {
	f.copyValue(c.cell, f.poolCell(p, f.cells[c.cell].typ))
	f.callStd(p, c.sig, c.m.Signature(), inv)
}

// stdReceiver：标准库方法 c 的接收者指向池分配的存储时，调用 inv 也在分配它的池里执行。
type stdReceiver struct {
	c   callable
	inv int
}

func (r stdReceiver) on(f *flow, x fact) {
	if p, ok := f.allocator[x.at]; ok {
		f.callStdOn(p, r.c, r.inv)
	}
}

// poolInvocation 是池 p 以签名 sig 回调函数时的调用：入参与出参都是池里对应类型的值槽。
func (f *flow) poolInvocation(p int, sig *types.Signature) int {
	return f.intern(invKey{base: -1, pool: p, sig: sig}, func() invocation {
		in := invocation{ins: make([]int, sig.Params().Len()), outs: make([]int, sig.Results().Len()), pool: p}
		for i := range in.ins {
			in.ins[i] = f.poolCell(p, sig.Params().At(i).Type())
		}
		for j := range in.outs {
			in.outs[j] = f.poolCell(p, sig.Results().At(j).Type())
		}
		return in
	})
}

// poolCall：池 p 以签名 sig 调用到达回调实参的每个函数。
type poolCall struct {
	p   int
	sig *types.Signature
}

func (r poolCall) on(f *flow, x fact) { f.invoke(x.fn, f.poolInvocation(r.p, r.sig)) }

// poolMethods：池 p 让到达接口实参的每个事实执行接口的每个方法（callOn）。
type poolMethods struct {
	p     int
	iface *types.Interface
}

func (r poolMethods) on(f *flow, x fact) {
	for m := range r.iface.Methods() {
		f.callOn(x, m, f.poolInvocation(r.p, m.Signature()))
	}
}
