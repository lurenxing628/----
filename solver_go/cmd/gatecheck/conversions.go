package main

import (
	"go/ast"
	"go/token"
	"go/types"
)

// end 是一次承接的一端：类型形态与它在层 2 值槽里的位置。
type end struct {
	shape
	value valueRef
}

// valueKind 是承接一端在层 2 值槽里的位置种类；o、x、n、v 的含义见各项。
type valueKind uint8

const (
	noValue     valueKind = iota // 不流动：相等比较、switch 的标签与 case 只比较，panic 的实参交出程序可见的值流之外；逗号 ok 的布尔不带来源的值
	exprValue                    // 逻辑值 o 的值（表达式自己的值或多返回值调用的一个结果）；作去向时是表达式 o.x 指代的存储
	varValue                     // 变量 v：return 承接进的结果
	argValue                     // 调用 x 的第 n 个实参交给被调的入参（不带 ... 的可变实参打包进元素存储）
	rangeValue                   // range 表达式 x 第 n 个迭代变量的来源
	elemsValue                   // 逻辑值 o 指向的存储（切片与通道的元素、指针指向的值）：copy、展开与 append 追加的元素、发送的值、new 的初值
	mapKeyValue                  // 逻辑值 o 指向的 map 存储的键：map 下标与 delete 的键
	fieldValue                   // 复合字面量 x 第 n 个元素写入的结构体字段
	elemValue                    // 复合字面量 x 的元素：数组与切片的元素、map 的值
	keyValue                     // map 复合字面量 x 的键
)

type valueRef struct {
	kind valueKind
	o    operand
	x    ast.Expr
	n    int
	v    *types.Var
}

func exprRef(x ast.Expr) valueRef { return valueRef{kind: exprValue, o: single(x)} }

// conversion 是一次把值隐式或显式转成目标类型的承接：at 是源表达式的位置；result 是多返回值来源的第几个结果（单值来源为 -1）。
type conversion struct {
	at       token.Pos
	result   int
	src, dst end
}

// conversions 在本环境下报告单元里每一处承接：赋值与短变量声明、range 的键值、变量声明、返回值、调用实参（含内建函数、可变参数
// 与多返回值实参）、显式类型转换、复合字面量元素、发送语句、map 下标的键、相等比较的两侧，以及 switch 的标签与 case。
// 两端类型都取求值结果；赋给 _ 的不报告。
func (e *env) conversions(emit func(conversion)) {
	info := e.info()
	pair := func(s conversion, d end) {
		if d.typ != nil {
			s.dst = d
			emit(s)
		}
	}
	assign := func(srcs []conversion, dsts []end) {
		for i, s := range srcs {
			pair(s, dsts[i])
		}
	}
	e.ps.walk(e.unit, func(n ast.Node, stack []ast.Node) bool {
		switch n := n.(type) {
		case *ast.AssignStmt:
			if n.Tok == token.ASSIGN || n.Tok == token.DEFINE {
				dsts := make([]end, len(n.Lhs))
				for i, lhs := range n.Lhs {
					dsts[i] = e.exprEnd(lhs)
				}
				assign(e.exprSources(n.Rhs, len(n.Lhs)), dsts)
			}
		case *ast.RangeStmt:
			for _, side := range e.sides(single(n.X)) {
				actual, shown := e.rangeTypes(side.typ, e.subst()), e.rangeTypes(side.shown, subst{})
				for i, kv := range actual {
					for k, lhs := range [2]ast.Expr{n.Key, n.Value} {
						if lhs != nil {
							src := end{shape{kv[k], shown[i][k]}, valueRef{kind: rangeValue, x: n.X, n: k}}
							pair(conversion{at: lhs.Pos(), result: -1, src: src}, e.exprEnd(lhs))
						}
					}
				}
			}
		case *ast.ValueSpec:
			if len(n.Values) > 0 {
				dsts := make([]end, len(n.Names))
				for i, name := range n.Names {
					dsts[i] = e.exprEnd(name)
				}
				assign(e.exprSources(n.Values, len(n.Names)), dsts)
			}
		case *ast.ReturnStmt:
			if len(n.Results) > 0 {
				dsts := e.resultEnds(stack)
				assign(e.exprSources(n.Results, len(dsts)), dsts)
			}
		case *ast.CallExpr:
			e.callConversions(n, pair)
		case *ast.CompositeLit:
			e.literalConversions(n, pair)
		case *ast.SendStmt:
			for _, side := range e.sides(single(n.Chan)) {
				elem := shape{e.apply(e.ps.under(side.typ).(*types.Chan).Elem()), side.shown.Underlying().(*types.Chan).Elem()}
				pair(e.exprSource(n.Value), end{elem, valueRef{kind: elemsValue, o: single(n.Chan)}})
			}
		case *ast.IndexExpr:
			if isValueIndex(info, n) {
				for _, side := range e.sides(single(n.X)) {
					if m, ok := e.ps.under(side.typ).(*types.Map); ok {
						key := side.shown.Underlying().(*types.Map).Key()
						pair(e.exprSource(n.Index), end{shape{e.apply(m.Key()), key}, valueRef{kind: mapKeyValue, o: single(n.X)}})
					}
				}
			}
		case *ast.BinaryExpr:
			if n.Op == token.EQL || n.Op == token.NEQ {
				pair(e.exprSource(n.X), end{shape: e.shapeOf(n.Y)})
				pair(e.exprSource(n.Y), end{shape: e.shapeOf(n.X)})
			}
		case *ast.SwitchStmt:
			if n.Tag != nil {
				for _, stmt := range n.Body.List {
					for _, c := range stmt.(*ast.CaseClause).List {
						pair(e.exprSource(c), end{shape: e.shapeOf(n.Tag)})
						pair(e.exprSource(n.Tag), end{shape: e.shapeOf(c)})
					}
				}
			}
		}
		return true
	})
}

// callConversions 报告调用实参到形参的承接：显式类型转换承接唯一实参到目标类型；内建函数按 builtinConversions；其余调用的形参
// 取被调在本环境下的签名（被调是没有代入的类型参数时按约束的各个函数类型分别报告，写法取约束项），写法取类型检查器为被调记录的
// 签名。
func (e *env) callConversions(call *ast.CallExpr, pair func(conversion, end)) {
	info := e.info()
	if tv := info.Types[call.Fun]; tv.IsType() {
		pair(e.exprSource(call.Args[0]), end{shape{e.evalType(call.Fun), tv.Type}, exprRef(call)})
		return
	}
	if b, ok := builtinOf(info, call.Fun); ok {
		e.builtinConversions(b, call, pair)
		return
	}
	srcs := e.sources(e.args(call))
	ellipsis := call.Ellipsis.IsValid()
	recorded := signatureOf(info.TypeOf(call.Fun))
	for _, fn := range e.concrete(e.eval(call.Fun)) {
		sig := e.ps.sigOf(fn)
		shown := recorded
		if shown == nil {
			shown = sig
		}
		for i, s := range srcs {
			pair(s, end{shape{paramAt(sig, i, ellipsis), paramAt(shown, i, ellipsis)}, valueRef{kind: argValue, x: call, n: i}})
		}
	}
}

// builtinConversions 报告内建函数调用里的承接，承接值的 append、copy、delete、new 与 panic 各自经 e.args 展开实参（含 copy(pair())
// 这类多返回值实参）：append 追加的元素承接进结果指向的元素存储（第一个实参原有的存储与本次新分配的存储），带 ... 时展开的切片元素
// 按值复制进去（展开字符串复制的是字节，展开 nil 没有元素，都不承接）；copy 让源切片的元素按值承接为目标切片的元素（源是字符串时不
// 承接）；delete 的键承接为 map 的键；new 的值形态让初值承接进结果指向的新分配的值；panic 的实参承接为它记录的形参类型 any，没有
// 去向（noValue）。其余内建函数（cap、clear、close、complex、imag、len、make、max、min、print、println、real、recover 与 unsafe 包
// 的全部内建函数）只读取、比较或按类型与长度运算实参，不承接值，也不展开实参。
func (e *env) builtinConversions(b *types.Builtin, call *ast.CallExpr, pair func(conversion, end)) {
	switch b.Name() {
	case "append":
		ops := e.args(call)
		for _, res := range e.sides(ops[0]) {
			elem, _ := e.sliceElem(res)
			dst := end{elem, valueRef{kind: elemsValue, o: single(call)}}
			if !call.Ellipsis.IsValid() {
				for _, o := range ops[1:] {
					pair(e.source(o), dst)
				}
				continue
			}
			for _, s := range e.sides(ops[1]) {
				if se, ok := e.sliceElem(s); ok {
					pair(conversion{at: ops[1].x.Pos(), result: ops[1].result, src: end{se, valueRef{kind: elemsValue, o: ops[1]}}}, dst)
				}
			}
		}
	case "copy":
		ops := e.args(call)
		for _, d := range e.sides(ops[0]) {
			de, _ := e.sliceElem(d)
			for _, s := range e.sides(ops[1]) {
				if se, ok := e.sliceElem(s); ok {
					src := end{se, valueRef{kind: elemsValue, o: ops[1]}}
					pair(conversion{at: ops[1].x.Pos(), result: ops[1].result, src: src}, end{de, valueRef{kind: elemsValue, o: ops[0]}})
				}
			}
		}
	case "delete":
		ops := e.args(call)
		for _, m := range e.sides(ops[0]) {
			key := shape{e.apply(e.ps.under(m.typ).(*types.Map).Key()), m.shown.Underlying().(*types.Map).Key()}
			pair(e.source(ops[1]), end{key, valueRef{kind: mapKeyValue, o: ops[0]}})
		}
	case "new":
		if !e.info().Types[call.Args[0]].IsType() {
			pointee := shape{e.ps.under(e.eval(call)).(*types.Pointer).Elem(), e.info().TypeOf(call).Underlying().(*types.Pointer).Elem()}
			pair(e.source(e.args(call)[0]), end{pointee, valueRef{kind: elemsValue, o: single(call)}})
		}
	case "panic":
		param := signatureOf(e.recorded(call.Fun)).Params().At(0).Type()
		pair(e.source(e.args(call)[0]), end{shape: shape{param, param}})
	}
}

// sliceElem 是切片形态 s 的元素形态；s 不是切片（字符串、无类型 nil）时 ok 为假。
func (e *env) sliceElem(s shape) (shape, bool) {
	actual, ok := e.ps.under(s.typ).(*types.Slice)
	if !ok {
		return shape{}, false
	}
	return shape{e.apply(actual.Elem()), s.shown.Underlying().(*types.Slice).Elem()}, true
}

// literalConversions：复合字面量各元素承接为所在位置的类型（结构体字段、切片与数组元素、map 的键与值），字面量的每种形态
// （shapes）分别报告。
func (e *env) literalConversions(lit *ast.CompositeLit, pair func(conversion, end)) {
	for _, s := range e.shapes(lit) {
		switch u := e.ps.under(s.typ).(type) {
		case *types.Struct:
			shown := s.shown.Underlying().(*types.Struct)
			for i, elt := range lit.Elts {
				actual := e.elementPath(u, i, elt, e.subst())
				written := e.elementPath(shown, i, elt, subst{})
				field := shape{actual[len(actual)-1].Type(), written[len(written)-1].Type()}
				pair(e.exprSource(elementValue(elt)), end{field, valueRef{kind: fieldValue, x: lit, n: i}})
			}
		case *types.Map:
			shown := s.shown.Underlying().(*types.Map)
			for _, elt := range lit.Elts {
				kv := elt.(*ast.KeyValueExpr)
				pair(e.exprSource(kv.Key), end{shape{e.apply(u.Key()), shown.Key()}, valueRef{kind: keyValue, x: lit}})
				pair(e.exprSource(kv.Value), end{shape{e.apply(u.Elem()), shown.Elem()}, valueRef{kind: elemValue, x: lit}})
			}
		default:
			elem := end{shape{e.apply(indexedElem(e.ps.under(s.typ))), indexedElem(s.shown)}, valueRef{kind: elemValue, x: lit}}
			for _, elt := range lit.Elts {
				pair(e.exprSource(elementValue(elt)), elem)
			}
		}
	}
}

func elementValue(elt ast.Expr) ast.Expr {
	if kv, ok := elt.(*ast.KeyValueExpr); ok {
		return kv.Value
	}
	return elt
}

// source 是以逻辑值 o 为来源、去向待定的承接：单值是它自己的值，多返回值调用的结果带结果序号；逗号 ok 形式的第二个值是类型检查器
// 记录的布尔类型，不带来源的值。sources、exprSource 与 exprSources 都经它构造。
func (e *env) source(o operand) conversion {
	s := shape{e.operandType(o), e.operandShown(o)}
	if o.ok {
		return conversion{at: o.x.Pos(), result: -1, src: end{shape: s}}
	}
	return conversion{at: o.x.Pos(), result: o.result, src: end{s, valueRef{kind: exprValue, o: o}}}
}

// sources 是逻辑值 ops 依次作为来源的承接。
func (e *env) sources(ops []operand) []conversion {
	out := make([]conversion, len(ops))
	for i, o := range ops {
		out[i] = e.source(o)
	}
	return out
}

// exprSource 是以表达式 x 自己的值为来源的承接。
func (e *env) exprSource(x ast.Expr) conversion { return e.source(single(x)) }

// exprSources 是右值列表 exprs 配平成的 n 个逻辑值（operands）依次作为来源的承接。
func (e *env) exprSources(exprs []ast.Expr, n int) []conversion { return e.sources(operands(exprs, n)) }

// exprEnd 是赋值目标 x 这一端；空白标识符没有目标。
func (e *env) exprEnd(x ast.Expr) end {
	if isBlank(x) {
		return end{}
	}
	return end{e.shapeOf(x), exprRef(x)}
}

// resultEnds 是 return 所在函数（最近的函数字面量或函数声明）的各个结果：保真签名（funcSig）给出的实际类型、写法与结果变量。
func (e *env) resultEnds(stack []ast.Node) []end {
	info := e.info()
	for i := len(stack) - 1; ; i-- {
		switch stack[i].(type) {
		case *ast.FuncLit, *ast.FuncDecl:
		default:
			continue
		}
		actual := e.funcSig(stack[i]).Results()
		results := declSig(info, stack[i]).Results()
		out := make([]end, results.Len())
		for j := range out {
			out[j] = end{shape{actual.At(j).Type(), results.At(j).Type()}, valueRef{kind: varValue, v: results.At(j)}}
		}
		return out
	}
}

// boxes 判断承接 c 把具体类型的值装进接口。
func (c conversion) boxes() bool {
	return isInterface(c.dst.typ) && !isInterface(c.src.typ) && !isUntypedNil(c.src.typ)
}
