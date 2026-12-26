package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"slices"
	"strings"
)

// collectWireResourceFields 按本平台的 *types.Var.Origin() 建立受 T1 监管的 wire 请求方向资源字段身份集合，
// 字段清单由 wiregen 显式生成在 wireResourceFieldSpecs 中，不再依赖字段名正则。
func (ps *pass) collectWireResourceFields() {
	for _, p := range ps.prog.pkgs {
		if p.rel != "internal/wire" {
			continue
		}
		scope := p.types.Scope()
		for _, name := range scope.Names() {
			tn, ok := scope.Lookup(name).(*types.TypeName)
			if !ok || tn.IsAlias() {
				continue
			}
			st, ok := tn.Type().Underlying().(*types.Struct)
			if !ok {
				continue
			}
			for field := range st.Fields() {
				if wireResourceFieldSpecs[tn.Name()+"."+field.Name()] {
					ps.wireResourceFields[field.Origin()] = true
				}
			}
		}
	}
}

// checkWireResourceFields 要求未在分层表登记 wireResources 的 internal 包不碰 wire 结构体的资源字段（T1）：
// 选择（读写都算，含经指针与嵌入提升：字段选择、方法调用、方法值、方法表达式与约束方法在实例下的选择，途经的任一字段是资源字段
// 即算）、wire 结构体复合字面量的元素（带键、按位置与经嵌入提升的键），以及让 wire 资源字段与非 wire 结构体字段互相承接的承接
// （本包同布局镜像 struct、指针转换、匿名 struct 的隐式赋值、传参与返回）。每个顶层声明单元在它的每个环境（wireEnvs）下各核对
// 一遍，泛型声明不论是否被调用都在检查之列；纯约束接口声明只描述形状，不核对。
func (ps *pass) checkWireResourceFields() {
	for _, u := range ps.units {
		if u.local || !isInternal(u.pkg.rel) || layers[u.pkg.rel].wireResources || ps.constraints[u.node] {
			continue
		}
		ps.checkWireResourceUnit(u, ps.wireEnvs(u))
	}
}

// wireEnvs 是 T1 核对声明单元 u 时逐个求值的环境：非泛型声明只有它的实例；泛型声明取层 1 的具体实例与层 3 的假设见证。两者都
// 没有时用不代入实参的裸环境（类型参数按约束项展开），并且它自己书写的约束若触及 wire 资源字段形状，就在声明处报 T1：模块里没有
// 类型实参能通过它的约束校验，无法静态判定它会不会承接 wire 资源字段（Fail-Closed）。
func (ps *pass) wireEnvs(u *unit) []*env {
	envs := envsOf(u.instances)
	if len(u.params) == 0 {
		return envs
	}
	for _, e := range ps.envsAt(u, ps.hypotheses(u)) {
		if !slices.Contains(envs, e) { // 见证与层 1 实例同实参时是同一个环境（envOf）
			envs = append(envs, e)
		}
	}
	if len(envs) > 0 {
		return envs
	}
	if slices.ContainsFunc(u.params[u.inherited:], func(tp *types.TypeParam) bool { return ps.termsOf(tp).wire }) {
		ps.report(ps.prog.place(u.name.Pos()).diag("T1",
			u.pkg.rel+" 的泛型声明 "+u.name.Name+" 用类型参数约束包裹 wire 资源字段形状，模块里却没有任何类型实参能通过它的约束校验，"+
				"无法静态判定它会不会承接 wire 资源字段",
			"改用具体类型；需要资源信息就经 internal/model 准入定型，本包只消费 model 给出的结果",
			"禁止用带抽象方法或自引用的高阶泛型约束包裹资源字段形状，也禁止为让门禁找到类型实参而补假实现"))
	}
	return []*env{ps.bareEnv(u)}
}

// checkWireResourceUnit 在每个环境下核对一个声明单元。选择按本环境求出的途经路径（fieldPath：字段选择以选中的字段结尾，方法选择
// 是途经的嵌入字段）判定，复合字面量的元素按实际字段路径判定（约束核心类型里的匿名 struct 字段落到类型实参自己的字段），同一选择、
// 同一元素只报一次；承接按两端的实际类型同步展开，同一位置、同一对两端写法的多次承接合并成一条，字段名去重，多返回值在同一位置
// 承接的各个不同结果分别成条。
func (ps *pass) checkWireResourceUnit(u *unit, envs []*env) {
	selected := map[*ast.SelectorExpr]bool{}
	written := map[ast.Expr]bool{}
	type crossingKey struct {
		pos      token.Pos
		src, dst string
	}
	var order []crossingKey
	fields := map[crossingKey][]string{}
	for _, e := range envs {
		info := e.info()
		ps.walk(u, func(n ast.Node, _ []ast.Node) bool {
			switch n := n.(type) {
			case *ast.SelectorExpr:
				if _, ok := info.Selections[n]; ok && !selected[n] {
					if field, ok := ps.firstWireResource(e.fieldPath(n)); ok {
						selected[n] = true
						ps.reportWireResourceField(u.pkg, n.Sel.Pos(), field)
					}
				}
			case *ast.CompositeLit:
				for _, s := range e.shapes(n) {
					st, ok := ps.under(s.typ).(*types.Struct)
					if !ok {
						continue
					}
					for i, elt := range n.Elts {
						if field, ok := ps.firstWireResource(e.elementPath(st, i, elt, e.subst())); ok && !written[elt] {
							written[elt] = true
							ps.reportWireResourceField(u.pkg, elt.Pos(), field)
						}
					}
				}
			}
			return true
		})
		e.conversions(func(c conversion) {
			crossed := ps.crossings(c.src.typ, c.dst.typ, e)
			if len(crossed) == 0 {
				return
			}
			key := crossingKey{pos: c.at, src: types.TypeString(c.src.shown, qualifier), dst: types.TypeString(c.dst.shown, qualifier)}
			if _, ok := fields[key]; !ok {
				order = append(order, key)
			}
			for _, name := range crossed {
				if !slices.Contains(fields[key], name) {
					fields[key] = append(fields[key], name)
				}
			}
		})
	}
	for _, key := range order {
		ps.reportWireResourceConversion(u.pkg, key.pos, key.src, key.dst, fields[key])
	}
}

// firstWireResource 是字段路径上第一个 wire 资源字段。
func (ps *pass) firstWireResource(path []*types.Var) (*types.Var, bool) {
	i := slices.IndexFunc(path, ps.isWireResourceField)
	if i < 0 {
		return nil, false
	}
	return path[i], true
}

func (ps *pass) isWireResourceStruct(t types.Type) bool {
	st, ok := t.(*types.Struct)
	if !ok {
		return false
	}
	for field := range st.Fields() {
		if ps.isWireResourceField(field) {
			return true
		}
	}
	return false
}

// isWireResourceField 判断字段是否是 internal/wire 声明的受控资源字段；泛型实例的字段按本平台原始声明判断。
func (ps *pass) isWireResourceField(field *types.Var) bool {
	return ps.wireResourceFields[field.Origin()]
}

func (ps *pass) reportWireResourceField(p *pkg, pos token.Pos, field *types.Var) {
	ps.report(ps.prog.place(pos).diag("T1",
		p.rel+" 直接读写 wire 资源字段 "+field.Name(),
		"经 internal/model 准入，把机台/人员索引翻译成 model.ResourceID、资质与停机交给 model 判定，下游只消费 model 给出的结果",
		"禁止在下游直读或直写 wire 的机台/人员/资质/停机字段，也禁止经嵌入、本包镜像结构或中转函数绕过"))
}

// crossings 是一次合法转换按 pairFields 配对的字段里，一端是 wire 资源字段、另一端是非 wire 结构体字段的字段名。
func (ps *pass) crossings(src, dst types.Type, e *env) []string {
	var crossed []string
	pairFields(src, dst, e, func(p fieldPair) {
		if ps.isWireResourceField(p.from) != ps.isWireResourceField(p.to) && !slices.Contains(crossed, p.from.Name()) {
			crossed = append(crossed, p.from.Name())
		}
	})
	return crossed
}

func (ps *pass) reportWireResourceConversion(p *pkg, pos token.Pos, src, dst string, crossed []string) {
	ps.report(ps.prog.place(pos).diag("T1",
		p.rel+" 把 "+src+" 转换为 "+dst+"，让 wire 资源字段 "+strings.Join(crossed, "、")+" 与非 wire 结构体字段互相承接",
		"回 internal/model 准入定型：由 model 把机台/人员索引翻译成 model.ResourceID、资质与停机交给 model 判定，本包只消费 model 给出的结果",
		"禁止用同布局的本包镜像结构、匿名 struct 或指针转换承接 wire 资源字段，也禁止把翻译下移到本包另写默认值或回退"))
}
