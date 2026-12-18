package main

import (
	"go/types"
	"maps"
	"slices"
)

// binding 是代入声明单元类型参数的一组类型实参。代入是同时置换：apply 命中某个类型参数就换成它的实参，不在实参里再代入。
// 层 1 与层 2 的绑定都是具体类型；约束投影与层 3 假设见证的实参可以引用同组的其他类型参数，先经 closed 求出闭包再使用。
type binding map[*types.TypeParam]types.Type

func (b binding) with(tp *types.TypeParam, t types.Type) binding {
	nb := make(binding, len(b)+1)
	maps.Copy(nb, b)
	nb[tp] = t
	return nb
}

// closed 是 b 的闭包：每个实参里引用到的、同组绑定了的类型参数换成它闭包后的实参。成环的引用（T -> []T、T -> []U、U -> T）不展开：
// 环上的类型参数在别处出现时保留为类型参数，它自己的实参只代入不在环上的类型参数；结果不依赖遍历次序。
func (b binding) closed() binding {
	refs := make(map[*types.TypeParam][]*types.TypeParam, len(b))
	for tp, t := range b {
		eachTypeParam(t, func(p *types.TypeParam) bool {
			if _, bound := b[p]; bound && !slices.Contains(refs[tp], p) {
				refs[tp] = append(refs[tp], p)
			}
			return false
		})
	}
	onCycle := func(tp *types.TypeParam) bool {
		seen := map[*types.TypeParam]bool{}
		stack := slices.Clone(refs[tp])
		for len(stack) > 0 {
			p := stack[len(stack)-1]
			stack = stack[:len(stack)-1]
			if p == tp {
				return true
			}
			if !seen[p] {
				seen[p] = true
				stack = append(stack, refs[p]...)
			}
		}
		return false
	}
	cyclic := map[*types.TypeParam]bool{}
	for tp := range b {
		cyclic[tp] = onCycle(tp)
	}
	// 只沿不在环上的类型参数递归：它们之间的引用无环，递归必然终止。
	out := make(binding, len(b))
	var resolve func(tp *types.TypeParam) types.Type
	resolve = func(tp *types.TypeParam) types.Type {
		if t, ok := out[tp]; ok {
			return t
		}
		inner := binding{}
		for _, p := range refs[tp] {
			if !cyclic[p] {
				inner[p] = resolve(p)
			}
		}
		out[tp] = inner.apply(b[tp])
		return out[tp]
	}
	for tp := range b {
		resolve(tp)
	}
	return out
}

// apply 把 t 里 b 代入了的类型参数同时换成实参（不经局部类型，见 subst）。
func (b binding) apply(t types.Type) types.Type { return subst{b: b}.apply(t) }

// subst 是一次同时代入：b 是实参；ps 非空时，捕获了外层类型参数的局部类型按 localType 取它在 b 下的实例——类型检查器不随外层
// 实例化局部类型，它的底层一直写着外层的类型参数。函数与方法的签名里不会出现局部类型，代入它们只需 binding.apply。
type subst struct {
	b  binding
	ps *pass
}

// apply 只重建途经且确有变化的复合类型：结构体、元组、接口与并集只为变了的成员新建对象（保留原位置、原包、原名、嵌入标志与
// tag），没变的成员沿用原对象；没有变化的类型原样交回。包级泛型别名的实例按代入后的实参重新实例化别名本身，不先展开：保真底层
// （pass.under）按别名自己的声明与实参求值，类型检查器给别名记录的右侧是按 types.Identical 复用的首次实例。局部别名可能捕获外层的
// 类型参数（它们不在别名的实参里），展开成右侧再代入。
func (s subst) apply(t types.Type) types.Type {
	if len(s.b) == 0 {
		return t
	}
	return s.sub(t)
}

func (s subst) sub(orig types.Type) types.Type {
	b := s.b
	if al, ok := orig.(*types.Alias); ok && al.TypeArgs().Len() > 0 && isPackageLevel(al.Origin().Obj()) {
		if args := changed(al.TypeArgs().Len(), al.TypeArgs().At, s.subAt); args != nil {
			inst, _ := types.Instantiate(nil, al.Origin(), args, false) // 不校验时不会返回错误
			return inst
		}
		return orig
	}
	switch t := types.Unalias(orig).(type) {
	case *types.TypeParam:
		if v, ok := b[t]; ok {
			return v
		}
	case *types.Pointer:
		if e := s.sub(t.Elem()); e != t.Elem() {
			return types.NewPointer(e)
		}
	case *types.Slice:
		if e := s.sub(t.Elem()); e != t.Elem() {
			return types.NewSlice(e)
		}
	case *types.Array:
		if e := s.sub(t.Elem()); e != t.Elem() {
			return types.NewArray(e, t.Len())
		}
	case *types.Map:
		if k, e := s.sub(t.Key()), s.sub(t.Elem()); k != t.Key() || e != t.Elem() {
			return types.NewMap(k, e)
		}
	case *types.Chan:
		if e := s.sub(t.Elem()); e != t.Elem() {
			return types.NewChan(t.Dir(), e)
		}
	case *types.Struct:
		if fields := changed(t.NumFields(), t.Field, s.subVar); fields != nil {
			return withFields(t, fields)
		}
	case *types.Signature:
		params, results := s.subTuple(t.Params()), s.subTuple(t.Results())
		if params != t.Params() || results != t.Results() {
			return types.NewSignatureType(nil, nil, nil, params, results, t.Variadic())
		}
	case *types.Interface:
		methods := changed(t.NumExplicitMethods(), t.ExplicitMethod, func(_ int, m *types.Func) *types.Func {
			if s := s.sub(m.Type()); s != m.Type() {
				return types.NewFunc(m.Pos(), m.Pkg(), m.Name(), s.(*types.Signature))
			}
			return m
		})
		if embeddeds := changed(t.NumEmbeddeds(), t.EmbeddedType, s.subAt); methods != nil || embeddeds != nil {
			return withMembers(t, methods, embeddeds)
		}
	case *types.Union:
		terms := changed(t.Len(), t.Term, func(_ int, term *types.Term) *types.Term {
			if s := s.sub(term.Type()); s != term.Type() {
				return types.NewTerm(term.Tilde(), s)
			}
			return term
		})
		if terms != nil {
			return types.NewUnion(terms)
		}
	case *types.Named:
		n := t
		if args := changed(t.TypeArgs().Len(), t.TypeArgs().At, s.subAt); args != nil {
			inst, _ := types.Instantiate(nil, t.Origin(), args, false) // 不校验时不会返回错误
			n = inst.(*types.Named)
		}
		if u := s.localUnit(t); u != nil {
			return s.ps.localType(u, n, b)
		}
		if n != t {
			return n
		}
	}
	return orig
}

// localUnit 是 t 所属的、捕获了外层类型参数的局部单元（ps 为空或 t 不是这种局部类型时为 nil）。
func (s subst) localUnit(t *types.Named) *unit {
	if s.ps == nil {
		return nil
	}
	if u := s.ps.unitOf[t.Origin().Obj()]; u != nil && u.local && u.inherited > 0 {
		return u
	}
	return nil
}

// under 是 t 在这次代入视角下的底层：实际视角（ps 非空）取保真底层（pass.under）；写法视角（类型检查器记录的写法，ps 为空）取
// t.Underlying()。
func (s subst) under(t types.Type) types.Type {
	if s.ps == nil {
		return t.Underlying()
	}
	return s.ps.under(t)
}

func (s subst) subTuple(t *types.Tuple) *types.Tuple {
	if vars := changed(t.Len(), t.At, s.subVar); vars != nil {
		return types.NewTuple(vars...)
	}
	return t
}

// subAt 与 subVar 是 changed 逐项代入的一项：类型、变量（字段、形参与结果）换上代入后的类型，没有变化时原样交回。
func (s subst) subAt(_ int, t types.Type) types.Type { return s.sub(t) }

func (s subst) subVar(_ int, v *types.Var) *types.Var {
	if t := s.sub(v.Type()); t != v.Type() {
		return retype(v, t)
	}
	return v
}

// changed 依次把 f 作用于 at(0)…at(n-1)（f 收到序号与原值）：全部原样返回时结果为 nil（不分配），否则返回完整的新切片，没变的位置
// 沿用原值。代入与写出类型的保真求值都经它“首次变化才复制”。
func changed[T comparable](n int, at func(int) T, f func(int, T) T) []T {
	var out []T
	for i := 0; i < n; i++ {
		x := at(i)
		y := f(i, x)
		if out == nil {
			if y == x {
				continue
			}
			out = make([]T, n)
			for j := 0; j < i; j++ {
				out[j] = at(j)
			}
		}
		out[i] = y
	}
	return out
}

// hasTypeParam 判断 t 是否含类型参数（eachTypeParam）。
func hasTypeParam(t types.Type) bool {
	return eachTypeParam(t, func(*types.TypeParam) bool { return true })
}

// eachTypeParam 依次把 t 里出现的类型参数交给 visit，visit 返回真即停下并返回真：穿过复合类型、结构体字段、签名、接口的方法与
// 内嵌、并集项与具名类型的类型实参，以及局部类型（不在包作用域声明的具名类型）的底层——捕获外层类型参数的局部类型没有类型实参，
// 类型参数写在底层里。
func eachTypeParam(t types.Type, visit func(*types.TypeParam) bool) bool {
	return typeParamIn(t, visit, map[*types.Named]bool{})
}

func typeParamIn(t types.Type, visit func(*types.TypeParam) bool, seen map[*types.Named]bool) bool {
	in := func(t types.Type) bool { return typeParamIn(t, visit, seen) }
	switch t := types.Unalias(t).(type) {
	case *types.TypeParam:
		return visit(t)
	case *types.Pointer:
		return in(t.Elem())
	case *types.Slice:
		return in(t.Elem())
	case *types.Array:
		return in(t.Elem())
	case *types.Chan:
		return in(t.Elem())
	case *types.Map:
		return in(t.Key()) || in(t.Elem())
	case *types.Struct:
		for f := range t.Fields() {
			if in(f.Type()) {
				return true
			}
		}
	case *types.Tuple:
		for v := range t.Variables() {
			if in(v.Type()) {
				return true
			}
		}
	case *types.Signature:
		return in(t.Params()) || in(t.Results())
	case *types.Interface:
		for m := range t.ExplicitMethods() {
			if in(m.Type()) {
				return true
			}
		}
		for e := range t.EmbeddedTypes() {
			if in(e) {
				return true
			}
		}
	case *types.Union:
		for term := range t.Terms() {
			if in(term.Type()) {
				return true
			}
		}
	case *types.Named:
		for arg := range t.TypeArgs().Types() {
			if in(arg) {
				return true
			}
		}
		if !isPackageLevel(t.Obj()) && !seen[t] {
			seen[t] = true
			return in(t.Underlying())
		}
	}
	return false
}

// localInstance 是局部类型在一组实参（自己的类型实参在前、外层声明的类型参数的代入值在后）下合成的具名类型。
type localInstance struct {
	args []types.Type
	typ  *types.Named
}

// localType 是局部单元 u 的类型 n（可带它自己的类型实参）在绑定 b 下的实例：每组实参合成一个具名类型并缓存，底层是声明右侧的
// 类型写法在 u 里按这组实参的求值（字段保留原始声明位置）；底层不含类型参数，或外层声明的类型参数都没有代入时就是 n 本身。先登记
// 再求底层，递归的局部类型引用回同一个实例。
func (ps *pass) localType(u *unit, n *types.Named, b binding) types.Type {
	if !hasTypeParam(n.Underlying()) {
		return n // 没有捕获外层类型参数（如局部枚举）
	}
	args := slices.Collect(n.TypeArgs().Types())
	own := len(args)
	bound := false
	for _, tp := range u.params[:u.inherited] {
		v := b.apply(tp)
		bound = bound || v != tp
		args = append(args, v)
	}
	if !bound {
		return n
	}
	for _, l := range ps.locals[u] {
		if sameTypes(l.args, args) {
			return l.typ
		}
	}
	obj := n.Obj()
	typ := types.NewNamed(types.NewTypeName(obj.Pos(), obj.Pkg(), obj.Name(), nil), nil, nil)
	ps.locals[u] = append(ps.locals[u], localInstance{args: args, typ: typ})
	eb := make(binding, len(u.params))
	for i, tp := range u.params[:u.inherited] {
		eb[tp] = args[own+i]
	}
	for i, tp := range u.params[u.inherited:] {
		eb[tp] = args[i]
	}
	typ.SetUnderlying(ps.under(ps.declType(ps.typeDecls[obj], eb)))
	return typ
}

// closedBinding 判断绑定的每个实参都不含类型参数。
func closedBinding(b binding) bool {
	for _, t := range b {
		if hasTypeParam(t) {
			return false
		}
	}
	return true
}

// sameArgs 判断两组绑定在 params 上是否代入同一组实参：types.Identical 之外，途经的每个结构体字段还须是同一个原始字段声明——
// 同布局的匿名 struct（同包的两个字段，或分属 internal/wire 与本包）互为 types.Identical，却承接不同字段声明的值。
func sameArgs(params []*types.TypeParam, a, b binding) bool {
	for _, tp := range params {
		if !sameType(a[tp], b[tp]) {
			return false
		}
	}
	return true
}

func sameType(x, y types.Type) bool { return types.Identical(x, y) && sameFields(x, y) }

func sameTypes(xs, ys []types.Type) bool { return slices.EqualFunc(xs, ys, sameType) }

// sameFields 沿两个 types.Identical 的类型同步展开，核对每个结构体字段的原始声明位置一致。
func sameFields(x, y types.Type) bool {
	switch x := types.Unalias(x).(type) {
	case *types.Struct:
		y := types.Unalias(y).(*types.Struct)
		for i := 0; i < x.NumFields(); i++ {
			if x.Field(i).Origin().Pos() != y.Field(i).Origin().Pos() || !sameFields(x.Field(i).Type(), y.Field(i).Type()) {
				return false
			}
		}
	case *types.Pointer:
		return sameFields(x.Elem(), types.Unalias(y).(*types.Pointer).Elem())
	case *types.Slice:
		return sameFields(x.Elem(), types.Unalias(y).(*types.Slice).Elem())
	case *types.Array:
		return sameFields(x.Elem(), types.Unalias(y).(*types.Array).Elem())
	case *types.Chan:
		return sameFields(x.Elem(), types.Unalias(y).(*types.Chan).Elem())
	case *types.Map:
		y := types.Unalias(y).(*types.Map)
		return sameFields(x.Key(), y.Key()) && sameFields(x.Elem(), y.Elem())
	case *types.Signature:
		y := types.Unalias(y).(*types.Signature)
		return sameFields(x.Params(), y.Params()) && sameFields(x.Results(), y.Results())
	case *types.Tuple:
		y := y.(*types.Tuple)
		for i := 0; i < x.Len(); i++ {
			if !sameFields(x.At(i).Type(), y.At(i).Type()) {
				return false
			}
		}
	case *types.Interface:
		y := types.Unalias(y).(*types.Interface)
		for i := 0; i < x.NumMethods(); i++ {
			if !sameFields(x.Method(i).Type(), y.Method(i).Type()) {
				return false
			}
		}
	case *types.Named:
		y := types.Unalias(y).(*types.Named)
		for i := 0; i < x.TypeArgs().Len(); i++ {
			if !sameFields(x.TypeArgs().At(i), y.TypeArgs().At(i)) {
				return false
			}
		}
	}
	return true
}
