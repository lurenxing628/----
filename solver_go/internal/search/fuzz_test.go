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

// searchFuzzBases 是模糊测试的车间底座，种子按 seed mod len 选取：线性、外协与合并外协组、种子与停机与范围外实占、不可
// 移动的种子批次、两机车间（被拒、不完整与完整解码并存），以及有底盘的随机铺开、黄金样例与受挤老批次（含不自动派工）。底座经
// hostShaped 归一到宿主编帧口径后，带钉死种子的底座也是有底盘请求。
var searchFuzzBases = []func(rng *rand.Rand) wire.SolveRequest{
	func(rng *rand.Rand) wire.SolveRequest { return scenarioRequest(1+rng.IntN(5), 1+rng.IntN(3)) },
	func(*rand.Rand) wire.SolveRequest { return fxFlowShop() },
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
	// 一人多机有底盘饱和底座：3 批各 1 道工序均预设人员 0（K=2），前两批在用底盘同刻占机台 0/1 并行保留，第 3 批做工种 1（机台 2 空闲）仅受人员 K=2 饱和约束。
	func(*rand.Rand) wire.SolveRequest {
		req := scenarioRequest(3, 1)
		req.CalOperators[0].MaxMachines = 2
		for i := range req.SolveOps {
			req.SolveOps[i].WorkUs = 2 * hourUs
			req.SolveOps[i].HasOperator, req.SolveOps[i].OperatorIdx = true, 0
		}
		req.SolveOps[2].WorkTypeIdx = 1
		req.SolveBatches[0].InChassis, req.SolveBatches[1].InChassis = true, true
		req.SolveFills = []wire.SolveFillRow{
			chassisFill(0, 0, 0, 8, 10),
			chassisFill(1, 1, 0, 8, 10),
		}
		return req
	},
	// 一人多机新排并行 + 实绩/续占多分段 + 范围外实占底座：人员 0（K=2）；
	// 工序 0 为 2 段 Completed 实绩（[6,7) m0/o1 + [7,8) m0/o0）；
	// 工序 1 为 2 段 Continuation（[7,8) 历史 m1/o0 + [8,10) 续占末段 m0/o0）；
	// 工序 2（待排，工种 1，预设人员 0）与工序 3（待排，工种 0，预设人员 0）各需 2h，不写死排入先后：
	// [8,10) 恰有一道在空闲机台与续占末段（m0/o0）同人异机并行，另一道在 [10,12) 与未绑定卡内工序的 SolveOutside（OpID=9001，[10,12) m1/o0）同人异机并行。
	func(*rand.Rand) wire.SolveRequest {
		req := scenarioRequest(4, 1)
		req.CalOperators[0].MaxMachines = 2
		// 工序 0：Completed 多分段
		op0 := &req.SolveOps[0]
		op0.Role = wire.SolveOpHardSeed
		op0.HasFirstStart, op0.FirstStartUs = true, dayBase+6*hourUs
		// 工序 1：Continuation 历史分段 + 续占末段
		op1 := &req.SolveOps[1]
		op1.Role = wire.SolveOpHardSeed
		op1.HasFirstStart, op1.FirstStartUs = true, dayBase+7*hourUs
		// 工序 2 & 3：待排自制，预设人员 0
		req.SolveOps[2].WorkTypeIdx, req.SolveOps[2].WorkUs = 1, 2*hourUs
		req.SolveOps[2].HasOperator, req.SolveOps[2].OperatorIdx = true, 0
		req.SolveOps[3].WorkTypeIdx, req.SolveOps[3].WorkUs = 0, 2*hourUs
		req.SolveOps[3].HasOperator, req.SolveOps[3].OperatorIdx = true, 0
		req.SolveSeeds = []wire.SolveSeedRow{
			{
				OpIdx: 0, Kind: wire.SolveSeedCompleted, StartUs: dayBase + 6*hourUs, EndUs: dayBase + 8*hourUs,
				HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0, SegCount: 2,
			},
			{
				OpIdx: 1, Kind: wire.SolveSeedContinuation, StartUs: dayBase + 8*hourUs, EndUs: dayBase + 10*hourUs,
				HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0, SegCount: 2,
			},
		}
		req.SolveSeedSegs = []wire.SolveSeedSegRow{
			{StartUs: dayBase + 6*hourUs, EndUs: dayBase + 7*hourUs, MachineIdx: 0, OperatorIdx: 1},
			{StartUs: dayBase + 7*hourUs, EndUs: dayBase + 8*hourUs, MachineIdx: 0, OperatorIdx: 0},
			{StartUs: dayBase + 7*hourUs, EndUs: dayBase + 8*hourUs, MachineIdx: 1, OperatorIdx: 0},
			{StartUs: dayBase + 8*hourUs, EndUs: dayBase + 10*hourUs, MachineIdx: 0, OperatorIdx: 0},
		}
		req.SolveOutside = []wire.SolveOutsideRow{
			{
				OpID: 9001, MachineIdx: 1, OperatorIdx: 0, HasWorkType: true, WorkTypeIdx: 0,
				StartUs: dayBase + 10*hourUs, EndUs: dayBase + 12*hourUs,
			},
		}
		return req
	},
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
// 底盘候选与种子里最晚的完工（底座不含延后行）。
func hostShaped(req *wire.SolveRequest) {
	if rest := req.WindowEndExclUs % dayUs; rest != 0 {
		req.WindowEndExclUs += dayUs - rest
	}
	ops := req.SolveOps
	for i := range ops {
		op := &ops[i]
		if op.Role == wire.SolveOpHardSeed && !op.External {
			op.WorkUs = 0
		}
		if op.Role == wire.SolveOpPending && !op.External && !op.HasExecRelease && op.WorkUs == 0 {
			op.PointEligible = true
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

// searchFuzzCoverage 是一次核对命中的形态与核对量，种子语料须让每一项都非零、且有部分失败的有效方案；completePlans 是没有失败的
// 有效方案数，arrangedOps 是有效方案上有安排的活动工序数。
type searchFuzzCoverage struct {
	chassis, representative, graphMode, linear, greedy, improve, validPlans, completePlans, dedupedPlans, arrangedOps, busyIntervals int
	multiCapParallel, ownMultiCapParallel, ownContParallel, seedSegs, outsideSpans, ownSingleExternal, ownExtGroup                   int
}

func (c *searchFuzzCoverage) add(o searchFuzzCoverage) {
	c.chassis += o.chassis
	c.representative += o.representative
	c.graphMode += o.graphMode
	c.linear += o.linear
	c.greedy += o.greedy
	c.improve += o.improve
	c.validPlans += o.validPlans
	c.completePlans += o.completePlans
	c.dedupedPlans += o.dedupedPlans
	c.arrangedOps += o.arrangedOps
	c.busyIntervals += o.busyIntervals
	c.multiCapParallel += o.multiCapParallel
	c.ownMultiCapParallel += o.ownMultiCapParallel
	c.ownContParallel += o.ownContParallel
	c.seedSegs += o.seedSegs
	c.outsideSpans += o.outsideSpans
	c.ownSingleExternal += o.ownSingleExternal
	c.ownExtGroup += o.ownExtGroup
}

// checkSearchSeed 对种子生成的请求跑完整求解并核：① 准入放行；② GOMAXPROCS = 1 与 4 的结果体与进度帧逐字节相同；③ 实耗不超过预算，
// 三个方向的已用之和等于实耗、配额之和等于预算；④ 至少出一张卡；有底盘时出卡满足 checkChassisInvariants，无底盘时全是业务代表卡，
// 有有效卡时必有推荐且推荐卡有效；被拒卡零方案（rejectedBare）；⑤ SolvePlans 按唯一解码去重且每条方案的 ScopeIdx 与 ProcScopes
// 一致，复用卡与来源卡共享同一 PlanIdx；流表先按 SolvePlans 序铺满、再按 SolveCardRejections 序铺满且零剩余；每条有效方案的最终
// 安排满足 checkCardArrangement，且有安排的活动工序数加方案失败工序数等于活动工序总数。
func checkSearchSeed(t testing.TB, seed uint64) searchFuzzCoverage {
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
	if req.GraphSearchEnabled {
		cov.graphMode = 1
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
	scopeOps := make([][]uint32, len(resp.ProcScopes))
	rawScopeOps := resp.ProcScopeOps
	for i, sc := range resp.ProcScopes {
		if int(sc.OpCount) > len(rawScopeOps) {
			t.Fatalf("种子 %d：ProcScopes[%d] 工序计数越界", seed, i)
		}
		ops := make([]uint32, sc.OpCount)
		for j, r := range rawScopeOps[:sc.OpCount] {
			ops[j] = r.OpIdx
		}
		scopeOps[i], rawScopeOps = ops, rawScopeOps[sc.OpCount:]
	}
	if len(rawScopeOps) != 0 {
		t.Fatalf("种子 %d：ProcScopeOps 未耗尽，剩 %d 条", seed, len(rawScopeOps))
	}

	results, fills := resp.SolveResults, resp.SolveCardFills
	failures, preExcl := resp.SolveFailures, resp.SolveCardPreExclusions
	rush, rejections := resp.SolveCardRushBatches, resp.SolveCardRejections
	seenSeq := make([]uint32, 0, len(resp.SolvePlans))
	planRefs := make([]int, len(resp.SolvePlans))
	for pIdx := range resp.SolvePlans {
		p := &resp.SolvePlans[pIdx]
		if p.FirstFoundSeq == 0 || slices.Contains(seenSeq, p.FirstFoundSeq) {
			t.Fatalf("种子 %d：方案 %d 首次发现序号 %d 非法或重复", seed, pIdx, p.FirstFoundSeq)
		}
		seenSeq = append(seenSeq, p.FirstFoundSeq)
		if int(p.ScopeIdx) >= len(resp.ProcScopes) {
			t.Fatalf("种子 %d：方案 %d ScopeIdx=%d 越界 ProcScopes(%d)", seed, pIdx, p.ScopeIdx, len(resp.ProcScopes))
		}
		own, kept := results[:p.ResultCount], fills[:p.FillCount]
		results, fills = results[p.ResultCount:], fills[p.FillCount:]
		failures, preExcl = failures[p.FailureCount:], preExcl[p.PreExcludedCount:]
		arr := checkCardArrangement(t, &req, kept, own)
		if arr.arrangedOps+int(p.FailedOps) != activeOps {
			t.Fatalf("种子 %d：有效方案 %d 安排了 %d 道活动工序、失败 %d 道，活动工序共 %d 道", seed, pIdx, arr.arrangedOps, p.FailedOps, activeOps)
		}
		sc := resp.ProcScopes[p.ScopeIdx]
		if sc.ObjectiveScope != p.CompletionKind || !slices.Equal(scopeOps[p.ScopeIdx], arr.ops) {
			t.Fatalf("种子 %d：方案 %d 的 ProcScopes[%d]（kind=%d ops=%v）与安排（kind=%d ops=%v）不一致",
				seed, pIdx, p.ScopeIdx, sc.ObjectiveScope, scopeOps[p.ScopeIdx], p.CompletionKind, arr.ops)
		}
		cov.validPlans++
		if p.FailedOps == 0 {
			cov.completePlans++
		}
		cov.arrangedOps += arr.arrangedOps
		cov.busyIntervals += arr.busyIntervals
		cov.multiCapParallel += arr.multiCapParallel
		cov.ownMultiCapParallel += arr.ownMultiCapParallel
		cov.ownContParallel += arr.ownContParallel
		cov.seedSegs += arr.seedSegs
		cov.outsideSpans += arr.outsideSpans
		cov.ownSingleExternal += arr.ownSingleExternal
		cov.ownExtGroup += arr.ownExtGroup
	}
	validCards := 0
	for k := range resp.SolveCards {
		c := &resp.SolveCards[k]
		rush = rush[c.RushCount:]
		if c.PubStatus == wire.SolvePubRejected {
			if !rejectedBare(c) {
				t.Fatalf("种子 %d：被拒卡 %d 违反零方案契约：%+v", seed, k, *c)
			}
			if c.HasRejection {
				rej := rejections[0]
				rejections = rejections[1:]
				failures, preExcl = failures[rej.FailureCount:], preExcl[rej.PreExcludedCount:]
			}
			continue
		}
		validCards++
		if !c.HasPlan || c.HasRejection || int(c.PlanIdx) >= len(resp.SolvePlans) {
			t.Fatalf("种子 %d：有效卡 %d 方案引用非法：%+v", seed, k, *c)
		}
		planRefs[c.PlanIdx]++
		if c.HasReusedFrom {
			src := &resp.SolveCards[c.ReusedFrom-1]
			if !src.HasPlan || src.PlanIdx != c.PlanIdx {
				t.Fatalf("种子 %d：复用卡 %d 未与来源卡共享 PlanIdx（src=%+v dst=%+v）", seed, k, *src, *c)
			}
		}
	}
	if len(resp.SolvePlans) < validCards {
		cov.dedupedPlans++
	}
	if slices.Contains(planRefs, 0) {
		t.Fatalf("种子 %d：存在未被有效卡引用的孤立方案：%v", seed, planRefs)
	}
	if len(results) != 0 || len(fills) != 0 || len(failures) != 0 || len(preExcl) != 0 || len(rush) != 0 || len(rejections) != 0 {
		t.Fatalf("种子 %d：流表未耗尽：results=%d fills=%d failures=%d preExcl=%d rush=%d rejections=%d",
			seed, len(results), len(fills), len(failures), len(preExcl), len(rush), len(rejections))
	}
	return cov
}

// opWindow 是工序的排程起止窗口（供前后道与合并外协组同起同止核对）。
type opWindow struct {
	startUs, endUs int64
}

// resSpan 是资源时间线上的一段 [startUs, endUs)；key 为工序 OpID（机台停机取负序号）用于按身份去重，planned 为假表示纯历史实占、范围外实占或设备停机，fromOwn 标记来自本卡新排结果 own，fromCont 标记来自 Continuation 续占计划尾段。
type resSpan struct {
	startUs, endUs int64
	key            int64
	planned        bool
	fromOwn        bool
	fromCont       bool
}

type cardArrangementStats struct {
	arrangedOps         int
	ops                 []uint32
	busyIntervals       int
	multiCapParallel    int
	ownMultiCapParallel int
	ownContParallel     int
	seedSegs            int
	outsideSpans        int
	ownSingleExternal   int
	ownExtGroup         int
}

// checkCardArrangement 核一张有效卡的最终安排：硬底种子、本卡保留的底盘候选 kept 与本卡结果 own 合起来每道工序至多一份安排；
// 非 GroupDerived 的自制安排两侧资源均存在、外协安排两侧资源均不存在（零长点事件照验）；同一设备（容量 1）或人员（容量 MaxMachines）上，
// 涉计划段的正长时间片按工序身份去重的总并发不超过资源容量（纯历史重叠豁免）；有安排的工序的每个活动前道都有安排且完工不晚于它开工；
// 同一合并外协组的成员同起同止。
func checkCardArrangement(t testing.TB, req *wire.SolveRequest, kept []wire.SolveCardFillRow, own []wire.SolveResultRow) cardArrangementStats {
	t.Helper()
	spans := map[uint32]opWindow{}
	machines := make([][]resSpan, req.MachineCount)
	operators := make([][]resSpan, req.OperatorCount)
	var stats cardArrangementStats
	recordOp := func(op uint32, startUs, endUs int64) {
		if _, dup := spans[op]; dup {
			t.Fatalf("工序 %d 在同一张卡上有两份安排", op)
		}
		spans[op] = opWindow{startUs: startUs, endUs: endUs}
	}
	checkResources := func(opIdx uint32, hasMachine, hasOperator bool, source string) {
		if req.SolveOps[opIdx].External {
			if hasMachine || hasOperator {
				t.Fatalf("%s：外协工序 %d 不应携带资源（hasMachine=%t hasOperator=%t）", source, opIdx, hasMachine, hasOperator)
			}
			return
		}
		if !hasMachine || !hasOperator {
			t.Fatalf("%s：自制工序 %d 缺失资源（hasMachine=%t hasOperator=%t）", source, opIdx, hasMachine, hasOperator)
		}
	}
	addOcc := func(key, startUs, endUs int64, hasMachine bool, machine uint32, hasOperator bool, operator uint32, planned, fromOwn, fromCont bool) {
		if endUs <= startUs {
			return
		}
		rs := resSpan{startUs: startUs, endUs: endUs, key: key, planned: planned, fromOwn: fromOwn, fromCont: fromCont}
		if hasMachine {
			machines[machine] = append(machines[machine], rs)
			stats.busyIntervals++
		}
		if hasOperator {
			operators[operator] = append(operators[operator], rs)
			stats.busyIntervals++
		}
	}
	segPos := 0
	fixedGroup := make([]bool, len(req.SolveExtGroups))
	for _, s := range req.SolveSeeds {
		if op := &req.SolveOps[s.OpIdx]; op.HasExtGroup {
			fixedGroup[op.ExtGroupIdx] = true
		}
		recordOp(s.OpIdx, s.StartUs, s.EndUs)
		segs := req.SolveSeedSegs[segPos : segPos+int(s.SegCount)]
		segPos += int(s.SegCount)
		key := req.SolveOps[s.OpIdx].OpID
		switch s.Kind {
		case wire.SolveSeedCompleted, wire.SolveSeedContinuation:
			checkResources(s.OpIdx, s.HasMachine, s.HasOperator, "实绩/续占种子")
			hist := len(segs)
			if s.Kind == wire.SolveSeedContinuation {
				hist--
			}
			for i, g := range segs {
				stats.seedSegs++
				isContTail := s.Kind == wire.SolveSeedContinuation && i >= hist
				addOcc(key, g.StartUs, g.EndUs, true, g.MachineIdx, true, g.OperatorIdx, i >= hist, false, isContTail)
			}
		case wire.SolveSeedPinned, wire.SolveSeedHoldWindow:
			checkResources(s.OpIdx, s.HasMachine, s.HasOperator, "硬底种子")
			if !req.SolveOps[s.OpIdx].External {
				addOcc(key, s.StartUs, s.EndUs, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx, true, false, false)
			}
		case wire.SolveSeedGroupDerived:
		}
	}
	for _, k := range kept {
		fl := &req.SolveFills[k.FillIdx]
		if op := &req.SolveOps[fl.OpIdx]; op.HasExtGroup {
			fixedGroup[op.ExtGroupIdx] = true
		}
		recordOp(fl.OpIdx, fl.StartUs, fl.EndUs)
		checkResources(fl.OpIdx, fl.HasMachine, fl.HasOperator, "保留底盘")
		if !req.SolveOps[fl.OpIdx].External {
			addOcc(req.SolveOps[fl.OpIdx].OpID, fl.StartUs, fl.EndUs, fl.HasMachine, fl.MachineIdx, fl.HasOperator, fl.OperatorIdx, true, false, false)
		}
	}
	for _, r := range own {
		recordOp(r.OpIdx, r.StartUs, r.EndUs)
		checkResources(r.OpIdx, r.HasMachine, r.HasOperator, "新排结果")
		if op := &req.SolveOps[r.OpIdx]; op.External {
			if !op.HasExtGroup {
				stats.ownSingleExternal++
				if r.EndUs-r.StartUs != op.WorkUs {
					t.Fatalf("新排单道外协工序 %d 时长 %d，应为 %d", r.OpIdx, r.EndUs-r.StartUs, op.WorkUs)
				}
			} else if !fixedGroup[op.ExtGroupIdx] {
				stats.ownExtGroup++
				if want := req.SolveExtGroups[op.ExtGroupIdx].TotalUs; r.EndUs-r.StartUs != want {
					t.Fatalf("新排合并外协工序 %d（组 %d）时长 %d，应为组周期 %d", r.OpIdx, op.ExtGroupIdx, r.EndUs-r.StartUs, want)
				}
			} else if r.EndUs <= r.StartUs {
				t.Fatalf("新排固定组外协工序 %d 非正长 %+v", r.OpIdx, r)
			}
		}
		addOcc(req.SolveOps[r.OpIdx].OpID, r.StartUs, r.EndUs, r.HasMachine, r.MachineIdx, r.HasOperator, r.OperatorIdx, true, true, false)
	}
	for _, o := range req.SolveOutside {
		stats.outsideSpans++
		rs := resSpan{startUs: o.StartUs, endUs: o.EndUs, key: o.OpID, planned: false}
		machines[o.MachineIdx] = append(machines[o.MachineIdx], rs)
		operators[o.OperatorIdx] = append(operators[o.OperatorIdx], rs)
	}
	for idx, d := range req.Downtimes {
		machines[d.MachineIdx] = append(machines[d.MachineIdx], resSpan{startUs: d.StartUs, endUs: d.EndUs, key: -(int64(idx) + 1), planned: false})
	}
	type ev struct {
		at       int64
		key      int64
		delta    int8
		planned  bool
		fromOwn  bool
		fromCont bool
	}
	for kind, timelines := range [][][]resSpan{machines, operators} {
		for r, line := range timelines {
			cap := 1
			if kind == 1 {
				cap = int(req.CalOperators[r].MaxMachines)
			}
			if len(line) == 0 || (cap > 0 && len(line) == 1) {
				continue
			}
			events := make([]ev, 0, 2*len(line))
			for _, sp := range line {
				events = append(events,
					ev{at: sp.startUs, key: sp.key, delta: 1, planned: sp.planned, fromOwn: sp.fromOwn, fromCont: sp.fromCont},
					ev{at: sp.endUs, key: sp.key, delta: -1, planned: sp.planned, fromOwn: sp.fromOwn, fromCont: sp.fromCont},
				)
			}
			slices.SortFunc(events, func(a, b ev) int {
				return cmp.Or(cmp.Compare(a.at, b.at), cmp.Compare(a.delta, b.delta))
			})
			active := map[int64]int{}
			planned := map[int64]int{}
			ownActive := map[int64]int{}
			contActive := map[int64]int{}
			for i := 0; i < len(events); {
				t0 := events[i].at
				for i < len(events) && events[i].at == t0 {
					e := events[i]
					if e.delta > 0 {
						active[e.key]++
						if e.planned {
							planned[e.key]++
						}
						if e.fromOwn {
							ownActive[e.key]++
						}
						if e.fromCont {
							contActive[e.key]++
						}
					} else {
						if active[e.key]--; active[e.key] == 0 {
							delete(active, e.key)
						}
						if e.planned {
							if planned[e.key]--; planned[e.key] == 0 {
								delete(planned, e.key)
							}
						}
						if e.fromOwn {
							if ownActive[e.key]--; ownActive[e.key] == 0 {
								delete(ownActive, e.key)
							}
						}
						if e.fromCont {
							if contActive[e.key]--; contActive[e.key] == 0 {
								delete(contActive, e.key)
							}
						}
					}
					i++
				}
				if i < len(events) && len(planned) > 0 {
					if len(active) > cap {
						t.Fatalf("资源（0 设备 1 人员）%d/%d 在 [%d,%d) 并发 %d 超过容量 %d", kind, r, t0, events[i].at, len(active), cap)
					}
					if kind == 1 && cap > 1 && len(active) >= 2 {
						if len(planned) >= 2 {
							stats.multiCapParallel++
						}
						if len(ownActive) > 0 {
							stats.ownMultiCapParallel++
							if len(contActive) > 0 {
								stats.ownContParallel++
							}
						}
					}
				}
			}
		}
	}
	at := uint32(0)
	groups := map[uint32]opWindow{}
	for i, op := range req.SolveOps {
		preds := req.SolvePreds[at : at+op.PredCount]
		at += op.PredCount
		s, has := spans[uint32(i)]
		if !has {
			continue
		}
		if op.Role != wire.SolveOpInactive {
			stats.arrangedOps++
			stats.ops = append(stats.ops, uint32(i))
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
	return stats
}

// searchFuzzSeeds 让 seed mod 底座数取遍全部底座、奇偶取遍贪心与 improve（种子 0..2*底座数-1）。
var searchFuzzSeeds = func() []uint64 {
	seeds := make([]uint64, 2*len(searchFuzzBases))
	for i := range seeds {
		seeds[i] = uint64(i)
	}
	return seeds
}()

// TestSearchFuzzSeedsCoverEveryShape：模糊测试的种子语料覆盖有底盘与无底盘、普通图搜索与线性、贪心与 improve、方案去重、一人多机并行（含新排结果真实参与及与续占尾段同人异机并行）、
// 种子分段与范围外实占，且确有有效方案、没有失败与部分失败的有效方案、有安排的工序与参与资源核对的正长区间。
func TestSearchFuzzSeedsCoverEveryShape(t *testing.T) {
	var cov searchFuzzCoverage
	for _, seed := range searchFuzzSeeds {
		cov.add(checkSearchSeed(t, seed))
	}
	t.Logf("覆盖 %+v", cov)
	if cov.chassis == 0 || cov.representative == 0 || cov.graphMode == 0 || cov.linear == 0 || cov.greedy == 0 || cov.improve == 0 ||
		cov.validPlans == 0 || cov.completePlans == 0 || cov.completePlans == cov.validPlans || cov.dedupedPlans == 0 || cov.arrangedOps == 0 ||
		cov.busyIntervals == 0 || cov.multiCapParallel == 0 || cov.ownMultiCapParallel == 0 || cov.ownContParallel == 0 ||
		cov.seedSegs == 0 || cov.outsideSpans == 0 || cov.ownSingleExternal == 0 || cov.ownExtGroup == 0 {
		t.Fatalf("种子语料覆盖不全：%+v", cov)
	}
}

// FuzzSearchDeterminismAndValidity 是求解全链路的合法域模糊入口（全量形态覆盖由 TestSearchFuzzSeedsCoverEveryShape 核验，
// 入口仅挂载代表性全形与多机并行种子以避免重复全量求解）。
func FuzzSearchDeterminismAndValidity(f *testing.F) {
	n := uint64(len(searchFuzzBases))
	for _, seed := range []uint64{2, 6, n - 2, n - 1, n + 2, 2*n - 1} {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, seed uint64) {
		checkSearchSeed(t, seed)
	})
}
