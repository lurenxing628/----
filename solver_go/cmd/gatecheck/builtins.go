package main

import (
	"go/ast"
	"go/types"
)

// builtinResults 按 *types.Builtin 对象登记 Go 1.27.5 全部 26 个内建函数（types.Universe 18 个、unsafe 8 个）调用结果在本环境下的
// 类型，callType 只经它求内建函数调用：结果随实参变化的由实参（args 展开，含 append(pair())、unsafe.Slice(data()) 的多返回值实参）
// 在本环境下的求值推出；结果不承载实参字段身份的——类型固定的（len、cap、copy、recover 与 unsafe.Add、Alignof、Offsetof、Sizeof、
// String、StringData）与只随类型参数变化的（min、max、complex、real、imag）——一律取类型检查器为调用记录的类型代入绑定（常量折叠的
// len、cap 与 unsafe.Sizeof、Alignof、Offsetof 不记录被调的函数类型，调用的类型照样记录）；没有结果的为 nil。求值与它互相引用，
// 表在 init 里建。
var builtinResults map[*types.Builtin]func(e *env, call *ast.CallExpr) types.Type

func init() {
	builtinResults = map[*types.Builtin]func(e *env, call *ast.CallExpr) types.Type{
		universe("append"):  appendResult,
		universe("cap"):     recordedResult,
		universe("clear"):   noResult,
		universe("close"):   noResult,
		universe("complex"): recordedResult,
		universe("copy"):    recordedResult,
		universe("delete"):  noResult,
		universe("imag"):    recordedResult,
		universe("len"):     recordedResult,
		universe("make"):    makeResult,
		universe("max"):     recordedResult,
		universe("min"):     recordedResult,
		universe("new"):     newResult,
		universe("panic"):   noResult,
		universe("print"):   noResult,
		universe("println"): noResult,
		universe("real"):    recordedResult,
		universe("recover"): recordedResult,

		unsafeBuiltin("Add"):        recordedResult,
		unsafeBuiltin("Alignof"):    recordedResult,
		unsafeBuiltin("Offsetof"):   recordedResult,
		unsafeBuiltin("Sizeof"):     recordedResult,
		unsafeBuiltin("Slice"):      unsafeSliceResult,
		unsafeBuiltin("SliceData"):  sliceDataResult,
		unsafeBuiltin("String"):     recordedResult,
		unsafeBuiltin("StringData"): recordedResult,
	}
}

func universe(name string) *types.Builtin { return types.Universe.Lookup(name).(*types.Builtin) }

func unsafeBuiltin(name string) *types.Builtin {
	return types.Unsafe.Scope().Lookup(name).(*types.Builtin)
}

func noResult(*env, *ast.CallExpr) types.Type { return nil }

func recordedResult(e *env, call *ast.CallExpr) types.Type { return e.recorded(call) }

// appendResult：append 的结果就是第一个逻辑值（追加到的切片）的实际类型。
func appendResult(e *env, call *ast.CallExpr) types.Type { return e.operandType(e.args(call)[0]) }

// makeResult：make 的第一个实参是类型。
func makeResult(e *env, call *ast.CallExpr) types.Type { return e.evalType(call.Args[0]) }

// newResult：new(T) 指向类型实参 T；Go 1.27 的 new(expr) 指向表达式的类型（无类型常量实参由类型检查器按默认类型记录）。
func newResult(e *env, call *ast.CallExpr) types.Type {
	arg := call.Args[0]
	if e.info().Types[arg].IsType() {
		return types.NewPointer(e.evalType(arg))
	}
	return types.NewPointer(e.operandType(e.args(call)[0]))
}

// unsafeSliceResult：unsafe.Slice(ptr, len) 是 ptr 指向的类型的切片（ptr 是没有代入的类型参数时取记录类型）。
func unsafeSliceResult(e *env, call *ast.CallExpr) types.Type {
	ptr := e.operandType(e.args(call)[0])
	if isTypeParam(ptr) {
		return e.recorded(call)
	}
	return types.NewSlice(e.ps.under(ptr).(*types.Pointer).Elem())
}

// sliceDataResult：unsafe.SliceData(s) 指向切片 s 的元素类型（s 是没有代入的类型参数时取记录类型）。
func sliceDataResult(e *env, call *ast.CallExpr) types.Type {
	s := e.operandType(e.args(call)[0])
	if isTypeParam(s) {
		return e.recorded(call)
	}
	return types.NewPointer(e.ps.under(s).(*types.Slice).Elem())
}
