package main

import (
	"go/ast"
	"go/types"
	"maps"
	"slices"
)

// hypothesisTypes 是层 3 假设见证做结构合一与补齐实参的全模块事实，只在 T1 真要为泛型声明枚举假设见证时构造一次。
type hypothesisTypes struct {
	// named 是 ~u 约束项做结构合一的对象：全模块包级非泛型定义类型（纯约束接口不能当实参，不在其内），既有 wire 的具名类型与
	// 派生自它们并附加方法的类型（如 type D wire.Slot），也有带方法的本包镜像——方法约束挡掉约束项自身时，由它们代表非 wire 一侧。
	named []types.Type
	// fillers 是约束没有类型项的类型参数依次尝试的实参：int、named，再是非接口 named 的指针（指针接收者方法实现约束的常见形态），
	// 最后是模块里函数与方法签名、结构体字段写出的闭合具体类型及其组成部分（signatureTypes），按 sameType 去重。
	fillers []types.Type
}

func (ps *pass) hypothesisFacts() *hypothesisTypes {
	if ps.hypo != nil {
		return ps.hypo
	}
	h := &hypothesisTypes{}
	var pointers []types.Type
	for _, p := range ps.prog.pkgs {
		scope := p.types.Scope()
		for _, name := range scope.Names() {
			tn, ok := scope.Lookup(name).(*types.TypeName)
			if !ok || tn.IsAlias() || tn.Type().(*types.Named).TypeParams().Len() > 0 {
				continue
			}
			iface, isIface := tn.Type().Underlying().(*types.Interface)
			if isIface && !iface.IsMethodSet() {
				continue
			}
			h.named = append(h.named, tn.Type())
			if !isIface {
				pointers = append(pointers, types.NewPointer(tn.Type()))
			}
		}
	}
	h.fillers = append(append([]types.Type{types.Typ[types.Int]}, h.named...), pointers...)
	ps.signatureTypes(func(t types.Type) {
		if !slices.ContainsFunc(h.fillers, func(f types.Type) bool { return sameType(f, t) }) {
			h.fillers = append(h.fillers, t)
		}
	})
	ps.hypo = h
	return h
}

// signatureTypes 按模块包序与声明序把函数、方法与函数字面量的签名、结构体类型写法里出现的闭合具体类型依次交给 add，先给整体再给
// 组成部分：基础类型、指针、切片、数组、map、通道、方法集接口、签名（去掉接收者与类型参数）、结构体与具名类型（含闭合实例，组成
// 部分是类型实参）。含类型参数的整体不给（组成部分照常展开），元组与并集只展开，纯约束接口与无类型常量的类型不给。
func (ps *pass) signatureTypes(add func(types.Type)) {
	var visit func(t types.Type)
	visit = func(t types.Type) {
		var parts []types.Type
		switch t := types.Unalias(t).(type) {
		case *types.Basic:
			if isUntyped(t) {
				return
			}
		case *types.Pointer:
			parts = []types.Type{t.Elem()}
		case *types.Slice:
			parts = []types.Type{t.Elem()}
		case *types.Array:
			parts = []types.Type{t.Elem()}
		case *types.Chan:
			parts = []types.Type{t.Elem()}
		case *types.Map:
			parts = []types.Type{t.Key(), t.Elem()}
		case *types.Tuple:
			for v := range t.Variables() {
				visit(v.Type())
			}
			return
		case *types.Signature:
			if t.Recv() != nil || t.TypeParams().Len() > 0 {
				visit(types.NewSignatureType(nil, nil, nil, t.Params(), t.Results(), t.Variadic()))
				return
			}
			parts = []types.Type{t.Params(), t.Results()}
		case *types.Struct:
			for f := range t.Fields() {
				parts = append(parts, f.Type())
			}
		case *types.Interface:
			if !t.IsMethodSet() {
				return
			}
			for m := range t.ExplicitMethods() {
				parts = append(parts, m.Type())
			}
		case *types.Named:
			parts = slices.Collect(t.TypeArgs().Types())
		default: // 类型参数与并集
			return
		}
		if !hasTypeParam(t) {
			add(t)
		}
		for _, part := range parts {
			visit(part)
		}
	}
	for _, u := range ps.units {
		info := u.pkg.info
		ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
			switch n := n.(type) {
			case *ast.FuncDecl:
				visit(info.Defs[n.Name].Type())
			case *ast.FuncLit, *ast.StructType:
				visit(info.TypeOf(n.(ast.Expr)))
			}
			return true
		})
	}
}

// hypotheses 枚举泛型声明单元 u 的层 3 假设见证（只供 T1）：按声明顺序逐个决定写了类型项的类型参数——取约束的各个项，~u 项
// 另与每个 named 做跨类型参数一致的结构合一——约束没有类型项的由 complete 从 fillers 补齐。整组实参闭合后不含类型参数，且逐个
// 满足各自代入后的约束（并集、交集、方法集、comparable 与跨参数关联约束），才算见证。
func (ps *pass) hypotheses(u *unit) []binding {
	h := ps.hypothesisFacts()
	var out []binding
	var search func(i int, b binding)
	search = func(i int, b binding) {
		if i == len(u.params) {
			if full, ok := complete(u.params, b, h.fillers); ok {
				out = append(out, full)
			}
			return
		}
		tp := u.params[i]
		set := ps.termsOf(tp)
		if _, bound := b[tp]; bound || !set.typed {
			search(i+1, b)
			return
		}
		for _, term := range set.terms {
			search(i+1, b.with(tp, term.Type()))
			if !term.Tilde() {
				continue
			}
			for _, named := range h.named {
				// 先登记 tp 再合一：约束项提到 tp 自身（自引用约束）时须与具名类型一致。
				if nb := b.with(tp, named); unify(term.Type(), named.Underlying(), nb) {
					search(i+1, nb)
				}
			}
		}
	}
	search(0, binding{})
	return out
}

// complete 为 b 里没绑定的类型参数（自由参数）按声明顺序从 fillers 挑实参，求按 fillers 次序逐个回溯时最先找到的那组见证：整组
// 闭合后每个类型参数都满足代入后的约束。起点经 satisfiable 核对；成环的实参（T -> []T）永远闭合不了，没有见证。之后每挑定一个
// 自由参数就做排在它之后的约束核对（checkPlan）；某个自由参数的候选全被否定时，否定它们的核对所引用的其余自由参数是冲突集，直接
// 回到冲突集里最近的那个改挑下一个候选（冲突定向回跳），冲突集并入它的冲突集。冲突集里的参数不变，这些核对的结论就不变，跳过的
// 挑法里没有见证，所以找到的与逐个回溯找到的是同一组；冲突集为空即没有见证。没有自由参数时起点闭包就是见证。
func complete(params []*types.TypeParam, b binding, fillers []types.Type) (binding, bool) {
	base, ok := satisfiable(params, b, nil)
	if !ok {
		return nil, false
	}
	for _, t := range base {
		if eachTypeParam(t, func(p *types.TypeParam) bool { _, bound := b[p]; return bound }) {
			return nil, false
		}
	}
	var free []*types.TypeParam
	for _, tp := range params {
		if _, ok := b[tp]; !ok {
			free = append(free, tp)
		}
	}
	if len(free) == 0 {
		return base, true
	}
	plan := checkPlan(params, base, free)
	cur := maps.Clone(b)
	next := make([]int, len(free))        // 每层下一个要试的候选
	conflict := make([][]bool, len(free)) // conflict[i][j]：第 j 层（j < i）在第 i 层的冲突集里
	for i := 0; i < len(free); {
		if next[i] == len(fillers) {
			h := -1
			for j, in := range conflict[i] {
				if in {
					h = j
				}
			}
			if h < 0 {
				return nil, false
			}
			for j := range h {
				conflict[h][j] = conflict[h][j] || conflict[i][j]
			}
			i = h
			continue
		}
		cur[free[i]] = fillers[next[i]]
		next[i]++
		if k := slices.IndexFunc(plan[i], func(c check) bool { return !c.holds(cur, free) }); k >= 0 {
			for _, j := range plan[i][k].blame(cur, free) {
				if j < i {
					conflict[i][j] = true
				}
			}
			continue
		}
		if i++; i < len(free) {
			next[i], conflict[i] = 0, make([]bool, i)
		}
	}
	return cur.closed(), true
}

// check 是一个类型参数的一次约束核对：arg 与 bound 是它的实参与代入后的约束在起点闭包下的写法（只含自由参数）；核对时只代入
// scope 里的自由参数（free 的下标，升序，最后一个是排到的层），其余的按未定（admits）。own 是实参引用的自由参数（scope 的子集），
// 只代入它们时实参已闭合。
type check struct {
	arg, bound types.Type
	own, scope []int
}

func (c check) holds(cur binding, free []*types.TypeParam) bool {
	sub := pick(cur, free, c.scope)
	return admits(sub.apply(c.arg), sub.apply(c.bound))
}

// blame 是核对被否定时的冲突集。scope 比 own 大时，只代入 own 的那次核对（或起点核对）已经通过，约束的方法合得上（forcedBy 必然
// 成功），合一出的是约束里其余自由参数唯一可能的取值：有一个已挑的与之不同，单凭 own 与它就否定了核对。否则是整个 scope。
func (c check) blame(cur binding, free []*types.TypeParam) []int {
	if len(c.own) < len(c.scope) {
		sub := pick(cur, free, c.own)
		forced, _ := forcedBy(sub.apply(c.arg), sub.apply(c.bound))
		for _, j := range c.scope {
			if v, ok := forced[free[j]]; ok && !types.Identical(v, cur[free[j]]) {
				return append(slices.Clone(c.own), j)
			}
		}
	}
	return c.scope
}

// pick 是 cur 在 free[j]（j 属于 levels）上的代入。
func pick(cur binding, free []*types.TypeParam, levels []int) binding {
	sub := make(binding, len(levels))
	for _, j := range levels {
		sub[free[j]] = cur[free[j]]
	}
	return sub
}

// checkPlan 把每个类型参数的约束核对排到它引用的自由参数挑定之后，plan[i] 是挑定 free[i] 后要做的核对。实参引用的自由参数都挑定
// 时实参闭合，先只代入它们核对已确定的部分（约束里其余自由参数按未定，否定时冲突集只有实参引用的参数，如 C interface{ Close(A) }
// 的 C 没有 Close 方法与 A 无关）；约束引用的也都挑定时再完整核对。不引用自由参数的核对已在起点做过。
func checkPlan(params []*types.TypeParam, base binding, free []*types.TypeParam) [][]check {
	plan := make([][]check, len(free))
	for _, tp := range params {
		arg, ok := base[tp]
		if !ok {
			arg = tp
		}
		bound := base.apply(tp.Constraint())
		own, scope := freeRefs(free, arg), freeRefs(free, arg, bound)
		if len(own) > 0 && len(own) < len(scope) {
			at := own[len(own)-1]
			plan[at] = append(plan[at], check{arg: arg, bound: bound, own: own, scope: own})
		}
		if len(scope) > 0 {
			at := scope[len(scope)-1]
			plan[at] = append(plan[at], check{arg: arg, bound: bound, own: own, scope: scope})
		}
	}
	return plan
}

// freeRefs 是 ts 引用到的自由参数在 free 里的下标（升序）。
func freeRefs(free []*types.TypeParam, ts ...types.Type) []int {
	var out []int
	for j, p := range free {
		if slices.ContainsFunc(ts, func(t types.Type) bool {
			return eachTypeParam(t, func(q *types.TypeParam) bool { return q == p })
		}) {
			out = append(out, j)
		}
	}
	return out
}
