package main

import (
	"go/ast"
	"go/types"
)

// 层 2 的值流向按有限值槽求解。值槽（cell）是一个静态根（root）下沿按值子路径走到的位置：结构体按字段、数组按汇总的元素、map
// 存储按键与值展开成子槽，Go 禁止按值自嵌套，子路径因此有限。引用类型的值槽不展开，装的是它指向的值槽（目标）：指针指向被指向的
// 值，切片与通道指向元素，map 指向它的存储；目标只取自静态根与它们的按值子槽，递归类型（type Node []Node、type Bag []any、
// type Loop struct{ V any }）也只在有限个分配点各有一份存储。静态根里只有切片转数组指针的数组视图（viewRoot）按另一个值槽编号：
// 那个值槽只能是这种转换表达式自己的结果，每个转换结果一份视图。接口值槽装的是装箱事实 {动态类型, 载荷值槽}：装进去的值留在载荷
// 值槽里，容器的元素留在容器指向的存储里，不混进接口自身；标准库交出的带方法接口值是池接口事实 {接口类型, 池}。函数值槽装的是
// 可能执行的函数（callable）。
//
// 值槽、事实与约束都取自有限集合：静态根是可达实例的环境与其语法节点、变量、端口序号、标准库池里的类型的有限组合；事实只是值槽
// 编号、装箱处的类型、池里的接口类型与池编号、可达实例里出现的函数；约束（reaction）挂在值槽上，按可比较的值判重。求解是单调的
// 工作表：每对（约束, 事实）恰好执行一次，没有任何值槽、事实或约束被删除，所以必然在有限步内到达不动点，结果与 map 遍历次序无关。

// rootKind 区分静态根的种类；n 是端口、结果、迭代变量或途经步骤的序号。
type rootKind uint8

const (
	varRoot       rootKind = iota // 变量：本模块包级变量在它 var 单元的唯一实例环境，标准库包级变量没有环境，其余在所属函数实例
	exprRoot                      // 表达式的值：经引用读出的值、内建调用的结果与其余右值（其余调用的结果在出参端口）
	loadRoot                      // 字段选择途经指针时第 n 步读出的指针值
	elemsRoot                     // 逻辑值（x 的第 n 个结果，n < 0 时是 x 自己）指向的元素读出的值
	inRoot                        // 调用的第 n 个入参端口
	outRoot                       // 调用的第 n 个出参端口
	packRoot                      // 可变参数打包的元素存储
	allocRoot                     // 分配点：内建调用（n=0），复合字面量省略写法的被指向值（n=0）与切片、map 的存储（n=1）
	rangeRoot                     // range 表达式第 n 个迭代变量的来源
	yieldRoot                     // range 迭代函数时交给它的 yield
	viewRoot                      // 切片转数组指针时，去向值槽 n 指向的数组视图
	poolRoot                      // 标准库调用池 n 里第 k 种类型的值
	poolAllocRoot                 // 标准库调用池 n 为第 k 种类型新分配的存储
)

type root struct {
	env  *env
	v    *types.Var
	node ast.Node
	kind rootKind
	n, k int
}

// 子槽的步骤：非负数是结构体字段下标。
const (
	elemStep  = -1 // 数组元素
	keyStep   = -2 // map 存储的键
	valueStep = -3 // map 存储的值
)

// cell 是一个值槽：typ 是它装的值的类型；facts 是它装着的事实，reacts 是挂在它上面的约束。
type cell struct {
	typ    types.Type
	facts  []int
	reacts []reaction
}

// fact 是值槽里的一个事实：引用类型的值槽里 at 是目标值槽；接口值槽里 typ 是动态类型、at 是载荷值槽，typ 本身是接口时是池接口
// 事实（at 是交出它的标准库池，动态类型在标准库内部）；函数值槽里 fn 是可能执行的函数。一个值槽只装它的类型对应的那一种事实。
type fact struct {
	at  int
	typ types.Type
	fn  callable
}

// reaction 是挂在值槽上的约束：值槽每得到一个事实就执行一次 on。实现都是可比较的值，同一值槽上相同的约束只挂一次。
type reaction interface{ on(f *flow, x fact) }

type job struct {
	r  reaction
	id int
}

// pathStep 是按值子路径的一步：在路径 parent 之后走 step；路径 0 是空路径。
type pathStep struct{ parent, step int }

type cellFact struct{ cell, id int }

type cellReaction struct {
	c int
	r reaction
}

// flow 是一个目标平台层 2 的值流向现场：随层 2 可达实例逐个加入而增量求解。
type flow struct {
	ps   *pass
	mark func(*instance)

	cells  []cell
	roots  map[root]int
	kids   map[[2]int]int
	paths  []pathStep
	pathOf map[pathStep]int
	facts  []fact
	factID map[fact]int
	has    map[cellFact]bool
	hooked map[cellReaction]bool
	jobs   []job

	invs       []invocation
	invOf      map[invKey]int
	deliveries []delivery
	deliveryOf map[deliveryKey]int
	pools      []*pool
	poolOf     map[poolKey]int
	allocator  map[int]int // 池分配的存储 → 分配它的池
	selections map[methodKey]selection
	dispatched map[methodKey]*instance
}

func newFlow(ps *pass, mark func(*instance)) *flow {
	return &flow{ps: ps, mark: mark, roots: map[root]int{}, kids: map[[2]int]int{}, paths: []pathStep{{}},
		pathOf: map[pathStep]int{}, factID: map[fact]int{}, has: map[cellFact]bool{}, hooked: map[cellReaction]bool{}, invOf: map[invKey]int{},
		deliveryOf: map[deliveryKey]int{}, poolOf: map[poolKey]int{}, allocator: map[int]int{},
		selections: map[methodKey]selection{}, dispatched: map[methodKey]*instance{}}
}

// cellOf 是静态根 r 的值槽，fresh 表示这次新建（类型为 t，无类型常量取默认类型）：新建者负责登记它的来源。
func (f *flow) cellOf(r root, t types.Type) (c int, fresh bool) {
	if c, ok := f.roots[r]; ok {
		return c, false
	}
	c = f.newCell(types.Default(t))
	f.roots[r] = c
	return c, true
}

func (f *flow) newCell(t types.Type) int {
	f.cells = append(f.cells, cell{typ: t})
	return len(f.cells) - 1
}

// child 是值槽 c 沿一步按值子路径走到的子槽，字段与元素的类型经 ps.under 取保真的底层。
func (f *flow) child(c, step int) int {
	k := [2]int{c, step}
	if id, ok := f.kids[k]; ok {
		return id
	}
	var t types.Type
	switch u := f.ps.under(f.cells[c].typ).(type) {
	case *types.Struct:
		t = u.Field(step).Type()
	case *types.Array:
		t = u.Elem()
	case *types.Map:
		t = u.Elem()
		if step == keyStep {
			t = u.Key()
		}
	}
	id := f.newCell(t)
	f.kids[k] = id
	return id
}

func (f *flow) extend(p, step int) int {
	s := pathStep{p, step}
	if id, ok := f.pathOf[s]; ok {
		return id
	}
	f.paths = append(f.paths, s)
	f.pathOf[s] = len(f.paths) - 1
	return len(f.paths) - 1
}

// follow 是值槽 c 沿路径 p 走到的子槽。
func (f *flow) follow(c, p int) int {
	if p == 0 {
		return c
	}
	s := f.paths[p]
	return f.child(f.follow(c, s.parent), s.step)
}

// referent 是类型为 t 的引用值指向的值槽的类型：指针指向被指向的值，切片与通道指向元素，map 指向它的存储（子槽是键与值）。
func (f *flow) referent(t types.Type) types.Type {
	switch u := f.ps.under(t).(type) {
	case *types.Pointer:
		return u.Elem()
	case *types.Slice:
		return u.Elem()
	case *types.Chan:
		return u.Elem()
	}
	return t
}

// add 把事实 x 放进值槽 c，挂在 c 上的每个约束随后各执行一次。
func (f *flow) add(c int, x fact) {
	// 同一事实穿过多个值槽时，只在本次分析里保存一份完整的类型与调用目标。
	id, ok := f.factID[x]
	if !ok {
		id = len(f.facts)
		f.facts = append(f.facts, x)
		f.factID[x] = id
	}
	k := cellFact{c, id}
	if f.has[k] {
		return
	}
	f.has[k] = true
	f.cells[c].facts = append(f.cells[c].facts, id)
	for _, r := range f.cells[c].reacts {
		f.jobs = append(f.jobs, job{r, id})
	}
}

// react 把约束 r 挂到值槽 c 上，c 已有的每个事实随后各执行一次。
func (f *flow) react(c int, r reaction) {
	k := cellReaction{c, r}
	if f.hooked[k] {
		return
	}
	f.hooked[k] = true
	f.cells[c].reacts = append(f.cells[c].reacts, r)
	for _, id := range f.cells[c].facts {
		f.jobs = append(f.jobs, job{r, id})
	}
}

func (f *flow) drain() {
	for i := 0; i < len(f.jobs); i++ {
		j := f.jobs[i]
		j.r.on(f, f.facts[j.id])
	}
	f.jobs = f.jobs[:0]
}

// cellKind 是值槽的种类：按底层类型区分值槽装的事实与展开方式。
type cellKind uint8

const (
	plainKind cellKind = iota
	structKind
	arrayKind
	pointerKind
	sliceKind
	mapKind
	chanKind
	funcKind
	ifaceKind
)

func (f *flow) kindOf(t types.Type) cellKind {
	switch f.ps.under(t).(type) {
	case *types.Struct:
		return structKind
	case *types.Array:
		return arrayKind
	case *types.Pointer:
		return pointerKind
	case *types.Slice:
		return sliceKind
	case *types.Map:
		return mapKind
	case *types.Chan:
		return chanKind
	case *types.Signature:
		return funcKind
	case *types.Interface:
		return ifaceKind
	}
	return plainKind
}

// copyValue 让值槽 s 的值按值承接进值槽 d：结构体逐字段、数组按元素递归承接；引用与函数复制事实；具体值进接口时装箱——载荷就是
// s，并分派接口的全部方法；切片转数组按元素承接，切片转数组指针指向与切片元素互通的数组视图；字符串与字节、码点切片的转换不承接
// 结构。
func (f *flow) copyValue(s, d int) {
	ts, td := f.cells[s].typ, f.cells[d].typ
	switch dk, sk := f.kindOf(td), f.kindOf(ts); {
	case dk == ifaceKind && sk != ifaceKind:
		f.add(d, fact{at: s, typ: ts})
		f.dispatchAll(ts, td.Underlying().(*types.Interface))
	case dk == structKind:
		for i := range f.ps.under(td).(*types.Struct).NumFields() {
			f.copyValue(f.child(s, i), f.child(d, i))
		}
	case dk == arrayKind && sk == sliceKind:
		f.react(s, loadThrough{to: f.child(d, elemStep)})
	case dk == arrayKind:
		f.copyValue(f.child(s, elemStep), f.child(d, elemStep))
	case dk == pointerKind && sk == sliceKind:
		v, _ := f.cellOf(root{kind: viewRoot, n: d}, f.referent(td))
		f.add(d, fact{at: v})
		f.react(s, alias{f.child(v, elemStep)})
	case dk == sk && dk != plainKind:
		f.react(s, copyTo{d})
	}
}

// loc 是一个值所在的位置：via < 0 时是静态值槽 at；否则是值槽 via 的每个目标沿路径 path 走到的值槽。
type loc struct{ via, at, path int }

func static(c int) loc { return loc{via: -1, at: c} }

func deref(c int) loc { return loc{via: c} }

func (f *flow) step(l loc, s int) loc {
	if l.via < 0 {
		return static(f.child(l.at, s))
	}
	return loc{via: l.via, path: f.extend(l.path, s)}
}

// assign 让值槽 s 的值承接进位置 l；s < 0 表示没有值（无类型 nil），什么也不承接。
func (f *flow) assign(s int, l loc) {
	if s < 0 {
		return
	}
	if l.via < 0 {
		f.copyValue(s, l.at)
		return
	}
	f.react(l.via, storeThrough{l.path, s})
}

// load 让位置 l 的值承接进值槽 to。
func (f *flow) load(l loc, to int) {
	if l.via < 0 {
		f.copyValue(l.at, to)
		return
	}
	f.react(l.via, loadThrough{l.path, to})
}

// addrOf 让值槽 to 指向位置 l。
func (f *flow) addrOf(l loc, to int) {
	if l.via < 0 {
		f.add(to, fact{at: l.at})
		return
	}
	f.react(l.via, addrThrough{l.path, to})
}

// materialize 是位置 l 的值所在的值槽：静态位置就是它自己；经引用的位置读进静态根 r（类型 t）的值槽。
func (f *flow) materialize(l loc, r root, t types.Type) int {
	if l.via < 0 {
		return l.at
	}
	c, fresh := f.cellOf(r, t)
	if fresh {
		f.load(l, c)
	}
	return c
}

type copyTo struct{ to int }

func (r copyTo) on(f *flow, x fact) { f.add(r.to, x) }

type loadThrough struct{ path, to int }

func (r loadThrough) on(f *flow, x fact) { f.copyValue(f.follow(x.at, r.path), r.to) }

type storeThrough struct{ path, from int }

func (r storeThrough) on(f *flow, x fact) { f.copyValue(r.from, f.follow(x.at, r.path)) }

type addrThrough struct{ path, to int }

func (r addrThrough) on(f *flow, x fact) { f.add(r.to, fact{at: f.follow(x.at, r.path)}) }

// alias：切片的每个元素存储与数组视图的元素 elem 互通（经任一端写入的值都能从另一端读出）。
type alias struct{ elem int }

func (r alias) on(f *flow, x fact) {
	f.copyValue(x.at, r.elem)
	f.copyValue(r.elem, x.at)
}
