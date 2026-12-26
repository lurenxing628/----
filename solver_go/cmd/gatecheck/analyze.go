package main

import (
	"go/ast"
	"go/types"
)

// funcFact 是一个函数声明：symbol 是它在 windows/amd64 链接依赖图里的名字（linkerSymbol），只由该平台的规则现场写入。
type funcFact struct {
	at      place
	display string
	symbol  string
}

type fieldFact struct {
	at      place
	display string
}

type varFact struct {
	at      place
	display string
}

// facts 是跨两个目标平台合并的事实，键是声明位置。声明取并集；可达、读取、存活在任一平台成立即成立，
// 这样只在某个平台的文件里被使用的代码不会被另一个平台误报。
type facts struct {
	funcs      map[string]funcFact
	reached    map[string]bool
	reachedBy  map[target]map[string]bool
	fields     map[string]fieldFact
	readFields map[string]bool
	funcVars   map[string]varFact
	liveVars   map[string]bool
	constArgs  map[string]*constArgs
	hasMain    bool
}

func newFacts() *facts {
	return &facts{
		funcs: map[string]funcFact{}, reached: map[string]bool{}, reachedBy: map[target]map[string]bool{},
		fields: map[string]fieldFact{}, readFields: map[string]bool{},
		funcVars: map[string]varFact{}, liveVars: map[string]bool{}, constArgs: map[string]*constArgs{},
	}
}

func (f *facts) reachedOn(t target) map[string]bool {
	if f.reachedBy[t] == nil {
		f.reachedBy[t] = map[string]bool{}
	}
	return f.reachedBy[t]
}

// crossTargetDiags 在两个平台的事实都收齐后判定 T3 不可达函数与死函数值、T4 僵尸字段（各平台已按自己的蕴含图求完读取闭包）与
// 恒定字面量实参。
func (f *facts) crossTargetDiags() []diag {
	var out []diag
	if !f.hasMain {
		out = append(out, place{file: "cmd/aps-solver", line: 1, col: 1}.diag("T3",
			"cmd/aps-solver 没有 func main，可达性分析缺少唯一根",
			"在 cmd/aps-solver 声明 main 作为帧服务入口", "禁止把其他函数登记成额外的根来豁免死代码"))
	}
	for _, key := range sortedKeys(f.funcs) {
		if fn := f.funcs[key]; !f.reached[key] {
			out = append(out, fn.at.diag("T3", "函数 "+fn.display+" 从 aps-solver 的 main 出发不可达（含只被测试调用）",
				"删除它；测试改为经生产入口驱动同一行为",
				"禁止为保活加假调用、改成导出或挂到包级变量上"))
		}
	}
	for _, key := range sortedKeys(f.funcVars) {
		if v := f.funcVars[key]; !f.liveVars[key] {
			out = append(out, v.at.diag("T3", "函数类型变量/字段 "+v.display+" 在可达代码中从未被调用",
				"删除这个回调及其全部传参链路，或在真正需要的地方调用它",
				"禁止层层透传不被调用的回调，也禁止写 `_ = f` 骗过门禁"))
		}
	}
	for _, key := range sortedKeys(f.fields) {
		if fd := f.fields[key]; !f.readFields[key] {
			out = append(out, fd.at.diag("T4", fd.display+" 在可达生产代码中没有任何右值读取（只写或未用）",
				"删除该字段及其全部写入点；确需交付就让消费方真实读取它",
				"禁止写 `_ = x.f` 或无意义读取骗过门禁，也禁止改存到包级变量或 map"))
		}
	}
	for _, key := range sortedKeys(f.constArgs) {
		out = append(out, f.constArgs[key].diags()...)
	}
	return out
}

// pass 是一个目标平台上的规则执行现场，持有该平台唯一一份声明索引（buildIndex）与三层泛型实例事实：层 1 是语法里真实存在的
// 具体实例闭包（unit.instances；没有实例的泛型声明按约束投影 envs 核对），T1、T2、T3 的签名、T4 的指针字段与 T5 消费；层 2 是
// 其中从 main、init 与包级 var 出发生产可达的实例（reached），T3 的可达与函数值、T4 的读取消费；层 3 是只供 T1 的假设见证
// （hypotheses，只在 T1 核对泛型声明时构造，不流入其他规则）。全部规则经 walk 遍历单元语法、经 env.eval 求表达式的实际类型。
type pass struct {
	prog  *program
	facts *facts
	diags []diag
	said  map[diag]bool

	units       []*unit
	unitOf      map[types.Object]*unit
	local       map[ast.Node]bool // 局部单元的类型声明，按自己的实例另行遍历
	constraints map[ast.Node]bool // 非运行时的约束子树：类型参数列表与纯约束接口声明
	imports     []fileImport
	roots       []*unit
	nodes       []*funcNode
	decls       map[*types.Func]*funcNode

	defs    map[*types.Var]varDef
	pkgVars map[*types.Var]*unit // 本模块包级变量所在的 var 声明单元
	elided  map[*ast.CompositeLit]elidedLit
	callOf  map[*ast.Ident]*ast.CallExpr
	selOf   map[*ast.Ident]*ast.SelectorExpr
	terms   map[*types.TypeParam]termSet
	locals  map[*unit][]localInstance

	typeDecls map[*types.TypeName]typeDecl    // 本模块类型声明（具名类型与别名）的右侧写法，供保真求值
	bounds    map[*types.TypeParam]paramBound // 本模块类型参数的约束写法，供 under 求类型参数的保真底层
	indices   map[*ast.Ident][]ast.Expr       // 泛型引用处写出的类型实参
	sites     map[*ast.Ident]inferSite        // 作为值使用的泛型函数或方法引用所在的赋值语境

	// readFields 与 readsFrom 是本平台的字段读取与读取蕴含图（readsFrom[k] 是 k 被读取时一并算读取的字段）：本平台求完闭包后
	// 才并入跨平台的 facts.readFields，不同平台的承接与读取不互相拼接。funcLinks 是本平台经承接配对的函数类型字段（linkReads），
	// T3 按所属类型实例把它们连进函数值的反向存活图。
	readFields map[string]bool
	readsFrom  map[string][]string
	funcLinks  []fieldPair

	pending            []*instance
	reached            map[*instance]bool
	dynamic            map[*types.Func]bool // 层 2 里经接口值执行的方法（装箱或断言到接口时登记）
	hypo               *hypothesisTypes
	wireResourceFields map[*types.Var]bool
}

func newPass(prog *program, f *facts) *pass {
	return &pass{prog: prog, facts: f, said: map[diag]bool{},
		unitOf: map[types.Object]*unit{}, local: map[ast.Node]bool{}, constraints: map[ast.Node]bool{},
		decls: map[*types.Func]*funcNode{}, defs: map[*types.Var]varDef{}, pkgVars: map[*types.Var]*unit{}, elided: map[*ast.CompositeLit]elidedLit{},
		callOf: map[*ast.Ident]*ast.CallExpr{}, selOf: map[*ast.Ident]*ast.SelectorExpr{}, terms: map[*types.TypeParam]termSet{},
		locals: map[*unit][]localInstance{}, readFields: map[string]bool{}, readsFrom: map[string][]string{},
		typeDecls: map[*types.TypeName]typeDecl{}, indices: map[*ast.Ident][]ast.Expr{},
		bounds: map[*types.TypeParam]paramBound{}, sites: map[*ast.Ident]inferSite{},
		wireResourceFields: map[*types.Var]bool{}}
}

// report 记下一条报错；同一单元在多个实例或投影下得出的同一条（位置与事实都相同）只记一次。
func (ps *pass) report(d diag) {
	if !ps.said[d] {
		ps.said[d] = true
		ps.diags = append(ps.diags, d)
	}
}

func (ps *pass) run() {
	ps.buildIndex()
	ps.collectWireResourceFields()
	ps.computeReachability()
	ps.checkImports()
	ps.checkBannedCalls()
	ps.checkCoreDeterminism()
	ps.checkInterfaceDecls()
	ps.checkInterfaceConversions()
	ps.recordFuncFacts()
	ps.collectFieldFacts()
	ps.collectFuncValueFacts()
	ps.checkDomainSignatures()
	ps.checkWireResourceFields()
	ps.checkEnumSwitches()
	ps.collectConstArgFacts()
}

type staticResult struct {
	targets []target
	host    *pass // 宿主平台的规则现场（宿主平台类型检查通过时才有）
	facts   *facts
	diags   []diag
	// typed 为真表示两个平台都类型检查通过，跨平台规则与链接核对才有意义。
	typed bool
}

// analyzeStatic 在宿主平台与 windows/amd64 上各类型检查一次并执行 T1～T5。
func analyzeStatic(dir, goBin, goVersion string) (*staticResult, error) {
	res := &staticResult{targets: []target{hostTarget}, facts: newFacts(), typed: true}
	if hostTarget != windowsTarget {
		res.targets = append(res.targets, windowsTarget)
	}
	for _, t := range res.targets {
		prog, err := loadProgram(dir, goBin, goVersion, t)
		if err != nil {
			return nil, err
		}
		res.diags = append(res.diags, prog.errs...)
		if len(prog.errs) > 0 {
			res.typed = false
			continue
		}
		ps := newPass(prog, res.facts)
		ps.run()
		if t == hostTarget {
			res.host = ps
		}
		res.diags = append(res.diags, ps.diags...)
	}
	if res.typed {
		res.diags = append(res.diags, res.facts.crossTargetDiags()...)
	}
	return res, nil
}
