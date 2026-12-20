package decode

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// demandFrame：批次序派工，65 个批次各一道 1h 自动派工工序（工序 i 在批次 i）；两台设备各有一名授权人员，(机0,人0)、(机1,人1)
// 授权秩相同。第 64 批（工序 63）只能上机 0，第 65 批（工序 64）只能上机 1，其余两台都能上。
func demandFrame() wire.SolveRequest {
	req := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 1}, {1, 1, 1}}}.request()
	req.DispatchMode, req.AutoAssign = wire.SolveDispatchBatchOrder, true
	for i := range 65 {
		req.SolveBatches = append(req.SolveBatches, batch(wire.SolvePriorityNormal, monday+1))
		req.SolveOps = append(req.SolveOps, internalOp(uint32(i), int64(10*(i+1)), 1, 0, hourUs))
	}
	req.SolveOps[63].HasMachine = true
	req.SolveOps[64].HasMachine, req.SolveOps[64].MachineIdx = true, 1
	return req
}

// decodeConfigured 补齐身份列、准入并按请求配置的构造决策解码一趟。
func decodeConfigured(t *testing.T, req wire.SolveRequest) Outcome {
	t.Helper()
	finalize(&req, nil)
	card := cardOf(t, &req)
	return decodeOnce(&card, configured(&req))
}

// machinesOf 是各结果行按派工顺序所用的设备。
func machinesOf(out Outcome) []uint32 {
	var machines []uint32
	for _, r := range out.Results {
		machines = append(machines, r.MachineIdx)
	}
	return machines
}

// TestDemandWindow：资源需求提示只看前 64 条活链。工序 0 在两台设备上都是周一 08:00 完工 09:00、换型 0，窗口是批次 0..63 的链：
// 机 0 挡住第 64 批唯一的配对，机 1 一个也挡不住，于是选机 1；第 65 批的声明在窗口外，看得到它两边就会打平、按设备下标选机 0。
// 此后工序 1 在机 0 上更早完工；工序 2..62 两台设备同时空出，窗口里机 0、机 1 各挡住一条链（第 64、65 批），负荷与授权秩也相同，
// 按设备下标偶数道上机 0、奇数道上机 1；最后两道各上唯一的设备。第 64 批改成两台都能上时，工序 0 两边都挡不住链，选机 0。
func TestDemandWindow(t *testing.T) {
	want := []uint32{1, 0}
	for op := 2; op <= 62; op++ {
		want = append(want, uint32(op%2))
	}
	want = append(want, 0, 1)
	req := demandFrame()
	out := decodeConfigured(t, req)
	if got := machinesOf(out); !slices.Equal(got, want) || out.Metrics.FailedOps != 0 {
		t.Fatalf("派工设备 %v（失败 %d 道），应为 %v", got, out.Metrics.FailedOps, want)
	}
	if first := out.Results[0]; first.OpIdx != 0 || first.StartUs != at(monday, 8) || first.EndUs != at(monday, 9) {
		t.Fatalf("首道结果 %+v", first)
	}
	req.SolveOps[63].HasMachine = false
	if got := decodeConfigured(t, req).Results[0]; got.OpIdx != 0 || got.MachineIdx != 0 {
		t.Fatalf("第 64 批两台都能上时首道结果 %+v，应上机 0", got)
	}
}

// TestDemandWithoutAutoAssign：非自动派工没有资源需求链；全部工序双固定在 (机0,人0) 上，周一到周五排满 40 道，其余越出窗口，每道
// 工序恰有一条结果或失败。
func TestDemandWithoutAutoAssign(t *testing.T) {
	req := demandFrame()
	req.AutoAssign = false
	for i := range req.SolveOps {
		req.SolveOps[i].HasMachine, req.SolveOps[i].MachineIdx, req.SolveOps[i].HasOperator = true, 0, true
	}
	out := decodeConfigured(t, req)
	if len(out.Results) != 40 || len(out.Results)+len(out.Failures) != len(req.SolveOps) {
		t.Fatalf("非自动派工排出 %d 道、失败明细 %d 条", len(out.Results), len(out.Failures))
	}
}

// TestDemandBatchFailure：批次序自动派工里一道失败后，同批的资源需求声明整批作废。两台设备各有一名授权人员、授权秩相同；批次 0 的
// 首道外协越出窗口，次道（只能上机 0）连带跳过，声明随批次作废；批次 1 的工序在两台设备上完工、换型、负荷、授权秩都相同，没有被
// 挡住的声明，按设备下标上机 0。对照：只能上机 0 的工序在尚未派工的批次 2，声明有效，机 0 挡住它唯一的配对，批次 1 退让到机 1。
func TestDemandBatchFailure(t *testing.T) {
	req := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 1}, {1, 1, 1}}}.request()
	req.DispatchMode, req.AutoAssign = wire.SolveDispatchBatchOrder, true
	for range 3 {
		req.SolveBatches = append(req.SolveBatches, batch(wire.SolvePriorityNormal, monday+1))
	}
	onlyMachine0 := internalOp(0, 20, 2, 0, hourUs)
	onlyMachine0.HasMachine = true
	req.SolveOps = []wire.SolveOpRow{externalOp(0, 10, 1, 6*dayUs), onlyMachine0, internalOp(1, 30, 1, 0, hourUs)}
	out := decodeConfigured(t, req)
	if got := machinesOf(out); !slices.Equal(got, []uint32{0}) || out.Results[0].OpIdx != 2 || out.Metrics.FailedOps != 2 {
		t.Fatalf("同批失败后派工设备 %v（结果 %+v，失败 %d 道），批次 1 应上机 0", got, out.Results, out.Metrics.FailedOps)
	}
	req.SolveOps[1].BatchIdx, req.SolveOps[1].Seq = 2, 1
	out = decodeConfigured(t, req)
	if got := machinesOf(out); !slices.Equal(got, []uint32{1, 0}) || out.Metrics.FailedOps != 1 {
		t.Fatalf("声明有效时派工设备 %v（失败 %d 道），批次 1 应退让到机 1", got, out.Metrics.FailedOps)
	}
}

// enumerateDemand 从本卡原始需求链、已排记录和失败记录逐次重建窗口，逐对检查，独立于生产窗口及掩码。
func enumerateDemand(d *decoder, current uint32, pair resourcePair) int {
	failed := make([]bool, len(d.c.Request().SolveBatches))
	for _, f := range d.failures {
		failed[d.c.Request().SolveOps[f.OpIdx].BatchIdx] = true
	}
	live, score := 0, 0
	for _, b := range d.batchOrder {
		if failed[b] {
			continue
		}
		for _, ch := range d.c.DemandChains(b) {
			for _, h := range ch.Members {
				if d.done[h] {
					continue
				}
				if h != current && hitsEveryCandidate(d, h, pair) {
					score++
				}
				live++
				if live == 64 {
					return score
				}
				break
			}
		}
	}
	return score
}

func hitsEveryCandidate(d *decoder, h uint32, pair resourcePair) bool {
	opExclusive := d.c.Capacity(pair.operator) == 1
	for _, p := range d.dec.Pins {
		if p.Op == h {
			return p.Machine == pair.machine || opExclusive && p.Operator == pair.operator
		}
	}
	for _, mc := range d.c.Candidates(int(h)) {
		for _, ro := range mc.Operators {
			if mc.Machine != pair.machine && !(opExclusive && ro.Operator == pair.operator) {
				return false
			}
		}
	}
	return true
}

func TestDemandMasks(t *testing.T) {
	req := demandFrame()
	// 新增 (机0,人1) 使它恰好挡住三对候选。批 0 恰在窗口止点放行，越窗失败时链首 op0 作废，第 65 条链补入。
	req.SolveAuthorizations = slices.Insert(req.SolveAuthorizations, 1, wire.SolveAuthorizationRow{
		MachineIdx: 0, OperatorIdx: 1, IsPrimary: true, SkillLevel: 1,
	})
	req.WindowEndExclUs = at(monday+4, 15)
	req.SolveOps[0] = released(req.SolveOps[0], req.WindowEndExclUs)
	finalize(&req, nil)
	card := cardOf(t, &req)
	ws := NewWorkspace(&card)
	dec := configured(&req)
	for _, pins := range [][]Pin{nil, {{Op: 4, Machine: 1, Operator: 3}}, nil} {
		dec.Pins = pins
		d := &ws.d
		d.reset(&card, &dec)
		d.inject()
		for step := range 2 {
			if step == 1 {
				d.dispatch(d.batchOrderCandidate(0))
				d.failBatchRemainder(0, 0, nil)
			}
			d.refreshDemand()
			expected := []int{1, 63, len(pins) + step}
			for i, p := range []resourcePair{{0, 2}, {0, 3}, {1, 3}} {
				got, want := d.demandScore(1, p), enumerateDemand(d, 1, p)
				if got != want || want != expected[i] {
					t.Fatalf("第 %d 步钉选 %+v 配对 %+v 需求 %d，枚举为 %d，预期 %d", step, pins, p, got, want, expected[i])
				}
			}
		}
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 64 || out.Metrics.FailedOps != 1 {
			t.Fatalf("钉选 %+v 排出 %d 道，失败 %d 道", pins, len(out.Results), out.Metrics.FailedOps)
		}
	}

	// 2 工序同链 complete() 推进链首：旧链首 headBit 归零、新链首接位，同时覆盖 offOperator.distinct == 1 的精确配对。
	// 授权 (机0,人0)、(机1,人0)、(机1,人1) 使未限工序的 offMachine.distinct==2、offOperator.distinct==1（仅 (机1,人0) 挡住全部候选）。
	chainReq := world{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 0}, {1, 0}},
		auths: [][3]int32{{0, 0, 1}, {0, 1, 1}, {1, 1, 1}},
	}.request()
	chainReq.DispatchMode, chainReq.AutoAssign = wire.SolveDispatchBatchOrder, true
	chainReq.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday+1),
		batch(wire.SolvePriorityNormal, monday+1),
	}
	op1 := internalOp(0, 20, 2, 0, hourUs)
	op1.HasOperator, op1.OperatorIdx = true, 1 // 唯一候选 (机1,人1)
	chainReq.SolveOps = []wire.SolveOpRow{
		internalOp(0, 10, 1, 0, hourUs), // 批 0 链首：offOperator.distinct == 1
		op1,                             // 批 0 次道：op0 完成后接任链首
		internalOp(1, 30, 1, 0, hourUs), // 批 1 链首：offOperator.distinct == 1
	}
	finalize(&chainReq, chain(&chainReq))
	chainCard := cardOf(t, &chainReq)
	chainWS := NewWorkspace(&chainCard)
	chainDec := configured(&chainReq)
	cd := &chainWS.d
	cd.reset(&chainCard, &chainDec)
	cd.inject()
	cd.refreshDemand()
	if cd.demand.headBit[0] != 1 || cd.demand.headBit[1] != 0 || cd.demand.headBit[2] != 2 {
		t.Fatalf("初始链首位图 %v，应为 [1 0 2]", cd.demand.headBit)
	}
	allPairs := []resourcePair{{0, 2}, {0, 3}, {1, 2}, {1, 3}}
	for cur := range uint32(3) {
		for _, p := range allPairs {
			got, want := cd.demandScore(cur, p), enumerateDemand(cd, cur, p)
			if got != want {
				t.Fatalf("推进前 current=%d pair=%+v 需求 %d，枚举为 %d", cur, p, got, want)
			}
		}
	}
	if cd.demandScore(0, resourcePair{1, 2}) != 1 || cd.demandScore(1, resourcePair{1, 2}) != 2 {
		t.Fatalf("推进前精确配对 (机1,人0) 应命中两条 offOperator.distinct==1 链首")
	}

	cd.dispatch(cd.batchOrderCandidate(0))
	if cd.demand.headBit[0] != 0 {
		t.Fatalf("complete(0) 后旧链首 headBit 应立即归零，实际 %d", cd.demand.headBit[0])
	}
	cd.refreshDemand()
	if cd.demand.headBit[0] != 0 || cd.demand.headBit[1] != 1 || cd.demand.headBit[2] != 2 {
		t.Fatalf("推进后链首位图 %v，应为 [0 1 2]", cd.demand.headBit)
	}
	for cur := range uint32(3) {
		for _, p := range allPairs {
			got, want := cd.demandScore(cur, p), enumerateDemand(cd, cur, p)
			if got != want {
				t.Fatalf("推进后 current=%d pair=%+v 需求 %d，枚举为 %d", cur, p, got, want)
			}
		}
	}
	if cd.demandScore(0, resourcePair{1, 3}) != 1 || cd.demandScore(1, resourcePair{1, 3}) != 0 || cd.demandScore(2, resourcePair{1, 2}) != 1 {
		t.Fatalf("推进后新链首 op1 接位得分异常")
	}
	chainOut, _ := assertMatchesRef(t, &chainCard, &chainDec, &chainWS)
	if len(chainOut.Results) != 3 || chainOut.Metrics.FailedOps != 0 {
		t.Fatalf("同链推进全量对拍异常：%+v", chainOut)
	}
}
