package model

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// proveHoliday 是人员 o 在 [from, to] 各日的个人休息日（整日替换为 0 分钟、两类许可都关）。
func proveHoliday(o uint32, from, to int32) []wire.CalPersonalDayRow {
	var rows []wire.CalPersonalDayRow
	for d := from; d <= to; d++ {
		rows = append(rows, wire.CalPersonalDayRow{OperatorIdx: o, Day: d, Holiday: true, EffBp: 10000})
	}
	return rows
}

// proveCandidates 是测试用的候选：预设了人员的自制待排行只有该人员（设备取预设或机台 0），其余自制待排行是机台 0 上的全部三名人员。
func proveCandidates(f *Frame) [][]MachineCandidate {
	ops := f.Request().SolveOps
	out := make([][]MachineCandidate, len(ops))
	for i, op := range ops {
		if op.External || op.Role != wire.SolveOpPending {
			continue
		}
		if op.HasOperator {
			out[i] = proveCand(f, op.MachineIdx, op.OperatorIdx)
		} else {
			out[i] = proveCand(f, 0, 0, 1, 2)
		}
	}
	return out
}

// proveCand 是机台 machine 上按给定人员下标的一台候选设备。
func proveCand(f *Frame, machine uint32, operators ...uint32) []MachineCandidate {
	mc := MachineCandidate{Machine: ResourceID(machine)}
	for _, o := range operators {
		mc.Operators = append(mc.Operators, RankedOperator{Operator: f.operatorID(o)})
	}
	return []MachineCandidate{mc}
}

// proveRun 按保留底盘 fills 的固定端点证明一张卡：待排是 Pending 行去掉保留底盘。
func proveRun(f *Frame, fills []uint32, candidates [][]MachineCandidate, prior proveResult) proveResult {
	windows := f.boundWindows(fills)
	pending := make([]bool, f.OpCount())
	for i, op := range f.Request().SolveOps {
		pending[i] = op.Role == wire.SolveOpPending && !windows.rows[i].seeded
	}
	res, _ := f.proveCard(proveInput{pending: pending, candidates: candidates, windows: windows, prior: prior})
	return res
}

// proveFormat 是证明结论的可读快照：预隔离行按结论顺序，之后是有排除人员的行（人员写人员下标）。
func proveFormat(f *Frame, res proveResult) string {
	var lines []string
	for _, r := range res.rows {
		var s string
		switch r.Code {
		case wire.SolvePreExcludeCalendarNoWorkingTime:
			s = fmt.Sprintf("行%d 视界内无工作时间", r.OpIdx)
		case wire.SolvePreExcludeFixedSuccessorDeadline:
			s = fmt.Sprintf("行%d 越过截止%s", r.OpIdx, boundClock(r.DeadlineUs))
			if r.HasEstimatedEnd {
				s += " 估算完工" + boundClock(r.EstimatedEndUs)
			}
		case wire.SolvePreExcludePredecessorExcluded:
			s = fmt.Sprintf("行%d 前道已隔离 源头行%d", r.OpIdx, r.RootOpIdx)
		}
		if r.HasDeadline != (r.Code == wire.SolvePreExcludeFixedSuccessorDeadline) ||
			r.HasRootOp != (r.Code == wire.SolvePreExcludePredecessorExcluded) {
			s += " 字段有无不符"
		}
		lines = append(lines, s)
	}
	for i, people := range res.exhausted {
		if len(people) > 0 {
			var idx []uint32
			for _, o := range people {
				idx = append(idx, uint32(o)-f.machineCount)
			}
			lines = append(lines, fmt.Sprintf("行%d 排除人员%v", i, idx))
		}
	}
	return strings.Join(lines, "\n")
}

// proveChainRequest：批次 0（普通）行0→1→2→3→4：行0 自制预设人员 1（两周全休），行1 自制自动派工，行2 外协 2 小时，行3 是钉死外协
// 种子 [d1 08:00, d1 10:00)，行4 自制预设人员 0。批次 1（急件）：行5 自制自动派工；行6 自制预设人员 0、3 小时，后道行7 是钉死外协
// 种子 [d0 10:00, d0 12:00)，另一后道行8 待排外协。
func proveChainRequest() wire.SolveRequest {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs, HasMachine: true, HasOperator: true, OperatorIdx: 1},
		{Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs},
		{Role: wire.SolveOpPending, External: true, Seq: 3, WorkUs: 2 * hourUs},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 4},
		{Role: wire.SolveOpPending, Seq: 5, WorkUs: hourUs, HasMachine: true, HasOperator: true},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 2, WorkUs: 3 * hourUs, HasMachine: true, MachineIdx: 1, HasOperator: true},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, External: true, Seq: 3},
		{BatchIdx: 1, Role: wire.SolveOpPending, External: true, Seq: 4, WorkUs: hourUs},
	}, [][]uint32{nil, {0}, {1}, {2}, {3}, nil, nil, {6}, {6}})
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 3, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 8), EndUs: at(monday+1, 10)},
		{OpIdx: 7, Kind: wire.SolveSeedPinned, StartUs: at(monday, 10), EndUs: at(monday, 12)},
	}
	req.CalPersonalDays = proveHoliday(1, monday-1, monday+13)
	return req
}

// TestProveChain：自身失败的行沿必经后道级联隔离（源头是首个失败者），固定种子不受前道隔离影响、照常给后道下界；自动派工工序
// 只记视界内无班段的人员；预隔离行按名次最小优先的拓扑推进顺序，与工序行号无关。
func TestProveChain(t *testing.T) {
	f := boundAdmit(t, proveChainRequest())
	res := proveRun(&f, nil, proveCandidates(&f), proveResult{})
	boundExpect(t, "按工序名次", proveFormat(&f, res), strings.Join([]string{
		"行0 视界内无工作时间",
		"行1 前道已隔离 源头行0",
		"行2 前道已隔离 源头行0",
		"行6 越过截止d0 10:00 估算完工d0 11:00",
		"行8 前道已隔离 源头行6",
		"行5 排除人员[1]",
	}, "\n"))
	want := []bool{true, true, true, false, false, false, true, false, true}
	if !slices.Equal(res.excluded, want) {
		t.Fatalf("隔离集 %v，应为 %v", res.excluded, want)
	}
	req := proveChainRequest()
	for i := range req.SolveOps {
		req.SolveOps[i].RefRank = uint32((i + 4) % len(req.SolveOps))
	}
	f = boundAdmit(t, req)
	boundExpect(t, "批次 1 名次在前", proveFormat(&f, proveRun(&f, nil, proveCandidates(&f), proveResult{})), strings.Join([]string{
		"行6 越过截止d0 10:00 估算完工d0 11:00",
		"行8 前道已隔离 源头行6",
		"行0 视界内无工作时间",
		"行1 前道已隔离 源头行0",
		"行2 前道已隔离 源头行0",
		"行5 排除人员[1]",
	}, "\n"))
}

// TestLatestFinishAcrossGroupAndRelax：行2、3 合并外协，只有行3 通向固定后道；行1 预设人员周二休息，松弛后可换人周二开工。
func TestLatestFinishAcrossGroupAndRelax(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpPending, Seq: 1, External: true, WorkUs: hourUs},
		{Role: wire.SolveOpPending, Seq: 2, HasOperator: true, WorkUs: 2 * hourUs},
		{Role: wire.SolveOpPending, Seq: 3, External: true, HasExtGroup: true},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 1, External: true, HasExtGroup: true},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 2, External: true, WorkUs: hourUs},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, Seq: 3, External: true},
	}, [][]uint32{nil, {0}, {1}, nil, {3}, {4}})
	req.SolveBatches[1].HasDueDay, req.SolveBatches[1].DueDay = true, monday+1
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 2 * hourUs}}
	req.SolveSeeds = []wire.SolveSeedRow{{OpIdx: 5, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 13), EndUs: at(monday+1, 14)}}
	req.CalPersonalDays = proveHoliday(0, monday+1, monday+1)
	f := boundAdmit(t, req)
	card := f.Card(CardSpec{})
	relaxed := card.Relax([]uint32{1})
	for i, want := range []int64{at(monday, 14), at(monday+1, 10), at(monday+1, 12), at(monday+1, 12), at(monday+1, 13)} {
		if got, ok := card.LatestFinish(i); !ok || got != want {
			t.Fatalf("行%d 最迟完工 %s (%t)，应为 %s", i, boundClock(got), ok, boundClock(want))
		}
	}
	if got, ok := relaxed.LatestFinish(0); !ok || got != at(monday+1, 8) {
		t.Fatalf("松弛后行0 最迟完工 %s (%t)，应为 d1 08:00", boundClock(got), ok)
	}
}

// proveReferenceTopology 是证明拓扑的参照：节点按行号建、成员排成 OrderRank 序，每步线性挑外部前道节点都已交出的名次最小节点。
func proveReferenceTopology(f *Frame, active, movable []bool) []Supernode {
	ops := f.Request().SolveOps
	var nodes []Supernode
	nodeOf := map[int]int{}
	for row := range ops {
		if !active[row] {
			continue
		}
		k := len(nodes)
		for j, nd := range nodes {
			if movable[row] && nd.Group && f.Group(nd.Members[0]).Idx == f.Group(row).Idx {
				k = j
			}
		}
		if k == len(nodes) {
			nodes = append(nodes, Supernode{Group: movable[row]})
		}
		nodes[k].Members = append(nodes[k].Members, row)
		nodeOf[row] = k
	}
	rank := make([]uint32, len(nodes))
	for k := range nodes {
		slices.SortFunc(nodes[k].Members, func(a, b int) int { return int(ops[a].OrderRank) - int(ops[b].OrderRank) })
		rank[k] = ^uint32(0)
		for _, m := range nodes[k].Members {
			rank[k] = min(rank[k], ops[m].RefRank)
			for _, p := range f.Preds(m) {
				if active[p] && nodeOf[int(p)] != k && !slices.Contains(nodes[k].Outside, int(p)) {
					nodes[k].Outside = append(nodes[k].Outside, int(p))
				}
			}
		}
	}
	emitted := make([]bool, len(nodes))
	var out []Supernode
	for {
		best := -1
		for k, nd := range nodes {
			ready := !emitted[k] && !slices.ContainsFunc(nd.Outside, func(p int) bool { return !emitted[nodeOf[p]] })
			if ready && (best < 0 || rank[k] < rank[best]) {
				best = k
			}
		}
		if best < 0 {
			return out
		}
		emitted[best] = true
		out = append(out, nodes[best])
	}
}

// proveRandom 是一帧随机请求（boundRandom 之上）：人员 0 全勤，人员 1 两周全休，人员 2 周一至周三休息；活动的自制与单道外协工时
// 1～40 小时，活动自制行一半预设人员；候选是一到三名随机人员。
func proveRandom(next func(int) int, n int) (wire.SolveRequest, func(f *Frame) [][]MachineCandidate) {
	req := boundRandom(next, n)
	for i := range req.SolveOps {
		op := &req.SolveOps[i]
		if op.Role == wire.SolveOpInactive {
			continue
		}
		if !op.HasExtGroup {
			op.WorkUs = int64(1+next(40)) * hourUs
		}
		if !op.External && next(2) == 0 {
			op.HasMachine, op.HasOperator, op.OperatorIdx = true, true, uint32(next(3))
		}
	}
	req.CalPersonalDays = append(proveHoliday(1, monday-1, monday+13), proveHoliday(2, monday, monday+2)...)
	picks := make([][]uint32, n)
	for i := range picks {
		picks[i] = []uint32{uint32(next(3)), uint32(next(3)), uint32(next(3))}[:1+next(3)]
	}
	return req, func(f *Frame) [][]MachineCandidate {
		out := proveCandidates(f)
		for i, op := range f.Request().SolveOps {
			if out[i] != nil && !op.HasOperator {
				out[i] = proveCand(f, 0, picks[i]...)
			}
		}
		return out
	}
}

// TestProveTopologyReference：随机工艺图、合并外协组、保留底盘与预隔离上，证明拓扑（活跃行 = 本卡固定安排与未隔离的待排行，活跃
// 非固定的外协组成员收缩；成员按 OrderRank、外部活跃前道去重保序）与名次最小优先的拓扑序同线性参照一致；收缩后成环的节点及其下游
// 不出现。
func TestProveTopologyReference(t *testing.T) {
	next := boundNext(99)
	groups, cycles, isolated := 0, 0, 0
	for round := 0; round < 400; round++ {
		req := boundRandom(next, 1+next(14))
		for i, rank := range boundRand(next, len(req.SolveOps)) {
			req.SolveOps[i].RefRank = uint32(rank)
		}
		f := boundAdmit(t, req)
		var fills []uint32
		for k := range req.SolveFills {
			if next(2) == 0 {
				fills = append(fills, uint32(k))
			}
		}
		windows := f.boundWindows(fills)
		n := f.OpCount()
		pending, excluded := make([]bool, n), make([]bool, n)
		active, movable := make([]bool, n), make([]bool, n)
		for i, op := range req.SolveOps {
			seeded := windows.rows[i].seeded
			pending[i] = op.Role == wire.SolveOpPending && !seeded
			excluded[i] = pending[i] && next(5) == 0
			active[i] = seeded || pending[i] && !excluded[i]
			movable[i] = active[i] && !seeded && op.External && op.HasExtGroup
			if excluded[i] {
				isolated++
			}
		}
		got := f.proveNodes(proveInput{pending: pending, windows: windows}, excluded)
		want := proveReferenceTopology(&f, active, movable)
		if !slices.EqualFunc(got, want, supernodeEqual) {
			t.Fatalf("第 %d 轮：得 %s，参照 %s", round, supernodeFormat(got), supernodeFormat(want))
		}
		total, live := 0, 0
		for _, nd := range want {
			total += len(nd.Members)
			if nd.Group && len(nd.Members) > 1 {
				groups++
			}
		}
		for _, a := range active {
			if a {
				live++
			}
		}
		if total < live {
			cycles++
		}
	}
	if groups == 0 || cycles == 0 || isolated == 0 {
		t.Fatalf("随机样本没有覆盖多成员组、收缩成环或预隔离：%d %d %d", groups, cycles, isolated)
	}
}

// TestProveInvariants：随机卡与随机再证起点上，证明结论满足：隔离集恰是起点隔离集与本次新增行；新增行只隔离本卡尚未隔离的待排行、
// 各行至多一次；级联行的源头是更早的自身失败行，且就是它所在超节点外部前道（OrderRank × 宿主序）里首个被隔离者的源头；外部前道有
// 被隔离者的超节点整体被级联隔离；自身失败行的外部前道都未被隔离。
func TestProveInvariants(t *testing.T) {
	next := boundNext(4242)
	cascades, selfFails, relaxed := 0, 0, 0
	for round := 0; round < 300; round++ {
		req, cands := proveRandom(next, 1+next(14))
		f := boundAdmit(t, req)
		var fills []uint32
		for k := range req.SolveFills {
			if next(2) == 0 {
				fills = append(fills, uint32(k))
			}
		}
		prior := proveResult{}
		if next(2) == 0 {
			prior = proveRun(&f, fills, cands(&f), proveResult{})
			relaxed += len(prior.rows)
		}
		res := proveRun(&f, fills, cands(&f), prior)
		windows := f.boundWindows(fills)
		n := f.OpCount()
		if !slices.Equal(res.rows[:len(prior.rows)], prior.rows) {
			t.Fatalf("第 %d 轮：起点的预隔离行被改写", round)
		}
		excluded := slices.Clone(prior.excluded)
		if excluded == nil {
			excluded = make([]bool, n)
		}
		active, movable := make([]bool, n), make([]bool, n)
		for i, op := range req.SolveOps {
			pending := op.Role == wire.SolveOpPending && !windows.rows[i].seeded
			active[i] = windows.rows[i].seeded || pending && !excluded[i]
			movable[i] = active[i] && !windows.rows[i].seeded && op.External && op.HasExtGroup
		}
		at := map[uint32]int{}
		for k, r := range res.rows[len(prior.rows):] {
			if !active[r.OpIdx] || windows.rows[r.OpIdx].seeded || excluded[r.OpIdx] {
				t.Fatalf("第 %d 轮：隔离了非活跃待排行或重复隔离 %+v", round, r)
			}
			excluded[r.OpIdx] = true
			at[r.OpIdx] = k
		}
		if !slices.Equal(excluded, res.excluded) {
			t.Fatalf("第 %d 轮：隔离集 %v 与预隔离行 %v 不符", round, res.excluded, res.rows)
		}
		root := func(q int) uint32 {
			if r := res.rows[len(prior.rows)+at[uint32(q)]]; r.HasRootOp {
				return r.RootOpIdx
			}
			return uint32(q)
		}
		for _, nd := range proveReferenceTopology(&f, active, movable) {
			first := slices.IndexFunc(nd.Outside, func(q int) bool { return res.excluded[q] })
			if windows.rows[nd.Members[0]].seeded {
				continue
			}
			for _, m := range nd.Members {
				k, hit := at[uint32(m)]
				if first < 0 {
					if hit && res.rows[len(prior.rows)+k].Code == wire.SolvePreExcludePredecessorExcluded {
						t.Fatalf("第 %d 轮：行 %d 没有被隔离的外部前道却被级联", round, m)
					}
					if hit {
						selfFails++
					}
					continue
				}
				r := res.rows[len(prior.rows)+k]
				q := nd.Outside[first]
				if !hit || r.Code != wire.SolvePreExcludePredecessorExcluded || r.RootOpIdx != root(q) || at[uint32(q)] >= k {
					t.Fatalf("第 %d 轮：行 %d 应按外部前道 %d 级联（源头 %d），得 %+v", round, m, q, root(q), r)
				}
				cascades++
			}
		}
		card := f.Card(CardSpec{Fills: fills})
		for _, nd := range proveReferenceTopology(&f, active, movable) {
			if !nd.Group || windows.rows[nd.Members[0]].seeded || card.proof.excluded[nd.Members[0]] {
				continue
			}
			var minFin int64
			hasFin := false
			for _, m := range nd.Members {
				if fin, ok := card.LatestFinish(m); ok && (!hasFin || fin < minFin) {
					minFin, hasFin = fin, true
				}
			}
			if !hasFin {
				continue
			}
			wantUpper := minFin - req.SolveExtGroups[req.SolveOps[nd.Members[0]].ExtGroupIdx].TotalUs
			for _, q := range nd.Outside {
				if card.IsSeed(q) || card.proof.excluded[q] {
					continue
				}
				if qFin, qOK := card.LatestFinish(q); !qOK || qFin > wantUpper {
					t.Fatalf("第 %d 轮：外协组前道 %d 最迟完工 (%d, %v) 未扣除组周期，上界应 <= %d", round, q, qFin, qOK, wantUpper)
				}
			}
		}
	}
	if cascades == 0 || selfFails == 0 || relaxed == 0 {
		t.Fatalf("随机样本覆盖不足：级联 %d、自身失败 %d、再证起点行 %d", cascades, selfFails, relaxed)
	}
}
