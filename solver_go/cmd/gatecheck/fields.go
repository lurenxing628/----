package main

import (
	"fmt"
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"strings"
)

// collectFieldFacts 登记运行时包声明的全部 struct 字段；internal 的字段在所属声明单元的某个层 1 实例下（没有实例的泛型声明按约束
// 投影）直接是指针类型时当场报 T4，同一字段声明只报首个违规的实例（假设见证不参与）。再记下可达生产代码的每个实例在它的绑定下
// 的每一次右值读取。写入位置（赋值左侧、range 的键值、自增自减、复合字面量的键）与赋给 _ 都不算读取：写进按值存储的子位置
// （s.before.cost、s.slots[2]）时途经的外层字段同样只被写入，只有为途中指针解引用读出的字段算读取（readPath）。约束子树与接口里写的
// struct 只描述实例化类型或方法的形状，字段由实际类型各自声明，不在此登记。读取蕴含已由层 2 值流向在承接、调用端口与断言回具体
// 类型处登记（linkReads），最后在本平台求读取闭包（closeReads）。
func (ps *pass) collectFieldFacts() {
	for _, u := range ps.units {
		envs := ps.envs(u)
		ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
			if _, ok := n.(*ast.InterfaceType); ok {
				return false
			}
			st, ok := n.(*ast.StructType)
			if !ok {
				return true
			}
			for field := range u.pkg.info.TypeOf(st).(*types.Struct).Fields() {
				if field.Name() == "_" {
					continue
				}
				at := ps.prog.place(field.Pos())
				ps.facts.fields[at.String()] = fieldFact{at: at, display: u.pkg.rel + " 字段 " + field.Name()}
				if !isInternal(u.pkg.rel) {
					continue
				}
				for _, e := range envs {
					if s := (shape{e.apply(field.Type()), field.Type()}); isPointer(s.typ) {
						ps.report(at.diag("T4",
							"核心包 struct 字段 "+field.Name()+" 是指针类型 "+typeLabel(s),
							"字段直接持有值；“没有”用长度为 0 的切片或独立的布尔字段在源头表达",
							"禁止用 nil 指针表示可选并在下游判空回退"))
						break
					}
				}
			}
			return true
		})
	}
	ps.forEachReachedInstance(ps.recordFieldReads)
	ps.closeReads()
}

// linkReads 记下值从类型 src 流向 dst（一次承接，或流进接口的动态类型断言回具体类型）让哪些字段的使用互相蕴含：两端按
// pairFields 配对的字段里，按值拷贝时去向字段被使用意味着来源字段被使用，途经共享存储时两端互相蕴含。T4 按字段的原始声明
// 登记读取蕴含（readsFrom 由去向指向来源）：同布局的匿名 struct 互为 types.Identical，字段却各有原始声明，值换了一份字段声明后读取
// 只记在读到的那份上。T3 按所属类型实例登记函数类型字段的存活蕴含（funcLinks，同一声明在不同类型实例上也要连）。
func (ps *pass) linkReads(src, dst types.Type, e *env) {
	key := func(v *types.Var) string { return ps.prog.place(v.Origin().Pos()).String() }
	pairFields(src, dst, e, func(p fieldPair) {
		if signatureOf(p.to.Type()) != nil {
			ps.funcLinks = append(ps.funcLinks, p)
		}
		from, to := p.from, p.to
		if from.Origin().Pos() == to.Origin().Pos() || !inModule(from.Pkg().Path()) || !inModule(to.Pkg().Path()) {
			return
		}
		ps.readsFrom[key(to)] = append(ps.readsFrom[key(to)], key(from))
		if p.shared {
			ps.readsFrom[key(from)] = append(ps.readsFrom[key(from)], key(to))
		}
	})
}

// closeReads 在本平台沿 readsFrom 求读取闭包，再并入跨平台的 facts.readFields。
func (ps *pass) closeReads() {
	queue := sortedKeys(ps.readFields)
	for len(queue) > 0 {
		key := queue[0]
		queue = queue[1:]
		for _, from := range ps.readsFrom[key] {
			if !ps.readFields[from] {
				ps.readFields[from] = true
				queue = append(queue, from)
			}
		}
	}
	for key := range ps.readFields {
		ps.facts.readFields[key] = true
	}
}

// fieldPair 是一次承接两端按位对应的一对字段：fromOwner、toOwner 是直接持有它们的结构体所在的实际类型（具名或匿名）；shared 表示
// 途经了共享存储。
type fieldPair struct {
	from, to           *types.Var
	fromOwner, toOwner types.Type
	shared             bool
}

// pairFields 沿一次合法转换（值从 src 流向 dst）的两端同步展开，对两端结构体按位对应的每对字段调用 visit：类型参数按 e.concrete
// 展开；结构经 ps.under 取保真底层，同步穿透指针、切片、数组、切片转数组与数组指针、map 的键与值、通道元素、函数的结果与入参（入参
// 的值反向流动，两端互换），以及结构体（合法转换两端结构体底层相同，字段按位一一对应且同名）。shared 表示途经了指针、切片、切片转
// 数组指针、map 或通道：两端共享底层存储，经任一端写入的值都能从另一端读出。已配对的类型对不再展开，防递归类型成环；只按指针身份
// 跳过两端相同的类型——同布局匿名 struct 互为 types.Identical，字段却可能各有原始声明。
func pairFields(src, dst types.Type, e *env, visit func(fieldPair)) {
	type pair struct {
		src, dst types.Type
		shared   bool
	}
	under := e.ps.under
	seen := map[pair]bool{}
	var walk func(src, dst types.Type, shared bool)
	walk = func(src, dst types.Type, shared bool) {
		src, dst = types.Unalias(src), types.Unalias(dst)
		if src == dst || seen[pair{src, dst, shared}] {
			return
		}
		seen[pair{src, dst, shared}] = true
		if isTypeParam(src) || isTypeParam(dst) {
			for _, s := range e.concrete(src) {
				for _, d := range e.concrete(dst) {
					walk(s, d, shared)
				}
			}
			return
		}
		switch s := under(src).(type) {
		case *types.Pointer:
			if d, ok := under(dst).(*types.Pointer); ok {
				walk(s.Elem(), d.Elem(), true)
			}
		case *types.Slice:
			switch d := under(dst).(type) {
			case *types.Slice:
				walk(s.Elem(), d.Elem(), true)
			case *types.Array:
				walk(s.Elem(), d.Elem(), shared)
			case *types.Pointer:
				if a, ok := under(d.Elem()).(*types.Array); ok {
					walk(s.Elem(), a.Elem(), true)
				}
			}
		case *types.Array:
			if d, ok := under(dst).(*types.Array); ok {
				walk(s.Elem(), d.Elem(), shared)
			}
		case *types.Map:
			if d, ok := under(dst).(*types.Map); ok {
				walk(s.Key(), d.Key(), true)
				walk(s.Elem(), d.Elem(), true)
			}
		case *types.Chan:
			if d, ok := under(dst).(*types.Chan); ok {
				walk(s.Elem(), d.Elem(), true)
			}
		case *types.Signature:
			if d, ok := under(dst).(*types.Signature); ok {
				walk(d.Params(), s.Params(), shared)
				walk(s.Results(), d.Results(), shared)
			}
		case *types.Tuple:
			d := dst.(*types.Tuple)
			for i := 0; i < s.Len(); i++ {
				walk(s.At(i).Type(), d.At(i).Type(), shared)
			}
		case *types.Struct:
			if d, ok := under(dst).(*types.Struct); ok {
				for i := 0; i < s.NumFields(); i++ {
					visit(fieldPair{from: s.Field(i), to: d.Field(i), fromOwner: src, toOwner: dst, shared: shared})
					walk(s.Field(i).Type(), d.Field(i).Type(), shared)
				}
			}
		}
	}
	walk(src, dst, false)
}

func isPointer(t types.Type) bool {
	_, ok := t.Underlying().(*types.Pointer)
	return ok
}

// recordFieldReads 记下实例 in 的每一次右值读取：每个字段选择、方法值与方法表达式读出它在本实例下途经字段（fieldPath：嵌入提升
// 途经的嵌入字段与选中的实际字段）里真正被读出的那些（readPath）。
func (ps *pass) recordFieldReads(in *instance) {
	info := in.info()
	ps.walk(in.unit, func(n ast.Node, stack []ast.Node) bool {
		sel, ok := n.(*ast.SelectorExpr)
		if !ok {
			return true
		}
		if _, ok := info.Selections[sel]; !ok {
			return true
		}
		for _, field := range in.readPath(sel, stack) {
			ps.markFieldRead(field)
		}
		return true
	})
}

// markFieldRead 记下字段的一次读取：泛型实例的字段按原始声明；只有本模块声明的字段登记过事实。
func (ps *pass) markFieldRead(field *types.Var) {
	if inModule(field.Pkg().Path()) {
		ps.readFields[ps.prog.place(field.Origin().Pos()).String()] = true
	}
}

// checkEnumSwitches 核对运行时包（含 internal/* 与 cmd/aps-solver）里封闭具名整数枚举的 switch：
// ① 带标签 switch 按标签求值后的类型判定，每个 case 都是编译期常量，且按值覆盖该枚举在声明作用域（包级或函数内）里的全部常量
// （T5，有 default 也不豁免）；② 无标签 switch 仅当全部非 default 分支均为同一标识符或字段选择链与同一封闭枚举常量的 == 比较
// （含括号与 ||）时按常量的值核穷举，多主体或混合条件整条跳过；两类均不留空操作或只返回零值的 default（T4）。
func (ps *pass) checkEnumSwitches() {
	for _, u := range ps.units {
		info := u.pkg.info
		for _, e := range ps.envs(u) {
			ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
				sw, ok := n.(*ast.SwitchStmt)
				if !ok {
					return true
				}
				if sw.Tag != nil {
					named, consts := enumConsts(e.eval(sw.Tag))
					if len(consts) == 0 {
						return true
					}
					ps.checkEnumSwitch(info, sw, named, consts, nil)
					return true
				}
				if named, consts, exprs, ok := ps.taglessEnumSwitch(info, e, sw); ok {
					ps.checkEnumSwitch(info, sw, named, consts, exprs)
				}
				return true
			})
		}
	}
}

func (ps *pass) taglessEnumSwitch(info *types.Info, e *env, sw *ast.SwitchStmt) (*types.Named, []*types.Const, []ast.Expr, bool) {
	var exprs []ast.Expr
	var subject string
	var enumNamed *types.Named
	var enumList []*types.Const
	for _, stmt := range sw.Body.List {
		clause := stmt.(*ast.CaseClause)
		if clause.List == nil {
			continue
		}
		var terms []*ast.BinaryExpr
		for _, item := range clause.List {
			if !collectOrEqualityTerms(item, &terms) {
				return nil, nil, nil, false
			}
		}
		for _, eq := range terms {
			xConst := info.Types[eq.X].Value != nil
			yConst := info.Types[eq.Y].Value != nil
			if xConst == yConst {
				return nil, nil, nil, false
			}
			subj, val := eq.X, eq.Y
			if xConst {
				subj, val = eq.Y, eq.X
			}
			key, ok := enumSubjectKey(info, subj)
			if !ok {
				return nil, nil, nil, false
			}
			named, consts := enumConsts(e.eval(subj))
			if len(consts) == 0 {
				return nil, nil, nil, false
			}
			if subject == "" {
				subject, enumNamed, enumList = key, named, consts
			} else if key != subject || !types.Identical(named, enumNamed) {
				return nil, nil, nil, false
			}
			exprs = append(exprs, val)
		}
	}
	if len(exprs) == 0 {
		return nil, nil, nil, false
	}
	return enumNamed, enumList, exprs, true
}

func collectOrEqualityTerms(expr ast.Expr, out *[]*ast.BinaryExpr) bool {
	be, ok := ast.Unparen(expr).(*ast.BinaryExpr)
	if !ok {
		return false
	}
	switch be.Op {
	case token.LOR:
		return collectOrEqualityTerms(be.X, out) && collectOrEqualityTerms(be.Y, out)
	case token.EQL:
		*out = append(*out, be)
		return true
	default:
		return false
	}
}

func enumSubjectKey(info *types.Info, expr ast.Expr) (string, bool) {
	switch x := ast.Unparen(expr).(type) {
	case *ast.Ident:
		obj, ok := info.Uses[x].(*types.Var)
		if !ok || obj == nil {
			return "", false
		}
		return fmt.Sprintf("var:%p", obj), true
	case *ast.SelectorExpr:
		if sel := info.Selections[x]; sel != nil {
			if sel.Kind() != types.FieldVal {
				return "", false
			}
			base, ok := enumSubjectKey(info, x.X)
			if !ok {
				return "", false
			}
			return base + "." + x.Sel.Name, true
		}
		pkgIdent, ok := ast.Unparen(x.X).(*ast.Ident)
		if !ok {
			return "", false
		}
		if _, isPkg := info.Uses[pkgIdent].(*types.PkgName); !isPkg {
			return "", false
		}
		obj, ok := info.Uses[x.Sel].(*types.Var)
		if !ok || obj == nil {
			return "", false
		}
		return fmt.Sprintf("var:%p", obj), true
	}
	return "", false
}

func (ps *pass) checkEnumSwitch(info *types.Info, sw *ast.SwitchStmt, named *types.Named, consts []*types.Const, taglessValues []ast.Expr) {
	enum, constPrefix := ps.enumLabel(named)
	covered := map[string]bool{}
	for _, stmt := range sw.Body.List {
		clause := stmt.(*ast.CaseClause)
		if clause.List == nil && isSilentDefault(info, clause.Body) {
			ps.report(ps.prog.place(clause.Pos()).diag("T4",
				"对具名整数枚举 "+enum+" 的 switch 带空操作或只返回零值的 default 分支",
				"穷举全部枚举值；值来自外部输入就在准入处一次拒绝并返回具名拒绝码",
				"禁止保留静默 default，也禁止把它改写成返回零值的 helper"))
		}
		if taglessValues != nil {
			continue
		}
		for _, e := range clause.List {
			if v := info.Types[e].Value; v != nil {
				covered[v.ExactString()] = true
				continue
			}
			ps.report(ps.prog.place(e.Pos()).diag("T5",
				"对具名整数枚举 "+enum+" 的 switch 用非常量表达式作 case",
				"case 只写 "+enum+" 的具名常量；运行时才知道的值先在准入处翻译成该枚举，再按常量分派",
				"禁止用变量、字段或函数调用当 case 绕过穷举核对"))
		}
	}
	for _, e := range taglessValues {
		covered[info.Types[e].Value.ExactString()] = true
	}
	var missing []string
	for _, c := range consts {
		if !covered[c.Val().ExactString()] {
			missing = append(missing, constPrefix+c.Name())
		}
	}
	if len(missing) > 0 {
		list := strings.Join(missing, "、")
		ps.report(ps.prog.place(sw.Pos()).diag("T5",
			"对具名整数枚举 "+enum+" 的 switch 没有覆盖常量 "+list,
			"为 "+list+" 补显式 case，逐个写出该值的处理；值来自外部输入就在准入处一次拒绝",
			"禁止用 default 吞掉未列出的值，也禁止删减枚举常量或把 switch 改写成 if 链逃避穷举核对"))
	}
}

// enumConsts 判断 t 是否是封闭的具名整数枚举：具名整数类型、不是 openIndexTypes 登记的开放索引，且类型的声明作用域
// （包级或函数内）里有该类型的常量；是则返回类型与这些常量（按名字排序）。
func enumConsts(t types.Type) (*types.Named, []*types.Const) {
	named, ok := types.Unalias(t).(*types.Named)
	if !ok {
		return nil, nil
	}
	basic, ok := named.Underlying().(*types.Basic)
	if !ok || basic.Info()&types.IsInteger == 0 {
		return nil, nil
	}
	obj := named.Obj()
	if isPackageLevel(obj) && openIndexTypes[obj.Pkg().Path()+"."+obj.Name()] {
		return nil, nil
	}
	scope := obj.Parent()
	var consts []*types.Const
	for _, name := range scope.Names() {
		if c, ok := scope.Lookup(name).(*types.Const); ok && types.Identical(c.Type(), named) {
			consts = append(consts, c)
		}
	}
	return named, consts
}

// isPackageLevel 判断对象声明在包作用域，或是预声明的（没有所属包）：不是函数里声明的局部对象。
func isPackageLevel(obj types.Object) bool {
	return obj.Pkg() == nil || obj.Parent() == obj.Pkg().Scope()
}

// enumLabel 是报错里枚举的称呼与其常量名的前缀：包级类型写作 包名.类型名、常量写作 包名.常量名；
// 函数内局部类型写出声明位置（各函数可以各有同名局部类型），常量只写本名。
func (ps *pass) enumLabel(named *types.Named) (string, string) {
	obj := named.Obj()
	if isPackageLevel(obj) {
		return obj.Pkg().Name() + "." + obj.Name(), obj.Pkg().Name() + "."
	}
	return obj.Name() + "（函数内局部类型，声明于 " + ps.prog.place(obj.Pos()).String() + "）", ""
}

// isSilentDefault：分支体为空，或只由 break、continue（悄悄跳过未知值）、不带值的 return、只返回“默认值”的 return、把默认值赋给
// 变量，以及同样静默的代码块组成。
// 默认值指零值（0、""、nil、空复合字面量）与常量 true；常量 false 与非零拒绝码属于显式失败信号，不算静默。
func isSilentDefault(info *types.Info, body []ast.Stmt) bool {
	for _, stmt := range body {
		switch s := stmt.(type) {
		case *ast.BranchStmt:
			if s.Tok != token.BREAK && s.Tok != token.CONTINUE {
				return false
			}
		case *ast.ReturnStmt:
			for _, r := range s.Results {
				if !isSilentValue(info, r) {
					return false
				}
			}
		case *ast.AssignStmt:
			for _, r := range s.Rhs {
				if !isSilentValue(info, r) {
					return false
				}
			}
		case *ast.BlockStmt:
			if !isSilentDefault(info, s.List) {
				return false
			}
		default:
			return false
		}
	}
	return true
}

func isSilentValue(info *types.Info, e ast.Expr) bool {
	e = ast.Unparen(e)
	if lit, ok := e.(*ast.CompositeLit); ok {
		return len(lit.Elts) == 0
	}
	if id, ok := e.(*ast.Ident); ok {
		if _, isNil := info.Uses[id].(*types.Nil); isNil {
			return true
		}
	}
	tv, ok := info.Types[e]
	if !ok || tv.Value == nil {
		return false
	}
	switch tv.Value.Kind() {
	case constant.Bool:
		return constant.BoolVal(tv.Value)
	case constant.String:
		return constant.StringVal(tv.Value) == ""
	case constant.Int, constant.Float, constant.Complex:
		return constant.Sign(tv.Value) == 0
	}
	return false
}
