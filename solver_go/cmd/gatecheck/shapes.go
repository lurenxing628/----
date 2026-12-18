package main

import (
	"go/ast"
	"go/types"
)

// shape 是一个值的类型：typ 是本环境下的实际类型；shown 是报错展示用的源码写法（类型检查器记录的类型，写法本身是类型参数时取
// concrete 展开的项），转换按它合并同一位置的多个实例。
type shape struct{ typ, shown types.Type }

// shapes 是复合字面量 lit 在本环境下可能的形态：写法是类型参数时按 concrete 展开；省略写法的元素字面量（[]*T{{...}}）类型是指针时
// 取指向的类型，再展开一次。
func (e *env) shapes(lit *ast.CompositeLit) []shape {
	var out []shape
	var add func(s shape, deref bool)
	add = func(s shape, deref bool) {
		if isTypeParam(s.shown) {
			for _, c := range e.concrete(s.shown) {
				add(shape{c, c}, deref)
			}
			return
		}
		if ptr, ok := s.shown.Underlying().(*types.Pointer); ok && deref {
			add(shape{e.apply(e.ps.under(s.typ).(*types.Pointer).Elem()), ptr.Elem()}, false)
			return
		}
		out = append(out, s)
	}
	add(shape{e.eval(lit), e.info().TypeOf(lit)}, true)
	return out
}

// sides 是逻辑值 o 的类型可能的形态：写法是类型参数时按 concrete 展开（实际类型与写法都取展开项），否则是求值结果与记录的写法。
func (e *env) sides(o operand) []shape {
	s := shape{e.operandType(o), e.operandShown(o)}
	if !isTypeParam(s.shown) {
		return []shape{s}
	}
	var out []shape
	for _, c := range e.concrete(s.shown) {
		out = append(out, shape{c, c})
	}
	return out
}

func (e *env) shapeOf(x ast.Expr) shape { return shape{e.eval(x), e.written(x)} }

// written 是类型检查器为 x 记录的类型；逗号 ok 形式（v, ok := m[k]、x.(T)、<-ch）记录的是（值, bool），取值的类型。
func (e *env) written(x ast.Expr) types.Type {
	t := e.info().TypeOf(x)
	if tuple, ok := t.(*types.Tuple); ok && !isCall(x) {
		return tuple.At(0).Type()
	}
	return t
}

// concrete 是 t 在本环境下可能代表的类型：代入了的类型参数取代入值，没代入的取约束各项代入绑定，不是类型参数就是它本身。
func (e *env) concrete(t types.Type) []types.Type {
	tp, ok := types.Unalias(t).(*types.TypeParam)
	if !ok {
		return []types.Type{t}
	}
	if bound, ok := e.b[tp]; ok {
		return []types.Type{bound}
	}
	var out []types.Type
	for _, term := range e.ps.termsOf(tp).terms {
		out = append(out, e.apply(term.Type()))
	}
	return out
}

// rangeTypes 是 range 子句依次产出的键与值的类型，range 对象与迭代函数的 yield 形参经 concrete 展开，每种可能一组；不产出的一侧
// 为 nil。底层经 s.under 取（实际视角是保真底层；求写法时 s 为空，取类型检查器的），取出的元素类型经 s 代入。range 只接受指向数组
// 的指针，指向的类型不会是类型参数。
func (e *env) rangeTypes(t types.Type, s subst) [][2]types.Type {
	var out [][2]types.Type
	for _, c := range e.concrete(t) {
		if ptr, ok := s.under(c).(*types.Pointer); ok {
			c = ptr.Elem()
		}
		switch u := s.under(c).(type) {
		case *types.Basic:
			if u.Info()&types.IsString != 0 {
				out = append(out, [2]types.Type{types.Typ[types.Int], types.Universe.Lookup("rune").Type()})
			} else {
				out = append(out, [2]types.Type{c, nil})
			}
		case *types.Array:
			out = append(out, [2]types.Type{types.Typ[types.Int], s.apply(u.Elem())})
		case *types.Slice:
			out = append(out, [2]types.Type{types.Typ[types.Int], s.apply(u.Elem())})
		case *types.Map:
			out = append(out, [2]types.Type{s.apply(u.Key()), s.apply(u.Elem())})
		case *types.Chan:
			out = append(out, [2]types.Type{s.apply(u.Elem()), nil})
		case *types.Signature:
			for _, y := range e.concrete(u.Params().At(0).Type()) {
				var kv [2]types.Type
				params := s.under(y).(*types.Signature).Params()
				for i := range params.Len() {
					kv[i] = s.apply(params.At(i).Type())
				}
				out = append(out, kv)
			}
		}
	}
	return out
}

// isInterface 判断 t 是接口类型；类型参数不是。
func isInterface(t types.Type) bool {
	return !isTypeParam(t) && types.IsInterface(t)
}

func isUntypedNil(t types.Type) bool {
	b, ok := t.(*types.Basic)
	return ok && b.Kind() == types.UntypedNil
}
