package search

import (
	"cmp"
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 改进算子测试的请求构造件（名字统一带 fx 前缀，与执行器测试的构造件分开）。

const (
	fxMinute = int64(60_000_000)
	fxHour   = 60 * fxMinute
	fxDay    = 24 * fxHour
	// fxMonday 是 1970-01-05；日历视界是策略日 fxMonday−1 .. fxMonday+13，可查询自然日是两周的周一到周日。
	fxMonday = int32(4)
)

func fxAt(day int32, hour int64) int64 { return int64(day)*fxDay + hour*fxHour }

// fxShop 是测试车间：全局与人员都按默认时段 08:00–16:00（周一到周五），排产窗口 [周一 08:00, 下周六 00:00)。types 是 (设备, 工种)，
// auths 是 (人员, 设备, 授权秩)，秩是协议口径 (IsPrimary ? 0 : 1) × 10 + SkillLevel。
type fxShop struct {
	machines, operators int
	types               [][2]uint32
	auths               [][3]int32
}

func (w fxShop) request() wire.SolveRequest {
	req := wire.SolveRequest{
		AlgoMode: wire.SolveAlgoImprove, SearchDepthTier: wire.SolveDepthFast, Objective: wire.SolveObjMinOverdue,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		AutoAssign: true, MachineCount: uint32(w.machines), OperatorCount: uint32(w.operators),
		CalFirstDay: fxMonday - 1, CalLastDay: fxMonday + 13,
		WindowStartUs: fxAt(fxMonday, 8), WindowEndExclUs: fxAt(fxMonday+12, 0),
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 16 * 60}},
	}
	for range w.machines {
		req.CalMachines = append(req.CalMachines, wire.CalMachineRow{State: wire.CalResourceActive})
	}
	for range w.operators {
		req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone})
		req.QualOperators = append(req.QualOperators, wire.RcOperatorInputRow{})
	}
	for _, t := range w.types {
		req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: t[0], WorkTypeIdx: t[1]})
	}
	slices.SortFunc(req.QualMachineTypes, func(a, b wire.RcMachineTypeInputRow) int {
		return cmp.Or(cmp.Compare(a.MachineIdx, b.MachineIdx), cmp.Compare(a.WorkTypeIdx, b.WorkTypeIdx))
	})
	auths := slices.Clone(w.auths)
	slices.SortFunc(auths, func(a, b [3]int32) int { return cmp.Or(cmp.Compare(a[1], b[1]), cmp.Compare(a[0], b[0])) })
	for _, a := range auths {
		req.SolveAuthorizations = append(req.SolveAuthorizations, wire.SolveAuthorizationRow{
			MachineIdx: uint32(a[1]), OperatorIdx: uint32(a[0]), IsPrimary: a[2] < 10, SkillLevel: wire.SolveSkillLevel(a[2] % 10),
		})
	}
	return req
}

func fxInternal(batch uint32, opID, seq int64, typ uint32, workUs int64) wire.SolveOpRow {
	return wire.SolveOpRow{BatchIdx: batch, OpID: opID, Seq: seq, Role: wire.SolveOpPending, HasWorkType: true, WorkTypeIdx: typ, WorkUs: workUs}
}

func fxExternal(batch uint32, opID, seq int64, workUs int64) wire.SolveOpRow {
	return wire.SolveOpRow{BatchIdx: batch, OpID: opID, Seq: seq, Role: wire.SolveOpPending, External: true, WorkUs: workUs}
}

func fxMember(batch uint32, opID, seq int64, group uint32) wire.SolveOpRow {
	return wire.SolveOpRow{BatchIdx: batch, OpID: opID, Seq: seq, Role: wire.SolveOpPending, External: true, HasExtGroup: true, ExtGroupIdx: group}
}

func fxPiece(op wire.SolveOpRow, piece uint32) wire.SolveOpRow {
	op.HasPiece, op.PieceIdx = true, piece
	return op
}

func fxBatch(priority wire.SolvePriority, dueDay int32) wire.SolveBatchRow {
	return wire.SolveBatchRow{Priority: priority, HasDueDay: true, DueDay: dueDay, BaseUs: fxAt(fxMonday, 8)}
}

func fxNoDue(priority wire.SolvePriority) wire.SolveBatchRow {
	return wire.SolveBatchRow{Priority: priority, BaseUs: fxAt(fxMonday, 8)}
}

// fxFinalize 补齐工序表的身份列：RefRank 取行号，OrderRank 是 (批次, Seq, OpID) 名次；preds 按工序行给出直接前道。
func fxFinalize(req *wire.SolveRequest, preds map[uint32][]uint32) {
	ops := req.SolveOps
	order := make([]int, len(ops))
	for i := range order {
		order[i] = i
	}
	slices.SortFunc(order, func(x, y int) int {
		return cmp.Or(cmp.Compare(ops[x].BatchIdx, ops[y].BatchIdx), cmp.Compare(ops[x].Seq, ops[y].Seq), cmp.Compare(ops[x].OpID, ops[y].OpID))
	})
	for rank, i := range order {
		ops[i].OrderRank = uint32(rank)
	}
	req.SolvePreds = nil
	for i := range ops {
		ops[i].RefRank = uint32(i)
		ps := preds[uint32(i)]
		ops[i].PredCount = uint32(len(ps))
		for _, p := range ps {
			req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: p})
		}
	}
}

// fxChain 是把各批行按 Seq 连成链的前道表。
func fxChain(req *wire.SolveRequest) map[uint32][]uint32 {
	ops := req.SolveOps
	order := make([]uint32, len(ops))
	for i := range order {
		order[i] = uint32(i)
	}
	slices.SortFunc(order, func(x, y uint32) int {
		return cmp.Or(cmp.Compare(ops[x].BatchIdx, ops[y].BatchIdx), cmp.Compare(ops[x].Seq, ops[y].Seq), cmp.Compare(x, y))
	})
	preds := map[uint32][]uint32{}
	for k := 1; k < len(order); k++ {
		if ops[order[k]].BatchIdx == ops[order[k-1]].BatchIdx {
			preds[order[k]] = []uint32{order[k-1]}
		}
	}
	return preds
}

// fxCard 准入请求并派生不保留底盘的卡。
func fxCard(t *testing.T, req *wire.SolveRequest) model.CardEnv {
	t.Helper()
	frame, rejection, ok := model.AdmitFrame(req)
	if !ok {
		t.Fatalf("请求被拒：%+v", rejection)
	}
	return frame.Card(model.CardSpec{})
}

// fxConfigured 是卡 c 所在请求配置的构造决策：经执行器的 configured（配置规范化的唯一实现）。
func fxConfigured(c *model.CardEnv) decode.Decision {
	s := solver{frame: c.Frame}
	return s.configured(c.Request().SortStrategy)
}

// fxAttempt 是在卡 c 上按 d 解码一趟的尝试（seq 由调用方给）。
func fxAttempt(c *model.CardEnv, d decode.Decision, seq uint32) attempt {
	ws := decode.NewWorkspace(c)
	return attempt{seq: seq, dec: d, out: decode.Decode(c, &d, &ws)}
}

// fxFlowShop 是非分件的流水车间：设备 0、1 做工种 1，设备 1、2 做工种 2；人员 0..2 各授权两台设备。六个批次按 Seq 串链：
// 批次 b 有工种 1、工种 2 两道自制（工时随批次变化），批次 1、4 中间夹一道外协，批次 3 的末道是外协合并组 0 的两个成员。交期从
// 周一到下周二错开，批次 5 没有交期。
func fxFlowShop() wire.SolveRequest {
	shop := fxShop{
		machines: 3, operators: 3,
		types: [][2]uint32{{0, 1}, {1, 1}, {1, 2}, {2, 2}},
		auths: [][3]int32{{0, 0, 0}, {0, 1, 11}, {1, 1, 1}, {1, 2, 12}, {2, 2, 0}, {2, 0, 10}},
	}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday), fxBatch(wire.SolvePriorityUrgent, fxMonday+1),
		fxBatch(wire.SolvePriorityNormal, fxMonday+1), fxBatch(wire.SolvePriorityCritical, fxMonday+2),
		fxBatch(wire.SolvePriorityNormal, fxMonday+7), fxNoDue(wire.SolvePriorityNormal),
	}
	id := int64(100)
	next := func() int64 { id += 10; return id }
	for b := range uint32(6) {
		w := int64(b%3+1) * fxHour
		req.SolveOps = append(req.SolveOps, fxInternal(b, next(), 1, 1, w))
		if b == 1 || b == 4 {
			req.SolveOps = append(req.SolveOps, fxExternal(b, next(), 2, 3*fxHour))
		}
		req.SolveOps = append(req.SolveOps, fxInternal(b, next(), 3, 2, 2*fxHour-int64(b)*10*fxMinute))
		if b == 3 {
			req.SolveOps = append(req.SolveOps, fxMember(b, next(), 4, 0), fxMember(b, next(), 5, 0))
		}
	}
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 5 * fxHour}}
	fxFinalize(&req, fxChain(&req))
	return req
}

// fxPieceShop 是分件工艺图车间（GraphMode）：两台设备做工种 1，一台做工种 2；批次 0 是菱形：不分件的共同首道 0 分叉成两件 (0→1,
// 0→2)，再汇到不分件的共同后道 3；批次 1 是三道链，批次 2 的两件各带一个合并外协组（组身份含分件：件 0 是组 0、件 1 是组 1）后汇到
// 不分件的共同末道。
func fxPieceShop() wire.SolveRequest {
	shop := fxShop{
		machines: 3, operators: 2,
		types: [][2]uint32{{0, 1}, {1, 1}, {2, 2}},
		auths: [][3]int32{{0, 0, 0}, {0, 1, 1}, {1, 1, 0}, {1, 2, 0}, {0, 2, 11}},
	}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityUrgent, fxMonday+1), fxBatch(wire.SolvePriorityNormal, fxMonday),
		fxBatch(wire.SolvePriorityNormal, fxMonday+2),
	}
	req.SolveOps = []wire.SolveOpRow{
		fxInternal(0, 10, 1, 1, 2*fxHour),
		fxPiece(fxInternal(0, 20, 2, 1, 3*fxHour), 0),
		fxPiece(fxInternal(0, 30, 2, 2, fxHour), 1),
		fxInternal(0, 40, 3, 2, 2*fxHour),
		fxPiece(fxInternal(1, 50, 1, 2, fxHour), 0),
		fxPiece(fxInternal(1, 60, 2, 1, 4*fxHour), 0),
		fxPiece(fxExternal(1, 70, 3, fxDay), 0),
		fxPiece(fxInternal(2, 80, 1, 1, fxHour), 0),
		fxPiece(fxInternal(2, 90, 1, 1, fxHour), 1),
		fxPiece(fxMember(2, 100, 2, 0), 0),
		fxPiece(fxMember(2, 110, 2, 1), 1),
		fxInternal(2, 120, 3, 2, 3*fxHour),
	}
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 6 * fxHour}, {TotalUs: 6 * fxHour}}
	fxFinalize(&req, map[uint32][]uint32{1: {0}, 2: {0}, 3: {1, 2}, 5: {4}, 6: {5}, 9: {7}, 10: {8}, 11: {9, 10}})
	return req
}

// fxCapShop 是剩余产能与交期特征的车间（GraphSearchEnabled，非分件）：设备 0、1 都做工种 1；人员 0 只授权设备 0（主），人员 1 授权
// 设备 0（非主）与设备 1（主）。设备 0 周一 10:00–12:00 停机；范围外实占设备 1/人员 1 周一 13:00–14:00；硬底种子（工序 0）钉在
// 设备 0/人员 0 周一 08:00–09:00。批次与工序（工序行 = 下标）：
//
//	批次 0 normal 交期周一：0 种子 → 1 自制 3h
//	批次 1 urgent 交期周二：2 自制 2h → 3 外协 1 天
//	批次 2 normal 无交期：4 自制 1h
//	批次 3 normal 交期周五：5 自制 0 工时
//	批次 4 normal 交期周六：6 自制 1h，执行放行周六 08:00（产能窗口没有工作时间）
//	批次 5 normal 交期周一：7 自制 1h，执行放行周二 08:00（已过交期，窗口为空）
//	批次 6 normal 交期周一：8 自制 5h36m（剩余工作量恰为窗口工时的 7/10）
//	批次 7 critical 交期第 40 天：9 自制 2h（产能窗口截在 30 天，越过排产窗口末端）
func fxCapShop() wire.SolveRequest {
	shop := fxShop{machines: 2, operators: 2, types: [][2]uint32{{0, 1}, {1, 1}}, auths: [][3]int32{{0, 0, 0}, {1, 0, 11}, {1, 1, 0}}}
	req := shop.request()
	// 视界贴合生产（窗口止日后还有 MAX_CALENDAR_DATES 天量级），30 天产能窗口完整落在已下发日历里。
	req.CalLastDay = fxMonday + 45
	req.GraphSearchEnabled = true
	req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 0, StartUs: fxAt(fxMonday, 10), EndUs: fxAt(fxMonday, 12), RowID: 1}}
	req.SolveOutside = []wire.SolveOutsideRow{{OpID: 999, MachineIdx: 1, OperatorIdx: 1, HasWorkType: true, WorkTypeIdx: 1,
		StartUs: fxAt(fxMonday, 13), EndUs: fxAt(fxMonday, 14)}}
	req.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday), fxBatch(wire.SolvePriorityUrgent, fxMonday+1), fxNoDue(wire.SolvePriorityNormal),
		fxBatch(wire.SolvePriorityNormal, fxMonday+4), fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday), fxBatch(wire.SolvePriorityNormal, fxMonday),
		fxBatch(wire.SolvePriorityCritical, fxMonday+40),
	}
	seed := fxInternal(0, 10, 1, 1, 0)
	seed.Role = wire.SolveOpHardSeed
	late := fxInternal(4, 70, 1, 1, fxHour)
	late.HasExecRelease, late.ExecReleaseUs = true, fxAt(fxMonday+5, 8)
	past := fxInternal(5, 80, 1, 1, fxHour)
	past.HasExecRelease, past.ExecReleaseUs = true, fxAt(fxMonday+1, 8)
	req.SolveOps = []wire.SolveOpRow{
		seed, fxInternal(0, 20, 2, 1, 3*fxHour), fxInternal(1, 30, 1, 1, 2*fxHour), fxExternal(1, 40, 2, fxDay),
		fxInternal(2, 50, 1, 1, fxHour), fxInternal(3, 60, 1, 1, 0), late, past, fxInternal(6, 90, 1, 1, 5*fxHour+36*fxMinute),
		fxInternal(7, 100, 1, 1, 2*fxHour),
	}
	req.SolveSeeds = []wire.SolveSeedRow{{OpIdx: 0, Kind: wire.SolveSeedPinned, HasMachine: true, MachineIdx: 0, HasOperator: true,
		OperatorIdx: 0, StartUs: fxAt(fxMonday, 8), EndUs: fxAt(fxMonday, 9)}}
	fxFinalize(&req, fxChain(&req))
	return req
}

// fxSeedBatch 把批次 b 的全部工序（按行序，即 Seq 序）改成钉死的硬底种子，从 startUs 起首尾相接：自制钉在设备 machine、人员
// operator 上，外协不带资源。批次 b 于是没有待排工序，不是可移动批次（混合卡：可移动批次的下标不连续）。
func fxSeedBatch(req *wire.SolveRequest, b, machine, operator uint32, startUs int64) {
	for i := range req.SolveOps {
		op := &req.SolveOps[i]
		if op.BatchIdx != b {
			continue
		}
		op.Role = wire.SolveOpHardSeed
		seed := wire.SolveSeedRow{OpIdx: uint32(i), Kind: wire.SolveSeedPinned, StartUs: startUs, EndUs: startUs + op.WorkUs}
		if !op.External {
			seed.HasMachine, seed.MachineIdx, seed.HasOperator, seed.OperatorIdx = true, machine, true, operator
		}
		req.SolveSeeds = append(req.SolveSeeds, seed)
		startUs = seed.EndUs
	}
}

// fxMixedFlowShop 是流水车间把批次 1（工序 2、3、4）改成周三 08:00 起钉死在设备 1、人员 1 上的种子：批次 1 周三 14:50 完工，比排他
// 交期周三 0 时晚 14h50m，是逾期最重的批次却不可移动；可移动批次是 0、2、3、4、5。
func fxMixedFlowShop() wire.SolveRequest {
	req := fxFlowShop()
	fxSeedBatch(&req, 1, 1, 1, fxAt(fxMonday+2, 8))
	return req
}

// fxMixedCapShop 是剩余产能车间把批次 2（工序 4）改成周一 15:00–16:00 钉死在设备 1、人员 1 上的种子：可移动批次是 0、1、3..7。
func fxMixedCapShop() wire.SolveRequest {
	req := fxCapShop()
	fxSeedBatch(&req, 2, 1, 1, fxAt(fxMonday, 15))
	return req
}

// fxEmptySlotShop 是只差空批位置的混合卡（启用图搜索）：批次 0 normal 交期周一、批次 2 normal 交期周二各一道 1h 自制；批次 1
// critical 交期周五，只有一道周五钉死的种子，不可移动。按全部批次排时优先级策略是 1 0 2、交期策略是 0 2 1，只差空批 1 的位置；
// 批次次序只排可移动批次，两者都是 0 2。
func fxEmptySlotShop() wire.SolveRequest {
	shop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	req := shop.request()
	req.GraphSearchEnabled = true
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday), fxBatch(wire.SolvePriorityCritical, fxMonday+4),
		fxBatch(wire.SolvePriorityNormal, fxMonday+1)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour), fxInternal(1, 20, 1, 1, fxHour), fxInternal(2, 30, 1, 1, fxHour)}
	fxFinalize(&req, nil)
	fxSeedBatch(&req, 1, 0, 0, fxAt(fxMonday+4, 8))
	return req
}

// fxTrioShop 是三批小车间（批次序派工、自动派工）：设备 0、1 都做工种 1，人员 0、1 在两台设备上都有授权，于是每道自制有四个候选
// 配对；批次 b 是一道 1h 自制（工序 b），交期都是周一。seeded 里的批次改成周二 (8+b):00 起钉在设备 0、人员 0 上的种子（逾期，不可
// 移动）。
func fxTrioShop(seeded ...uint32) wire.SolveRequest {
	shop := fxShop{machines: 2, operators: 2, types: [][2]uint32{{0, 1}, {1, 1}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}, {0, 1, 11}, {1, 0, 11}}}
	req := shop.request()
	req.DispatchMode = wire.SolveDispatchBatchOrder
	for b := range uint32(3) {
		req.SolveBatches = append(req.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday))
		req.SolveOps = append(req.SolveOps, fxInternal(b, int64(10*(b+1)), 1, 1, fxHour))
	}
	fxFinalize(&req, nil)
	for _, b := range seeded {
		fxSeedBatch(&req, b, 0, 0, fxAt(fxMonday+1, 8+int64(b)))
	}
	return req
}

// fxSeen 是登记了决策 ds 的去重表。
func fxSeen(c *model.CardEnv, ds ...decode.Decision) map[string]bool {
	seen := map[string]bool{}
	for i := range ds {
		seen[decisionKey(c, &ds[i])] = true
	}
	return seen
}

// fxPropose 跑算子 o 的一代收集：阶段 stage、方向 dir、当前解 cur、代 gen（随机流的一维）、槽数 n；去重表与复用计数由调用方持有。
func fxPropose(o *ops, seen map[string]bool, reused *uint32, stage improveStage, dir wire.SolveObjective, cur *attempt, gen uint32, n int) []proposal {
	r := newRng(stage.solveStage(), dir, gen)
	g := gather{seen: seen, n: n}
	o.propose(stage, dir, cur, &r, &g)
	*reused += g.reused
	return g.props
}

// flowOps 是流水车间的改进算子与卡。
func flowOps(t *testing.T) (ops, model.CardEnv) {
	t.Helper()
	req := fxFlowShop()
	card := fxCard(t, &req)
	return newOps(&card, fxConfigured(&card)), card
}

// row 是工序 op 在 (machine, 人员 p) 上 [s, e) 的结果行（时刻是离周一 0:00 的小时数）。
func row(card *model.CardEnv, op uint32, machine, p model.ResourceID, s, e int64) wire.SolveResultRow {
	return card.BuildSolveResultRow(op, machine, p, fxAt(fxMonday, s), fxAt(fxMonday, e))
}
