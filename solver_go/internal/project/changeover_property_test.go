package project

import (
	"fmt"
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// chgDraw 是生成器的取数口：返回 [0, n) 里的一个数。固定种子与模糊测试的字节流各自实现它。
type chgDraw func(n int) int

// chgRandomSource 造一个来源：起止取自少数锚点（并列、首尾相接、±1µs），一部分复制已有物理占用换种类；
// 一道工序在一侧只有一种工种身份（或都缺）；同机不同工序的物理占用终点互不相同（同终点并列交给黄金表），同工序可以同终点。
func chgRandomSource(draw chgDraw, machines, ops int) []wire.ChgArrangementRow {
	anchors := make([]int64, 2+draw(5))
	for i := range anchors {
		anchors[i] = hm(8, 0) + int64(draw(12))*minuteUs + int64(draw(3)-1)
	}
	types := make([]int, ops)
	for op := range types {
		types[op] = draw(4)
		if types[op] == 3 {
			types[op] = chgNoType
		}
	}
	var rows []wire.ChgArrangementRow
	for range draw(13) {
		if len(rows) > 0 && draw(5) == 0 {
			alias := rows[draw(len(rows))]
			alias.Kind = wire.ChgArrangementKind(draw(3))
			rows = append(rows, alias)
			continue
		}
		start, end := anchors[draw(len(anchors))], anchors[draw(len(anchors))]
		start, end = min(start, end), max(start, end)
		if end == start {
			end += minuteUs
		}
		machine, op := draw(machines), draw(ops)
		if draw(9) == 0 {
			machine = chgNoMachine
		}
		r := chgArr(machine, op, types[op], start, end, wire.ChgArrangementKind(draw(3)))
		for slices.ContainsFunc(rows, func(o wire.ChgArrangementRow) bool {
			return o.HasMachine && r.HasMachine && o.MachineIdx == r.MachineIdx && o.EndUs == r.EndUs && o.OperationIdx != r.OperationIdx
		}) {
			r.EndUs++
		}
		rows = append(rows, r)
	}
	ranks := make([]uint32, len(rows))
	for i := range ranks {
		j := draw(i + 1)
		ranks[i] = ranks[j]
		ranks[j] = uint32(i)
	}
	for i := range rows {
		rows[i].SortRank = ranks[i]
	}
	return rows
}

// chgRandomRequest 造 1～3 个来源与 1～5 次扫描；窗口端点多半吸附到安排的起点，范围是随机工序子集。
func chgRandomRequest(draw chgDraw) wire.ProjectRequest {
	machines, ops := 1+draw(3), 1+draw(5)
	sources := make([][]wire.ChgArrangementRow, 1+draw(3))
	var starts []int64
	for k := range sources {
		sources[k] = chgRandomSource(draw, machines, ops)
		for _, r := range sources[k] {
			starts = append(starts, r.StartUs)
		}
	}
	point := func() int64 {
		if len(starts) > 0 && draw(3) != 0 {
			return starts[draw(len(starts))] + int64(draw(3)-1)
		}
		return hm(7, 0) + int64(draw(16))*minuteUs
	}
	var windows []wire.WindowInputRow
	var scans []chgScanSpec
	for range 1 + draw(5) {
		scan := chgScanSpec{source: uint32(draw(len(sources))), window: -1}
		if draw(5) != 0 {
			a, b := point(), point()
			windows = append(windows, chgWindow(min(a, b), max(a, b)))
			scan.window = len(windows) - 1
		}
		for op := range ops {
			if draw(3) != 0 {
				scan.scope = append(scan.scope, uint32(op))
			}
		}
		scans = append(scans, scan)
	}
	return chgRequest(uint32(machines), uint32(ops), windows, sources, scans...)
}

// chgScanView 是一次扫描的结果行与切出的明细。
type chgScanView struct {
	result  wire.ChgScanResultRow
	covered []uint32
	events  [][2]uint32
}

func chgViews(resp wire.ProjectResponse) []chgScanView {
	var out []chgScanView
	covered, events := resp.ChgCovered, resp.ChgEvents
	for _, r := range resp.ChgScanResults {
		v := chgScanView{result: r}
		for _, c := range covered[:r.CoveredCount] {
			v.covered = append(v.covered, c.OperationIdx)
		}
		for _, e := range events[:r.EventCount] {
			v.events = append(v.events, [2]uint32{e.PreviousIdx, e.CurrentIdx})
		}
		covered, events = covered[r.CoveredCount:], events[r.EventCount:]
		out = append(out, v)
	}
	return out
}

func chgSubset(a, b []uint32) bool {
	return !slices.ContainsFunc(a, func(x uint32) bool { return !slices.Contains(b, x) })
}

// TestChgMatchesBruteForce 用固定种子造 3,000 组请求与对拍器逐表比对，并核对这些性质：
// 完整当且仅当没有缺口与冲突、未知工作非零当且仅当不完整；没有无设备安排时窗口 [a,c) 的事件恰是 [a,b) 与 [b,c) 的不交并、
// 成员工序是两半之并；范围扩大时成员与事件只增；追加一条同物理占用的安排不改任何计数与状态。
func TestChgMatchesBruteForce(t *testing.T) {
	r := splitMix{state: 20261214}
	draw := func(n int) int { return r.intn(n) }
	cov := newCoverage("有事件", "有冲突", "无设备阻断", "不完整但有事件", "不可用", "读到报工与历史背景",
		"拆窗两半都有事件", "扩范围新增成员", "别名不改冲突数")
	for i := range 3000 {
		req := chgRandomRequest(draw)
		label := fmt.Sprintf("用例 %d", i)
		resp := chgRequireOracle(t, label, req)
		for j, v := range chgViews(resp) {
			complete := v.result.State == wire.ChgScanComplete
			if complete != (v.result.GapCount == 0 && v.result.ConflictCount == 0) || complete != (v.result.UnknownCount == 0) {
				t.Fatalf("%s 扫描 %d: 状态 %s 与缺口 %d、冲突 %d、未知 %d 不符", label, j, chgStateNames[v.result.State],
					v.result.GapCount, v.result.ConflictCount, v.result.UnknownCount)
			}
			cov.add("有事件", v.result.EventCount > 0)
			cov.add("有冲突", v.result.ConflictCount > 0)
			cov.add("无设备阻断", v.result.ConflictState == wire.ChgConflictUnknown)
			cov.add("不完整但有事件", !complete && v.result.EventCount > 0)
			cov.add("不可用", v.result.State == wire.ChgScanUnavailable)
			cov.add("读到报工与历史背景", v.result.ConsultedRowActuals && v.result.ConsultedBackground)
		}
		chgCheckWindowSplit(t, label, req, draw, cov)
		chgCheckScopeGrowth(t, label, req, cov)
		chgCheckAlias(t, label, req, draw, cov)
	}
	cov.requireAll(t)
}

// chgCheckWindowSplit 在第一个来源没有无设备安排时，取一个切点把窗口一分为二。
func chgCheckWindowSplit(t *testing.T, label string, req wire.ProjectRequest, draw chgDraw, cov *coverage) {
	t.Helper()
	rows := req.ChgArrangements[:req.ChgSources[0].ArrangementCount]
	if len(rows) == 0 || slices.ContainsFunc(rows, func(r wire.ChgArrangementRow) bool { return !r.HasMachine }) {
		return
	}
	a, b, c := hm(7, 0), rows[draw(len(rows))].StartUs, hm(9, 0)
	scope := []uint32{}
	for op := range req.ChgOperationCount {
		scope = append(scope, op)
	}
	split := chgRequest(req.MachineCount, req.ChgOperationCount, []wire.WindowInputRow{chgWindow(a, c), chgWindow(a, b), chgWindow(b, c)},
		[][]wire.ChgArrangementRow{rows}, chgScanSpec{0, 0, scope}, chgScanSpec{0, 1, scope}, chgScanSpec{0, 2, scope})
	views := chgViews(chgRequireOracle(t, label+" 拆窗", split))
	whole, left, right := views[0], views[1], views[2]
	joined := append(slices.Clone(left.events), right.events...)
	slices.SortFunc(joined, func(x, y [2]uint32) int { return int(x[1]) - int(y[1]) })
	wholeEvents := slices.Clone(whole.events)
	slices.SortFunc(wholeEvents, func(x, y [2]uint32) int { return int(x[1]) - int(y[1]) })
	union := slices.Compact(slices.Sorted(slices.Values(append(slices.Clone(left.covered), right.covered...))))
	if !slices.Equal(joined, wholeEvents) || !slices.Equal(union, whole.covered) {
		t.Fatalf("%s: 窗口 [a,c) 的事件 %v / 成员 %v 不等于两半 %v+%v / %v+%v", label, whole.events, whole.covered,
			left.events, right.events, left.covered, right.covered)
	}
	cov.add("拆窗两半都有事件", len(left.events) > 0 && len(right.events) > 0)
}

// chgCheckScopeGrowth 把每次扫描的范围扩成全部工序，成员与事件只增。
func chgCheckScopeGrowth(t *testing.T, label string, req wire.ProjectRequest, cov *coverage) {
	t.Helper()
	grown := req
	grown.ChgScans = slices.Clone(req.ChgScans)
	grown.ChgScopeOperations = nil
	for k := range grown.ChgScans {
		grown.ChgScans[k].ScopeCount = req.ChgOperationCount
		for op := range req.ChgOperationCount {
			grown.ChgScopeOperations = append(grown.ChgScopeOperations, wire.ChgScopeOperationRow{OperationIdx: op})
		}
	}
	before, after := chgViews(chgRequireOracle(t, label, req)), chgViews(chgRequireOracle(t, label+" 扩范围", grown))
	for j := range before {
		eventsBefore, eventsAfter := []uint32{}, []uint32{}
		for _, e := range before[j].events {
			eventsBefore = append(eventsBefore, e[1])
		}
		for _, e := range after[j].events {
			eventsAfter = append(eventsAfter, e[1])
		}
		if !chgSubset(before[j].covered, after[j].covered) || !chgSubset(eventsBefore, eventsAfter) {
			t.Fatalf("%s 扫描 %d: 扩范围后成员 %v→%v、事件 %v→%v 不是只增", label, j, before[j].covered, after[j].covered,
				before[j].events, after[j].events)
		}
		cov.add("扩范围新增成员", len(after[j].covered) > len(before[j].covered))
	}
}

// chgCheckAlias 在第一个来源末尾追加一条与某条机上安排同物理占用的安排（排序名次最大、种类换掉）。
func chgCheckAlias(t *testing.T, label string, req wire.ProjectRequest, draw chgDraw, cov *coverage) {
	t.Helper()
	n := int(req.ChgSources[0].ArrangementCount)
	if n == 0 {
		return
	}
	alias := req.ChgArrangements[draw(n)]
	alias.SortRank, alias.Kind = uint32(n), wire.ChgArrangementKind((int(alias.Kind)+1)%3)
	more := req
	more.ChgSources = slices.Clone(req.ChgSources)
	more.ChgSources[0].ArrangementCount++
	more.ChgArrangements = slices.Insert(slices.Clone(req.ChgArrangements), n, alias)
	before, after := chgViews(chgRequireOracle(t, label, req)), chgViews(chgRequireOracle(t, label+" 加别名", more))
	for j := range before {
		x, y := before[j].result, after[j].result
		if req.ChgScans[j].SourceIdx != 0 {
			continue
		}
		if x.State != y.State || x.ConflictState != y.ConflictState || x.EventCount != y.EventCount ||
			x.ConflictCount != y.ConflictCount || x.UnknownCount != y.UnknownCount || x.CoveredCount != y.CoveredCount ||
			x.GapCount != y.GapCount || x.ConsultedCount != y.ConsultedCount || x.ChangedMachineCount != y.ChangedMachineCount {
			t.Fatalf("%s 扫描 %d: 追加别名改了计数\n之前 %+v\n之后 %+v", label, j, x, y)
		}
		cov.add("别名不改冲突数", x.ConflictCount > 0)
	}
}

// FuzzChgScans 把任意字节解成一组合法请求，与对拍器逐表比对。
func FuzzChgScans(f *testing.F) {
	f.Add([]byte{})
	f.Add([]byte{2, 1, 3, 4, 5, 6, 7, 8, 1, 2, 0, 1, 2, 0, 1, 1, 0, 3, 2, 1, 0, 4, 1, 1, 2, 2, 0, 1})
	f.Add([]byte{0, 0, 4, 2, 2, 2, 2, 2, 9, 0, 0, 1, 0, 0, 2, 0, 0, 3, 0, 1, 1, 1, 1, 1, 1, 0, 0, 0, 1})
	f.Fuzz(func(t *testing.T, data []byte) {
		draw := func(n int) int {
			if len(data) == 0 {
				return 0
			}
			b := int(data[0])
			data = data[1:]
			return b % n
		}
		chgRequireOracle(t, "模糊用例", chgRandomRequest(draw))
	})
}
