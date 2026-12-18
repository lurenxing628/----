package main

import (
	"fmt"
	"go/ast"
	"go/token"
	"go/types"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestCleanFixturePassesEveryStaticRule(t *testing.T) {
	dir := writeModule(t, cleanFixture, nil)
	ds, static := staticDiags(t, dir)
	if len(ds) != 0 {
		t.Fatalf("干净夹具不应有报错：\n%v", ds)
	}
	// 规则确实看到了代码：函数全部可达、字段全部被读，集合非空才说明不是空跑。
	if len(static.facts.funcs) != 4 || len(static.facts.reached) != 4 {
		t.Fatalf("函数事实 %d 个、可达 %d 个，期望 4/4", len(static.facts.funcs), len(static.facts.reached))
	}
	if len(static.facts.fields) != 6 || len(static.facts.readFields) < 6 {
		t.Fatalf("字段事实 %d 个、读取 %d 个", len(static.facts.fields), len(static.facts.readFields))
	}
}

// staticCases 每组在干净夹具上覆盖或追加文件，注释里的 `want <规则号>` 标出必须恰好报出的位置。
var staticCases = []struct {
	name  string
	patch map[string]string
}{
	{"运行时包的导入分层、反射版 binary 与 recover、内部类型转接口", map[string]string{
		"cmd/aps-solver/main.go": `package main

import (
	"encoding/binary"
	"fmt" // want T1
	"io"
	"os"
	"reflect" // want T1

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

var sink any

func main() {
	defer func() { _ = recover() }() // want T1
	b, _ := io.ReadAll(os.Stdin)
	var n uint32
	_ = binary.Read(os.Stdin, binary.LittleEndian, &n) // want T1
	req := wire.Decode(b)
	sink = req // want T2
	total, ok := project.Total(req)
	fmt.Println(total, ok, reflect.TypeOf(n), sink)
}
`,
	}},
	{"核心包的浮点、time 与 map 遍历", map[string]string{
		"internal/project/float.go": `package project

import "time" // want T1

var tick = time.Second

var scale = 1.5 // want T1

func scaled(x int64) int64 { // want T3
	return int64(float64(x)*scale) + int64(tick) // want T1
}

func keys(m map[int64]int64) int64 { // want T3
	var s int64
	for k := range m { // want T1
		s += k
	}
	return s
}
`,
	}},
	{"核心包声明接口与内部类型转接口；类型集约束放行", map[string]string{
		"internal/project/iface.go": `package project

import "aps/solver_go/internal/wire"

type shape interface { // want T2
	area() int64
}

type number interface {
	~int64 | ~uint32
}

func sum[T number](xs []T) T { // want T3
	var s T
	for _, x := range xs {
		s += x
	}
	return s
}

func describe(r wire.Row) any { // want T3
	return r // want T2
}
`,
	}},
	{"不可达函数、只被测试调用的函数、从不调用的回调、签名含 error", map[string]string{
		"internal/project/dead.go": `package project

type hooks struct {
	onDone func(int64) // want T3 T4
	keep   int64
}

func Tally(xs []int64, report func(int64)) int64 { // want T3
	h := hooks{onDone: report, keep: 1}
	var s int64
	for _, x := range xs {
		s += x * h.keep
	}
	return s
}

func Relay(xs []int64, cb func(int64)) int64 { // want T3
	return Tally(xs, cb)
}

func Apply(xs []int64, each func(int64)) {
	for _, x := range xs {
		each(x)
	}
}

func Validate(x int64) error { // want T3
	if x < 0 {
		return nil
	}
	return nil
}

func onlyTests() int64 { return 7 } // want T3
`,
		"internal/project/dead_test.go": `package project

import "testing"

func TestOnlyTests(t *testing.T) {
	if onlyTests() != 7 {
		t.Fatal("onlyTests")
	}
}
`,
		"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	project.Apply([]int64{total}, func(int64) {})
	if !ok || project.Relay([]int64{total}, func(int64) {}) < 0 || project.Validate(total) != nil {
		os.Exit(1)
	}
}
`,
	}},
	{"指针字段（被读取）、僵尸字段（只写）、赋给 _ 不算读取、静默 default、恒定字面量实参", map[string]string{
		"internal/project/state.go": `package project

import "aps/solver_go/internal/wire"

type cursor struct {
	next *cursor // want T4
	pos  int64
	seen int64 // want T4
}

func Step(m wire.Mode, n int64) int64 {
	c := cursor{pos: n}
	c.seen = n
	c.seen++
	_ = c.seen
	if c.next != nil {
		return c.next.pos
	}
	switch m { // want T5
	case wire.ModeA:
		return Scale(c.pos, 3)
	default: // want T4
		return 0
	}
}

func Scale(
	x int64,
	factor int64, // want T4
) int64 {
	return x * factor
}

func Reject(m wire.Mode) bool {
	switch m {
	case wire.ModeA, wire.ModeB:
		return true
	default:
		return false
	}
}
`,
		"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	req := wire.Decode(b)
	total, ok := project.Total(req)
	if !ok || project.Step(req.Mode, total) != project.Scale(total, 3) || !project.Reject(req.Mode) {
		os.Exit(1)
	}
}
`,
	}},
	{"类型参数约束含 map 的遍历、别名与定义类型形式的接口声明", map[string]string{
		"internal/project/generic.go": `package project

type anything = any // want T2

type opaque any // want T2

type stringer = interface{ String() string } // want T2

type numeric = interface{ ~int64 | ~uint32 }

type table interface {
	~map[int64]int64
}

func total[M map[int64]int64](m M) int64 { // want T3
	var s int64
	for _, v := range m { // want T1
		s += v
	}
	return s
}

func count[M interface{ table }](m M) int64 { // want T3
	var n int64
	for range m { // want T1
		n++
	}
	return n
}

func widen[N numeric](xs []N) N { // want T3
	var s N
	for _, x := range xs {
		s += x
	}
	return s
}
`,
	}},
	{"range 赋给既有接口变量（含类型参数）、多返回值实参传给可变参数", map[string]string{
		"internal/project/convert.go": `package project

import "aps/solver_go/internal/wire"

func pairOf(rows []wire.Row) (int, wire.Row) { // want T3
	return len(rows), rows[0]
}

func collect(head int, xs ...any) int { // want T3
	return head + len(xs)
}

func leak(rows []wire.Row) int { // want T3
	var last any
	for _, last = range rows { // want T2
	}
	n := collect(pairOf(rows)) // want T2
	return collect(n, last)
}

func leakGeneric[Rows ~[]wire.Row](rows Rows) int { // want T3
	var last any
	for _, last = range rows { // want T2
	}
	return collect(0, last)
}
`,
	}},
	{"range 键值位置上的字段只算写入", map[string]string{
		"internal/project/tally.go": `package project

type tally struct {
	last  int64 // want T4
	count int64
}

func Count(xs []int64) int64 {
	var t tally
	for _, t.last = range xs {
		t.count++
	}
	return t.count
}
`,
		"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	if !ok || project.Count([]int64{total}) < 0 {
		os.Exit(1)
	}
}
`,
	}},
	{"不变量注释只认同包 *_test.go 中符合 go test 签名规则的测试与模糊测试入口", map[string]string{
		"internal/project/entries.go": `package project

// 不变量：TestMain 不是测试 [TestMain]。 want C3
var entryMain = 0

// 不变量：无参函数不是测试 [TestHelper]。 want C3
var entryHelper = entryMain

// 不变量：前缀后紧跟小写字母不是测试 [Testlower]。 want C3
var entryLower = entryHelper

// 不变量：方法不是测试 [TestOnFixture]。 want C3
var entryMethod = entryLower

// 不变量：真实入口照常放行 [TestEntry]、[FuzzEntry]、[TestTotalCases]。
var entryReal = entryMethod
`,
		"internal/project/entries_test.go": `package project

import (
	"os"
	"testing"
)

type fixture struct{}

func TestMain(m *testing.M) { os.Exit(m.Run()) }

func TestHelper() {}

func Testlower(t *testing.T) { t.Log("lower") }

func (fixture) TestOnFixture(t *testing.T) { t.Log("method") }

func TestEntry(t *testing.T) { t.Log("entry") }

func FuzzEntry(f *testing.F) { f.Add(int64(1)) }
`,
	}},
	{"枚举 switch 按值穷举声明包常量、case 只许常量、default 不豁免、只约束 internal", enumSwitchPatch},
	{"函数内局部枚举同样穷举；开放索引只按包级类型身份豁免", localEnumPatch},
	{"wire 资源字段只许登记 wireResources 的 internal 包直接读写", wireResourcePatch},
	{"wire 资源字段经镜像结构、指针与匿名 struct 转换承接也报；透传 wire 类型与不含资源字段的结构放行", wireConversionPatch},
	{"wire 资源字段经类型参数的镜像转换与字面量承接也报（含未调用的泛型）；同一类型参数、交集排除与不含资源字段的放行", wireGenericPatch},
	{"提升泛型方法、方法表达式、指针别名接收者与空白名泛型方法：嵌入字段经调用读取，丢给 _ 的方法值与实例化不算读取", genericMethodPatch},
	{"泛型返回接口时按实例分派：经嵌入提升的方法可达、嵌入字段算读取，接口外的方法不可达", genericDispatchPatch},
	{"泛型转调与约束核心类型的下标、解引用按实例还原 wire 资源字段；同布局本包与 wire 匿名 struct 先传本包不串线", genericWireFlowPatch("keep(local) + keep(l.Row) + pass(local) + pass(l.Row)")},
	{"同布局本包与 wire 匿名 struct 先传 wire 不串线", genericWireFlowPatch("keep(l.Row) + keep(local) + pass(l.Row) + pass(local)")},
	{"泛型实例把含内部类型的值转接口报 T2，[]int 实例不报", genericConversionPatch},
	{"泛型实例的指针字段（含经别名链实例化）报 T4、切片字段不报；实例化为函数的字段未调用报 T3、调用了不报", genericInstanceFieldPatch},
	{"纯约束接口与简写约束里写的 struct 字段不登记 T2、T3、T4", constraintShapePatch},
	{"注释纪律与未登记目录", map[string]string{
		"internal/project/notes.go": `package project

// TODO 以后补 want C1
// 这里先兜底一下 want C2
// 不变量: 总时长非负，见 [TestMissing]。 want C3
// Invariant: 同时引用存在的测试 [TestTotalCases]。
var notes = 0

// 不变量：这段没有引用任何测试 want C3
var more = notes
`,
		"internal/extra/extra.go": `package extra // want T1

func Hidden() {} // want T3
`,
	}},
}

// enumSwitchPatch：同值别名按值覆盖，其他包声明的同类型常量不计入，非常量 case 不算覆盖，非静默 default 也要穷举；
// 具名字符串与结构体标签不是整数枚举，cmd/aps-solver 不受约束。
var enumSwitchPatch = map[string]string{
	"internal/project/phase.go": `package project

import "aps/solver_go/internal/wire"

type phase uint8

const (
	phaseIdle phase = iota
	phaseRun
	phaseStop
	phaseHalt = phaseStop
)

const extraMode wire.Mode = 7

type label string

const (
	labelA label = "a"
	labelB label = "b"
)

// Classify 按模式与阶段累计分值。
func Classify(m wire.Mode, n int64) int64 {
	p := phase(n)
	l := labelA
	if n > 0 {
		l = labelB
	}
	var s int64
	switch l {
	case labelA:
		s += 8
	}
	switch (span{lo: n}) {
	case span{}:
		s += 9
	}
	switch p { // want T5
	case phaseIdle:
		s++
	}
	switch p {
	case phaseIdle, phaseRun:
		s += 2
	case phaseHalt:
		s += 3
	}
	switch m { // want T5
	case wire.ModeA:
		s += 4
	default:
		return -1
	}
	switch m {
	case 0, wire.Mode(1):
		s += 5
	}
	switch wire.Mode(n) { // want T5
	case wire.ModeA:
		s += 6
	case m: // want T5
		s += 7
	}
	return s
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	req := wire.Decode(b)
	total, ok := project.Total(req)
	switch req.Mode {
	case wire.ModeA:
		total += project.Classify(req.Mode, total)
	}
	if !ok || total < 0 {
		os.Exit(1)
	}
}
`,
}

// localEnumPatch：函数内局部枚举按声明作用域里的常量穷举、case 只许常量；internal/model.ResourceID 是登记的开放索引，
// 混用哨兵、变量 case 与静默 default 都放行；internal/model 函数内同名局部类型与 internal/eval 的同名包级类型不借用豁免。
var localEnumPatch = map[string]string{
	"internal/project/stage.go": `package project

// Stage 按函数内的阶段累计分值。
func Stage(n int64) int64 {
	type step uint8
	const (
		stepIdle step = iota
		stepRun
		stepStop
	)
	s := step(n)
	var total int64
	switch s { // want T5
	case stepIdle:
		total++
	case step(n + 1): // want T5
		total += 2
	}
	switch s {
	case stepIdle, stepRun, stepStop:
		total += 3
	}
	return total
}
`,
	"internal/model/model.go": `package model

// ResourceID 是本帧目录里的一台机台或一名人员。
type ResourceID uint32

// NoResource 表示没有资源。
const NoResource = ^ResourceID(0)

// Pick 在 r 是 want 时返回 1，是哨兵时返回 2。
func Pick(r, want ResourceID) int64 {
	switch r {
	case NoResource:
		return 2
	case want:
		return 1
	default:
		return 0
	}
}

// Shadow 用函数内同名局部类型分派。
func Shadow(n int64) int64 {
	type ResourceID uint8
	const (
		first  ResourceID = 0
		second ResourceID = 1
	)
	switch ResourceID(n) { // want T5
	case first:
		return 1
	}
	return 0
}
`,
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/model"

type ResourceID uint8

const (
	slotA ResourceID = 0
	slotB ResourceID = 1
)

// Score 汇总资源分派与同名包级类型的分值。
func Score(n int64) int64 {
	var s int64
	switch ResourceID(n) { // want T5
	case slotA:
		s++
	}
	return s + model.Pick(model.ResourceID(n), model.ResourceID(n+1)) + model.Shadow(n)
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	if !ok || project.Stage(total)+eval.Score(total) < 0 {
		os.Exit(1)
	}
}
`,
}

// wireConversionPatch：internal/eval 把 wire 结构体与本包同布局镜像结构双向显式转换、经指针转换、整帧镜像
// （资源字段藏在切片与数组元素的匿名 struct 里）、隐式赋给匿名 struct 变量、传给匿名 struct 形参、作为匿名 struct 返回值，
// 以及切片转数组与数组指针、map 值、通道元素、函数结果里的匿名 struct 承接都报；把 wire 类型原样交给 internal/model 与
// 转换不含资源字段的 wire 结构体放行。
var wireConversionPatch = map[string]string{
	"internal/wire/slot.go": `package wire

type Slot struct {
	StartUs    int64
	MachineIdx uint32
}

type Span struct {
	StartUs int64
	EndUs   int64
}

type Frame struct {
	Slots []Slot
	Spans []Span
	Pins  []struct{ OperatorIdx uint32 }
	Lanes [2]struct{ MachineIdx uint32 }
}

type Taps struct {
	ByPin map[int64]struct{ OperatorIdx uint32 }
	Feed  chan struct{ MachineIdx uint32 }
}

func FirstPin(f Frame) struct{ OperatorIdx uint32 } {
	return f.Pins[0]
}
`,
	"internal/model/model.go": `package model

import "aps/solver_go/internal/wire"

// Resources 累计槽位、人员钉与机台道的资源号。
func Resources(f wire.Frame) int64 {
	var n int64
	for _, s := range f.Slots {
		n += int64(s.MachineIdx)
	}
	for _, p := range f.Pins {
		n += int64(p.OperatorIdx)
	}
	return n + int64(f.Lanes[0].MachineIdx)
}
`,
	"internal/eval/eval.go": `package eval

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

type mirror struct {
	StartUs    int64
	MachineIdx uint32
}

type span struct {
	StartUs int64
	EndUs   int64
}

type frame struct {
	Slots []wire.Slot
	Spans []wire.Span
	Pins  []struct{ OperatorIdx uint32 }
	Lanes [2]struct{ MachineIdx uint32 }
}

// Run 汇总帧里的槽位。
func Run(f wire.Frame, t wire.Taps) int64 {
	total := model.Resources(f) + tap(f, t)
	fr := frame(f) // want T1
	total += int64(len(fr.Slots)+len(fr.Spans)) + int64(fr.Pins[0].OperatorIdx) + int64(fr.Lanes[0].MachineIdx)
	m := mirror(f.Slots[0]) // want T1
	back := wire.Slot(m) // want T1
	p := (*mirror)(&f.Slots[0]) // want T1
	s := span(f.Spans[0])
	var anon struct {
		StartUs    int64
		MachineIdx uint32
	}
	anon = f.Slots[0] // want T1
	total += m.StartUs + int64(m.MachineIdx) + back.StartUs + p.StartUs + int64(p.MachineIdx)
	total += s.EndUs - s.StartUs + f.Spans[0].EndUs - f.Spans[0].StartUs
	total += anon.StartUs + int64(anon.MachineIdx) + sum(f.Slots[0]) // want T1
	r := relay(f.Slots[0])
	return total + r.StartUs + int64(r.MachineIdx)
}

func sum(s struct {
	StartUs    int64
	MachineIdx uint32
}) int64 {
	return s.StartUs + int64(s.MachineIdx)
}

func relay(s wire.Slot) struct {
	StartUs    int64
	MachineIdx uint32
} {
	return s // want T1
}

func tap(f wire.Frame, t wire.Taps) int64 {
	arr := [1]struct{ OperatorIdx uint32 }(f.Pins) // want T1
	ptr := (*[1]struct{ OperatorIdx uint32 })(f.Pins) // want T1
	var byPin map[int64]struct{ OperatorIdx uint32 } = t.ByPin // want T1
	var feed chan struct{ MachineIdx uint32 } = t.Feed // want T1
	var first func(wire.Frame) struct{ OperatorIdx uint32 } = wire.FirstPin // want T1
	return int64(arr[0].OperatorIdx + ptr[0].OperatorIdx + byPin[0].OperatorIdx + (<-feed).MachineIdx + first(f).OperatorIdx)
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	f := wire.Frame{Slots: []wire.Slot{{StartUs: total}}, Spans: []wire.Span{{StartUs: total, EndUs: total}}}
	var t wire.Taps
	taps := t.ByPin[0].OperatorIdx + (<-t.Feed).MachineIdx + wire.FirstPin(f).OperatorIdx
	if !ok || eval.Run(f, t) < int64(taps) {
		os.Exit(1)
	}
}
`,
}

// wireGenericPatch：internal/eval 经类型参数把 wire 结构体与本包镜像互转（双向、经指针类型参数、隐式赋给匿名 struct、
// ~struct 约束与简写约束匹配到 wire 具名类型、带方法的约束由本包镜像或派生自 wire 并附加方法的 D 满足、泛型类型的方法与
// Go 1.27 泛型方法）、以类型参数字面量写 wire 资源字段（含省略写法 []*T{{...}} 与 map[int]*T{0: {...}}、Go 1.27 经嵌入提升的键）、
// 经 ~func（含可变参数与多返回值实参）、~chan、~map、泛型 yield 的迭代函数承接 wire 匿名 struct，都报；未调用的泛型声明同样报，
// 跨类型参数关联的约束经结构合一绑定到 wire 类型（dep）也报。同一类型参数自赋值、
// 交集把 wire 项排除、转换不含资源字段的 wire 结构体、关联约束经 types.Instantiate 校验后排除 wire 绑定（neg 的类型集、neg2 的
// 方法集、clash 的跨字段矛盾）放行；约束没有类型项的辅助类型参数（any、comparable、只有方法）从 int 与具名类型里补齐实参；
// 只有真实实例才带来的 wire 匿名 struct 实参（pinOf(h.Pin)）照报；类型参数约束里写的 struct 字段不登记 T4，泛型 struct 自身的僵尸字段照报。约束触及资源字段
// 形状、模块里却没有类型实参能通过校验的泛型声明报 T1 处方式诊断，不触及的放行。多返回值在同一位置承接的不同结果分别成条，
// 同一对两端类型的多次承接合并成一条、字段名去重。
var wireGenericPatch = map[string]string{
	"internal/wire/slot.go": `package wire

type Slot struct {
	StartUs    int64
	MachineIdx uint32
}

type Span struct {
	StartUs int64
	EndUs   int64
}

type Holder struct {
	Pin struct{ OperatorIdx uint32 }
}

func (h Holder) Pins() (struct{ OperatorIdx uint32 }, struct{ OperatorIdx uint32 }) {
	return h.Pin, h.Pin
}

type Pair struct {
	MachineIdx  uint32
	WorkTypeIdx uint32
}

type Window struct {
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}
`,
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

type mirror struct {
	StartUs    int64
	MachineIdx uint32
}

func (m mirror) Key() int64 { return m.StartUs }

type span struct {
	StartUs int64
	EndUs   int64
}

type holder struct {
	Pin struct{ OperatorIdx uint32 }
}

type pin struct{ OperatorIdx uint32 }

type pair[I any] struct {
	MachineIdx  I
	WorkTypeIdx I
}

type window[I any] struct {
	MachineIdx I
	StartUs    I
	EndUs      I
}

type idx uint32

func (i idx) Key() int64 { return int64(i) }

type D wire.Slot

func (d D) Key() int64 { return d.StartUs }

type slotShape interface {
	~struct {
		StartUs    int64
		MachineIdx uint32
	}
}

type keyedShape interface {
	slotShape
	Key() int64
}

type resettable interface {
	slotShape
	Reset()
}

type spanResettable interface {
	~struct {
		StartUs int64
		EndUs   int64
	}
	Reset()
}

type onlyMirror interface {
	wire.Slot | mirror
	mirror | span
}

type Box[T any] struct {
	wire.Slot
	Extra T
	spare T // want T4
}

type keeper[T slotShape] struct {
	v T
}

type stash[T resettable] struct { // want T1
	v T // want T4
}

// Run 汇总槽位、时段与人员钉。
func Run(s wire.Slot, sp wire.Span, h wire.Holder, n uint32) int64 {
	m := toMirror(s)
	back := fromMirror[wire.Slot](m)
	total := m.StartUs + int64(m.MachineIdx) + int64(len([]wire.Slot{back}))
	total += build[mirror](n).StartUs + buildAt[mirror](n).StartUs + viaTilde(s).StartUs + viaKeyed(m).StartUs
	total += viaPointer(&s).StartUs + anon(s).StartUs + int64(anon(m).MachineIdx) + same(s).StartUs + narrowed(m).StartUs
	sp2 := spanOf(sp)
	var seed holder
	seed.Pin.OperatorIdx = n
	hd := fill[holder](seed)
	var a struct {
		StartUs    int64
		MachineIdx uint32
	}
	var b struct {
		Pin struct{ OperatorIdx uint32 }
	}
	var c struct {
		StartUs    int64
		MachineIdx uint32
	}
	a, b, c = parts(s) // want T1
	total += a.StartUs + int64(a.MachineIdx) + int64(b.Pin.OperatorIdx) + c.StartUs + int64(c.MachineIdx)
	total += sp2.EndUs - sp2.StartUs + int64(hd.Pin.OperatorIdx)
	total += calls(func(p pin) int64 { return int64(p.OperatorIdx) }, func(ps ...pin) int64 { return int64(len(ps)) }, h)
	ch := make(chan pin, 1)
	sendPin(ch, h)
	total += int64((<-ch).OperatorIdx) + countPin(map[pin]int64{}, h) + ptrs[mirror](n)
	total += lastOf(func(yield func(wire.Slot) bool) { yield(s) }) + boxed(n) + viaShort(s).StartUs + viaDerived(D(s)).StartUs
	total += keeper[mirror]{v: m}.mirrored().StartUs + keeper[mirror]{v: m}.as(s).StartUs + pinOf(h.Pin)
	pr := pair[uint32]{MachineIdx: n, WorkTypeIdx: n}
	wd := window[int64]{MachineIdx: 1, StartUs: 2, EndUs: 3}
	return total + int64(pr.MachineIdx+pr.WorkTypeIdx) + wd.MachineIdx + wd.StartUs + wd.EndUs + idx(n).Key()
}

func toMirror[T wire.Slot | mirror](v T) mirror {
	return mirror(v) // want T1
}

func fromMirror[T wire.Slot | mirror](m mirror) T {
	return T(m) // want T1
}

func build[T mirror | wire.Slot](n uint32) T {
	return T{MachineIdx: n} // want T1
}

func buildAt[T mirror | wire.Slot](n uint32) T {
	return T{0, n} // want T1
}

func viaTilde[T slotShape](v T) mirror {
	return mirror(v) // want T1
}

func viaKeyed[T keyedShape](v T) wire.Slot {
	return wire.Slot(v) // want T1
}

func viaDerived[T keyedShape](v T) mirror {
	return mirror(v) // want T1
}

func viaShort[T ~struct {
	StartUs    int64
	MachineIdx uint32
}](v T) mirror {
	return mirror(v) // want T1
}

func viaPointer[P *wire.Slot | *mirror](p P) *mirror {
	return (*mirror)(p) // want T1
}

func anon[T wire.Slot | mirror](v T) struct {
	StartUs    int64
	MachineIdx uint32
} {
	return v // want T1
}

func fill[T wire.Holder | holder](h holder) T {
	return T{Pin: h.Pin} // want T1
}

func unused[T wire.Slot | mirror](v T) mirror { // want T3
	return mirror(v) // want T1
}

func same[T wire.Slot | mirror](v T) T {
	var w T = v
	return w
}

func narrowed[T onlyMirror](v T) mirror {
	return mirror(v)
}

func spanOf[T wire.Span | span](v T) span {
	return span(v)
}

func parts(s wire.Slot) (wire.Slot, wire.Holder, wire.Slot) {
	return s, wire.Holder{}, s
}

func calls[F ~func(pin) int64, G ~func(...pin) int64](f F, g G, h wire.Holder) int64 {
	n := f(h.Pin) // want T1
	return n + g(h.Pins()) // want T1
}

func sendPin[C ~chan pin](c C, h wire.Holder) {
	c <- h.Pin // want T1
}

func countPin[M ~map[pin]int64](m M, h wire.Holder) int64 {
	return m[h.Pin] // want T1
}

func ptrs[T wire.Slot | mirror](n uint32) int64 {
	list := []*T{{MachineIdx: n}} // want T1
	byKey := map[int]*T{0: {MachineIdx: n}} // want T1
	return int64(len(list) + len(byKey))
}

func lastOf[Y ~func(wire.Slot) bool](seq func(Y)) int64 {
	var last struct {
		StartUs    int64
		MachineIdx uint32
	}
	for last = range seq { // want T1
	}
	return last.StartUs + int64(last.MachineIdx)
}

func boxed(n uint32) int64 {
	b := Box[int64]{MachineIdx: n, Extra: 1} // want T1
	return b.StartUs + b.Extra
}

func (k keeper[T]) mirrored() mirror {
	return mirror(k.v) // want T1
}

func (k keeper[T]) as[U slotShape](u U) mirror {
	return mirror(u) // want T1
}

func dep[I ~uint32, T ~struct { // want T3
	MachineIdx  I
	WorkTypeIdx I
}](v T) pair[I] {
	return pair[I](v) // want T1
}

func neg[I ~uint16, T ~struct { // want T3
	MachineIdx  I
	WorkTypeIdx I
}](v T) pair[I] {
	return pair[I](v)
}

func neg2[I interface { // want T3
	~uint32
	Key() int64
}, T ~struct {
	MachineIdx  I
	WorkTypeIdx I
}](v T) pair[I] {
	return pair[I](v)
}

func clash[I ~uint32 | ~int64, T ~struct { // want T3
	MachineIdx I
	StartUs    I
	EndUs      I
}](v T) window[I] {
	return window[I](v)
}

func keyedBy[K interface{ Key() int64 }, C comparable, T slotShape](k K, c C, v T) mirror { // want T3
	return mirror(v) // want T1
}

func pinOf[E ~struct{ OperatorIdx uint32 }](e E) int64 {
	return int64(pin(e).OperatorIdx) // want T1
}

func viaAbstract[T resettable](v T) int64 { // want T1 T3
	return mirror(v).StartUs
}

func spanAbstract[T spanResettable](v T) int64 { // want T3
	return span(v).EndUs
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	s := wire.Slot{StartUs: total, MachineIdx: uint32(total)}
	sp := wire.Span{StartUs: total, EndUs: total}
	var h wire.Holder
	h.Pin.OperatorIdx = uint32(total)
	p1, p2 := h.Pins()
	pr := wire.Pair{MachineIdx: 1, WorkTypeIdx: 2}
	wd := wire.Window{MachineIdx: 1, StartUs: 2, EndUs: 3}
	sum := s.StartUs + int64(s.MachineIdx) + sp.EndUs - sp.StartUs + int64(h.Pin.OperatorIdx+p1.OperatorIdx+p2.OperatorIdx)
	sum += int64(pr.MachineIdx+pr.WorkTypeIdx+wd.MachineIdx) + wd.StartUs + wd.EndUs
	if !ok || eval.Run(s, sp, h, uint32(total)) < sum {
		os.Exit(1)
	}
}
`,
}

// wireResourcePatch：未登记 wireResources 的 internal/eval 经指针、嵌入提升、写入、带键与按位置的复合字面量碰 wire 资源字段
// 都报；本包同名字段与 wire 非资源字段放行；登记了的 internal/project 与非 internal 的 cmd/aps-solver 不受约束。
var wireResourcePatch = map[string]string{
	"internal/wire/slot.go": `package wire

type Slot struct {
	StartUs     int64
	MachineIdx  uint32
	HasOperator bool
}

type Frame struct {
	QualQueries      []Slot
	Downtimes        []Slot
	RcAuthorizations []Slot
	SkillsDeclared   bool
	Slots            []Slot
}
`,
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

type local struct {
	MachineIdx uint32
}

type wrapped struct {
	wire.Slot
}

// Run 汇总帧里的槽位。
func Run(f *wire.Frame, n int64) int64 {
	total := n + int64(len(f.QualQueries)) // want T1
	total += int64(len(f.Downtimes)) // want T1
	total += int64(len(f.RcAuthorizations)) // want T1
	if f.SkillsDeclared { // want T1
		total++
	}
	for i := range f.Slots {
		s := &f.Slots[i]
		total += s.StartUs + int64(s.MachineIdx) // want T1
		s.HasOperator = total > 0 // want T1
	}
	w := wrapped{Slot: f.Slots[0]}
	l := local{MachineIdx: uint32(total)}
	keyed := wire.Slot{StartUs: total, MachineIdx: l.MachineIdx} // want T1
	positional := wire.Slot{total, l.MachineIdx, false} // want T1
	return total + int64(w.MachineIdx) + keyed.StartUs + positional.StartUs // want T1
}
`,
	"internal/project/slots.go": `package project

import "aps/solver_go/internal/wire"

// Machines 累计配了人员的槽位机台号。
func Machines(f wire.Frame) int64 {
	var n int64
	for _, s := range f.Slots {
		if s.HasOperator {
			n += int64(s.MachineIdx)
		}
	}
	return n + int64(len(f.QualQueries))
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	f := wire.Frame{Slots: []wire.Slot{{MachineIdx: uint32(total), StartUs: total}}}
	if !ok || eval.Run(&f, total)+project.Machines(f) < int64(f.Slots[0].MachineIdx) {
		os.Exit(1)
	}
}
`,
}

// mainCalling 是调用 expr（结果为 int64）的 aps-solver 入口。
func mainCalling(expr string) string {
	return `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	if !ok || ` + expr + ` < total {
		os.Exit(1)
	}
}
`
}

// genericMethodPatch：泛型外层 frame[int64] 嵌普通 base 与 gbase[*T]、匿名 struct{base} 上调用与方法表达式取 Go 1.27 泛型方法，
// type handle = *buffer 指针别名接收者上的泛型方法、空白名泛型方法，类型实参只取方法声明接收者自身的；经调用读取的嵌入字段放行，
// 只丢给 _ 的方法值、方法表达式与泛型方法实例化（含外层括号）不保活 idle 的嵌入字段；gbase[*int64] 实例的指针字段报 T4。
var genericMethodPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type base struct{ n int64 }

func (b base) Add[U ~int64](u U) int64 { return b.n + int64(u) }

func (b base) Plain() int64 { return b.n }

type gbase[T any] struct {
	v T // want T4
}

func (b gbase[T]) Get[U ~int64](u U) T { return b.v }

func (gbase[T]) _[U any](u U) {}

type frame[T any] struct {
	base
	gbase[*T]
	w T
}

type idle struct {
	base // want T4
	k    int64
}

type buffer struct{ n int64 }

type handle = *buffer

func (h handle) Sum[T ~int64](t T) int64 { return h.n + int64(t) }

// Run 汇总提升方法、方法表达式与指针别名接收者上的泛型方法。
func Run(x int64) int64 {
	f := frame[int64]{w: x}
	add := frame[int64].Add[int64]
	s := struct{ base }{base{n: x}}
	i := idle{k: x}
	_ = i.Add[int64]
	_ = (i.Add[int64])
	_ = i.Plain
	_ = idle.Add[int64]
	n := f.Add[int64](x) + add(f, x) + s.Add[int64](x) + struct{ base }.Add[int64](s, x) + f.w + i.k
	if f.Get[int64](x) == nil {
		n += (&buffer{n: x}).Sum[int64](x)
	}
	return n
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// genericDispatchPatch：as[T] 在返回处把 x[T] 转成接口，按实例 x[int64] 分派：经嵌入提升实现 M 的 base.M 与 V 可达、嵌入字段 base
// 与 V 读取的 v 算读取；接口外的 N 不可达，只写的 w 报 T4。
var genericDispatchPatch = map[string]string{
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

type base struct{ n int64 }

func (b base) M() int64 { return b.n }

type x[T any] struct {
	base
	v T
	w T // want T4
}

func (x x[T]) V() T { return x.v }

func (x[T]) N() int64 { return 1 } // want T3

func as[T any](v T) interface {
	M() int64
	V() T
} {
	return x[T]{v: v, w: v}
}

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	if !ok || as(total).M() < as(total).V() {
		os.Exit(1)
	}
}
`,
}

// genericWireFlowPatch：scan[T] 转调 wrap(s)、约束核心类型 ~[]struct{ MachineIdx uint32 } 的下标读写与 ~*struct{...} 的解引用，
// 在 wire 匿名 struct 实例下还原成 wire 资源字段报 T1；keep 在 wire 实例下把它转成本包匿名 struct 报 T1。calls 按给定先后把同布局的
// 本包与 wire 匿名 struct 传给同一个泛型函数：调用处的形参按各自实参还原，不串线误报。
func genericWireFlowPatch(calls string) map[string]string {
	return map[string]string{
		"internal/wire/lane.go": `package wire

type Lanes struct {
	Rows []struct{ MachineIdx uint32 }
	Row  struct{ MachineIdx uint32 }
}
`,
		"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

func wrap[S ~[]struct{ MachineIdx uint32 }](s S) int64 {
	return int64(s[0].MachineIdx) // want T1
}

func scan[T ~[]struct{ MachineIdx uint32 }](s T) int64 {
	return wrap(s)
}

func write[S ~[]struct{ MachineIdx uint32 }](s S) {
	s[0].MachineIdx = 1 // want T1
}

func deref[P ~*struct{ MachineIdx uint32 }](p P) int64 {
	return int64((*p).MachineIdx) // want T1
}

func keep[T ~struct{ MachineIdx uint32 }](v T) int64 {
	x := struct{ MachineIdx uint32 }(v) // want T1
	return int64(x.MachineIdx)
}

func pass[T any](v T) int64 {
	var w T = v
	_ = w
	return 1
}

// Run 汇总。
func Run(l wire.Lanes) int64 {
	var local struct{ MachineIdx uint32 }
	local.MachineIdx = uint32(scan(l.Rows) + deref(&l.Rows[0]))
	write(l.Rows)
	n := ` + calls + `
	return n + int64(local.MachineIdx)
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(wire.Lanes{})"),
	}
}

// genericConversionPatch：lastOf 的 wire.Row 与 wire.Mode 实例在同一位置把含内部类型的值转成 any，报一条 T2；[]int 实例不报。
var genericConversionPatch = map[string]string{
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

func lastOf[T any, Rows ~[]T](rows Rows) int {
	var last any = rows[len(rows)-1] // want T2
	if last == nil {
		return 0
	}
	return len(rows)
}

// Run 汇总。
func Run(x int64) int64 {
	return int64(lastOf([]int{1})+lastOf([]wire.Row{{Start: x}})+lastOf([]wire.Mode{wire.ModeA})) + x
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// genericInstanceFieldPatch：frame[*int64] 与 frame[*int32] 两个指针实例只报一条 T4，经别名链 B[int] -> A[int] -> box[*int] ->
// deep[*int] 实例化的 deep 报 T4，cell[[]*int64] 的切片字段不报；hook[func() int64] 的 Fn 只与 nil 比较报 T3，call 的 Fn 调用了不报。
var genericInstanceFieldPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type frame[T any] struct {
	v T // want T4
}

type deep[T any] struct {
	v T // want T4
}

type box[T any] = deep[T]

type A[T any] = box[*T]

type B[T any] = A[T]

type cell[T any] struct {
	v T
}

type hook[T any] struct {
	Fn T // want T3
}

type call[T any] struct {
	Fn T
}

// Run 汇总。
func Run(x int64) int64 {
	f := frame[*int64]{v: &x}
	g := frame[*int32]{}
	var b B[int]
	c := cell[[]*int64]{v: []*int64{&x}}
	h := hook[func() int64]{Fn: func() int64 { return x }}
	k := call[func() int64]{Fn: func() int64 { return x }}
	n := *f.v + int64(len(c.v)) + k.Fn()
	if g.v == nil && b.v == nil && h.Fn != nil {
		n++
	}
	return n
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// constraintShapePatch：纯约束接口 fnShape 与简写约束 [T ~struct{ Fn func() int64 }] 里写的字段只描述形状，不报 T2、T3、T4；
// 实例化类型 shaped 自己的指针字段照报 T4。
var constraintShapePatch = map[string]string{
	"internal/eval/eval.go": `package eval

type fnShape interface {
	~struct {
		Fn func() int64
		P  *int
		N  int
	}
}

type shaped struct {
	Fn func() int64
	P  *int // want T4
	N  int
}

type fnOnly struct{ Fn func() int64 }

func call[T fnShape](v T) int64 {
	s := shaped(v)
	return s.Fn() + int64(s.N) + int64(*s.P)
}

func short[T ~struct{ Fn func() int64 }](v T) int64 { return fnOnly(v).Fn() }

// Run 汇总。
func Run(x int64) int64 {
	n := 1
	return call(shaped{Fn: func() int64 { return x }, P: &n}) + short(fnOnly{Fn: func() int64 { return x }})
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

func TestStaticRulesReportExactlyTheMarkedPositions(t *testing.T) {
	for _, tc := range staticCases {
		t.Run(tc.name, func(t *testing.T) {
			want := wantedHits(t, tc.patch)
			if len(want) == 0 {
				t.Fatal("用例没有任何期望标记")
			}
			ds, _ := staticDiags(t, writeModule(t, cleanFixture, tc.patch))
			got := hitSet(ds)
			if strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
				t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
					strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
			}
			for _, d := range ds {
				if d.fact == "" || d.fix == "" || d.forbid == "" {
					t.Fatalf("处方式报错缺字段：%s", d)
				}
			}
		})
	}
}

// 同一转换位置被多组实参实例化成违规（lastOf 的 wire.Row 与 wire.Mode 实例）、同一字段声明有多个指针实例（frame[*int64] 与
// frame[*int32]）时，该位置上同规则的全部报错恰好是每个目标平台一条期望事实（按多重集比较）：报错保留源码写法并注明首个违规的
// 实例，第二个违规实例（wire.Mode、*int32）不得另成一条。
func TestGenericInstancesReportOncePerTarget(t *testing.T) {
	conv := genericConversionPatch["internal/eval/eval.go"]
	field := genericInstanceFieldPatch["internal/eval/eval.go"]
	type siteFact struct {
		rule string
		line int
		fact string
	}
	for _, tc := range []struct {
		patch map[string]string
		sites []siteFact
	}{
		{genericConversionPatch, []siteFact{
			{"T2", lineOf(t, conv, "var last any", 0), "把含内部类型的值 T（实例化为 wire.Row） 转成接口类型 any"},
		}},
		{genericInstanceFieldPatch, []siteFact{
			{"T4", lineOf(t, field, "type frame[T any] struct {", 1), "核心包 struct 字段 v 是指针类型 T（实例化为 *int64）"},
			{"T4", lineOf(t, field, "type deep[T any] struct {", 1), "核心包 struct 字段 v 是指针类型 T（实例化为 *int）"},
		}},
	} {
		_, static := staticDiags(t, writeModule(t, cleanFixture, tc.patch))
		for _, s := range tc.sites {
			got := factsAt(static.diags, s.rule, "internal/eval/eval.go", s.line)
			want := slices.Repeat([]string{s.fact}, len(static.targets))
			if strings.Join(got, "\n") != strings.Join(want, "\n") {
				t.Fatalf("%s internal/eval/eval.go:%d 的报错多重集不符\n期望：\n%s\n实际：\n%s", s.rule, s.line,
					strings.Join(want, "\n"), strings.Join(got, "\n"))
			}
		}
	}
}

// T5 按名列出全部缺失常量（声明作用域内按名字排序；函数内局部类型写出声明位置），T1 写出被碰的 wire 字段名与转换两端类型，
// 人照着报错就知道补哪些 case、改读哪个字段、删哪处转换。每组夹具里该规则的报错事实必须与期望集合完全一致。
func TestEnumAndWireFieldReportsNameWhatToFix(t *testing.T) {
	for _, tc := range []struct {
		patch map[string]string
		rule  string
		facts []string
	}{
		{enumSwitchPatch, "T5", []string{
			"对具名整数枚举 project.phase 的 switch 没有覆盖常量 project.phaseHalt、project.phaseRun、project.phaseStop",
			"对具名整数枚举 wire.Mode 的 switch 没有覆盖常量 wire.ModeB",
			"对具名整数枚举 wire.Mode 的 switch 用非常量表达式作 case",
		}},
		{localEnumPatch, "T5", []string{
			"对具名整数枚举 step（函数内局部类型，声明于 internal/project/stage.go:5:7） 的 switch 没有覆盖常量 stepRun、stepStop",
			"对具名整数枚举 step（函数内局部类型，声明于 internal/project/stage.go:5:7） 的 switch 用非常量表达式作 case",
			"对具名整数枚举 ResourceID（函数内局部类型，声明于 internal/model/model.go:23:7） 的 switch 没有覆盖常量 second",
			"对具名整数枚举 eval.ResourceID 的 switch 没有覆盖常量 eval.slotB",
		}},
		{wireResourcePatch, "T1", []string{
			"internal/eval 直接读写 wire 资源字段 QualQueries",
			"internal/eval 直接读写 wire 资源字段 Downtimes",
			"internal/eval 直接读写 wire 资源字段 RcAuthorizations",
			"internal/eval 直接读写 wire 资源字段 SkillsDeclared",
			"internal/eval 直接读写 wire 资源字段 MachineIdx",
			"internal/eval 直接读写 wire 资源字段 HasOperator",
		}},
		{wireConversionPatch, "T1", []string{
			"internal/eval 把 wire.Slot 转换为 eval.mirror，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 eval.mirror 转换为 wire.Slot，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 *wire.Slot 转换为 *eval.mirror，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 wire.Slot 转换为 struct{StartUs int64; MachineIdx uint32}，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 wire.Frame 转换为 eval.frame，让 wire 资源字段 OperatorIdx、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 []struct{OperatorIdx uint32} 转换为 [1]struct{OperatorIdx uint32}，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 []struct{OperatorIdx uint32} 转换为 *[1]struct{OperatorIdx uint32}，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 map[int64]struct{OperatorIdx uint32} 转换为 map[int64]struct{OperatorIdx uint32}，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 chan struct{MachineIdx uint32} 转换为 chan struct{MachineIdx uint32}，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 func(f wire.Frame) struct{OperatorIdx uint32} 转换为 func(wire.Frame) struct{OperatorIdx uint32}，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
		}},
		{wireGenericPatch, "T1", []string{
			// a, b, c = parts(s)：第 1、3 个结果合并成一条，第 2 个结果单独成条，OperatorIdx 不串到 wire.Slot 名下。
			"internal/eval 把 wire.Slot 转换为 struct{StartUs int64; MachineIdx uint32}，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 wire.Holder 转换为 struct{Pin struct{OperatorIdx uint32}}，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 eval.mirror，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 eval.mirror 转换为 T，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 wire.Slot，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 P 转换为 *eval.mirror，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 struct{StartUs int64; MachineIdx uint32}，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 struct{OperatorIdx uint32} 转换为 struct{OperatorIdx uint32}，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 struct{OperatorIdx uint32} 转换为 eval.pin，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 U 转换为 eval.mirror，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 eval.pair[I]，让 wire 资源字段 MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 E 转换为 eval.pin，让 wire 资源字段 OperatorIdx 与非 wire 结构体字段互相承接",
			"internal/eval 直接读写 wire 资源字段 MachineIdx",
			"internal/eval 的泛型声明 viaAbstract 用类型参数约束包裹 wire 资源字段形状，模块里却没有任何类型实参能通过它的约束校验，无法静态判定它会不会承接 wire 资源字段",
			"internal/eval 的泛型声明 stash 用类型参数约束包裹 wire 资源字段形状，模块里却没有任何类型实参能通过它的约束校验，无法静态判定它会不会承接 wire 资源字段",
		}},
	} {
		ds, _ := staticDiags(t, writeModule(t, cleanFixture, tc.patch))
		got, want := map[string]bool{}, map[string]bool{}
		for _, d := range ds {
			if d.rule == tc.rule {
				got[d.fact] = true
			}
		}
		for _, fact := range tc.facts {
			want[fact] = true
		}
		if strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
			t.Fatalf("%s 报错事实不符\n期望：\n%s\n实际：\n%s", tc.rule,
				strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"))
		}
	}
}

// multiDomainPatch 加入第二个领域包 internal/calendar（经 internal/project 调用），并让协议层 internal/wire
// 声明一个签名含 error 的可达函数：领域包规则覆盖 calendar，wire 不受签名禁 error 约束。
var multiDomainPatch = map[string]string{
	"internal/calendar/calendar.go": `// Package calendar 是夹具的第二个领域包。
package calendar

type clock interface { // want T2
	now() int64
}

type slot struct {
	next *slot // want T4
	at   int64
}

var _ = 0.5 // want T1

// Admit 在时刻非负时放行。
func Admit(x int64) error { // want T3
	s := slot{at: x}
	if s.next != nil || s.at < 0 {
		return nil
	}
	return nil
}
`,
	"internal/project/project.go": `// Package project 是夹具的计算层。
package project

import (
	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

type span struct {
	lo, hi int64
}

// Total 返回全部行的总时长；模式非法或有行被日历拒绝时第二个返回值为 false。
func Total(req wire.Request) (int64, bool) {
	var total int64
	for _, r := range req.Rows {
		if calendar.Admit(r.Start) != nil {
			return 0, false
		}
		total += length(span{lo: r.Start, hi: r.End})
	}
	switch req.Mode {
	case wire.ModeA:
		return total, true
	case wire.ModeB:
		return -total, true
	}
	return 0, false
}

func length(s span) int64 {
	if s.hi < s.lo {
		return 0
	}
	return s.hi - s.lo
}
`,
	"internal/wire/verify.go": `package wire

// Verify 核对帧长度。
func Verify(b []byte) error {
	if len(b) < 5 {
		return nil
	}
	return nil
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil || wire.Verify(b) != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	if !ok || total < 0 {
		os.Exit(1)
	}
}
`,
}

func TestDomainRulesCoverEveryDomainPackageButWire(t *testing.T) {
	want := wantedHits(t, multiDomainPatch)
	if len(want) != 4 {
		t.Fatalf("夹具应在 internal/calendar 标出 T1/T2/T3/T4 各一处，得到 %v", sortedSet(want))
	}
	ds, _ := staticDiags(t, writeModule(t, cleanFixture, multiDomainPatch))
	if got := hitSet(ds); strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
		t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
			strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
	}
	for _, d := range ds {
		if d.rule == "T3" && !strings.HasPrefix(d.fact, "internal/calendar 的函数签名含 error 接口：") {
			t.Fatalf("签名禁 error 的报错应写出实际包路径：%s", d)
		}
	}
}

func TestGoModRequireIsReported(t *testing.T) {
	dir := t.TempDir()
	src := "module aps/solver_go\n\ngo 1.27\n\nrequire (\n\texample.com/x v1.0.0\n)\nrequire example.com/y v1.0.0 // 行尾注释\n"
	if err := os.WriteFile(filepath.Join(dir, "go.mod"), []byte(src), 0o644); err != nil {
		t.Fatal(err)
	}
	mod, err := readGoMod(dir)
	if err != nil {
		t.Fatal(err)
	}
	if mod.goVersion != "go1.27" {
		t.Fatalf("go 版本 = %q", mod.goVersion)
	}
	got := hitSet(mod.diags)
	want := map[string]bool{"T1 go.mod:5": true, "T1 go.mod:8": true}
	if strings.Join(sortedSet(got), ",") != strings.Join(sortedSet(want), ",") {
		t.Fatalf("require 命中 = %v", sortedSet(got))
	}
	if err := os.WriteFile(filepath.Join(dir, "go.mod"), []byte("module other\n\ngo 1.27\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := readGoMod(dir); err == nil || !strings.Contains(err.Error(), modulePath) {
		t.Fatalf("module 路径不符应报错，得到 %v", err)
	}
}

// canaryAnchor 判断注入文件里起始于探针目标行的一个语法节点是不是探针要命中或放过的那段代码；p 是该文件所在的已类型检查包。
type canaryAnchor func(p *pkg, n ast.Node) bool

// canaryRequired 是金丝雀必须保有的探针：规则、注入目录、期望报出与否，以及目标行上必须真实存在的语法节点。
// canaryProbes 与它逐项一一对应，删掉任一探针、改动期望或行号漂离目标代码都会失败。不报的探针最怕落空：目标代码被删、
// 注释掉或挪走时规则自然不报，只有在已解析、已类型检查的注入源码里核对到目标节点，“不报”才说明是规则放行。
var canaryRequired = []struct {
	rule, dir string
	want      bool
	anchor    canaryAnchor
}{
	{"T3", "internal/wire", true, declaresFunc("gatecheckCanaryUnreachable")},
	{"T4", "internal/wire", true, declaresField("Written")},
	{"T1", "internal/project", true, declaresTypedVar("float64")},
	{"T3", "internal/wire", false, declaresFunc("GatecheckCanaryProbe")},
	{"T4", "internal/wire", false, declaresReturnedField("Read")},
	{"T5", "internal/gatecheckcanary", true, switchesOn("wire.GatecheckCanaryKind")},
	{"T5", "internal/gatecheckcanary", false, switchesOn("wire.GatecheckCanaryKind")},
	{"T1", "internal/gatecheckcanary", true, selectsWireField("MachineIdx")},
	{"T1", "internal/gatecheckcanary", false, selectsWireField("StartUs")},
	{"T1", "internal/gatecheckcanary", true, converts("wire.GatecheckCanaryResource", "gatecheckcanary.mirrorResource")},
	{"T1", "internal/gatecheckcanary", false, converts("wire.GatecheckCanarySpan", "gatecheckcanary.mirrorSpan")},
	{"T5", "internal/gatecheckcanary", true, switchesOn("gatecheckcanary.phase")},
}

func declaresFunc(name string) canaryAnchor {
	return func(_ *pkg, n ast.Node) bool {
		decl, ok := n.(*ast.FuncDecl)
		return ok && decl.Name.Name == name
	}
}

func declaresField(name string) canaryAnchor {
	return func(_ *pkg, n ast.Node) bool {
		field, ok := n.(*ast.Field)
		return ok && len(field.Names) == 1 && field.Names[0].Name == name
	}
}

// declaresReturnedField：声明字段 name，且包里有 return 语句直接返回对它的选择（右值读取）。
func declaresReturnedField(name string) canaryAnchor {
	return func(p *pkg, n ast.Node) bool {
		if !declaresField(name)(p, n) {
			return false
		}
		field := p.info.Defs[n.(*ast.Field).Names[0]]
		read := false
		for _, f := range p.files {
			ast.Inspect(f, func(m ast.Node) bool {
				if ret, ok := m.(*ast.ReturnStmt); ok {
					for _, r := range ret.Results {
						if sel, ok := r.(*ast.SelectorExpr); ok && p.info.Selections[sel] != nil && p.info.Selections[sel].Obj() == field {
							read = true
						}
					}
				}
				return !read
			})
		}
		return read
	}
}

func declaresTypedVar(typ string) canaryAnchor {
	return func(p *pkg, n ast.Node) bool {
		spec, ok := n.(*ast.ValueSpec)
		return ok && spec.Type != nil && types.TypeString(p.info.TypeOf(spec.Type), qualifier) == typ
	}
}

func switchesOn(typ string) canaryAnchor {
	return func(p *pkg, n ast.Node) bool {
		sw, ok := n.(*ast.SwitchStmt)
		return ok && sw.Tag != nil && types.TypeString(p.info.TypeOf(sw.Tag), qualifier) == typ
	}
}

func selectsWireField(name string) canaryAnchor {
	return func(p *pkg, n ast.Node) bool {
		sel, ok := n.(*ast.SelectorExpr)
		if !ok {
			return false
		}
		selection, ok := p.info.Selections[sel]
		return ok && selection.Kind() == types.FieldVal && selection.Obj().Name() == name &&
			selection.Obj().Pkg().Path() == modulePath+"/internal/wire"
	}
}

func converts(from, to string) canaryAnchor {
	return func(p *pkg, n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok || len(call.Args) != 1 {
			return false
		}
		tv, ok := p.info.Types[call.Fun]
		return ok && tv.IsType() && types.TypeString(tv.Type, qualifier) == to &&
			types.TypeString(p.info.TypeOf(call.Args[0]), qualifier) == from
	}
}

// anchoredAt 判断 f 里有没有起始于第 line 行、满足 anchor 的语法节点。
func anchoredAt(fset *token.FileSet, p *pkg, f *ast.File, line int, anchor canaryAnchor) bool {
	found := false
	ast.Inspect(f, func(n ast.Node) bool {
		if n != nil && fset.Position(n.Pos()).Line == line && anchor(p, n) {
			found = true
		}
		return !found
	})
	return found
}

func TestCanaryPassesOnCleanFixture(t *testing.T) {
	ds, err := runCanary(writeModule(t, cleanFixture, nil), goBinary(t), "go1.27")
	if err != nil {
		t.Fatal(err)
	}
	if len(ds) != 0 {
		t.Fatalf("金丝雀在干净夹具上应全部符合期望：\n%v", ds)
	}
	injected := map[string]string{}
	for _, f := range canaryFiles {
		injected[f.dir+"/"+canaryFileName] = f.source
	}
	prog, err := loadProgram(writeModule(t, cleanFixture, injected), goBinary(t), "go1.27", hostTarget)
	if err != nil {
		t.Fatal(err)
	}
	if len(prog.errs) != 0 {
		t.Fatalf("注入金丝雀的夹具应通过类型检查：\n%v", prog.errs)
	}
	pkgs, files := map[string]*pkg{}, map[string]*ast.File{}
	for _, p := range prog.pkgs {
		for _, f := range p.files {
			if filepath.Base(prog.fset.Position(f.Pos()).Filename) == canaryFileName {
				pkgs[p.rel], files[p.rel] = p, f
			}
		}
	}
	if len(files) != len(canaryFiles) {
		t.Fatalf("解析到 %d 个注入文件，金丝雀注入 %d 个", len(files), len(canaryFiles))
	}
	if len(canaryProbes) != len(canaryRequired) {
		t.Fatalf("金丝雀有 %d 项期望，必需探针 %d 项", len(canaryProbes), len(canaryRequired))
	}
	for i, req := range canaryRequired {
		matched := 0
		for _, probe := range canaryProbes {
			if probe.rule == req.rule && probe.dir == req.dir && probe.want == req.want &&
				anchoredAt(prog.fset, pkgs[probe.dir], files[probe.dir], probe.line, req.anchor) {
				matched++
			}
		}
		if matched != 1 {
			t.Errorf("第 %d 项必需探针 %s %s want=%v 在目标行上核对到目标语法节点的金丝雀期望有 %d 项", i+1, req.rule, req.dir, req.want, matched)
		}
	}
}

// instanceCases 每组在干净夹具上覆盖或追加文件，注释里的 `want <规则号>` 标出必须恰好报出的位置；没有任何标记的用例要求零报错。
var instanceCases = []struct {
	name  string
	patch map[string]string
}{
	{"泛型类型实例化 Table[int] 与 Table[wire.Mode] 不当作 error 键的 map 下标；真实 map 下标把内部类型转成接口键照报", typeIndexPatch},
	{"泛型类型实例化 Table2[Slot] 不当作 ResourceKey 键的 map 下标，字段数不同的两端不配对", fieldCountPatch},
	{"泛型类型实例化 Table3[mirror] 不当作 wire.Key 键的 map 下标，不误报镜像承接", mirrorKeyPatch},
	{"有限互调换位的泛型 overlaps 按实例代入，两个 Bounds 方法都可达且没有多余报错", swapRecursionPatch},
	{"未实例化泛型外层里的闭合实例 cell[*int] 与约束投影：僵尸字段照报", closedHolderPatch},
	{"未调用泛型 unused 里闭合引用的 scan 与 box 实例照常触发 T1、T2，但不因此可达", closedCallPatch},
	{"未实例化 leak 按约束项 wire.Row、wire.Mode 展开后转接口报 T2", leakPatch},
	{"层 3 假设见证：P 约束 *T 加 Reset，有 *record 实现时不报 Fail-Closed", pointerWitnessPatch(true)},
	{"层 3 假设见证对照：record 没有 Reset 时照报 Fail-Closed", pointerWitnessPatch(false)},
	{"层 3 假设见证：T any 与 U 约束 Set(T)，有 writer.Set(key) 实现时不报 Fail-Closed", setterWitnessPatch("Set")},
	{"层 3 假设见证对照：没有任何 Set 方法时照报 Fail-Closed", setterWitnessPatch("Put")},
	{"同包同布局匿名 struct 字段按原始身份各成实例：先 Before 后 After 都不报 T4", anonPlanPatch("first(p.Before) + first(p.After)", "", "")},
	{"同包同布局匿名 struct 字段按原始身份各成实例：先 After 后 Before 都不报 T4", anonPlanPatch("first(p.After) + first(p.Before)", "", "")},
	{"对照：只读 Before 时只报 After 匿名 struct 的字段", anonPlanPatch("first(p.Before) + int64(len(p.After))", "", " // want T4")},
	{"对照：只读 After 时只报 Before 匿名 struct 的字段", anonPlanPatch("first(p.After) + int64(len(p.Before))", " // want T4", "")},
	{"泛型体内经局部变量、range、返回值与嵌套推断求值后的 wire 资源字段读取与承接都报 T1", flowPatch},
	{"id 与 elem 先传本包后传 wire：只有 wire 来源的读取与承接报 T1", orderPatch(false)},
	{"id 与 elem 先传 wire 后传本包：只有 wire 来源的读取与承接报 T1", orderPatch(true)},
	{"经嵌入资源字段 Machine 提升的读取与字面量键、copy 承接 wire 匿名 struct 都报 T1；copy 字符串放行", promotedPatch},
	{"普通类型 Plan 持有 Hook[func() int64]，Fn 只与 nil 比较报 T3", hookHolderPatch(false)},
	{"普通别名 Alias = Hook[func() int64]，Fn 只与 nil 比较报 T3", hookHolderPatch(true)},
	{"经类型断言与类型 switch 调用的接口方法可达；从未流入断言的 other.M 报 T3", assertPatch},
	{"Hook[int64] 的算术读取不保活 Hook[func() int64] 的 Fn；Live 的函数实例调用了不报", instanceLivenessPatch},
	{"约束核心类型里调用的 s[0].Fn() 保活实参自己的 Fn；只与 nil 比较的照报", constraintCallPatch},
	{"函数类型声明 Apply 里的形参名 cb 不是候选；函数字面量的形参未调用照报", funcTypeParamPatch},
	{"range 左值覆写、括号里的 _ 不算保活；括号非空白左值与立即调用的函数字面量按去向存活", flowBoundaryPatch},
	{"包限定变量赋值让函数值流向包级变量：被调用的 Callback 保活 f，未调用的 Idle 不保活 g", qualifiedVarPatch},
	{"泛型体内 type X = T 只以 int64 实例化时不报 T2", localAliasPatch("x")},
	{"泛型体内 type X = T 以 any 实例化时报 T2", localAliasPatch("any")},
	{"领域包泛型 Forward 以 error 实例化时签名含 error 报 T3", forwardErrorPatch},
	{"核心包泛型 switch 以封闭枚举 Stage 实例化时报漏常量 T5 与静默 default T4", enumInstancePatch},
	{"cmd/aps-solver 以浮点实例化核心包泛型 F 时 F 内表达式报浮点 T1", floatInstancePatch},
	{"同一位置的多返回值承接按结果各成一条 T2", multiResultPatch},
	{"实参一个是字面量一个是具名类型时保留类型检查器推断的具名类型：字面量在前", inferredArgsPatch(false)},
	{"实参一个是字面量一个是具名类型时保留类型检查器推断的具名类型：具名在前", inferredArgsPatch(true)},
	{"经接口值、约束方法、函数值、接口方法值、range 迭代函数与标准库回调、透传及装箱容器传递的值连到实际执行的函数；只进切片的 idle.mark 报 T3", dynamicArgsPatch},
	{"约束方法调用传 7、直接调用传 1：形参 n 不恒定", constArgPatch("return t.scale(7)", "")},
	{"约束方法当值引用：形参 n 不评估", constArgPatch("f := t.scale\n\treturn f(1)", "")},
	{"对照：约束方法调用与直接调用都传 1 时报 T4", constArgPatch("return t.scale(1)", " // want T4")},
	{"泛型体内捕获类型参数的局部类型按 []wire.Row 实例化后装进接口报 T2", localTypePatch("[]wire.Row{}", " // want T2")},
	{"对照：局部类型按 []int64 实例化时不报", localTypePatch("[]int64{}", "")},
	{"领域包 Probe[error] 里局部类型字段是 error，接收它的函数字面量报 T3", localSignaturePatch},
	{"包限定的内建函数 unsafe.Sizeof 照常求值：只报禁用导入与不可达", qualifiedBuiltinPatch},
	{"标准库经接口回调的 Less 与经接口值调用的 scale 不评估恒定实参；装箱与接口声明照报 T2", dynamicEscapePatch},
	{"约束投影解析不出具体方法时同名方法不评估恒定实参", projectionEscapePatch},
	{"交给约束方法的回调按本实例执行的方法跟踪：从未调用时两处函数值都报 T3", constraintCallbackPatch},
	{"append 元素、接口方法表达式、内嵌接口与嵌入字段提升的方法、断言到具体容器、range 接口方法值传递的值连到实际执行的函数", deliveryPatch},
	{"泛型体内不捕获类型参数的局部枚举按原类型核对 switch，漏常量报 T5", genericLocalEnumPatch},
	{"同布局匿名 struct 经切片共享存储时读取互相蕴含；不可达代码里的承接不传播读取", sharedAnonPatch},
	{"同布局匿名 struct 按值拷贝时只有去向被读才蕴含来源被读", copiedAnonPatch},
}

func TestInstanceSemanticsReportExactlyTheMarkedPositions(t *testing.T) {
	for _, tc := range instanceCases {
		t.Run(tc.name, func(t *testing.T) {
			want := wantedHits(t, tc.patch)
			ds, _ := staticDiags(t, writeModule(t, cleanFixture, tc.patch))
			got := hitSet(ds)
			if strings.Join(sortedSet(got), "\n") != strings.Join(sortedSet(want), "\n") {
				t.Fatalf("命中集合不符\n期望：\n%s\n实际：\n%s\n报错原文：\n%v",
					strings.Join(sortedSet(want), "\n"), strings.Join(sortedSet(got), "\n"), ds)
			}
			for _, d := range ds {
				if d.fact == "" || d.fix == "" || d.forbid == "" {
					t.Fatalf("处方式报错缺字段：%s", d)
				}
			}
		})
	}
}

// typeIndexPatch：Table[int] 与 Table[wire.Mode] 是类型实例化，不是对 map[error]V 的下标，不得把 int、wire.Mode 当成转向 error 的
// 键（也不得因此去找 int 的 Error 方法）；keys[wire.ModeA] 是真实下标，把 wire.Mode 转成 any 键报 T2。
var typeIndexPatch = map[string]string{
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

type Table[V any] map[error]V

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	plain := make(Table[int])
	modes := make(Table[wire.Mode])
	keys := map[any]int64{}
	keys[wire.ModeA] = total // want T2
	if !ok || len(plain)+len(modes)+len(keys) == 0 {
		os.Exit(1)
	}
}
`,
}

// fieldCountPatch：Table2[Slot] 是类型实例化，Slot（两个字段）不是要转换成 ResourceKey（一个字段）的键；slots[k] 才是下标。
var fieldCountPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type ResourceKey struct{ Idx int64 }

type Slot struct{ A, B int64 }

type Table2[V any] map[ResourceKey]V

// Run 汇总。
func Run(x int64) int64 {
	slots := make(Table2[Slot])
	k := ResourceKey{Idx: x}
	slots[k] = Slot{A: x, B: x}
	s := slots[k]
	return s.A + s.B + k.Idx + int64(len(slots))
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// mirrorKeyPatch：Table3[mirror] 是类型实例化，同布局的 eval.mirror 不是转换成 wire.Key 的键，不构成 wire 资源字段承接。
var mirrorKeyPatch = map[string]string{
	"internal/wire/key.go": `package wire

type Key struct{ MachineIdx uint32 }
`,
	"internal/model/model.go": `package model

import "aps/solver_go/internal/wire"

// Key 读出键的机台号。
func Key(k wire.Key) int64 { return int64(k.MachineIdx) }
`,
	"internal/eval/eval.go": `package eval

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

type mirror struct{ MachineIdx uint32 }

type Table3[V any] map[wire.Key]V

// Run 汇总。
func Run(x int64) int64 {
	byKey := make(Table3[mirror])
	byKey[wire.Key{}] = mirror{MachineIdx: uint32(x)}
	m := byKey[wire.Key{}]
	return int64(m.MachineIdx) + model.Key(wire.Key{}) + int64(len(byKey))
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// swapRecursionPatch：overlaps(b, a, depth-1) 把两个类型参数换位，实例 {Window, Point} 与 {Point, Window} 互相引用后终止；
// 换位调用的形参按引用处实例代入（不经成环代入塌回原类型参数），两个 Bounds 经约束分派可达，类型参数约束调方法不是接口转换。
var swapRecursionPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type Window struct {
	Lo int64
	Hi int64
}

func (w Window) Bounds() (int64, int64) { return w.Lo, w.Hi }

type Point struct {
	At int64
}

func (p Point) Bounds() (int64, int64) { return p.At, p.At }

func overlaps[A, B interface{ Bounds() (int64, int64) }](a A, b B, depth int) bool {
	if depth > 0 {
		return overlaps(b, a, depth-1)
	}
	alo, ahi := a.Bounds()
	blo, bhi := b.Bounds()
	return alo <= bhi && blo <= ahi
}

// Run 汇总。
func Run(x int64) int64 {
	if overlaps(Window{Lo: x, Hi: x + 1}, Point{At: x}, 1) {
		return x
	}
	return 0
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// closedHolderPatch：未实例化的 holder 里闭合的 cell[*int] 进入层 1，cell.v 在该实例下是指针（事实级断言见
// TestClosedInstancesInUninstantiatedOuterReportPointerFields）；未实例化的 only、mixed 按约束项投影出指针，values、slices 不是；
// 只以 mixed2[int] 实例化的不投影约束项。这些字段除 mixed2.M 外都没有右值读取，各报一条僵尸 T4。
var closedHolderPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type cell[T any] struct {
	v T // want T4
}

type holder[U any] struct {
	Ptr  cell[*int] // want T4
	Data U          // want T4
}

type only[T ~*int] struct {
	Only T // want T4
}

type mixed[T ~*int | ~int] struct {
	Mixed T // want T4
}

type values[T ~int | ~int64] struct {
	V T // want T4
}

type slices[T ~[]*int] struct {
	S T // want T4
}

type mixed2[T ~*int | ~int] struct {
	M T
}

// Run 汇总。
func Run(x int64) int64 {
	m := mixed2[int]{M: int(x)}
	return int64(m.M)
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// closedCallPatch：unused 没有实例，但它的语法里 scan(l.Rows) 与 box[wire.Row](r) 不依赖 U，是闭合的具体实例：scan 在 wire 匿名
// struct 实例下读 wire 资源字段报 T1，box 在 wire.Row 实例下转接口报 T2；它们只被 unused 引用，仍从 main 不可达。
var closedCallPatch = map[string]string{
	"internal/wire/lane.go": `package wire

type Lanes struct {
	Rows []struct{ MachineIdx uint32 }
}
`,
	"internal/model/model.go": `package model

import "aps/solver_go/internal/wire"

// Rows 读出首行的机台号。
func Rows(l wire.Lanes) int64 { return int64(l.Rows[0].MachineIdx) }
`,
	"internal/eval/eval.go": `package eval

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

func scan[S ~[]struct{ MachineIdx uint32 }](s S) int64 { // want T3
	return int64(s[0].MachineIdx) // want T1
}

func box[T any](v T) any { // want T3
	return v // want T2
}

func unused[U any](l wire.Lanes, r wire.Row) int64 { // want T3
	if box[wire.Row](r) == nil {
		return 0
	}
	return scan(l.Rows)
}

// Run 汇总。
func Run(l wire.Lanes) int64 {
	return model.Rows(l)
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(wire.Lanes{})"),
}

// leakPatch：未实例化的 leak 按约束项 wire.Row、wire.Mode 展开，return v 把内部类型转成 any。
var leakPatch = map[string]string{
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

func leak[T wire.Row | wire.Mode](v T) any { // want T3
	return v // want T2
}

// Run 汇总。
func Run(x int64) int64 { return x }
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// pointerWitnessPatch：reset 的 P 约束是 *T 加 Reset。withReset 时 T=record、P=*record 是合法见证，只报 reset 不可达；
// 否则模块里没有类型能通过约束，T 的约束项触及资源字段名形状，照报 Fail-Closed。
func pointerWitnessPatch(withReset bool) map[string]string {
	method, call, mark := "", "", " // want T1 T3"
	if withReset {
		method = "\nfunc (r *record) Reset() { r.MachineIdx = 0 }\n"
		call = "\n\tr.Reset()"
		mark = " // want T3"
	}
	return map[string]string{
		"internal/eval/eval.go": `package eval

type record struct{ MachineIdx uint32 }
` + method + `
func reset[T ~struct{ MachineIdx uint32 }, P interface{ *T; Reset() }](p P) {` + mark + `
	p.Reset()
}

// Run 汇总。
func Run(x int64) int64 {
	r := record{MachineIdx: uint32(x)}` + call + `
	return x + int64(r.MachineIdx)
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// setterWitnessPatch：函数 stamp 与类型 tagged 的 S 约束项触及资源字段名形状，T 没有类型项，U 约束 Set(T)。方法名为 Set 时
// T=key、U=writer 是合法见证（T 取第一个候选 int 时 U 无解，须换 T 的候选），只报 stamp 不可达与 tagged 的僵尸字段；方法名为 Put 时
// 没有任何类型能满足 U，两处声明照报 Fail-Closed。
func setterWitnessPatch(method string) map[string]string {
	mark, typeMark := " // want T3", ""
	if method != "Set" {
		mark, typeMark = " // want T1 T3", " // want T1"
	}
	return map[string]string{
		"internal/eval/eval.go": `package eval

type key struct{ k int64 }

type writer struct{ sink []int64 }

func (w writer) ` + method + `(k key) { w.sink[0] = k.k }

func stamp[S ~struct{ MachineIdx uint32 }, T any, U interface{ Set(T) }](s S, t T, u U) S {` + mark + `
	u.Set(t)
	return s
}

type tagged[S ~struct{ MachineIdx uint32 }, T any, U interface{ Set(T) }] struct {` + typeMark + `
	u U // want T4
}

// Run 汇总。
func Run(x int64) int64 {
	w := writer{sink: []int64{0}}
	w.` + method + `(key{k: x})
	return w.sink[0]
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// anonPlanPatch：Plan.Before 与 Plan.After 是同包、同布局却各自声明的匿名 struct，first 按各自实参成为两个实例，s[0].At 读取的是
// 各自的 At；sum 决定读哪几路，beforeWant、afterWant 标出每一路两处 At 字段声明（Plan 的字段与写入它的切片字面量，两者经切片共享
// 存储，读取互相蕴含）上的期望。
func anonPlanPatch(sum, beforeWant, afterWant string) map[string]string {
	return map[string]string{
		"internal/eval/eval.go": `package eval

type Plan struct {
	Before []struct {
		At int64` + beforeWant + `
	}
	After []struct {
		At int64` + afterWant + `
	}
}

func first[S ~[]struct{ At int64 }](s S) int64 { return s[0].At }

// Run 汇总。
func Run(x int64) int64 {
	p := Plan{
		Before: []struct{ At int64 }{{At: x}},` + beforeWant + `
		After:  []struct{ At int64 }{{At: x}},` + afterWant + `
	}
	return ` + sum + `
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// wireLanesShell 是值流夹具共用的协议层：wire.Lanes 的字段只由 internal/eval 经值流读取，没有旁路代读。
var wireLanesShell = map[string]string{
	"internal/wire/lane.go": `package wire

type Lanes struct {
	Rows []struct{ MachineIdx uint32 }
	Row  struct{ MachineIdx uint32 }
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(wire.Lanes{})"),
}

// flowPatch：pick 经局部变量 row := s[0]、walk 经 range 变量、head 把 s[0] 返回成本包匿名 struct、nest 经 id(s[0]) 嵌套推断，
// 在 wire 匿名 struct 实例下都还原成 wire 资源字段报 T1；count 只以本包切片实例化，不报。本包字段都由自己直接读取；wire.Lanes.Rows
// 的元素字段只经这些泛型实例读取，从没有任何代码读的 Row 与它的字段报 T4。
var flowPatch = union(wireLanesShell, map[string]string{
	"internal/wire/lane.go": `package wire

type Lanes struct {
	Rows []struct{ MachineIdx uint32 }
	Row  struct { // want T4
		MachineIdx uint32 // want T4
	}
}
`,
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

func pick[S ~[]struct{ MachineIdx uint32 }](s S) int64 {
	row := s[0]
	return int64(row.MachineIdx) // want T1
}

func walk[S ~[]struct{ MachineIdx uint32 }](s S) int64 {
	var n int64
	for _, row := range s {
		n += int64(row.MachineIdx) // want T1
	}
	return n
}

func head[S ~[]struct{ MachineIdx uint32 }](s S) struct{ MachineIdx uint32 } {
	return s[0] // want T1
}

func id[T any](v T) T { return v }

func nest[S ~[]struct{ MachineIdx uint32 }](s S) int64 {
	return int64(id(s[0]).MachineIdx) // want T1
}

func elem[S ~[]E, E any](s S) E { return s[0] }

func nested[S ~[]struct{ MachineIdx uint32 }](s S) int64 {
	v := id(s[0])
	return int64(v.MachineIdx) // want T1
}

func viaElem[S ~[]struct{ MachineIdx uint32 }](s S) int64 {
	v := elem(s)
	return int64(v.MachineIdx) // want T1
}

func count[S ~[]struct{ MachineIdx uint32 }](s S) int64 {
	row := s[0]
	return int64(row.MachineIdx)
}

// Run 汇总。
func Run(l wire.Lanes) int64 {
	locals := []struct{ MachineIdx uint32 }{{MachineIdx: 1}}
	v := head(l.Rows)
	n := pick(l.Rows) + walk(l.Rows) + int64(v.MachineIdx) + nest(l.Rows) + nested(l.Rows) + viaElem(l.Rows)
	return n + count(locals) + int64(locals[0].MachineIdx)
}
`,
})

// orderPatch：同布局的本包与 wire 匿名 struct 依次传给 id 与 elem；wireFirst 决定谁先实例化。只有 id(l.Row).MachineIdx 的读取与
// elem(l.Rows) 赋给本包匿名 struct 变量的承接报 T1，先后顺序不影响结果。
func orderPatch(wireFirst bool) map[string]string {
	ids := []string{
		"\tn += int64(id(local).MachineIdx)\n",
		"\tn += int64(id(l.Row).MachineIdx) // want T1\n",
	}
	elems := []string{
		"\tvar mine struct{ MachineIdx uint32 } = elem(locals)\n",
		"\tvar got struct{ MachineIdx uint32 } = elem(l.Rows) // want T1\n",
	}
	if wireFirst {
		slices.Reverse(ids)
		slices.Reverse(elems)
	}
	return union(wireLanesShell, map[string]string{
		"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

func id[T any](v T) T { return v }

func elem[S ~[]E, E any](s S) E { return s[0] }

// Run 汇总。
func Run(l wire.Lanes) int64 {
	locals := []struct{ MachineIdx uint32 }{{MachineIdx: 1}}
	var local struct{ MachineIdx uint32 }
	local.MachineIdx = locals[0].MachineIdx
	n := int64(local.MachineIdx)
` + strings.Join(ids, "") + strings.Join(elems, "") + `	return n + int64(mine.MachineIdx) + int64(got.MachineIdx)
}
`,
	})
}

// promotedPatch：l.Idx 与字面量键 Idx 经嵌入的 wire 资源字段 Machine 提升；copy 把 wire 匿名 struct 元素承接进本包匿名 struct
// 切片；copy 字符串到字节切片不涉及结构体。
var promotedPatch = map[string]string{
	"internal/wire/lane.go": `package wire

type Machine struct{ Idx uint32 }

type Lanes struct {
	Machine
	Rows []struct{ MachineIdx uint32 }
}
`,
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

// Run 汇总。
func Run(l wire.Lanes) int64 {
	n := int64(l.Idx) // want T1
	lit := wire.Lanes{Idx: 1} // want T1
	rows := make([]struct{ MachineIdx uint32 }, len(l.Rows))
	copy(rows, l.Rows) // want T1
	bs := make([]byte, 3)
	copy(bs, "abc")
	return n + int64(len(lit.Rows)) + int64(rows[0].MachineIdx) + int64(bs[0])
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(wire.Lanes{})"),
}

// hookHolderPatch：Hook[func() int64] 只经普通类型 Plan 的字段（alias 时经普通别名 Alias）进入可达代码，可达代码里从不写出
// Hook[...]；Fn 只被赋值、与 nil 比较，报 T3。
func hookHolderPatch(alias bool) map[string]string {
	holder := "type Plan struct {\n\tH Hook[func() int64]\n}\n"
	body := "\tvar p Plan\n\tp.H.Fn = func() int64 { return x }\n\tif p.H.Fn != nil {\n"
	if alias {
		holder = "type Alias = Hook[func() int64]\n"
		body = "\tvar a Alias\n\ta.Fn = func() int64 { return x }\n\tif a.Fn != nil {\n"
	}
	return map[string]string{
		"internal/eval/eval.go": `package eval

type Hook[T any] struct {
	Fn T // want T3
}

` + holder + `
// Run 汇总。
func Run(x int64) int64 {
` + body + `		return x
	}
	return 0
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// assertPatch：metric 装进 x 后只经逗号 ok 类型断言的 interface{ M() int } 调用 M，gauge 装进 z 后只经类型 switch 的
// interface{ G() int } 分支调用 G，probe 装进 box 的字段后经接口方法 source.Get 的结果断言调用 P：metric.M、gauge.G、box.Get、
// probe.P 可达，它们读的字段都被读取；other 装进 y，y 从不被断言，other.M 不可达。
var assertPatch = map[string]string{
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

type metric struct{ n int }

func (m metric) M() int { return m.n }

type gauge struct{ n int }

func (g gauge) G() int { return g.n }

type other struct{}

func (other) M() int { return 2 } // want T3

type source interface{ Get() any }

type box struct{ v any }

func (b box) Get() any { return b.v }

type probe struct{ n int }

func (p probe) P() int { return p.n }

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	var x any = metric{n: int(total)}
	var z any = gauge{n: int(total)}
	var y any = other{}
	n := 0
	if m, is := x.(interface{ M() int }); is {
		n += m.M()
	}
	switch v := z.(type) {
	case nil:
		n--
	case interface{ G() int }:
		n += v.G()
	}
	var src source = box{v: probe{n: n}}
	if p, is := src.Get().(interface{ P() int }); is {
		n += p.P()
	}
	if !ok || y == nil || n < 0 {
		os.Exit(1)
	}
}
`,
}

// instanceLivenessPatch：Hook 的 int64 实例做算术、函数实例只与 nil 比较，Fn 报 T3；Live 的函数实例被调用，不报。
var instanceLivenessPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type Hook[T any] struct {
	Fn T // want T3
}

type Live[T any] struct {
	Fn T
}

// Run 汇总。
func Run(x int64) int64 {
	a := Hook[int64]{Fn: x}
	f := Hook[func() int64]{Fn: func() int64 { return x }}
	b := Live[int64]{Fn: x}
	g := Live[func() int64]{Fn: func() int64 { return x }}
	n := a.Fn + 1 + b.Fn + g.Fn()
	if f.Fn != nil {
		n++
	}
	return n
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// constraintCallPatch：call 里 s[0].Fn() 在实例下调用的是实参切片元素自己的 Fn；skip 只把它与 nil 比较，实参的 Fn 报 T3。
var constraintCallPatch = map[string]string{
	"internal/eval/eval.go": `package eval

func call[S ~[]struct{ Fn func() int64 }](s S) int64 {
	return s[0].Fn()
}

func skip[S ~[]struct{ Fn func() int64 }](s S) bool {
	return s[0].Fn != nil
}

// Run 汇总。
func Run(x int64) int64 {
	n := call([]struct{ Fn func() int64 }{{Fn: func() int64 { return x }}})
	if skip([]struct{ Fn func() int64 }{{Fn: func() int64 { return x }}}) { // want T3
		n++
	}
	return n
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// funcTypeParamPatch：Apply 的 cb 只是函数类型的形参名，不是变量；赋给 idle 的函数字面量形参 g 从不调用，报 T3。
var funcTypeParamPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type Apply func(cb func() int64) int64

// Run 汇总。
func Run(x int64) int64 {
	var ap Apply = func(f func() int64) int64 { return f() }
	var idle Apply = func(g func() int64) int64 { return 1 } // want T3
	return ap(func() int64 { return x }) + idle(func() int64 { return x })
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// flowBoundaryPatch：f 只被 range 左值覆写、与 nil 比较，h 只赋给 (_)，都报 T3；g 覆写后被调用、k 经 (m) 流向被调用的 m，存活；
// 立即调用的函数字面量里 p 流向被调用的 cb 存活，q 流向从不调用的 cb，q 与那个 cb 都报 T3。
var flowBoundaryPatch = map[string]string{
	"internal/eval/eval.go": `package eval

// Run 汇总。
func Run(x int64) int64 {
	fs := []func() int64{func() int64 { return x }}
	var f func() int64 // want T3
	for _, f = range fs {
	}
	var g func() int64
	for _, g = range fs {
	}
	n := g()
	if f != nil {
		n++
	}
	h := func() int64 { return x } // want T3
	(_) = h
	k := func() int64 { return x }
	var m func() int64
	(m) = k
	n += m()
	p := func() int64 { return x }
	n += (func(cb func() int64) int64 { return cb() })(p)
	q := func() int64 { return x } // want T3
	n += (func(cb func() int64) int64 { return 1 })(q) // want T3
	return n
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// qualifiedVarPatch：main 经包限定名把 f 赋给 eval.Callback、把 g 赋给 eval.Idle；Callback 在 Fire 里被调用，Idle 从不调用。
var qualifiedVarPatch = map[string]string{
	"internal/eval/eval.go": `package eval

var Callback func() int64

var Idle func() int64 // want T3

// Fire 调用回调。
func Fire() int64 {
	return Callback()
}
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	f := func() int64 { return total }
	g := func() int64 { return 1 } // want T3
	eval.Callback = f
	eval.Idle = g
	if !ok || eval.Fire() < total {
		os.Exit(1)
	}
}
`,
}

// localAliasPatch：width 体内的 type X = T 随实例变化；arg 为 any 时以 width[any] 实例化，X 是接口类型。
func localAliasPatch(arg string) map[string]string {
	call, mark := "width(x)", ""
	if arg == "any" {
		call, mark = "width[any](x)", " // want T2"
	}
	return map[string]string{
		"internal/eval/eval.go": `package eval

func width[T any](v T) int64 {
	type X = T` + mark + `
	var x X = v
	return int64(len([]X{x}))
}

// Run 汇总。
func Run(x int64) int64 {
	return ` + call + ` + x
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// forwardErrorPatch：领域包 internal/eval 的 Forward 本身签名不含 error，Forward[error] 实例的签名含 error。
var forwardErrorPatch = map[string]string{
	"internal/eval/eval.go": `package eval

func Forward[T any](x T) T { // want T3
	return x
}

// Run 汇总。
func Run(x int64) int64 {
	if Forward[error](nil) != nil {
		return 0
	}
	return x
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// enumInstancePatch：process 的 switch 标签在 Stage 实例下是封闭具名整数枚举，漏了 StageDone，default 只返回零值。
var enumInstancePatch = map[string]string{
	"internal/eval/eval.go": `package eval

type Stage uint8

const (
	StageOpen Stage = 0
	StageRun  Stage = 1
	StageDone Stage = 2
)

func process[T ~uint8](s T) int64 {
	switch s { // want T5
	case 0:
		return 10
	case 1:
		return 20
	default: // want T4
		return 0
	}
}

// Run 汇总。
func Run(x int64) int64 {
	return process(Stage(x)) + x
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// floatInstancePatch：cmd/aps-solver 以 float64 实例化 project.F，F 写在一行，实例里的浮点表达式落在这一行；第二个调用点传非字面量，
// 不构成恒定字面量实参。
var floatInstancePatch = map[string]string{
	"internal/project/f.go": `package project

// F 原样返回。
func F[T any](x T) T { return x } // want T1
`,
	"cmd/aps-solver/main.go": `package main

import (
	"io"
	"os"

	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)

func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
	if !ok || project.F(1.5) < project.F(float64(total)) {
		os.Exit(1)
	}
}
`,
}

// multiResultPatch：return pair(r) 在同一位置把两个 wire.Row 结果分别转成 any（事实级多重集断言见
// TestMultiResultConversionsReportEachResult）。
var multiResultPatch = map[string]string{
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

func pair(r wire.Row) (wire.Row, wire.Row) {
	return r, r
}

func box(r wire.Row) (any, any) {
	return pair(r) // want T2
}

// Run 汇总。
func Run(x int64) int64 {
	a, b := box(wire.Row{Start: x, End: x})
	if a == nil || b == nil {
		return 0
	}
	return x
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// lineOf 是 src 里首个含 anchor 的行的行号（从 1 起）再加 offset。
func lineOf(t *testing.T, src, anchor string, offset int) int {
	t.Helper()
	for i, line := range strings.Split(src, "\n") {
		if strings.Contains(line, anchor) {
			return i + 1 + offset
		}
	}
	t.Fatalf("夹具里找不到「%s」", anchor)
	return 0
}

// factsAt 是 ds 里规则为 rule、位于 file:line 的全部报错事实（保留重复，已排序）。
func factsAt(ds []diag, rule, file string, line int) []string {
	var out []string
	for _, d := range ds {
		if d.rule == rule && d.file == file && d.line == line {
			out = append(out, d.fact)
		}
	}
	slices.Sort(out)
	return out
}

// TestClosedInstancesInUninstantiatedOuterReportPointerFields：closedHolderPatch 里 cell.v 在闭合实例 cell[*int] 下、only.Only 与
// mixed.Mixed 在约束项投影下是指针，每个目标平台恰好一条指针 T4；它们同时从未被读取，同一位置在两个平台的事实合并后另有一条未读
// T4（按多重集逐位置比较）。values.V、slices.S、mixed2.M 与 holder 的两个字段不是指针，其中只有 mixed2.M 被读取。
func TestClosedInstancesInUninstantiatedOuterReportPointerFields(t *testing.T) {
	_, static := staticDiags(t, writeModule(t, cleanFixture, closedHolderPatch))
	src := closedHolderPatch["internal/eval/eval.go"]
	for _, tc := range []struct {
		anchor, name, pointer string
		unread                bool
	}{
		{"v T // want T4", "v", "T（实例化为 *int）", true},
		{"Ptr  cell[*int]", "Ptr", "", true},
		{"Data U", "Data", "", true},
		{"Only T", "Only", "T（实例化为 *int）", true},
		{"Mixed T", "Mixed", "T（实例化为 *int）", true},
		{"V T", "V", "", true},
		{"S T", "S", "", true},
		{"M T", "M", "", false},
	} {
		var want []string
		if tc.pointer != "" {
			want = slices.Repeat([]string{"核心包 struct 字段 " + tc.name + " 是指针类型 " + tc.pointer}, len(static.targets))
		}
		if tc.unread {
			want = append(want, "internal/eval 字段 "+tc.name+" 在可达生产代码中没有任何右值读取（只写或未用）")
		}
		slices.Sort(want)
		got := factsAt(static.diags, "T4", "internal/eval/eval.go", lineOf(t, src, tc.anchor, 0))
		if strings.Join(got, "\n") != strings.Join(want, "\n") {
			t.Errorf("字段 %s 的 T4 报错多重集不符\n期望：\n%s\n实际：\n%s", tc.name, strings.Join(want, "\n"), strings.Join(got, "\n"))
		}
	}
	if t.Failed() {
		t.Fatalf("原始报错：\n%v", static.diags)
	}
}

// TestMultiResultConversionsReportEachResult：return pair(r) 的两个结果各自承接 wire.Row 转 any，每个目标平台各报一条、事实互不相同；
// 经 sortDiags 交付的最终报错里这两条恰好各一条，位置相同，按结果序号先后排列（逐条核对原顺序，不再排序）。
func TestMultiResultConversionsReportEachResult(t *testing.T) {
	ds, static := staticDiags(t, writeModule(t, cleanFixture, multiResultPatch))
	src := multiResultPatch["internal/eval/eval.go"]
	line := lineOf(t, src, "return pair(r)", 0)
	facts := factsAt(static.diags, "T2", "internal/eval/eval.go", line)
	distinct := slices.Compact(slices.Clone(facts))
	if len(facts) != 2*len(static.targets) || len(distinct) != 2 {
		t.Fatalf("return pair(r) 处 T2 共 %d 条（期望 %d 条）、不同事实 %d 种（期望 2 种）：\n%s",
			len(facts), 2*len(static.targets), len(distinct), strings.Join(facts, "\n"))
	}
	for _, fact := range distinct {
		count := 0
		for _, f := range facts {
			if f == fact {
				count++
			}
		}
		if count != len(static.targets) {
			t.Fatalf("事实「%s」出现 %d 次，期望每个目标平台一次", fact, count)
		}
	}
	col := strings.Index(strings.Split(src, "\n")[line-1], "pair(r)") + 1
	want := []string{
		fmt.Sprintf("[T2] internal/eval/eval.go:%d:%d 把含内部类型的值 wire.Row（第 1 个结果） 转成接口类型 any", line, col),
		fmt.Sprintf("[T2] internal/eval/eval.go:%d:%d 把含内部类型的值 wire.Row（第 2 个结果） 转成接口类型 any", line, col),
	}
	var delivered []string
	for _, d := range ds {
		if d.rule == "T2" {
			delivered = append(delivered, fmt.Sprintf("[%s] %s:%d:%d %s", d.rule, d.file, d.line, d.col, d.fact))
		}
	}
	if strings.Join(delivered, "\n") != strings.Join(want, "\n") {
		t.Fatalf("交付的 T2 报错不符\n期望：\n%s\n实际：\n%s", strings.Join(want, "\n"), strings.Join(delivered, "\n"))
	}
}

// solverMain 是 cmd/aps-solver 的夹具：imports 追加在标准导入后，decls 是包级声明，body 在读入请求后执行，cond 并入退出条件。
func solverMain(imports, decls, body, cond string) string {
	return `package main

import (
	"io"
	"os"
` + imports + `
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/wire"
)
` + decls + `
func main() {
	b, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(71)
	}
	total, ok := project.Total(wire.Decode(b))
` + body + `
	if !ok || total < 0 || ` + cond + ` {
		os.Exit(1)
	}
}
`
}

// inferredArgsPatch：pick 与 pickAny 的实参一个是 []int 字面量、一个是具名切片（pick 用 listPick、pickAny 用 listAny），类型检查器
// 取具名类型；先后顺序都不得改写成 []int（否则约束方法找不到、经 any 断言的 listAny.mark 被误判不可达）。两路各用自己的具名类型，
// 一路的方法可达不遮蔽另一路。
func inferredArgsPatch(namedFirst bool) map[string]string {
	args := func(named string) string {
		if namedFirst {
			return named + "{1}, []int{}"
		}
		return "[]int{}, " + named + "{1}"
	}
	return map[string]string{"cmd/aps-solver/main.go": solverMain("", `
type (
	listPick []int
	listAny  []int
)

func (l listPick) mark() int { return len(l) }
func (l listAny) mark() int  { return len(l) }

func pick[S interface{ mark() int }](a, b S) int { return a.mark() + b.mark() }

func pickAny[S any](a, b S) any { return b }
`, `	n := pick(`+args("listPick")+`)
	v := pickAny(`+args("listAny")+`).(interface{ mark() int }).mark()`, "n+v < 0")}
}

// dynamicArgsPatch：经接口值、约束方法、函数值、接口方法值、range 迭代函数与标准库（回调与透传）传递的实参与结果都连到实际执行
// 的函数，装进接口的切片里的元素随接收者流进实际执行的方法，流进去的类型被断言后调用的 mark 可达；只装进切片、从未流进任何断言
// 的 idle.mark 报 T3。
var dynamicArgsPatch = map[string]string{"cmd/aps-solver/main.go": solverMain(`	"slices" // want T1
`, `
type sink interface{ put(v any) }

type impl struct{}

func (impl) put(v any) { use(v) }

func (impl) get() any { return got{} }

func use(v any) int {
	if m, ok := v.(interface{ mark() int }); ok {
		return m.mark()
	}
	return 0
}

type (
	boxed   struct{}
	sent    struct{}
	got     struct{}
	called  struct{}
	wrapped struct{}
	viaVal  struct{}
	yielded struct{}
	sorted  struct{}
	cloned  struct{}
	held    struct{}
	idle    struct{}
)

func (boxed) mark() int   { return 1 }
func (sent) mark() int    { return 2 }
func (got) mark() int     { return 3 }
func (called) mark() int  { return 4 }
func (wrapped) mark() int { return 5 }
func (viaVal) mark() int  { return 6 }
func (yielded) mark() int { return 7 }
func (sorted) mark() int  { return 8 }
func (cloned) mark() int  { return 9 }
func (held) mark() int    { return 10 }
func (idle) mark() int    { return 11 } // want T3

type getter interface{ Get() any }

type list []any

func (l list) Get() any { return l[0] }

func send[T interface{ put(any) }](t T) {
	var x any = sent{}
	t.put(x)
}

func recv[T interface{ get() any }](t T) int { return use(t.get()) }

func each(yield func(int, any) bool) {
	yield(0, yielded{})
}
`, `	var s sink = impl{}
	s.put(boxed{})
	send(impl{})
	n := recv(impl{})
	h := use
	n += h(called{})
	var w any = wrapped{}
	n += h(w)
	put := s.put
	put(viaVal{})
	for _, v := range each {
		n += use(v)
	}
	n += slices.IndexFunc([]any{sorted{}}, func(v any) bool { return use(v) > 0 })
	n += use(slices.Clone([]any{cloned{}})[0])
	var g getter = list{held{}}
	n += use(g.Get())
	keep := []any{idle{}}`, "n+len(keep) < 0")}

// constArgPatch：unit.scale 直接调用传 1，泛型 viaConstraint 经约束方法调用它（call 是它的函数体）：传别的字面量或当值引用时形参 n
// 不恒定；同样传 1 时报 T4。
func constArgPatch(call, mark string) map[string]string {
	return map[string]string{
		"internal/eval/eval.go": `package eval

type unit struct{ k int64 }

func (u unit) scale(n int64) int64 { return u.k * n }` + mark + `

func viaConstraint[T interface{ scale(n int64) int64 }](t T) int64 {
	` + call + `
}

// Run 汇总。
func Run(x int64) int64 {
	u := unit{k: x}
	return u.scale(1) + viaConstraint(u)
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
	}
}

// localTypePatch：wrap 体内的局部类型 box 捕获外层类型参数 T，box 按 wrap 的实参实例化：[]wire.Row 实例装进接口报 T2，
// []int64 实例不报。
func localTypePatch(arg, mark string) map[string]string {
	return map[string]string{"cmd/aps-solver/main.go": solverMain("", `
var sinkv any

func wrap[T any](x []T) int {
	type box struct{ v []T }
	b := box{x}
	sinkv = b`+mark+`
	return len(b.v)
}
`, `	n := wrap(`+arg+`)`, "n < 0 || sinkv == nil")}
}

// localSignaturePatch：领域包 Probe[error] 里局部类型 L 的字段是 error，接收 L 的函数字面量签名含 error 报 T3；Probe 自己的签名不含。
var localSignaturePatch = map[string]string{
	"internal/eval/eval.go": `package eval

func Probe[T comparable]() bool {
	type L struct{ e T }
	var zero T
	f := func(l L) bool { return l.e == zero } // want T3
	return f(L{})
}

// Run 汇总。
func Run(x int64) int64 {
	if Probe[error]() {
		return x
	}
	return 0
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// qualifiedBuiltinPatch：经包限定调用的内建函数 unsafe.Sizeof 照常求值，不中断规则；unsafe 是永久禁用导入。
var qualifiedBuiltinPatch = map[string]string{
	"internal/project/size.go": `package project

import "unsafe" // want T1

func size(s span) uintptr { return unsafe.Sizeof(s) } // want T3
`,
}

// dynamicEscapePatch：byK 经 sort.Sort 装进 sort.Interface，Less 由标准库以任意下标回调，直接调用传字面量也不恒定；scale 经接口值
// sc 调用，调用处解析不出具体方法，同名方法不评估。两处装箱与接口声明照常报错。
var dynamicEscapePatch = map[string]string{
	"internal/eval/eval.go": `package eval

import "sort"

type byK []int64

func (s byK) Len() int           { return len(s) }
func (s byK) Less(i, j int) bool { return s[i] < s[j] }
func (s byK) Swap(i, j int)      { s[i], s[j] = s[j], s[i] }

type unit struct{ k int64 }

func (u unit) scale(n int64) int64 { return u.k * n }

type scaler interface{ scale(n int64) int64 } // want T2

// Run 汇总。
func Run(x int64) int64 {
	s := byK{x, 1}
	sort.Sort(s) // want T2
	if s.Less(0, 1) {
		x++
	}
	u := unit{k: x}
	var sc scaler = u // want T2
	return u.scale(1) + sc.scale(7)
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// projectionEscapePatch：未实例化的 viaProjection 按约束投影时 t.scale 解析不出具体方法，同名的 unit.scale 不评估恒定实参。
var projectionEscapePatch = map[string]string{
	"internal/eval/eval.go": `package eval

type unit struct{ k int64 }

func (u unit) scale(n int64) int64 { return u.k * n }

func viaProjection[T interface{ scale(n int64) int64 }](t T) int64 { // want T3
	return t.scale(7)
}

// Run 汇总。
func Run(x int64) int64 {
	return unit{k: x}.scale(1)
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// constraintCallbackPatch：viaRunner 把回调 cb 交给约束方法 t.run，本实例下执行的是 runner.run，它从不调用 cb：两处函数值都报 T3。
var constraintCallbackPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type runner struct{ k int64 }

func (r runner) run(cb func() int64) int64 { return r.k } // want T3

func viaRunner[T interface{ run(cb func() int64) int64 }](t T, cb func() int64) int64 { // want T3
	return t.run(cb)
}

// Run 汇总。
func Run(x int64) int64 {
	return viaRunner(runner{k: x}, func() int64 { return x })
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// deliveryPatch：append 追加的元素、接口方法表达式（调用与当值引用）、经内嵌接口字段提升的方法（经接口值、约束实例与自身嵌套的
// chain）、经嵌入字段提升的方法（接收者是被嵌入的字段：经接口值、方法表达式与约束实例）、断言到具体容器类型的元素、range 接口
// 方法值时的接收者都连到实际执行的函数，流进去的类型被断言后调用的 mark 可达；只装进切片的 idle.mark 报 T3。
var deliveryPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", `
type marker interface{ mark() int }

func use(v any) int {
	if m, ok := v.(marker); ok {
		return m.mark()
	}
	return 0
}

type sink interface{ put(v any) int }

type impl struct{}

func (impl) put(v any) int { return use(v) }

type getter interface{ Get() any }

type seq interface{ All(yield func(any) bool) }

type list []any

func (l list) Get() any { return l[0] }

func (l list) All(yield func(any) bool) {
	for _, v := range l {
		if !yield(v) {
			return
		}
	}
}

type (
	wrapper struct{ sink }
	holder  struct{ sink }
	chain   struct{ sink }
	outer   struct{ list }
)

func run[T interface{ put(any) int }](t T, v any) int { return t.put(v) }

func get[T interface{ Get() any }](t T) any { return t.Get() }

type (
	appended  struct{}
	spreadEl  struct{}
	viaExpr   struct{}
	exprValue struct{}
	viaEmbed  struct{}
	embedGen  struct{}
	viaOuter  struct{}
	outerExpr struct{}
	outerGen  struct{}
	asserted  struct{}
	switched  struct{}
	ranged    struct{}
	chained   struct{}
	idle      struct{}
)

func (appended) mark() int  { return 1 }
func (spreadEl) mark() int  { return 2 }
func (viaExpr) mark() int   { return 3 }
func (exprValue) mark() int { return 4 }
func (viaEmbed) mark() int  { return 5 }
func (embedGen) mark() int  { return 6 }
func (viaOuter) mark() int  { return 7 }
func (outerExpr) mark() int { return 8 }
func (outerGen) mark() int  { return 9 }
func (asserted) mark() int  { return 10 }
func (switched) mark() int  { return 11 }
func (ranged) mark() int    { return 12 }
func (chained) mark() int   { return 13 }
func (idle) mark() int      { return 14 } // want T3
`, `	var keep []any
	keep = append(keep, appended{})
	n := use(keep[0])
	var dst []any
	dst = append(dst, []any{spreadEl{}}...)
	n += use(dst[0])
	var s sink = impl{}
	n += sink.put(s, viaExpr{})
	put := sink.put
	n += put(s, exprValue{})
	var w sink = wrapper{impl{}}
	n += w.put(viaEmbed{})
	n += run(holder{impl{}}, embedGen{})
	var c sink = chain{chain{impl{}}}
	n += c.put(chained{})
	var g getter = outer{list{viaOuter{}}}
	n += use(g.Get())
	o := outer{list{outerExpr{}}}
	n += use(outer.Get(o))
	n += use(get(outer{list{outerGen{}}}))
	var a any = []any{asserted{}}
	if xs, ok := a.([]any); ok {
		n += use(xs[0])
	}
	var boxedList any = list{switched{}}
	switch l := boxedList.(type) {
	case list:
		n += use(l[0])
	}
	var sq seq = list{ranged{}}
	for v := range sq.All {
		n += use(v)
	}
	keepIdle := []any{idle{}}`, "n+len(keepIdle) < 0")}

// genericLocalEnumPatch：泛型 classify 体内的局部枚举 kind 不捕获类型参数，按原类型核对 switch：漏了 hi 报 T5。
var genericLocalEnumPatch = map[string]string{
	"internal/eval/eval.go": `package eval

func classify[T any](x []T, k int64) int64 {
	type kind int64
	const (
		lo kind = iota
		hi
	)
	switch kind(k) { // want T5
	case lo:
		return 1
	}
	return int64(len(x))
}

// Run 汇总。
func Run(x int64) int64 {
	return classify([]int64{x}, x)
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// sharedAnonPatch：plan.before、sum 与 fill 的形参、make 的元素各自声明同布局匿名 struct，经切片共享存储，sum 读取 a 即全组都算
// 读取；plan2 只在不可达的 dead 里把 before 交给 sumR，那次承接不传播读取，plan2 的字段照报 T4。
var sharedAnonPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type plan struct {
	before []struct{ a int64 }
}

func sum(xs []struct{ a int64 }) int64 { return xs[0].a }

func fill(xs []struct{ a int64 }, v int64) { xs[0].a = v }

type plan2 struct {
	before []struct { // want T4
		a int64 // want T4
	}
}

func sumR(xs []struct{ a int64 }) int64 { return xs[0].a }

func dead(p plan2) int64 { // want T3
	return sumR(p.before)
}

// Run 汇总。
func Run(x int64) int64 {
	p := plan{before: make([]struct{ a int64 }, 1)}
	fill(p.before, x)
	return sum(p.before) + sumR(make([]struct{ a int64 }, 1))
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}

// copiedAnonPatch：src.inner 按值拷进 readA 与 mirror 的形参：readA 读 a 意味着来源 s.inner 与写进它的字面量的 a 被读取（没有任何
// 代码直接读 s.inner.a）；来源被读取不让从未被读的 mirror 形参字段算作读取；t 只与 s.inner 整体比较，比较不是承接，t 的字段照报；没有任何一份被读取的 b 全报 T4。
var copiedAnonPatch = map[string]string{
	"internal/eval/eval.go": `package eval

type src struct {
	inner struct {
		a int64
		b int64 // want T4
	}
}

func readA(v struct {
	a int64
	b int64 // want T4
}) int64 {
	return v.a
}

func mirror(v struct {
	a int64 // want T4
	b int64 // want T4
}) int64 {
	return int64(len([]int64{}))
}

// Run 汇总。
func Run(x int64) int64 {
	s := src{inner: struct {
		a int64
		b int64 // want T4
	}{a: x, b: x}}
	t := struct {
		a int64 // want T4
		b int64 // want T4
	}{}
	if t == s.inner {
		x++
	}
	return readA(s.inner) + mirror(s.inner) + x
}
`,
	"cmd/aps-solver/main.go": mainCalling("eval.Run(total)"),
}
