package search

import (
	"cmp"
	"fmt"
	"math/rand/v2"
	"runtime"
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 求解全链路的合法域模糊测试：种子选一个样例车间底座，再在协议值域内随机化求解配置与批次属性，经真实准入、卡派生、搜索与发布复核
// 跑 Run，核结果与 GOMAXPROCS 无关、预算账自洽、出卡结构成立、每张有效卡的最终安排可执行。

// searchFuzzBases 是模糊测试的车间底座，种子按 seed mod len 选取：线性、外协与合并外协组、分件工艺图、种子与停机与范围外实占、不可
// 移动的种子批次、两机车间（被拒、不完整与完整解码并存），以及有底盘的随机铺开、黄金样例与受挤老批次（含不自动派工）。底座经
// hostShaped 归一到宿主编帧口径后，带钉死种子的底座也是有底盘请求。
var searchFuzzBases = []func(rng *rand.Rand) wire.SolveRequest{
	func(rng *rand.Rand) wire.SolveRequest { return scenarioRequest(1+rng.IntN(5), 1+rng.IntN(3)) },
	func(*rand.Rand) wire.SolveRequest { return fxFlowShop() },
	func(*rand.Rand) wire.SolveRequest { return fxPieceShop() },
	func(*rand.Rand) wire.SolveRequest { return fxCapShop() },
	func(*rand.Rand) wire.SolveRequest { return fxMixedFlowShop() },
	func(rng *rand.Rand) wire.SolveRequest {
		shops := []func() wire.SolveRequest{partialShop, unknownShop, completableShop, rejectingShop, processShop, tradeoffShop}
		return shops[rng.IntN(len(shops))]()
	},
	fuzzChassisRequest,
	func(rng *rand.Rand) wire.SolveRequest {
		cases := chassisCases()
		return cases[rng.IntN(len(cases))].req
	},
	func(rng *rand.Rand) wire.SolveRequest { return squeezedRequest(rng.IntN(2) == 0) },
}

// fuzzChassisRequest 是 chassisRequest 底座上随机铺开的有底盘请求：1..4 个批次各 1..3 道串行自制（工种 0/1、1..4 小时），批次 0
// 总在在用底盘里、其余随机；底盘批次的每道工序都有一条底盘候选，按工序次序在能做该工种的机台与任一人员上首尾相接地铺在每日
// 08:00-17:00 班内。约六分之一的候选落在做不了该工种的机台上（机台能力在底盘版本之后变了），由卡派生判为底盘不可行。
func fuzzChassisRequest(rng *rand.Rand) wire.SolveRequest {
	batches := make([]chassisBatch, 1+rng.IntN(4))
	for b := range batches {
		ops := make([]chassisOp, 1+rng.IntN(3))
		for k := range ops {
			ops[k] = chassisOp{work: uint32(rng.IntN(2)), hours: int64(1 + rng.IntN(4))}
		}
		batches[b] = chassisBatch{wire.SolvePriority(rng.IntN(3)), int32(rng.IntN(4)), b == 0 || rng.IntN(2) == 0, ops}
	}
	req := chassisRequest(batches)
	// scenarioRequest 的机台 0 只做工种 0、机台 2 只做工种 1、机台 1 两种都做；人员 0..2 在三台机台上都有授权。
	capable := [2][]uint32{{0, 1}, {1, 2}}
	var machineFree, operatorFree [3]int64
	var fills []wire.SolveFillRow
	predEnd := int64(0)
	for i, op := range req.SolveOps {
		if op.PredCount == 0 {
			predEnd = 8
		}
		if !req.SolveBatches[op.BatchIdx].InChassis {
			continue
		}
		m := capable[op.WorkTypeIdx][rng.IntN(2)]
		if rng.IntN(6) == 0 {
			m = 2 - 2*op.WorkTypeIdx
		}
		o := uint32(rng.IntN(3))
		hours := op.WorkUs / hourUs
		start := max(predEnd, machineFree[m], operatorFree[o])
		if day, h := start/24, start%24; h < 8 {
			start = day*24 + 8
		} else if h+hours > 17 {
			start = (day+1)*24 + 8
		}
		end := start + hours
		machineFree[m], operatorFree[o], predEnd = end, end, end
		fills = append(fills, chassisFill(uint32(i), m, o, start, end))
	}
	slices.SortFunc(fills, func(a, b wire.SolveFillRow) int {
		return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.OpIdx, b.OpIdx))
	})
	req.SolveFills = fills
	return req
}

// searchFuzzRequest 由种子确定地生成一帧合法求解请求：底座取 searchFuzzBases[seed mod 底座数]，算法按 seed / 底座数 的奇偶在贪心与
// improve 间交替（快速档）；主目标、派工模式、规则、排序策略、图搜索开关与加权量化权重在协议值域内随机取，各批次的优先级随机、有
// 交期的批次交期随机落在日历首个可查询日之后的一周内或改为无交期。
func searchFuzzRequest(seed uint64) wire.SolveRequest {
	rng := rand.New(rand.NewPCG(seed, 0x9e3779b97f4a7c15))
	n := uint64(len(searchFuzzBases))
	req := searchFuzzBases[seed%n](rng)
	hostShaped(&req)
	req.AlgoMode = []wire.SolveAlgoMode{wire.SolveAlgoGreedy, wire.SolveAlgoImprove}[seed/n%2]
	req.SearchDepthTier = wire.SolveDepthFast
	req.Objective = wire.SolveObjective(1 + rng.IntN(4))
	req.DispatchMode = wire.SolveDispatchMode(1 + rng.IntN(2))
	req.DispatchRule = wire.SolveDispatchRule(1 + rng.IntN(3))
	req.SortStrategy = wire.SolveSortStrategy(1 + rng.IntN(4))
	req.GraphSearchEnabled = rng.IntN(2) == 0
	if rng.IntN(2) == 0 {
		req.PriorityWeight, req.DueWeight = uint16(rng.IntN(402)), 160
	} else {
		req.PriorityWeight, req.DueWeight = uint16(rng.IntN(2)), 0
	}
	for i := range req.SolveBatches {
		b := &req.SolveBatches[i]
		b.Priority = wire.SolvePriority(rng.IntN(3))
		if b.HasDueDay {
			b.DueDay = req.CalFirstDay + 1 + int32(rng.IntN(7))
			if rng.IntN(5) == 0 {
				b.HasDueDay, b.DueDay = false, 0
			}
		}
	}
	return req
}

// hostShaped 把底座归一到宿主编帧口径（solve_wire.encode_solve_request）：窗口止点是整日零点；硬底自制种子的工时为 0；没有暂停
// 放行的零工时待排自制工序是点事件候选；钉死种子出自上一版在用底盘，所在批次是在用底盘批次；在用底盘批次带底盘版本完工，即它的
// 底盘候选与种子里最晚的完工（底座不含延后行）；分件身份是 (批次, 分件)，按它升序重新编号，批间不共享分件下标。
func hostShaped(req *wire.SolveRequest) {
	if rest := req.WindowEndExclUs % dayUs; rest != 0 {
		req.WindowEndExclUs += dayUs - rest
	}
	ops := req.SolveOps
	var pieces [][2]uint32
	for i := range ops {
		op := &ops[i]
		if op.Role == wire.SolveOpHardSeed && !op.External {
			op.WorkUs = 0
		}
		if op.Role == wire.SolveOpPending && !op.External && !op.HasExecRelease && op.WorkUs == 0 {
			op.PointEligible = true
		}
		if op.HasPiece {
			pieces = append(pieces, [2]uint32{op.BatchIdx, op.PieceIdx})
		}
	}
	byPiece := func(a, b [2]uint32) int { return cmp.Or(cmp.Compare(a[0], b[0]), cmp.Compare(a[1], b[1])) }
	slices.SortFunc(pieces, byPiece)
	pieces = slices.Compact(pieces)
	for i := range ops {
		if op := &ops[i]; op.HasPiece {
			k, _ := slices.BinarySearchFunc(pieces, [2]uint32{op.BatchIdx, op.PieceIdx}, byPiece)
			op.PieceIdx = uint32(k)
		}
	}
	finish := make([]int64, len(req.SolveBatches))
	dated := make([]bool, len(req.SolveBatches))
	for _, s := range req.SolveSeeds {
		b := ops[s.OpIdx].BatchIdx
		if s.Kind == wire.SolveSeedPinned {
			req.SolveBatches[b].InChassis = true
		}
		finish[b], dated[b] = max(finish[b], s.EndUs), true
	}
	for _, fl := range req.SolveFills {
		b := ops[fl.OpIdx].BatchIdx
		finish[b], dated[b] = max(finish[b], fl.EndUs), true
	}
	for b := range req.SolveBatches {
		if row := &req.SolveBatches[b]; row.InChassis && dated[b] && !row.HasBaselineFinish {
			row.HasBaselineFinish, row.BaselineFinishUs = true, finish[b]
		}
	}
}

// searchFuzzCoverage 是一次核对命中的形态与核对量，种子语料须让每一项都非零、且有部分失败的有效卡；completeCards 是没有失败的
// 有效卡数，arrangedOps 是有效卡上有安排的活动工序数。
type searchFuzzCoverage struct {
	chassis, representative, piece, linear, greedy, improve, validCards, completeCards, arrangedOps, busyIntervals int
}

func (c *searchFuzzCoverage) add(o searchFuzzCoverage) {
	c.chassis += o.chassis
	c.representative += o.representative
	c.piece += o.piece
	c.linear += o.linear
	c.greedy += o.greedy
	c.improve += o.improve
	c.validCards += o.validCards
	c.completeCards += o.completeCards
	c.arrangedOps += o.arrangedOps
	c.busyIntervals += o.busyIntervals
}

// checkSearchSeed 对种子生成的请求跑完整求解并核：① 准入放行；② GOMAXPROCS = 1 与 4 的结果体与进度帧逐字节相同；③ 实耗不超过预算，
// 三个方向的已用之和等于实耗、配额之和等于预算；④ 至少出一张卡；有底盘时出卡满足 checkChassisInvariants，无底盘时全是业务代表卡，
// 有有效卡时必有推荐且推荐卡有效；被拒卡零底盘（rejectedBare）；⑤ 结果行与保留底盘按各卡的计数逐卡取完、没有剩余；每张有效卡的最终
// 安排满足 checkCardArrangement，且有安排的活动工序数加卡上失败工序数等于活动工序总数。
func checkSearchSeed(t *testing.T, seed uint64) searchFuzzCoverage {
	t.Helper()
	req := searchFuzzRequest(seed)
	frame, rejection, ok := model.AdmitFrame(&req)
	if !ok {
		t.Fatalf("种子 %d：生成的请求被准入拒绝 %+v", seed, rejection)
	}
	var cov searchFuzzCoverage
	if frame.StrategyCards() {
		cov.chassis = 1
	} else {
		cov.representative = 1
	}
	if frame.PieceGraph() {
		cov.piece = 1
	} else {
		cov.linear = 1
	}
	if req.AlgoMode == wire.SolveAlgoGreedy {
		cov.greedy = 1
	} else {
		cov.improve = 1
	}

	var body []byte
	var frames []wire.SolveProgress
	var resp wire.SolveResponse
	for _, procs := range []int{1, 4} {
		old := runtime.GOMAXPROCS(procs)
		got, prog := solveRun(t, req)
		runtime.GOMAXPROCS(old)
		enc := wire.EncodeSolveResponse(got)
		if body == nil {
			body, frames, resp = enc, prog, got
			continue
		}
		if !slices.Equal(enc, body) || !slices.Equal(prog, frames) {
			t.Fatalf("种子 %d：GOMAXPROCS=%d 的结果体或进度帧与 GOMAXPROCS=1 不同", seed, procs)
		}
	}

	if resp.ProcConsumedDecodes > resp.ProcBudgetDecodes || len(resp.ProcDirections) != dirCount {
		t.Fatalf("种子 %d：实耗 %d、预算 %d、方向 %d 行", seed, resp.ProcConsumedDecodes, resp.ProcBudgetDecodes, len(resp.ProcDirections))
	}
	var used, allotted uint32
	for _, d := range resp.ProcDirections {
		used += d.ConsumedDecodes
		allotted += d.AllottedDecodes
	}
	if used != resp.ProcConsumedDecodes || allotted != resp.ProcBudgetDecodes {
		t.Fatalf("种子 %d：方向已用之和 %d、配额之和 %d，应等于实耗 %d 与预算 %d", seed, used, allotted, resp.ProcConsumedDecodes,
			resp.ProcBudgetDecodes)
	}

	if len(resp.SolveCards) == 0 {
		t.Fatalf("种子 %d：没有出卡", seed)
	}
	if frame.StrategyCards() {
		checkChassisInvariants(t, fmt.Sprint("种子 ", seed), &resp)
	} else {
		for k, c := range resp.SolveCards {
			if c.Role != wire.SolveCardBusinessRepresentative {
				t.Fatalf("种子 %d：无底盘请求的卡 %d 角色 %d", seed, k, c.Role)
			}
		}
		valid := slices.ContainsFunc(resp.SolveCards, func(c wire.SolveCardRow) bool { return c.PubStatus == wire.SolvePubValid })
		if valid != resp.HasSelectedCard || resp.HasSelectedCard && resp.SolveCards[resp.SelectedCardIdx].PubStatus != wire.SolvePubValid {
			t.Fatalf("种子 %d：有有效卡 %t，推荐 %t:%d", seed, valid, resp.HasSelectedCard, resp.SelectedCardIdx)
		}
	}
	activeOps := 0
	for _, op := range req.SolveOps {
		if op.Role != wire.SolveOpInactive {
			activeOps++
		}
	}
	results, fills := resp.SolveResults, resp.SolveCardFills
	for k := range resp.SolveCards {
		c := &resp.SolveCards[k]
		own, kept := results[:c.ResultCount], fills[:c.FillCount]
		results, fills = results[c.ResultCount:], fills[c.FillCount:]
		if c.PubStatus == wire.SolvePubRejected {
			if !rejectedBare(c) {
				t.Fatalf("种子 %d：被拒卡 %d 带了底盘 %d、急单 %d、结果 %d 或资源事实 %+v", seed, k, c.FillCount, c.RushCount,
					c.ResultCount, factsOf(c))
			}
			continue
		}
		ops, busy := checkCardArrangement(t, &req, kept, own)
		if ops+int(c.FailedOps) != activeOps {
			t.Fatalf("种子 %d：有效卡 %d 安排了 %d 道活动工序、失败 %d 道，活动工序共 %d 道", seed, k, ops, c.FailedOps, activeOps)
		}
		cov.validCards++
		if c.FailedOps == 0 {
			cov.completeCards++
		}
		cov.arrangedOps += ops
		cov.busyIntervals += busy
	}
	if len(results) != 0 || len(fills) != 0 {
		t.Fatalf("种子 %d：按各卡计数取完后还剩结果行 %d 条、保留底盘 %d 条", seed, len(results), len(fills))
	}
	return cov
}

// cardSpan 是资源时间线上的一段 [startUs, endUs)；fixed 是范围外实占或设备停机，不是卡上的安排。
type cardSpan struct {
	startUs, endUs int64
	fixed          bool
}

// checkCardArrangement 核一张有效卡的最终安排：硬底种子、本卡保留的底盘候选 kept 与本卡结果 own 合起来每道工序至多一份安排；同一
// 设备或人员上，卡上安排的正长区间与别的安排、范围外实占、设备停机两两不交；有安排的工序的每个活动前道都有安排且完工不晚于它开工；
// 同一合并外协组的成员同起同止。返回有安排的活动工序数与参与资源核对的正长安排区间数。
func checkCardArrangement(t *testing.T, req *wire.SolveRequest, kept []wire.SolveCardFillRow, own []wire.SolveResultRow) (int, int) {
	t.Helper()
	spans := map[uint32]cardSpan{}
	machines := make([][]cardSpan, req.MachineCount)
	operators := make([][]cardSpan, req.OperatorCount)
	planned := 0
	place := func(op uint32, startUs, endUs int64, hasMachine bool, machine uint32, hasOperator bool, operator uint32) {
		if _, dup := spans[op]; dup {
			t.Fatalf("工序 %d 在同一张卡上有两份安排", op)
		}
		s := cardSpan{startUs: startUs, endUs: endUs}
		spans[op] = s
		if endUs <= startUs {
			return
		}
		if hasMachine {
			machines[machine] = append(machines[machine], s)
			planned++
		}
		if hasOperator {
			operators[operator] = append(operators[operator], s)
			planned++
		}
	}
	for _, s := range req.SolveSeeds {
		place(s.OpIdx, s.StartUs, s.EndUs, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx)
	}
	for _, k := range kept {
		fl := &req.SolveFills[k.FillIdx]
		place(fl.OpIdx, fl.StartUs, fl.EndUs, fl.HasMachine, fl.MachineIdx, fl.HasOperator, fl.OperatorIdx)
	}
	for _, r := range own {
		place(r.OpIdx, r.StartUs, r.EndUs, r.HasMachine, r.MachineIdx, r.HasOperator, r.OperatorIdx)
	}
	for _, o := range req.SolveOutside {
		machines[o.MachineIdx] = append(machines[o.MachineIdx], cardSpan{o.StartUs, o.EndUs, true})
		operators[o.OperatorIdx] = append(operators[o.OperatorIdx], cardSpan{o.StartUs, o.EndUs, true})
	}
	for _, d := range req.Downtimes {
		machines[d.MachineIdx] = append(machines[d.MachineIdx], cardSpan{d.StartUs, d.EndUs, true})
	}
	for kind, timelines := range [][][]cardSpan{machines, operators} {
		for r, line := range timelines {
			for i, a := range line {
				for _, b := range line[i+1:] {
					if !(a.fixed && b.fixed) && a.startUs < b.endUs && b.startUs < a.endUs {
						t.Fatalf("资源（0 设备 1 人员）%d/%d 上 %+v 与 %+v 重叠", kind, r, a, b)
					}
				}
			}
		}
	}
	at := uint32(0)
	arranged := 0
	groups := map[uint32]cardSpan{}
	for i, op := range req.SolveOps {
		preds := req.SolvePreds[at : at+op.PredCount]
		at += op.PredCount
		s, has := spans[uint32(i)]
		if !has {
			continue
		}
		if op.Role != wire.SolveOpInactive {
			arranged++
		}
		for _, p := range preds {
			pred := &req.SolveOps[p.PredOpIdx]
			if pred.Role == wire.SolveOpInactive {
				continue
			}
			ps, ok := spans[p.PredOpIdx]
			// 同一合并外协组的成员是同一段外协周期（下面核同起同止），组内前后道不比完工与开工。
			sameGroup := op.HasExtGroup && pred.HasExtGroup && op.ExtGroupIdx == pred.ExtGroupIdx
			if !ok || !sameGroup && ps.endUs > s.startUs {
				t.Fatalf("工序 %d %+v 的前道 %d 未安排（%t）或晚于它开工 %+v", i, s, p.PredOpIdx, !ok, ps)
			}
		}
		if op.HasExtGroup {
			if g, seen := groups[op.ExtGroupIdx]; seen && g != s {
				t.Fatalf("合并外协组 %d 的成员 %d 安排 %+v，组内先前成员 %+v", op.ExtGroupIdx, i, s, g)
			}
			groups[op.ExtGroupIdx] = s
		}
	}
	return arranged, planned
}

// searchFuzzSeeds 让 seed mod 底座数取遍全部底座、奇偶取遍贪心与 improve（种子 0..17）。
var searchFuzzSeeds = func() []uint64 {
	seeds := make([]uint64, 2*len(searchFuzzBases))
	for i := range seeds {
		seeds[i] = uint64(i)
	}
	return seeds
}()

// TestSearchFuzzSeedsCoverEveryShape：模糊测试的种子语料覆盖有底盘与无底盘、分件与线性、贪心与 improve，且确有有效卡、没有失败与
// 部分失败的有效卡、有安排的工序与参与资源核对的正长区间。
func TestSearchFuzzSeedsCoverEveryShape(t *testing.T) {
	var cov searchFuzzCoverage
	for _, seed := range searchFuzzSeeds {
		cov.add(checkSearchSeed(t, seed))
	}
	t.Logf("覆盖 %+v", cov)
	if cov.chassis == 0 || cov.representative == 0 || cov.piece == 0 || cov.linear == 0 || cov.greedy == 0 || cov.improve == 0 ||
		cov.validCards == 0 || cov.completeCards == 0 || cov.completeCards == cov.validCards || cov.arrangedOps == 0 ||
		cov.busyIntervals == 0 {
		t.Fatalf("种子语料覆盖不全：%+v", cov)
	}
}

// FuzzSearchDeterminismAndValidity 是求解全链路的合法域模糊入口（核对见 checkSearchSeed）。
func FuzzSearchDeterminismAndValidity(f *testing.F) {
	for _, seed := range searchFuzzSeeds {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, seed uint64) {
		checkSearchSeed(t, seed)
	})
}
