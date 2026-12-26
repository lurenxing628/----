package main

import (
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
	{"指针字段（被读取）、僵尸字段（只写）、赋给 _ 不算读取、静默 default、恒定编译期常量实参", map[string]string{
		"internal/project/state.go": `package project

import "aps/solver_go/internal/wire"

const negOne int64 = -1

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
		return Scale(c.pos, negOne, wire.ModeA, wire.ModeA)
	default: // want T4
		return 0
	}
}

func Scale(
	x int64,
	factor int64, // want T4
	sameMode wire.Mode, // want T4
	varyMode wire.Mode,
) int64 {
	if sameMode == varyMode {
		return x * factor
	}
	return -x * factor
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
	if !ok || project.Step(req.Mode, total) != project.Scale(total, -1, wire.ModeA, wire.ModeB) || !project.Reject(req.Mode) {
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
	{"枚举 switch 按值穷举声明包常量、case 只许常量、default 不豁免、覆盖 cmd/aps-solver 与受控无标签 switch", enumSwitchPatch},
	{"函数内局部枚举同样穷举；开放索引只按包级类型身份豁免", localEnumPatch},
	{"wire 资源字段只许登记 wireResources 的 internal 包直接读写", wireResourcePatch},
	{"wire 资源字段经镜像结构、指针与匿名 struct 转换承接也报；透传 wire 类型与不含资源字段的结构放行", wireConversionPatch},
	{"wire 资源字段经类型参数的镜像转换与字面量承接也报（含未调用的泛型）；同一类型参数、交集排除与不含资源字段的放行", wireGenericPatch},
	{"提升泛型方法、方法表达式、指针别名接收者与空白名泛型方法：嵌入字段经调用读取，丢给 _ 的方法值与实例化不算读取", genericMethodPatch},
	{"泛型返回接口时按实例分派：经嵌入提升的方法可达、嵌入字段算读取，接口外的方法不可达", genericDispatchPatch},
	{"泛型转调与约束核心类型的下标、解引用按实例还原 wire 资源字段；同布局本包与 wire 结构体先传本包不串线", genericWireFlowPatch("keep(local) + keep(row) + pass(local) + pass(row)")},
	{"同布局本包与 wire 结构体先传 wire 不串线", genericWireFlowPatch("keep(row) + keep(local) + pass(row) + pass(local)")},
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
// 具名字符串与结构体标签不是整数枚举，cmd/aps-solver 同样受 T5 穷举监管；受控无标签 switch 仅在全部非 default 分支均为
// 同一标识符或字段选择链与枚举常量的 ==（含括号/||）比较时核穷举，多主体或混合条件整条跳过。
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
	switch { // want T5
	case (p == phaseIdle) || (phaseHalt == p):
		s += 10
	}
	switch {
	case (m == wire.ModeA) || (wire.ModeB == m):
		s += 11
	}
	// 混合业务条件或多主体比较整条跳过，不报 T5。
	switch {
	case m == wire.ModeA && n > 0:
		s += 12
	case m == wire.ModeB:
		s += 13
	}
	other := wire.ModeB
	switch {
	case m == wire.ModeA:
		s += 14
	case other == wire.ModeA:
		s += 15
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
	switch req.Mode { // want T5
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

// wireConversionPatch：internal/eval 把含受控资源字段的真实协议结构（TaskInputRow、SolveUnprovenRow、ProjectRequest）
// 与本包同布局镜像结构双向显式转换、经指针转换、容器镜像转换、隐式赋给匿名 struct 变量、传给匿名 struct 形参、作为匿名 struct
// 返回值，以及切片转数组与数组指针承接都报；把 wire 类型原样交给 internal/model 与转换不含资源字段的 WindowInputRow 放行。
var wireConversionPatch = map[string]string{
	"internal/wire/slot.go": `package wire

type TaskInputRow struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}

type SolveUnprovenRow struct {
	IsOperator  bool
	ResourceIdx uint32
}

type WindowInputRow struct {
	StartUs   int64
	EndExclUs int64
}

type DowntimeInputRow struct {
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
	RowID      int64
}

type ProjectRequest struct {
	Tasks     []TaskInputRow
	Windows   []WindowInputRow
	Downtimes []DowntimeInputRow
}
`,
	"internal/model/model.go": `package model

import "aps/solver_go/internal/wire"

// Resources 累计任务行的机台号、停机与未证资源号。
func Resources(f wire.ProjectRequest, u []wire.SolveUnprovenRow) int64 {
	var n int64
	for _, s := range f.Tasks {
		if s.HasMachine {
			n += int64(s.MachineIdx)
		}
	}
	for _, d := range f.Downtimes {
		n += int64(d.MachineIdx) + d.StartUs + d.EndUs + d.RowID
	}
	for _, r := range u {
		if r.IsOperator {
			n += int64(r.ResourceIdx)
		}
	}
	return n
}
`,
	"internal/eval/eval.go": `package eval

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

type mirrorTask struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}

type mirrorWindow struct {
	StartUs   int64
	EndExclUs int64
}

type mirrorProject struct {
	Tasks     []wire.TaskInputRow
	Windows   []wire.WindowInputRow
	Downtimes []wire.DowntimeInputRow
}

// Run 汇总帧里的任务与窗口。
func Run(f wire.ProjectRequest, u []wire.SolveUnprovenRow) int64 {
	total := model.Resources(f, u) + tap(u)
	fr := mirrorProject(f) // want T1
	total += int64(len(fr.Tasks) + len(fr.Windows) + len(fr.Downtimes))
	m := mirrorTask(f.Tasks[0]) // want T1
	back := wire.TaskInputRow(m) // want T1
	p := (*mirrorTask)(&f.Tasks[0]) // want T1
	w := mirrorWindow(f.Windows[0])
	var anon struct {
		HasMachine bool
		MachineIdx uint32
		StartUs    int64
		EndUs      int64
	}
	anon = f.Tasks[0] // want T1
	if m.HasMachine && p.HasMachine && anon.HasMachine {
		total++
	}
	total += m.StartUs + m.EndUs + int64(m.MachineIdx) + back.StartUs + p.StartUs + p.EndUs + int64(p.MachineIdx)
	total += w.EndExclUs - w.StartUs + f.Windows[0].EndExclUs - f.Windows[0].StartUs
	total += anon.StartUs + anon.EndUs + int64(anon.MachineIdx) + sum(f.Tasks[0]) // want T1
	r := relay(f.Tasks[0])
	if r.HasMachine {
		total++
	}
	return total + r.StartUs + r.EndUs + int64(r.MachineIdx)
}

func sum(s struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}) int64 {
	if s.HasMachine {
		return s.StartUs + s.EndUs + int64(s.MachineIdx)
	}
	return s.StartUs
}

func relay(s wire.TaskInputRow) struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
} {
	return s // want T1
}

func tap(u []wire.SolveUnprovenRow) int64 {
	type localUnproven struct {
		IsOperator  bool
		ResourceIdx uint32
	}
	arr := [1]wire.SolveUnprovenRow(u)
	ptr := (*[1]wire.SolveUnprovenRow)(u)
	var copyRow localUnproven = localUnproven(arr[0]) // want T1
	copyPtr := (*localUnproven)(&ptr[0]) // want T1
	var n int64
	if copyRow.IsOperator && copyPtr.IsOperator {
		n++
	}
	return n + int64(copyRow.ResourceIdx+copyPtr.ResourceIdx)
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
	f := wire.ProjectRequest{
		Tasks:   []wire.TaskInputRow{{HasMachine: true, MachineIdx: 1, StartUs: total, EndUs: total}},
		Windows: []wire.WindowInputRow{{StartUs: total, EndExclUs: total}},
	}
	u := []wire.SolveUnprovenRow{{IsOperator: true, ResourceIdx: 1}}
	if !ok || eval.Run(f, u) < 0 {
		os.Exit(1)
	}
}
`,
}

// wireGenericPatch：internal/eval 经类型参数把真实协议结构（TaskInputRow、SolveUnprovenRow、RcMachineTypeInputRow、
// EvalDowntimeQueryRow）与本包镜像互转（双向、经指针类型参数、隐式赋给匿名 struct、~struct 约束与简写约束、带方法的约束、
// 泛型类型的方法与 Go 1.27 泛型方法）、以类型参数字面量写 wire 资源字段（含省略写法 []*T{{...}} 与 map[int]*T{0: {...}}、
// 经嵌入提升的键）、泛型 yield 的迭代函数承接，以及未调用泛型与跨参数关联约束（dep）都报；同一类型参数自赋值、交集排除、
// 不含资源字段的 WindowInputRow、关联约束经校验排除 wire 绑定（neg/neg2/clash）放行；多返回值同一位置按两端类型合并/拆分。
var wireGenericPatch = map[string]string{
	"internal/wire/slot.go": `package wire

type TaskInputRow struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}

type WindowInputRow struct {
	StartUs   int64
	EndExclUs int64
}

type SolveUnprovenRow struct {
	IsOperator  bool
	ResourceIdx uint32
}

type RcMachineTypeInputRow struct {
	MachineIdx  uint32
	WorkTypeIdx uint32
}

type EvalDowntimeQueryRow struct {
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}
`,
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

type mirrorTask struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}

func (m mirrorTask) Key() int64 { return m.StartUs }

type mirrorWindow struct {
	StartUs   int64
	EndExclUs int64
}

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

type D wire.TaskInputRow

func (d D) Key() int64 { return d.StartUs }

type taskShape interface {
	~struct {
		HasMachine bool
		MachineIdx uint32
		StartUs    int64
		EndUs      int64
	}
}

type keyedShape interface {
	taskShape
	Key() int64
}

type onlyMirror interface {
	wire.TaskInputRow | mirrorTask
	mirrorTask | mirrorWindow
}

type Box[T any] struct {
	wire.TaskInputRow
	Extra T
	spare T // want T4
}

type keeper[T taskShape] struct {
	v T
}

// Run 汇总任务、窗口与未证资源。
func Run(s wire.TaskInputRow, sp wire.WindowInputRow, n uint32) int64 {
	m := toMirror(s)
	back := fromMirror[wire.TaskInputRow](m)
	var total int64
	if m.HasMachine {
		total++
	}
	total += m.StartUs + m.EndUs + int64(m.MachineIdx) + int64(len([]wire.TaskInputRow{back}))
	total += build[mirrorTask](n).StartUs + buildAt[mirrorTask](n).StartUs + viaTilde(s).StartUs + viaKeyed(m).StartUs
	anS, anM := anon(s), anon(m)
	if anS.HasMachine {
		total++
	}
	total += viaPointer(&s).StartUs + anS.StartUs + anS.EndUs + int64(anM.MachineIdx) + same(s).StartUs + narrowed(m).StartUs
	sp2 := spanOf(sp)
	var a struct {
		HasMachine bool
		MachineIdx uint32
		StartUs    int64
		EndUs      int64
	}
	var b struct {
		IsOperator  bool
		ResourceIdx uint32
	}
	var c struct {
		HasMachine bool
		MachineIdx uint32
		StartUs    int64
		EndUs      int64
	}
	a, b, c = parts(s) // want T1
	if a.HasMachine && b.IsOperator && c.HasMachine {
		total++
	}
	total += a.StartUs + a.EndUs + int64(a.MachineIdx) + int64(b.ResourceIdx) + c.StartUs + c.EndUs + int64(c.MachineIdx)
	total += sp2.EndExclUs - sp2.StartUs + ptrs[mirrorTask](n)
	total += lastOf(func(yield func(wire.TaskInputRow) bool) { yield(s) }) + boxed(n) + viaShort(s).StartUs + viaDerived(D(s)).StartUs
	total += keeper[mirrorTask]{v: m}.mirrored().StartUs + keeper[mirrorTask]{v: m}.as(s).StartUs
	pr := pair[uint32]{MachineIdx: n, WorkTypeIdx: n}
	wd := window[int64]{MachineIdx: 1, StartUs: 2, EndUs: 3}
	return total + int64(pr.MachineIdx+pr.WorkTypeIdx) + wd.MachineIdx + wd.StartUs + wd.EndUs + idx(n).Key()
}

func toMirror[T wire.TaskInputRow | mirrorTask](v T) mirrorTask {
	return mirrorTask(v) // want T1
}

func fromMirror[T wire.TaskInputRow | mirrorTask](m mirrorTask) T {
	return T(m) // want T1
}

func build[T mirrorTask | wire.TaskInputRow](n uint32) T {
	return T{MachineIdx: n} // want T1
}

func buildAt[T mirrorTask | wire.TaskInputRow](n uint32) T {
	return T{false, n, 0, 0} // want T1
}

func viaTilde[T taskShape](v T) mirrorTask {
	return mirrorTask(v) // want T1
}

func viaKeyed[T keyedShape](v T) wire.TaskInputRow {
	return wire.TaskInputRow(v) // want T1
}

func viaDerived[T keyedShape](v T) mirrorTask {
	return mirrorTask(v) // want T1
}

func viaShort[T ~struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
}](v T) mirrorTask {
	return mirrorTask(v) // want T1
}

func viaPointer[P *wire.TaskInputRow | *mirrorTask](p P) *mirrorTask {
	return (*mirrorTask)(p) // want T1
}

func anon[T wire.TaskInputRow | mirrorTask](v T) struct {
	HasMachine bool
	MachineIdx uint32
	StartUs    int64
	EndUs      int64
} {
	return v // want T1
}

func unused[T wire.TaskInputRow | mirrorTask](v T) mirrorTask { // want T3
	return mirrorTask(v) // want T1
}

func same[T wire.TaskInputRow | mirrorTask](v T) T {
	var w T = v
	return w
}

func narrowed[T onlyMirror](v T) mirrorTask {
	return mirrorTask(v)
}

func spanOf[T wire.WindowInputRow | mirrorWindow](v T) mirrorWindow {
	return mirrorWindow(v)
}

func parts(s wire.TaskInputRow) (wire.TaskInputRow, wire.SolveUnprovenRow, wire.TaskInputRow) {
	return s, wire.SolveUnprovenRow{}, s
}

func ptrs[T wire.TaskInputRow | mirrorTask](n uint32) int64 {
	list := []*T{{MachineIdx: n}} // want T1
	byKey := map[int]*T{0: {MachineIdx: n}} // want T1
	return int64(len(list) + len(byKey))
}

func lastOf[Y ~func(wire.TaskInputRow) bool](seq func(Y)) int64 {
	var last struct {
		HasMachine bool
		MachineIdx uint32
		StartUs    int64
		EndUs      int64
	}
	for last = range seq { // want T1
	}
	if last.HasMachine {
		return last.StartUs + last.EndUs + int64(last.MachineIdx)
	}
	return last.StartUs
}

func boxed(n uint32) int64 {
	b := Box[int64]{MachineIdx: n, Extra: 1} // want T1
	return b.StartUs + b.Extra
}

func (k keeper[T]) mirrored() mirrorTask {
	return mirrorTask(k.v) // want T1
}

func (k keeper[T]) as[U taskShape](u U) mirrorTask {
	return mirrorTask(u) // want T1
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

func keyedBy[K interface{ Key() int64 }, C comparable, T taskShape](k K, c C, v T) mirrorTask { // want T3
	return mirrorTask(v) // want T1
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
	s := wire.TaskInputRow{HasMachine: true, MachineIdx: uint32(total), StartUs: total, EndUs: total}
	sp := wire.WindowInputRow{StartUs: total, EndExclUs: total}
	u := wire.SolveUnprovenRow{IsOperator: true, ResourceIdx: 1}
	pr := wire.RcMachineTypeInputRow{MachineIdx: 1, WorkTypeIdx: 2}
	wd := wire.EvalDowntimeQueryRow{MachineIdx: 1, StartUs: 2, EndUs: 3}
	var sum int64
	if s.HasMachine && u.IsOperator {
		sum++
	}
	sum += s.StartUs + s.EndUs + int64(s.MachineIdx+u.ResourceIdx) + sp.EndExclUs - sp.StartUs
	sum += int64(pr.MachineIdx+pr.WorkTypeIdx+wd.MachineIdx) + wd.StartUs + wd.EndUs
	if !ok || eval.Run(s, sp, uint32(total)) < sum {
		os.Exit(1)
	}
}
`,
}

// wireResourcePatch：未登记 wireResources 的 internal/eval 经指针、嵌入提升、写入、带键与按位置的复合字面量碰真实协议的
// 受控资源字段都报；明确放行字段（OccSubjectInputRow.SourceIdx、PfScanConflictRow.ResourceIdx、PreflightRequest.EvaluateCapacity、
// EvalRequest.OccResourceUnknown、SolveOpRow.WorkTypeIdx）与本包同名字段放行；登记了的 internal/project 与 cmd/aps-solver 不受约束。
var wireResourcePatch = map[string]string{
	"internal/wire/slot.go": `package wire

type GanttSegmentInputRow struct {
	StartUs     int64
	EndUs       int64
	HasMachine  bool
	MachineIdx  uint32
	HasOperator bool
	OperatorIdx uint32
}

type OccSubjectInputRow struct {
	SourceIdx   uint32
	IsOperator  bool
	ResourceIdx uint32
}

type CalOperatorRow struct {
	State uint8
}

type RcOperatorInputRow struct {
	SkillsDeclared bool
}

type PfScanConflictRow struct {
	ResourceIdx uint32
}

type PreflightRequest struct {
	EvaluateCapacity bool
}

type SolveOpRow struct {
	WorkTypeIdx uint32
}

type EvalRequest struct {
	OccResourceUnknown bool
	QualQueries        []GanttSegmentInputRow
	Downtimes          []GanttSegmentInputRow
}

type ProjectRequest struct {
	RcAuthorizations []GanttSegmentInputRow
	GanttSegments    []GanttSegmentInputRow
}
`,
	"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

type local struct {
	MachineIdx uint32
}

type wrapped struct {
	wire.GanttSegmentInputRow
}

// Run 汇总受控字段与放行字段。
func Run(
	e *wire.EvalRequest,
	p *wire.ProjectRequest,
	op wire.RcOperatorInputRow,
	sub wire.OccSubjectInputRow,
	cal wire.CalOperatorRow,
	conf wire.PfScanConflictRow,
	pf wire.PreflightRequest,
	sop wire.SolveOpRow,
	n int64,
) int64 {
	total := n + int64(len(e.QualQueries)) // want T1
	total += int64(len(e.Downtimes)) // want T1
	total += int64(len(p.RcAuthorizations)) // want T1
	if op.SkillsDeclared { // want T1
		total++
	}
	total += int64(sub.ResourceIdx) // want T1
	total += int64(cal.State) // want T1
	// 放行字段：SourceIdx、响应冲突 ResourceIdx、控制开关与普通工序 WorkTypeIdx。
	total += int64(sub.SourceIdx + conf.ResourceIdx + sop.WorkTypeIdx)
	if pf.EvaluateCapacity || e.OccResourceUnknown {
		total++
	}
	for i := range p.GanttSegments {
		s := &p.GanttSegments[i]
		total += s.StartUs + s.EndUs + int64(s.MachineIdx) // want T1
		s.HasOperator = total > 0 // want T1
	}
	w := wrapped{GanttSegmentInputRow: p.GanttSegments[0]}
	l := local{MachineIdx: uint32(total)}
	keyed := wire.GanttSegmentInputRow{StartUs: total, MachineIdx: l.MachineIdx} // want T1
	positional := wire.GanttSegmentInputRow{total, total, false, l.MachineIdx, false, 0} // want T1
	return total + int64(w.MachineIdx) + keyed.StartUs + positional.StartUs // want T1
}
`,
	"internal/project/slots.go": `package project

import "aps/solver_go/internal/wire"

// Machines 累计配了人员的甘特段机台号。
func Machines(e wire.EvalRequest, p wire.ProjectRequest) int64 {
	var n int64
	for _, s := range p.GanttSegments {
		if s.HasMachine && s.HasOperator {
			n += int64(s.MachineIdx + s.OperatorIdx)
		}
	}
	return n + int64(len(e.QualQueries))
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
	e := wire.EvalRequest{}
	p := wire.ProjectRequest{GanttSegments: []wire.GanttSegmentInputRow{{HasMachine: true, MachineIdx: uint32(total), StartUs: total, EndUs: total}}}
	op := wire.RcOperatorInputRow{}
	sub := wire.OccSubjectInputRow{SourceIdx: 1, IsOperator: true, ResourceIdx: 2}
	cal := wire.CalOperatorRow{State: 1}
	conf := wire.PfScanConflictRow{ResourceIdx: 3}
	pf := wire.PreflightRequest{EvaluateCapacity: true}
	sop := wire.SolveOpRow{WorkTypeIdx: 4}
	if !ok || eval.Run(&e, &p, op, sub, cal, conf, pf, sop, total)+project.Machines(e, p) < int64(p.GanttSegments[0].MachineIdx) || !sub.IsOperator {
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

// genericWireFlowPatch：scan[T] 转调 wrap(s)、约束核心类型 ~[]wire.SolveUnprovenRow 的下标读写与 ~*wire.SolveUnprovenRow 的解引用，
// 在 wire 实例下还原成 wire 资源字段报 T1；keep 在 wire 实例下把它转成本包匿名 struct 报 T1。calls 按给定先后把同布局的
// 本包匿名 struct 与 wire.SolveUnprovenRow 传给同一个泛型函数：调用处的形参按各自实参还原，不串线误报。
func genericWireFlowPatch(calls string) map[string]string {
	return map[string]string{
		"internal/wire/lane.go": `package wire

type SolveUnprovenRow struct {
	IsOperator  bool
	ResourceIdx uint32
}
`,
		"internal/eval/eval.go": `package eval

import "aps/solver_go/internal/wire"

func wrap[S ~[]wire.SolveUnprovenRow](s S) int64 {
	return int64(s[0].ResourceIdx) // want T1
}

func scan[T ~[]wire.SolveUnprovenRow](s T) int64 {
	return wrap(s)
}

func write[S ~[]wire.SolveUnprovenRow](s S) {
	s[0].ResourceIdx = 1 // want T1
}

func deref[P ~*wire.SolveUnprovenRow](p P) int64 {
	return int64((*p).ResourceIdx) // want T1
}

func keep[T ~struct {
	IsOperator  bool
	ResourceIdx uint32
}](v T) int64 {
	x := struct {
		IsOperator  bool
		ResourceIdx uint32
	}(v) // want T1
	if x.IsOperator {
		return int64(x.ResourceIdx) + 1
	}
	return int64(x.ResourceIdx)
}

func pass[T any](v T) int64 {
	var w T = v
	_ = w
	return 1
}

// Run 汇总。
func Run(rows []wire.SolveUnprovenRow, row wire.SolveUnprovenRow) int64 {
	var local struct {
		IsOperator  bool
		ResourceIdx uint32
	}
	local.ResourceIdx = uint32(scan(rows) + deref(&rows[0]))
	write(rows)
	n := ` + calls + `
	if local.IsOperator {
		n++
	}
	return n + int64(local.ResourceIdx)
}
`,
		"cmd/aps-solver/main.go": mainCalling("eval.Run([]wire.SolveUnprovenRow{{IsOperator: true, ResourceIdx: 1}}, wire.SolveUnprovenRow{IsOperator: true, ResourceIdx: 1})"),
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
			t.Parallel()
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
			"对具名整数枚举 project.phase 的 switch 没有覆盖常量 project.phaseRun",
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
			"internal/eval 直接读写 wire 资源字段 ResourceIdx",
			"internal/eval 直接读写 wire 资源字段 State",
			"internal/eval 直接读写 wire 资源字段 HasMachine",
			"internal/eval 直接读写 wire 资源字段 MachineIdx",
			"internal/eval 直接读写 wire 资源字段 HasOperator",
			"internal/eval 直接读写 wire 资源字段 OperatorIdx",
		}},
		{wireConversionPatch, "T1", []string{
			"internal/eval 把 wire.TaskInputRow 转换为 eval.mirrorTask，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 eval.mirrorTask 转换为 wire.TaskInputRow，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 *wire.TaskInputRow 转换为 *eval.mirrorTask，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 wire.TaskInputRow 转换为 struct{HasMachine bool; MachineIdx uint32; StartUs int64; EndUs int64}，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 wire.ProjectRequest 转换为 eval.mirrorProject，让 wire 资源字段 Downtimes 与非 wire 结构体字段互相承接",
			"internal/eval 把 wire.SolveUnprovenRow 转换为 eval.localUnproven，让 wire 资源字段 IsOperator、ResourceIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 *wire.SolveUnprovenRow 转换为 *eval.localUnproven，让 wire 资源字段 IsOperator、ResourceIdx 与非 wire 结构体字段互相承接",
		}},
		{wireGenericPatch, "T1", []string{
			// a, b, c = parts(s)：第 1、3 个结果合并成一条，第 2 个结果单独成条，ResourceIdx 不串到 wire.TaskInputRow 名下。
			"internal/eval 把 wire.TaskInputRow 转换为 struct{HasMachine bool; MachineIdx uint32; StartUs int64; EndUs int64}，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 wire.SolveUnprovenRow 转换为 struct{IsOperator bool; ResourceIdx uint32}，让 wire 资源字段 IsOperator、ResourceIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 eval.mirrorTask，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 eval.mirrorTask 转换为 T，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 wire.TaskInputRow，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 P 转换为 *eval.mirrorTask，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 struct{HasMachine bool; MachineIdx uint32; StartUs int64; EndUs int64}，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 U 转换为 eval.mirrorTask，让 wire 资源字段 HasMachine、MachineIdx 与非 wire 结构体字段互相承接",
			"internal/eval 把 T 转换为 eval.pair[I]，让 wire 资源字段 MachineIdx、WorkTypeIdx 与非 wire 结构体字段互相承接",
			"internal/eval 直接读写 wire 资源字段 HasMachine",
			"internal/eval 直接读写 wire 资源字段 MachineIdx",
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
	{"T1", "internal/gatecheckcanary", true, selectsWireField("ResourceIdx")},
	{"T1", "internal/gatecheckcanary", false, selectsWireField("SourceIdx")},
	{"T1", "internal/gatecheckcanary", true, converts("wire.OccSubjectInputRow", "gatecheckcanary.mirrorSubject")},
	{"T1", "internal/gatecheckcanary", false, converts("wire.WindowInputRow", "gatecheckcanary.mirrorWindow")},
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
	ds, err := runCanaryFiles(canaryFiles, goBinary(t), "go1.27")
	if err != nil {
		t.Fatal(err)
	}
	if len(ds) != 0 {
		t.Fatalf("最小金丝雀应全部符合期望：\n%v", ds)
	}
	injected := map[string]string{}
	for _, f := range canaryFiles {
		injected[f.dir+"/"+canaryFileName] = f.source
	}
	prog, err := loadProgram(writeModule(t, nil, injected), goBinary(t), "go1.27", hostTarget)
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
