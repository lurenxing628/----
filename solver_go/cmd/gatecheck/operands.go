package main

import (
	"go/ast"
	"go/types"
)

// operand 是右值序列里的一个逻辑值：表达式 x 自己的值（result < 0 且 ok 为假）、多返回值调用 x 的第 result 个结果，或逗号 ok
// 形式 x 的第 2 项（ok：类型检查器记录的布尔类型，不带 x 的任何动态值）。赋值、变量声明、返回、调用实参与内建函数实参都经它
// 展开，单值位置上的 m[k]、<-ch 与 x.(T) 只是一个值。
type operand struct {
	x      ast.Expr
	result int
	ok     bool
}

func single(x ast.Expr) operand { return operand{x: x, result: -1} }

// operands 把右值列表 exprs 配平成 n 个逻辑值：一一对应时各取单值；否则右值只有一个——调用就是多返回值调用，取它的各个结果，
// 其余是逗号 ok 形式（map 下标、类型断言、通道接收）的值与 ok。变量登记时据此给每个新声明的变量配上它自己的那一个值。
func operands(exprs []ast.Expr, n int) []operand {
	if len(exprs) == n {
		out := make([]operand, n)
		for i, x := range exprs {
			out[i] = single(x)
		}
		return out
	}
	x := exprs[0]
	if isCall(x) {
		out := make([]operand, n)
		for i := range out {
			out[i] = operand{x: x, result: i}
		}
		return out
	}
	return []operand{single(x), {x: x, result: -1, ok: true}}
}

// args 是调用实参依次给出的逻辑值（operands）：f(g()) 里唯一的实参记录为元组时给出它的各个结果（含内建函数，如 copy(pair())、
// append(pair())），其余实参各取单值。
func (e *env) args(call *ast.CallExpr) []operand {
	n := len(call.Args)
	if n == 1 {
		if tuple, ok := e.info().TypeOf(call.Args[0]).(*types.Tuple); ok {
			n = tuple.Len()
		}
	}
	return operands(call.Args, n)
}

// isCall 判断 x（越过括号）是调用：类型检查器记录为元组的表达式是调用时是多返回值调用，否则是逗号 ok 形式（map 下标、类型断言、
// 通道接收）。operands 与 written 只经它区分两者。
func isCall(x ast.Expr) bool {
	_, ok := ast.Unparen(x).(*ast.CallExpr)
	return ok
}

// operandType 是逻辑值在本环境下的实际类型；逗号 ok 的第二项不带值，就是它的写法。
func (e *env) operandType(o operand) types.Type {
	switch {
	case o.ok:
		return e.operandShown(o)
	case o.result >= 0:
		return e.eval(o.x).(*types.Tuple).At(o.result).Type()
	}
	return e.eval(o.x)
}

// operandShown 是逻辑值的源码写法（类型检查器记录的类型）。
func (e *env) operandShown(o operand) types.Type {
	switch {
	case o.ok:
		return e.info().TypeOf(o.x).(*types.Tuple).At(1).Type()
	case o.result >= 0:
		return e.info().TypeOf(o.x).(*types.Tuple).At(o.result).Type()
	}
	return e.written(o.x)
}
