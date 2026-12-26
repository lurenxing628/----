package main

import (
	"go/types"
	"maps"
	"slices"
)

// termSet 是一个类型参数约束的类型项，每个类型参数只解析一次：typed 表示约束写了类型项（否则只有方法或 any、comparable）；
// terms 是其中真能实例化的项——不含类型参数的项按交集与方法集筛过（~u 项的 u 代表全部底层为 u 的类型，方法可以由具名类型补上，
// 只看类型集元素），含类型参数的项（如 interface{ *T; Reset() } 的 *T）要等关联的类型参数代入后随整组实参一起核对；~ 标记相同、
// 类型 sameType 的重复项（interface{ ~int64; ~int64 | ~string } 的两个 ~int64）代入出同一个环境，只留第一个。wire 表示约束
// 书写的类型项含有真实 wire 资源字段（typeContains + isWireResourceStruct），T1 的 Fail-Closed 核对直接读它。
type termSet struct {
	typed bool
	terms []*types.Term
	wire  bool
}

func (ps *pass) termsOf(tp *types.TypeParam) termSet {
	if s, ok := ps.terms[tp]; ok {
		return s
	}
	iface := tp.Underlying().(*types.Interface)
	all := typeSetTerms(iface)
	s := termSet{typed: len(all) > 0}
	var elements *types.Interface
	for _, term := range all {
		s.wire = s.wire || typeContains(term.Type(), ps.isWireResourceStruct, valueParts)
		if slices.ContainsFunc(s.terms, func(t *types.Term) bool { return t.Tilde() == term.Tilde() && sameType(t.Type(), term.Type()) }) {
			continue
		}
		bound := iface
		if term.Tilde() {
			if elements == nil {
				elements = typeSetElements(iface)
			}
			bound = elements
		}
		if hasTypeParam(term.Type()) || hasTypeParam(bound) || types.Satisfies(term.Type(), bound) {
			s.terms = append(s.terms, term)
		}
	}
	ps.terms[tp] = s
	return s
}

// typeSetTerms 逐项列出约束接口的内嵌类型：并集按各项展开，内嵌的约束接口递归展开。
func typeSetTerms(iface *types.Interface) []*types.Term {
	var out []*types.Term
	for embedded := range iface.EmbeddedTypes() {
		terms := []*types.Term{types.NewTerm(false, embedded)}
		if union, ok := embedded.(*types.Union); ok {
			terms = nil
			for term := range union.Terms() {
				terms = append(terms, term)
			}
		}
		for _, term := range terms {
			if inner, ok := term.Type().Underlying().(*types.Interface); ok {
				out = append(out, typeSetTerms(inner)...)
			} else {
				out = append(out, term)
			}
		}
	}
	return out
}

// typeSetElements 是去掉全部方法、只留类型集元素的约束：内嵌的约束接口递归剥掉方法，预声明的 comparable 是类型集元素
// （它的类型集只含可比较类型），原样保留——interface{ comparable; ~[]int } 的类型集为空。
func typeSetElements(iface *types.Interface) *types.Interface {
	embeddeds := make([]types.Type, iface.NumEmbeddeds())
	for i := range embeddeds {
		embedded := iface.EmbeddedType(i)
		if inner, ok := embedded.Underlying().(*types.Interface); ok && types.Unalias(embedded) != comparableType {
			embedded = typeSetElements(inner)
		}
		embeddeds[i] = embedded
	}
	return types.NewInterfaceType(nil, embeddeds).Complete()
}

var comparableType = types.Universe.Lookup("comparable").Type()

// projections 是没有层 1 实例的泛型单元 u 的约束投影：写了类型项的类型参数依次取约束的各项（笛卡尔积），只有方法或 any、
// comparable 约束的类型参数不代入，再求闭包，剔除已确定违反约束的组合（satisfiable：取自近似项 ~u 的类型参数只代表底层为 u 的
// 全部类型，按未定处理）。T1 的浮点与 map 遍历、T2、T3 的签名与 T4、T5 按它核对未被实例化的泛型声明。
func (ps *pass) projections(u *unit) []binding {
	type combo struct {
		b      binding
		approx []*types.TypeParam
	}
	combos := []combo{{b: binding{}}}
	for _, tp := range u.params {
		set := ps.termsOf(tp)
		if !set.typed {
			continue
		}
		var next []combo
		for _, c := range combos {
			for _, term := range set.terms {
				nc := combo{b: c.b.with(tp, term.Type()), approx: c.approx}
				if term.Tilde() {
					nc.approx = append(slices.Clip(c.approx), tp)
				}
				next = append(next, nc)
			}
		}
		combos = next
	}
	var out []binding
	for _, c := range combos {
		if full, ok := satisfiable(u.params, c.b, c.approx); ok {
			out = append(out, full)
		}
	}
	return out
}

// satisfiable 求 b 的闭包 full 并核对已确定的约束：每个实参都须可能满足代入后的约束（admits），如 Batch[T Count | *Count,
// U any, P interface{ *T; Set(U) }] 里 T = *Count 推出 P = **Count，没有 Set，U 取什么都不满足。approx 里的类型参数取自近似项
// ~u，只代表底层为 u 的全部类型，按未定处理：它们没有实参，由它们推出的实参与约束里出现它们的都只核对确定的部分。约束投影与层 3
// 假设见证的起点都经它闭合与核对；见证的实参都是真实类型，approx 为空。
func satisfiable(params []*types.TypeParam, b binding, approx []*types.TypeParam) (binding, bool) {
	full := b.closed()
	exact := full
	if len(approx) > 0 {
		exact = maps.Clone(b)
		maps.DeleteFunc(exact, func(tp *types.TypeParam, _ types.Type) bool { return slices.Contains(approx, tp) })
		exact = exact.closed()
	}
	for _, tp := range params {
		if arg, ok := exact[tp]; ok && !admits(arg, exact.apply(tp.Constraint())) {
			return nil, false
		}
	}
	return full, true
}

// admits 判断实参 arg 可能满足代入后的约束 bound，只在已确定矛盾时为假。arg 还含未定的类型参数时只看方法：约束要求方法，而 arg
// 不论代入什么都没有方法（methodless）。arg 与 bound 都闭合时就是 types.Satisfies；bound 还含未定的类型参数时核对已确定的部分：
// 方法须合得上（forcedBy），合一登记出的取值代入 bound 后闭合了就完整核对，仍不闭合时核对已确定的类型集元素（elementsAdmit）。
func admits(arg, bound types.Type) bool {
	if hasTypeParam(arg) {
		return bound.Underlying().(*types.Interface).NumMethods() == 0 || !methodless(arg)
	}
	if hasTypeParam(bound) {
		forced, ok := forcedBy(arg, bound)
		if !ok {
			return false
		}
		if bound = forced.apply(bound); hasTypeParam(bound) {
			return elementsAdmit(arg, bound.Underlying().(*types.Interface))
		}
	}
	return types.Satisfies(arg, bound.Underlying().(*types.Interface))
}

// methodless 判断 t 不论其中的类型参数取什么都没有方法：未命名的切片、数组、map、通道、函数与不带嵌入字段的结构体，指向它们的
// 指针，以及指针的指针。具名类型、类型参数、指向它们的指针与带嵌入字段的结构体的方法集取决于代入。
func methodless(t types.Type) bool {
	if p, ok := types.Unalias(t).(*types.Pointer); ok {
		t = p.Elem()
		if _, ok := types.Unalias(t).(*types.Pointer); ok {
			return true
		}
	}
	switch t := types.Unalias(t).(type) {
	case *types.Slice, *types.Array, *types.Map, *types.Chan, *types.Signature:
		return true
	case *types.Struct:
		for f := range t.Fields() {
			if f.Embedded() {
				return false
			}
		}
		return true
	}
	return false
}

// forcedBy 核对约束 bound 的每个方法都在闭合实参 arg 的方法集里，且约束的方法签名能与实际的方法签名合一（unify）；合一登记出的
// 是 bound 里这些类型参数唯一可能的取值——任何满足约束的代入都必须让它们与之 types.Identical。
func forcedBy(arg, bound types.Type) (binding, bool) {
	forced := binding{}
	methods := types.NewMethodSet(arg)
	for m := range bound.Underlying().(*types.Interface).Methods() {
		sel := methods.Lookup(m.Pkg(), m.Name())
		if sel == nil || !unify(m.Type(), sel.Type(), forced) {
			return nil, false
		}
	}
	return forced, true
}

// elementsAdmit 核对仍含未定类型参数的约束 iface 的类型集元素：闭合的内嵌元素 arg 须满足；含类型参数的内嵌元素（并集、单个类型项
// 或约束接口）须至少有一项可能含 arg（termAdmits）。各元素分别核对，不要求它们合一出的取值一致。
func elementsAdmit(arg types.Type, iface *types.Interface) bool {
	for e := range iface.EmbeddedTypes() {
		if !hasTypeParam(e) {
			if !types.Satisfies(arg, types.NewInterfaceType(nil, []types.Type{e}).Complete()) {
				return false
			}
			continue
		}
		terms := []*types.Term{types.NewTerm(false, e)}
		if union, ok := e.(*types.Union); ok {
			terms = slices.Collect(union.Terms())
		}
		if !slices.ContainsFunc(terms, func(term *types.Term) bool { return termAdmits(arg, term) }) {
			return false
		}
	}
	return true
}

// termAdmits 判断 arg 可能属于类型项 term：约束接口项看它的类型集元素，其余的项须能与 arg（~ 项与 arg 的底层）合一——unify 对
// 不含类型参数的两端就是 types.Identical。
func termAdmits(arg types.Type, term *types.Term) bool {
	if inner, ok := term.Type().Underlying().(*types.Interface); ok {
		return elementsAdmit(arg, inner)
	}
	target := arg
	if term.Tilde() {
		target = arg.Underlying()
	}
	return unify(term.Type(), target, binding{})
}

// unify 把约束项 pattern 与类型 target 按结构合一，把 pattern 里出现的类型参数登记进 b：指针、切片、同长数组、map、
// 同向通道、函数的入参与结果逐项合一；结构体要求字段数、顺序、名字、嵌入标志、tag 一致，未导出字段还须同包；方法集接口
// 要求同一组方法（Id 相同）并逐个合一签名；具名类型要求同一原型并逐个合一类型实参；其余类型须 types.Identical。同一类型
// 参数再次出现时须与已登记值 types.Identical。失败时 b 可能已登记了部分类型参数，调用方传入副本。
func unify(pattern, target types.Type, b binding) bool {
	pattern, target = types.Unalias(pattern), types.Unalias(target)
	if tp, ok := pattern.(*types.TypeParam); ok {
		if bound, ok := b[tp]; ok {
			return types.Identical(bound, target)
		}
		b[tp] = target
		return true
	}
	switch p := pattern.(type) {
	case *types.Pointer:
		t, ok := target.(*types.Pointer)
		return ok && unify(p.Elem(), t.Elem(), b)
	case *types.Slice:
		t, ok := target.(*types.Slice)
		return ok && unify(p.Elem(), t.Elem(), b)
	case *types.Array:
		t, ok := target.(*types.Array)
		return ok && p.Len() == t.Len() && unify(p.Elem(), t.Elem(), b)
	case *types.Map:
		t, ok := target.(*types.Map)
		return ok && unify(p.Key(), t.Key(), b) && unify(p.Elem(), t.Elem(), b)
	case *types.Chan:
		t, ok := target.(*types.Chan)
		return ok && p.Dir() == t.Dir() && unify(p.Elem(), t.Elem(), b)
	case *types.Signature:
		t, ok := target.(*types.Signature)
		return ok && p.Variadic() == t.Variadic() && unifyTuple(p.Params(), t.Params(), b) && unifyTuple(p.Results(), t.Results(), b)
	case *types.Struct:
		t, ok := target.(*types.Struct)
		if !ok || p.NumFields() != t.NumFields() {
			return false
		}
		for i := 0; i < p.NumFields(); i++ {
			pf, tf := p.Field(i), t.Field(i)
			if pf.Name() != tf.Name() || pf.Embedded() != tf.Embedded() || p.Tag(i) != t.Tag(i) ||
				(!pf.Exported() && pf.Pkg() != tf.Pkg()) || !unify(pf.Type(), tf.Type(), b) {
				return false
			}
		}
		return true
	case *types.Interface:
		t, ok := target.(*types.Interface)
		if !ok || p.NumMethods() != t.NumMethods() {
			return false
		}
		for i := 0; i < p.NumMethods(); i++ {
			if p.Method(i).Id() != t.Method(i).Id() || !unify(p.Method(i).Type(), t.Method(i).Type(), b) {
				return false
			}
		}
		return true
	case *types.Named:
		t, ok := target.(*types.Named)
		if !ok || p.Origin() != t.Origin() {
			return false
		}
		for i := 0; i < p.TypeArgs().Len(); i++ {
			if !unify(p.TypeArgs().At(i), t.TypeArgs().At(i), b) {
				return false
			}
		}
		return true
	}
	return types.Identical(pattern, target)
}

func unifyTuple(pattern, target *types.Tuple, b binding) bool {
	if pattern.Len() != target.Len() {
		return false
	}
	for i := 0; i < pattern.Len(); i++ {
		if !unify(pattern.At(i).Type(), target.At(i).Type(), b) {
			return false
		}
	}
	return true
}

func isTypeParam(t types.Type) bool {
	_, ok := types.Unalias(t).(*types.TypeParam)
	return ok
}
