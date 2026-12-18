package main

import (
	"go/ast"
	"go/types"
	"slices"
)

// computeReachability 在层 1 实例图上求层 2：以 aps-solver 的 main、各包 init 与包级 var 为根，沿实例的出边（调用、函数与方法的
// 引用、类型引用）、泛型实例化时类型实参提供的约束方法，以及层 2 的值流向（flow：装箱分派目标接口的方法，经接口值的调用只由流进
// 接收者的动态类型执行）求闭包。每个实例首次触达时派发一次它的约束方法（函数、方法与类型实例一致）；类型实例只沿它引用的类型
// 传播，自己的方法不因类型可达而可达。函数、方法与包级 var 实例的语法逐个登记进值流向。
func (ps *pass) computeReachability() {
	ps.reached = map[*instance]bool{}
	ps.dynamic = map[*types.Func]bool{}
	var queue []*instance
	var f *flow
	f = newFlow(ps, func(in *instance) {
		if !ps.reached[in] {
			ps.reached[in] = true
			queue = append(queue, in)
			f.dispatchConstraints(in)
		}
	})
	for _, u := range ps.roots {
		f.mark(u.instances[0])
	}
	for len(queue) > 0 {
		in := queue[0]
		queue = queue[1:]
		for _, t := range slices.Concat(in.calls, in.types) {
			f.mark(t)
		}
		if _, isType := in.unit.node.(*ast.TypeSpec); !isType {
			f.observe(in.env)
		}
	}
}

// observe 把可达实例 e 的语法登记进值流向：每一处承接（carry），以及类型断言、类型 switch、调用与 range 迭代函数。
func (f *flow) observe(e *env) {
	e.conversions(func(c conversion) { f.carry(e, c) })
	f.ps.walk(e.unit, func(n ast.Node, _ []ast.Node) bool {
		switch n := n.(type) {
		case *ast.TypeAssertExpr:
			if n.Type != nil {
				f.val(e, n)
			}
		case *ast.TypeSwitchStmt:
			f.typeSwitch(e, n)
		case *ast.CallExpr:
			f.call(e, n)
		case *ast.RangeStmt:
			f.rangeCall(e, n)
		}
		return true
	})
	f.drain()
}

// dispatchConstraints：泛型函数、方法与具名类型实例化时，类型实参必须提供本声明约束接口里的方法，这些方法会经字典被调用。
// 泛型别名只参与类型传播，不保活约束方法。
func (f *flow) dispatchConstraints(t *instance) {
	if t.unit.alias {
		return
	}
	for _, tp := range t.unit.params[t.unit.inherited:] {
		for m := range tp.Constraint().Underlying().(*types.Interface).Methods() {
			f.dispatch(methodKey{t.b[tp], m})
		}
	}
}

// methodKey 是在类型 recv 上选择方法 m：约束分派、装箱与断言分派（dispatchAll）以及沿选择执行（deliver）共用它的选择结论。
type methodKey struct {
	recv types.Type
	m    *types.Func
}

// selectMethod 是 k 的选择（promoted），每个 methodKey 只查找一次。
func (f *flow) selectMethod(k methodKey) selection {
	if s, ok := f.selections[k]; ok {
		return s
	}
	s := f.ps.promoted(k.recv, k.m)
	f.selections[k] = s
	return s
}

// dispatch 让类型 k.recv 经选择执行方法 k.m（execute），每个 methodKey 只执行一次，返回执行的实例。
func (f *flow) dispatch(k methodKey) *instance {
	if in, ok := f.dispatched[k]; ok {
		return in
	}
	in := f.execute(f.selectMethod(k))
	f.dispatched[k] = in
	return in
}

// execute 记下经选择 s 执行方法：途经的嵌入字段算读取，选中的本模块方法按实际接收者（s.recv）的实例可达并返回该实例——层 2 沿接口与
// 约束分派到的实例在用到出边前先在层 1 展开；选中内嵌接口字段的抽象方法或标准库方法时返回 nil。
func (f *flow) execute(s selection) *instance {
	for _, field := range s.path {
		f.ps.markFieldRead(field)
	}
	fn := s.fn.Origin()
	u := f.ps.unitOf[fn]
	if u == nil {
		return nil
	}
	in := f.ps.intern(u, recvBinding(fn, s.recv))
	f.ps.expand()
	f.mark(in)
	return in
}

// forEachReachedInstance 依次给出层 2 里每个可达的函数、方法与包级 var 实例（按声明单元顺序、实例发现顺序）。
func (ps *pass) forEachReachedInstance(visit func(in *instance)) {
	for _, u := range ps.units {
		if _, isType := u.node.(*ast.TypeSpec); isType {
			continue
		}
		for _, in := range u.instances {
			if ps.reached[in] {
				visit(in)
			}
		}
	}
}
