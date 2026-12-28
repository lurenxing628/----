package decode

import (
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

func opSet(ops ...int32) slot.BlockerSet {
	var s slot.BlockerSet
	for _, op := range ops {
		s.Ops[s.N] = op
		s.N++
	}
	return s
}

func verifyTraceSlots(t *testing.T, c *model.CardEnv, dec Decision, out *Outcome, trace []OpBlocker) {
	t.Helper()
	rows := c.Request().SolveOps
	d := decoder{
		c: *c, graph: dec.usesGraph(), timelines: make([]slot.Timeline, c.ResourceCount()),
		groups: make([]groupBlock, len(c.Request().SolveExtGroups)),
	}
	for r := range d.timelines {
		d.timelines[r].Init(c.Capacity(model.ResourceID(r)))
	}
	if d.graph {
		d.lower = make([]int64, c.OpCount())
	} else {
		d.progress = make([]int64, len(c.Request().SolveBatches))
	}
	d.injectTiming()
	for _, seed := range c.Seeds() {
		if got := trace[seed.OpIdx]; got != (OpBlocker{0, -1, opSet(), false}) {
			t.Fatalf("种子工序 %d 阻塞项应未计算，实际 %+v", seed.OpIdx, got)
		}
	}
	for _, r := range out.Results {
		op := r.OpIdx
		entry := trace[op]
		if !entry.HasRelease {
			t.Fatalf("已排工序 %d 缺少放行标记：%+v", op, entry)
		}
		if rows[op].External {
			continue
		}
		m, p := c.ResultResources(r)
		probe := d.probe(op, resourcePair{m, p}, 0)
		probe.ReleaseUs = entry.ReleaseUs
		if probe.WorkUs > 0 {
			s, mb, ob := slot.PlaceWithBlockers(c, probe, &d.timelines[m], &d.timelines[p])
			if s.Outcome != slot.Placed || s.StartUs != r.StartUs || s.EndUs != r.EndUs {
				t.Fatalf("工序 %d 复放槽位 %+v 与解码结果 [%d, %d) 不一致", op, s, r.StartUs, r.EndUs)
			}
			if mb != entry.MachBlocker || ob != entry.OperBlockers {
				t.Fatalf("工序 %d 复放阻塞者 (%d, %+v) 与 trace (%d, %+v) 不一致", op, mb, ob, entry.MachBlocker, entry.OperBlockers)
			}
			d.occupy(m, p, r.StartUs, r.EndUs, int32(op))
		}
	}
	for _, f := range out.Failures {
		entry := trace[f.OpIdx]
		if f.HasSourceOp {
			if entry != (OpBlocker{0, -1, opSet(), false}) {
				t.Fatalf("连带失败工序 %d（码 %v）应保持未计算态，实际 %+v", f.OpIdx, f.Code, entry)
			}
			continue
		}
		if !entry.HasRelease || entry.MachBlocker != -1 || entry.OperBlockers.N != 0 {
			t.Fatalf("根因失败工序 %d 阻塞项异常：%+v", f.OpIdx, entry)
		}
	}
}

func TestTraceBlockers(t *testing.T) {
	req := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 0}}}.request()
	req.GraphSearchEnabled = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityNormal, monday)}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, hourUs), 0, 0),
		groupMember(0, 20, 2, 0), groupMember(0, 30, 3, 0),
		fixed(internalOp(0, 40, 4, 0, 0), 0, 0),
		fixed(internalOp(1, 50, 1, 0, hourUs), 0, 0),
		fixed(internalOp(1, 60, 2, 0, 8*hourUs), 0, 0),
	}
	req.WindowEndExclUs = at(monday+1, 0)
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: hourUs}}
	req.SolveOutside = []wire.SolveOutsideRow{{OpID: 900, StartUs: at(monday, 8), EndUs: at(monday, 9)}}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	want := []OpBlocker{
		{at(monday, 8), 4, opSet(4), true},
		{at(monday, 11), -1, opSet(), true}, {at(monday, 11), -1, opSet(), true},
		{at(monday, 12), -1, opSet(), true},
		{at(monday, 8), -1, opSet(), true},
		{at(monday, 10), -1, opSet(), true},
	}
	batchOrder := decisionFor(&req, wire.SolveDispatchBatchOrder)
	batchOrder.BatchOrder = []uint32{1, 0}
	ranked := configured(&req)
	ranked.GraphRanks = []uint32{1, 2, 3, 4, 0, 5}
	for _, dec := range []Decision{batchOrder, ranked} {
		out := decodeOnce(&card, dec)
		if len(out.Results) != 5 || len(out.Failures) != 1 || out.Failures[0].OpIdx != 5 {
			t.Fatalf("预期只失败工序 5，实际 %+v", out)
		}
		got := TraceBlockers(&card, dec, &out)
		if !slices.Equal(got, want) {
			t.Fatalf("决策 %+v，阻塞表 %+v，期望 %+v", dec, got, want)
		}
		verifyTraceSlots(t, &card, dec, &out, got)
	}
}

func TestTraceBlockersDistinctResources(t *testing.T) {
	req := world{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 0}, {1, 0}},
		auths: [][3]int32{{0, 0, 0}, {1, 0, 1}, {0, 1, 1}, {1, 1, 0}},
	}.request()
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday),
		batch(wire.SolvePriorityNormal, monday+1),
		batch(wire.SolvePriorityNormal, monday+2),
		batch(wire.SolvePriorityNormal, monday+3),
		batch(wire.SolvePriorityNormal, monday+4),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, 2*hourUs), 0, 0),
		fixed(internalOp(1, 20, 1, 0, 2*hourUs), 1, 1),
		fixed(internalOp(2, 30, 1, 0, hourUs), 0, 1),
		fixed(internalOp(3, 40, 1, 0, hourUs), 0, 0),
		fixed(internalOp(4, 50, 1, 0, hourUs), 1, 1),
	}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	want := []OpBlocker{
		{at(monday, 8), -1, opSet(), true},
		{at(monday, 8), -1, opSet(), true},
		{at(monday, 8), 0, opSet(1), true},
		{at(monday, 8), 2, opSet(), true},
		{at(monday, 8), -1, opSet(2), true},
	}
	batchOrder := decisionFor(&req, wire.SolveDispatchBatchOrder)
	batchOrder.BatchOrder = []uint32{0, 1, 2, 3, 4}
	linearSgs := configured(&req)
	for _, dec := range []Decision{batchOrder, linearSgs} {
		out := decodeOnce(&card, dec)
		if len(out.Results) != 5 || len(out.Failures) != 0 {
			t.Fatalf("决策 %+v 预期全部排出，实际 %+v", dec, out)
		}
		got := TraceBlockers(&card, dec, &out)
		if got[2].OperBlockers.N != 1 || got[2].MachBlocker == got[2].OperBlockers.Ops[0] {
			t.Fatalf("工序 2 预期独立机台与人员阻塞，实际 %+v", got[2])
		}
		if !slices.Equal(got, want) {
			t.Fatalf("决策 %+v，阻塞表 %+v，期望 %+v", dec, got, want)
		}
		verifyTraceSlots(t, &card, dec, &out, got)
	}
}

func TestTraceBlockersSeedsGraphAndLinear(t *testing.T) {
	req := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 0}}}.request()
	req.GraphSearchEnabled = true
	req.WindowEndExclUs = at(monday+1, 0)
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday),
		batch(wire.SolvePriorityNormal, monday+1),
	}
	req.SolveOps = []wire.SolveOpRow{
		seedOp(internalOp(0, 10, 1, 0, 0)),
		fixed(internalOp(0, 20, 2, 0, 2*hourUs), 0, 0),
		fixed(internalOp(0, 30, 3, 0, 6*hourUs), 0, 0),
		fixed(internalOp(0, 40, 4, 0, hourUs), 0, 0),
		fixed(internalOp(1, 50, 1, 0, hourUs), 0, 0),
	}
	req.SolveSeeds = []wire.SolveSeedRow{internalSeed(0, 0, 0, at(monday, 8), at(monday, 10))}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	want := []OpBlocker{
		{0, -1, opSet(), false},
		{at(monday, 10), -1, opSet(), true},
		{at(monday, 12), -1, opSet(), true},
		{0, -1, opSet(), false},
		{at(monday, 8), 1, opSet(1), true},
	}
	linearSgs := configured(&req)
	ranked := configured(&req)
	ranked.GraphRanks = []uint32{0, 0, 2, 3, 1}
	for _, dec := range []Decision{linearSgs, ranked} {
		out := decodeOnce(&card, dec)
		if len(out.Results) != 2 || len(out.Failures) != 2 {
			t.Fatalf("决策 %+v 预期 2 排 2 败，实际 %+v", dec, out)
		}
		got := TraceBlockers(&card, dec, &out)
		if !slices.Equal(got, want) {
			t.Fatalf("决策 %+v，阻塞表 %+v，期望 %+v", dec, got, want)
		}
		verifyTraceSlots(t, &card, dec, &out, got)
	}
}

func TestTraceBlockersRankedGraphConvergence(t *testing.T) {
	req := world{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 0}, {1, 0}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
	}.request()
	req.GraphSearchEnabled = true
	req.WindowEndExclUs = at(monday+1, 0)
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 16 * hourUs}}
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday),
		batch(wire.SolvePriorityNormal, monday+1),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, 2*hourUs), 0, 0),
		groupMember(0, 20, 2, 0),
		groupMember(0, 30, 3, 0),
		fixed(internalOp(0, 40, 4, 0, hourUs), 0, 0),
		fixed(internalOp(1, 50, 1, 0, hourUs), 1, 1),
	}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	dec := configured(&req)
	dec.GraphRanks = []uint32{0, 0, 1, 2, 0}
	out := decodeOnce(&card, dec)
	if len(out.Results) != 2 || len(out.Failures) != 3 {
		t.Fatalf("预期 2 排 3 败，实际 %+v", out)
	}
	var sawGraphBlocked, sawSkipped bool
	for _, f := range out.Failures {
		if f.HasSourceOp && f.Code == wire.SolveFailGraphBlockedAfterFailure {
			sawGraphBlocked = true
		}
		if f.HasSourceOp && f.Code == wire.SolveFailSkippedAfterBatchFailure {
			sawSkipped = true
		}
	}
	if !sawGraphBlocked || !sawSkipped {
		t.Fatalf("预期同时命中图阻塞与批内跳过，实际 %+v", out.Failures)
	}
	want := []OpBlocker{
		{at(monday, 8), -1, opSet(), true},
		{at(monday, 10), -1, opSet(), true},
		{0, -1, opSet(), false},
		{0, -1, opSet(), false},
		{at(monday, 8), -1, opSet(), true},
	}
	got := TraceBlockers(&card, dec, &out)
	if !slices.Equal(got, want) {
		t.Fatalf("带秩图阻塞表 %+v，期望 %+v", got, want)
	}
	verifyTraceSlots(t, &card, dec, &out, got)
}

func TestTraceBlockersGraphFixedSuccessorOrderConflict(t *testing.T) {
	req := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 0}}}.request()
	req.GraphSearchEnabled = true
	req.WindowEndExclUs = at(monday+1, 0)
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday+1),
		batch(wire.SolvePriorityCritical, monday),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, 5*hourUs), 0, 0),
		seedOp(externalOp(0, 20, 2, hourUs)),
		fixed(internalOp(1, 30, 1, 0, 2*hourUs), 0, 0),
	}
	req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(1, at(monday, 14), at(monday, 15))}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	dec := configured(&req)
	dec.GraphRanks = []uint32{1, 2, 0}
	out := decodeOnce(&card, dec)
	if len(out.Results) != 1 || out.Metrics.FailedOps != 1 {
		t.Fatalf("预期 1 排且失败计数为 1，实际 results=%+v metrics=%+v", out.Results, out.Metrics)
	}
	var sawConflict, sawDeadline bool
	for _, f := range out.Failures {
		switch f.Code {
		case wire.SolveFailGraphFixedSuccessorOrderConflict:
			sawConflict = sawConflict || (f.OpIdx == 0 && !f.HasSourceOp)
		case wire.SolveFailFixedSuccessorDeadline:
			sawDeadline = sawDeadline || (f.OpIdx == 0 && !f.HasSourceOp)
		}
	}
	if !sawConflict || !sawDeadline {
		t.Fatalf("预期同时记录固定后继顺序冲突与越截止失败，实际 %+v", out.Failures)
	}
	got := TraceBlockers(&card, dec, &out)
	want := []OpBlocker{
		{at(monday, 8), -1, opSet(), true},
		{0, -1, opSet(), false},
		{at(monday, 8), -1, opSet(), true},
	}
	if !slices.Equal(got, want) {
		t.Fatalf("顺序冲突阻塞表 %+v，期望 %+v", got, want)
	}
	verifyTraceSlots(t, &card, dec, &out, got)
}

// TestTraceBlockersExtGroupFailure 核同批可移动合并外协组触及固定后继截止失败时的放行回放：
// 同批可移动合并外协组 {1,2} 共享成员 2 的固定后继截止 12:00；前道 0 被批 1 推至 10..11 后，
// 整组在 11..13 越过 12:00，成员 1 记根因失败（ReleaseUs=11:00）且同组成员 2 连带跳过，不出现半组排出半组失败。
func TestTraceBlockersExtGroupFailure(t *testing.T) {
	req := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 0}}}.request()
	req.GraphSearchEnabled = true
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday+1),
		batch(wire.SolvePriorityCritical, monday),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, hourUs), 0, 0),
		groupMember(0, 20, 2, 0),
		groupMember(0, 30, 3, 0),
		seedOp(externalOp(0, 40, 4, hourUs)),
		fixed(internalOp(1, 50, 1, 0, 2*hourUs), 0, 0),
	}
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 2 * hourUs}}
	req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(3, at(monday, 12), at(monday, 13))}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	want := []OpBlocker{
		{at(monday, 8), 4, opSet(4), true},
		{at(monday, 11), -1, opSet(), true},
		{0, -1, opSet(), false},
		{0, -1, opSet(), false},
		{at(monday, 8), -1, opSet(), true},
	}
	batchOrder := decisionFor(&req, wire.SolveDispatchBatchOrder)
	batchOrder.BatchOrder = []uint32{1, 0}
	ranked := configured(&req)
	ranked.GraphRanks = []uint32{1, 2, 3, 4, 0}
	for _, dec := range []Decision{batchOrder, ranked} {
		out := decodeOnce(&card, dec)
		if len(out.Results) != 2 {
			t.Fatalf("决策 %+v 预期仅排出 op4 与 op0（整组 1/2 均不排出），实际 %+v", dec, out)
		}
		var sawDeadline bool
		for _, f := range out.Failures {
			if f.OpIdx == 1 && !f.HasSourceOp && f.Code == wire.SolveFailFixedSuccessorDeadline {
				sawDeadline = true
			}
		}
		if !sawDeadline {
			t.Fatalf("决策 %+v 预期成员 1 命中组固定后继截止根失败，实际 %+v", dec, out.Failures)
		}
		got := TraceBlockers(&card, dec, &out)
		if !slices.Equal(got, want) {
			t.Fatalf("决策 %+v，阻塞表 %+v，期望 %+v", dec, got, want)
		}
		verifyTraceSlots(t, &card, dec, &out, got)
	}
}

// TestTraceBlockersMultiMachineOperator：人员 0 容量 K=2，三台设备上的三道工序共用人员 0，前两道 08:00 并行无阻塞，
// 第三道被推至 10:00 且 OperBlockers 同时收集 {0, 1}。
func TestTraceBlockersMultiMachineOperator(t *testing.T) {
	req := world{
		machines: 3, operators: 1,
		types: [][2]uint32{{0, 0}, {1, 0}, {2, 0}},
		auths: [][3]int32{{0, 0, 0}, {0, 1, 0}, {0, 2, 0}},
	}.request()
	req.CalOperators[0].MaxMachines = 2
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday),
		batch(wire.SolvePriorityNormal, monday+1),
		batch(wire.SolvePriorityNormal, monday+2),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, 2*hourUs), 0, 0),
		fixed(internalOp(1, 20, 1, 0, 2*hourUs), 1, 0),
		fixed(internalOp(2, 30, 1, 0, hourUs), 2, 0),
	}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	dec := decisionFor(&req, wire.SolveDispatchBatchOrder)
	dec.BatchOrder = []uint32{0, 1, 2}
	out := decodeOnce(&card, dec)
	if len(out.Results) != 3 || out.Results[0].StartUs != at(monday, 8) || out.Results[1].StartUs != at(monday, 8) ||
		out.Results[2].StartUs != at(monday, 10) {
		t.Fatalf("K=2 期望前两道并行、第三道 10:00 开工，实际 %+v", out.Results)
	}
	got := TraceBlockers(&card, dec, &out)
	want := []OpBlocker{
		{at(monday, 8), -1, opSet(), true},
		{at(monday, 8), -1, opSet(), true},
		{at(monday, 8), -1, opSet(0, 1), true},
	}
	if !slices.Equal(got, want) {
		t.Fatalf("K=2 阻塞表 %+v，期望 %+v", got, want)
	}
	verifyTraceSlots(t, &card, dec, &out, got)
}

// TestTraceBlockersMultiMachineExcludesConcurrentOpAtShiftTarget：K=2 人员授权 3 台设备，工序 0(M0 [08:00,09:00))、
// 工序 1(M1 [08:00,09:00))、工序 2(M0 [09:00,10:00)) 依次落定后，工序 3(M2, 2h) 初始尝试 [08:00,10:00) 被推至
// to=09:00 < endUs=10:00 落定 [09:00,11:00)；其人员阻塞集合精确为 {0, 1}，绝不含 09:00 同时开工并行的工序 2。
func TestTraceBlockersMultiMachineExcludesConcurrentOpAtShiftTarget(t *testing.T) {
	req := world{
		machines: 3, operators: 1,
		types: [][2]uint32{{0, 0}, {1, 0}, {2, 0}},
		auths: [][3]int32{{0, 0, 0}, {0, 1, 0}, {0, 2, 0}},
	}.request()
	req.CalOperators[0].MaxMachines = 2
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday),
		batch(wire.SolvePriorityNormal, monday+1),
		batch(wire.SolvePriorityNormal, monday+2),
		batch(wire.SolvePriorityNormal, monday+3),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, hourUs), 0, 0),
		fixed(internalOp(1, 20, 1, 0, hourUs), 1, 0),
		fixed(internalOp(2, 30, 1, 0, hourUs), 0, 0),
		fixed(internalOp(3, 40, 1, 0, 2*hourUs), 2, 0),
	}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	dec := decisionFor(&req, wire.SolveDispatchBatchOrder)
	dec.BatchOrder = []uint32{0, 1, 2, 3}
	out := decodeOnce(&card, dec)
	if len(out.Results) != 4 ||
		out.Results[0].StartUs != at(monday, 8) || out.Results[0].EndUs != at(monday, 9) ||
		out.Results[1].StartUs != at(monday, 8) || out.Results[1].EndUs != at(monday, 9) ||
		out.Results[2].StartUs != at(monday, 9) || out.Results[2].EndUs != at(monday, 10) ||
		out.Results[3].StartUs != at(monday, 9) || out.Results[3].EndUs != at(monday, 11) {
		t.Fatalf("槽位不符，实际 %+v", out.Results)
	}
	got := TraceBlockers(&card, dec, &out)
	if got[3].MachBlocker != -1 || got[3].OperBlockers != opSet(0, 1) {
		t.Fatalf("工序 3 阻塞者应为 (-1, {0,1}) 且不含并行工序 2，实际 %+v", got[3])
	}
	verifyTraceSlots(t, &card, dec, &out, got)
}
