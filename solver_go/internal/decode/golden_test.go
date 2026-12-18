package decode

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// 黄金表：每个场景写明输入与逐行期望；期望按 render 的格式（隔离/排/败/冲突固定/指标/范围）。

// TestGoldenBatchOrderFixed：批次序派工、双固定。Priority 策略下 critical 批次 1 先排；工序 10 在机台 0 上避让工序 30 到 14:00，
// 跨夜推到周二 10:00；批次 0 交期周一，完工周二 12:00 超期 12h；机台 0 上工种 0→1 换型一次。
func TestGoldenBatchOrderFixed(t *testing.T) {
	w := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {0, 1}, {1, 1}}, auths: [][3]int32{{0, 0, 1}, {1, 1, 1}}}
	req := w.request()
	req.DispatchMode = wire.SolveDispatchBatchOrder
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityCritical, monday+3)}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 1, 4*hourUs), 0, 0),
		fixed(internalOp(0, 20, 2, 1, 2*hourUs), 1, 1),
		fixed(internalOp(1, 30, 1, 0, 6*hourUs), 0, 0),
		externalOp(1, 40, 2, dayUs),
	}
	expectRender(t, req, chain(&req), configured(&req), `
排 30 机0 人0 周一 08:00..周一 14:00
排 40 周一 14:00..周二 14:00
排 10 机0 人0 周一 14:00..周二 10:00
排 20 机1 人1 周二 10:00..周二 12:00
指标 完整 完工批2 未排批0 失败0 超期1 拖期12h 加权12h 跨度30h 换型1
范围 工序[10 20 30 40] 批[0 1] 已知=true 完整=true
`)
}

// TestGoldenSgsAutoAssignDemand：SGS 线性、自动派工。两批批头同为 2h：第一轮两道工序的四个候选完工相同，资源需求提示让 (机1,人0)
// 退让（它挡住另一批批头的全部候选），按授权秩选 (机1,人1)；批次 0 余量更小先派。第二轮批次 1 的批头在机台 1 上要等到 10:00，
// 机台 0 上 08:00 即可开工。
func TestGoldenSgsAutoAssignDemand(t *testing.T) {
	req := demandWorld().request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityUrgent, monday+2)}
	req.SolveOps = []wire.SolveOpRow{internalOp(0, 10, 1, 0, 2*hourUs), internalOp(1, 20, 1, 0, 2*hourUs)}
	expectRender(t, req, nil, configured(&req), `
排 10 机1 人1 周一 08:00..周一 10:00
排 20 机0 人0 周一 08:00..周一 10:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0
范围 工序[10 20] 批[0 1] 已知=true 完整=true
`)
}

// demandWorld 是两台同工种设备、两名人员的授权：(人0,机0) 秩 10、(人0,机1) 秩 1、(人1,机1) 秩 2。
func demandWorld() world {
	return world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 10}, {0, 1, 1}, {1, 1, 2}}}
}

// TestGoldenPins：钉选让自动派工工序本趟在钉定的一对上直接放置。同 TestGoldenSgsAutoAssignDemand 的请求，把工序 10 钉在
// (机0,人0)：它在机台 0 上 08:00 开工；工序 20 的 (机0,人0)、(机1,人0) 都要等到 10:00，(机1,人1) 08:00 即可开工。
func TestGoldenPins(t *testing.T) {
	req := demandWorld().request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityUrgent, monday+2)}
	req.SolveOps = []wire.SolveOpRow{internalOp(0, 10, 1, 0, 2*hourUs), internalOp(1, 20, 1, 0, 2*hourUs)}
	dec := configured(&req)
	dec.Pins = []Pin{{Op: 0, Machine: 0, Operator: 2}} // 人员 0 的 ResourceID 是设备数 + 0
	expectRender(t, req, nil, dec, `
排 10 机0 人0 周一 08:00..周一 10:00
排 20 机1 人1 周一 08:00..周一 10:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0
范围 工序[10 20] 批[0 1] 已知=true 完整=true
`)
}

// TestGoldenPinDemand：钉选工序的资源需求声明只有钉定的一对，失败归因同双预设工序。批次序先派批次 1：工序 20 的三个配对完工都是
// 10:00。不钉选时批次 0 的工序 10 声明全部三对，只有 (机1,人0) 挡住它们，20 按授权秩选 (机1,人1)；把 10 钉在 (机1,人1) 后它的声明
// 只剩这一对，(机1,人0)、(机1,人1) 都挡住它，20 退到 (机0,人0)。两道都钉在 (机0,人0)、窗口止点 11:00 时，10 要等到 10:00 开工、
// 越出窗口，按直放记越出窗口（不是自动派工受阻）。
func TestGoldenPinDemand(t *testing.T) {
	req := demandWorld().request()
	req.DispatchMode, req.AutoAssign = wire.SolveDispatchBatchOrder, true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+1), batch(wire.SolvePriorityNormal, monday+1)}
	req.SolveOps = []wire.SolveOpRow{internalOp(0, 10, 1, 0, 2*hourUs), internalOp(1, 20, 1, 0, 2*hourUs)}
	dec := configured(&req)
	dec.BatchOrder = []uint32{1, 0}
	expectRender(t, req, nil, dec, `
排 20 机1 人1 周一 08:00..周一 10:00
排 10 机0 人0 周一 08:00..周一 10:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0
范围 工序[10 20] 批[0 1] 已知=true 完整=true
`)
	dec.Pins = []Pin{{Op: 0, Machine: 1, Operator: 3}}
	expectRender(t, req, nil, dec, `
排 20 机0 人0 周一 08:00..周一 10:00
排 10 机1 人1 周一 08:00..周一 10:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0
范围 工序[10 20] 批[0 1] 已知=true 完整=true
`)
	req.WindowEndExclUs = at(monday, 11)
	dec.Pins = []Pin{{Op: 0, Machine: 0, Operator: 2}, {Op: 1, Machine: 0, Operator: 2}}
	expectRender(t, req, nil, dec, `
排 20 机0 人0 周一 08:00..周一 10:00
败 10 越出窗口 估计完工周一 12:00
指标 部分已知 完工批1 未排批1 失败1 超期0 拖期0h 加权0h 跨度2h 换型0
范围 工序[20] 批[1] 已知=true 完整=false
`)
}

// TestGoldenSgsGraphFailure：活动分件图上的 SGS 失败传播，窗口止点周五 12:00。工序 10、40、60 放行太晚都越出窗口，工序 50 先排
// （不受罚）；受罚候选按余量先派工序 10：后继 20、70 图阻塞，种子 30 是固定后继记顺序冲突，同批的 40 连带跳过；工序 60 随后越出
// 窗口，它的后继 70 已阻塞。种子 30 是工序 10、20 的可达固定后道，它们的闭截止是周五 14:00，日历上可达，不被求解前隔离。
func TestGoldenSgsGraphFailure(t *testing.T) {
	w := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 1}}}
	req := w.request()
	req.WindowEndExclUs = at(monday+4, 12)
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityNormal, monday+1)}
	first := released(fixed(internalOp(0, 10, 1, 0, 2*hourUs), 0, 0), at(monday+4, 11))
	first.HasPiece = true
	req.SolveOps = []wire.SolveOpRow{
		first,
		fixed(internalOp(0, 20, 2, 0, hourUs), 0, 0),
		seedOp(internalOp(0, 30, 3, 0, 0)),
		released(fixed(internalOp(0, 40, 4, 0, hourUs), 0, 0), at(monday+4, 11)+45*minuteUs),
		fixed(internalOp(1, 50, 1, 0, hourUs), 0, 0),
		released(fixed(internalOp(1, 60, 2, 0, hourUs), 0, 0), at(monday+4, 11)+30*minuteUs),
		fixed(internalOp(1, 70, 3, 0, hourUs), 0, 0),
	}
	req.SolveSeeds = []wire.SolveSeedRow{internalSeed(2, 0, 0, at(monday+4, 14), at(monday+4, 15))}
	expectRender(t, req, map[uint32][]uint32{1: {0}, 2: {1}, 6: {1, 5}}, configured(&req), `
排 50 机0 人0 周一 08:00..周一 09:00
败 20 图阻塞 源10
败 70 图阻塞 源10
败 10 顺序冲突 冲突1
败 10 越出窗口 估计完工周五 13:00
败 40 批内跳过 源10
败 60 越出窗口 估计完工周五 12:30
冲突固定 30
指标 部分已知 完工批0 未排批0 失败5 超期0 拖期0h 加权0h 跨度103h 换型0
范围 工序[30 50] 批[] 已知=true 完整=false
`)
}

// TestGoldenGraphRanks：非分件卡（启用工艺图搜索）上，带图优先秩的 SGS 按派工图就绪派工，不带秩的按线性批头。派工图把批次 0 的
// 活动行连成链，越过跳过的工序 15（20 的前道是 10）。秩 30 < 10 < 20：秩先于余量，30 先派；20 等 10 完工后就绪。不带秩时
// 批次 0 交期更早，按批头 10、20、30。
func TestGoldenGraphRanks(t *testing.T) {
	req := world{}.request()
	req.GraphSearchEnabled = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityNormal, monday+1)}
	skipped := inactiveOp(externalOp(0, 15, 2, 0))
	req.SolveOps = []wire.SolveOpRow{externalOp(0, 10, 1, 2*hourUs), skipped, externalOp(0, 20, 3, hourUs), externalOp(1, 30, 1, 3*hourUs)}
	preds := chain(&req)
	ranked := configured(&req)
	ranked.GraphRanks = []uint32{1, 3, 2, 0}
	expectRender(t, req, preds, ranked, `
排 30 周一 08:00..周一 11:00
排 10 周一 08:00..周一 10:00
排 20 周一 10:00..周一 11:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度3h 换型0
范围 工序[10 20 30] 批[0 1] 已知=true 完整=true
`)
	expectRender(t, req, preds, configured(&req), `
排 10 周一 08:00..周一 10:00
排 20 周一 10:00..周一 11:00
排 30 周一 08:00..周一 11:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度3h 换型0
范围 工序[10 20 30] 批[0 1] 已知=true 完整=true
`)
}

// TestGoldenExternalGroups：外协单道与合并外协组。批次 1 的组 1 由种子定下组块，待排成员直接沿用；工序 70 可达异组固定前道（种子
// 50，周二 08:00 完工），执行放行周二 09:00 更晚。批次 0 的组 0 由首个排出的成员按组周期 2 天定下组块。批次 1 交期周一：批头
// 余量为 0、工序 70 余量为负（-3h，urgent 乘 12），都先于批次 0 派出；批次 1 完工周二 11:00，超期 11h、加权 22h。
func TestGoldenExternalGroups(t *testing.T) {
	w := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 1}}}
	req := w.request()
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+3), batch(wire.SolvePriorityUrgent, monday)}
	req.SolveOps = []wire.SolveOpRow{
		externalOp(0, 10, 1, dayUs),
		groupMember(0, 20, 2, 0),
		groupMember(0, 30, 3, 0),
		fixed(internalOp(0, 40, 4, 0, hourUs), 0, 0),
		seedOp(groupMember(1, 50, 1, 1)),
		groupMember(1, 60, 2, 1),
		released(externalOp(1, 70, 3, 2*hourUs), at(monday+1, 9)),
	}
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 2 * dayUs}, {TotalUs: hourUs}}
	seed := pinnedSeed(4, at(monday, 8), at(monday+1, 8))
	seed.Kind = wire.SolveSeedGroupDerived
	req.SolveSeeds = []wire.SolveSeedRow{seed}
	expectRender(t, req, chain(&req), configured(&req), `
排 60 周一 08:00..周二 08:00
排 70 周二 09:00..周二 11:00
排 10 周一 08:00..周二 08:00
排 20 周二 08:00..周四 08:00
排 30 周二 08:00..周四 08:00
排 40 机0 人0 周四 08:00..周四 09:00
指标 完整 完工批2 未排批0 失败0 超期1 拖期11h 加权22h 跨度73h 换型0
范围 工序[10 20 30 40 50 60 70] 批[0 1] 已知=true 完整=true
`)
}

// TestGoldenDispatchRules：三条派工规则在同一组批头上的次序。批次 2 已过交期（余量、剩余时间都为负）三条规则都先派；slack 下
// 批次 0、1 的余量键相同（48h），按优先级名次 urgent 在前；cr 与 atc 下批次 0 在前。
func TestGoldenDispatchRules(t *testing.T) {
	base := world{}.request()
	base.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday+1), batch(wire.SolvePriorityUrgent, monday+2), batch(wire.SolvePriorityNormal, monday-1),
	}
	base.SolveOps = []wire.SolveOpRow{
		externalOp(0, 10, 1, dayUs), externalOp(1, 20, 1, 8*hourUs), released(externalOp(2, 30, 1, 2*hourUs), at(monday, 10)),
	}
	const metrics = `
指标 完整 完工批3 未排批0 失败0 超期1 拖期12h 加权12h 跨度24h 换型0
范围 工序[10 20 30] 批[0 1 2] 已知=true 完整=true`
	for _, c := range []struct {
		rule wire.SolveDispatchRule
		want string
	}{
		{wire.SolveRuleSlack, `
排 30 周一 10:00..周一 12:00
排 20 周一 08:00..周一 16:00
排 10 周一 08:00..周二 08:00` + metrics},
		{wire.SolveRuleCr, `
排 30 周一 10:00..周一 12:00
排 10 周一 08:00..周二 08:00
排 20 周一 08:00..周一 16:00` + metrics},
		{wire.SolveRuleAtc, `
排 30 周一 10:00..周一 12:00
排 10 周一 08:00..周二 08:00
排 20 周一 08:00..周一 16:00` + metrics},
	} {
		req := base
		req.DispatchRule = c.rule
		expectRender(t, req, nil, configured(&req), c.want)
	}
}

// TestGoldenBatchStrategies：四种批次策略与显式批次序。每批一道 1h 外协，批次序派工下结果顺序就是批次名次，也就是 BatchSequence。
func TestGoldenBatchStrategies(t *testing.T) {
	base := world{}.request()
	base.DispatchMode = wire.SolveDispatchBatchOrder
	created := func(b wire.SolveBatchRow, us int64) wire.SolveBatchRow {
		b.HasCreatedAt, b.CreatedAtUs = true, us
		return b
	}
	noDue := wire.SolveBatchRow{Priority: wire.SolvePriorityCritical, BaseUs: at(monday, 8)}
	base.SolveBatches = []wire.SolveBatchRow{
		created(batch(wire.SolvePriorityNormal, monday+1), 300),
		created(noDue, 100),
		batch(wire.SolvePriorityUrgent, monday-1),
		created(batch(wire.SolvePriorityNormal, monday+1), 200),
		created(batch(wire.SolvePriorityNormal, monday+150), 50),
	}
	for b := range base.SolveBatches {
		base.SolveOps = append(base.SolveOps, externalOp(uint32(b), int64(10*(b+1)), 1, hourUs))
	}
	finalize(&base, nil)
	card := cardOf(t, &base)
	for _, c := range []struct {
		name     string
		strategy wire.SolveSortStrategy
		pw, dw   uint16
		override []uint32
		want     []int64
	}{
		// (优先级, 交期)：critical 无交期的批次 1 最先；批次 0、3 同为 normal 与周二交期，按批次下标。
		{"Priority", wire.SolveSortPriority, 0, 0, nil, []int64{20, 30, 10, 40, 50}},
		// (无交期在后, 交期, 优先级)。
		{"Due", wire.SolveSortDue, 0, 0, nil, []int64{30, 10, 40, 50, 20}},
		// 分 = 200×优先级分 + 160×交期分：批次 2 交期早于排产起日记满分 100，批次 4 交期 150 天后记 0。
		{"Weighted", wire.SolveSortWeighted, 200, 160, nil, []int64{30, 20, 10, 40, 50}},
		{"Weighted 只看优先级", wire.SolveSortWeighted, 1, 0, nil, []int64{20, 30, 10, 40, 50}},
		// (无创建时刻在后, 创建时刻)。
		{"Fifo", wire.SolveSortFifo, 0, 0, nil, []int64{50, 20, 40, 10, 30}},
		{"显式批次序", wire.SolveSortPriority, 0, 0, []uint32{3, 2, 4, 1, 0}, []int64{40, 30, 50, 20, 10}},
	} {
		dec := Decision{Mode: wire.SolveDispatchBatchOrder, Sort: c.strategy, PriorityWeight: c.pw, DueWeight: c.dw, BatchOrder: c.override}
		var got, sequence []int64
		for _, r := range decodeOnce(&card, dec).Results {
			got = append(got, base.SolveOps[r.OpIdx].OpID)
		}
		for _, b := range BatchSequence(&card, &dec) {
			sequence = append(sequence, base.SolveOps[card.PendingOps(b)[0]].OpID)
		}
		if !slices.Equal(got, c.want) || !slices.Equal(sequence, c.want) {
			t.Fatalf("%s：派工次序 %v、批次序 %v，应为 %v", c.name, got, sequence, c.want)
		}
	}
}

// TestGoldenBatchOrderFailures：批次序派工下的失败归因与求解前隔离，窗口止点周二 12:00。
//   - 工序 20 完工越过窗口（估计完工周二 14:00），同批工序 25 连带跳过；工序 30 是零工时，放行恰在窗口止点也算越出窗口；
//   - 求解前隔离：工序 40 的固定后道（种子 45）周二 10:00 开工，它的两名候选人员都要到 14:00 才完工，越截止；工序 60 周日放行，
//     日历耗尽，它的后道 65 随之隔离；隔离计入失败数与失败证据；
//   - 自动派工：工序 50 的配对都越出窗口；
//   - 工序 80 零工时自动派工：按设备、人员下标遍历，(机0,人0) 先放下；机台 1 上两个配对的开工恰为当前最优完工、不剪枝，
//     (机1,人1) 负荷最小入选；
//   - 显式批次序只排可移动批次 0、1、3、5：批次 2、4 没有待排工序（隔离或种子）。
func TestGoldenBatchOrderFailures(t *testing.T) {
	w := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 1}, {0, 1, 2}, {1, 1, 1}}}
	req := w.request()
	req.DispatchMode, req.AutoAssign = wire.SolveDispatchBatchOrder, true
	req.WindowEndExclUs = at(monday+1, 12)
	for range 6 {
		req.SolveBatches = append(req.SolveBatches, batch(wire.SolvePriorityNormal, monday+4))
	}
	req.SolveOps = []wire.SolveOpRow{
		released(fixed(internalOp(0, 10, 1, 0, 4*hourUs), 0, 0), at(monday, 14)),
		fixed(internalOp(0, 20, 2, 0, 4*hourUs), 0, 0),
		fixed(internalOp(0, 25, 3, 0, hourUs), 1, 1),
		released(fixed(internalOp(1, 30, 1, 0, 0), 1, 1), at(monday+1, 12)),
		released(internalOp(2, 40, 1, 0, 6*hourUs), at(monday+1, 8)),
		seedOp(externalOp(2, 45, 2, hourUs)),
		released(internalOp(3, 50, 1, 0, 3*hourUs), at(monday+1, 10)),
		released(internalOp(4, 60, 1, 0, 3*hourUs), at(monday+6, 8)),
		fixed(internalOp(4, 65, 2, 0, hourUs), 1, 1),
		released(internalOp(5, 80, 1, 0, 0), at(monday+1, 9)),
	}
	req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(5, at(monday+1, 10), at(monday+1, 11))}
	dec := configured(&req)
	dec.BatchOrder = []uint32{0, 1, 3, 5}
	expectRender(t, req, chain(&req), dec, `
隔离 40 越截止 估计完工周二 14:00
隔离 60 无工作时间
隔离 65 前道隔离 源60
排 10 机0 人0 周一 14:00..周二 10:00
排 80 机1 人1 周二 09:00..周二 09:00
败 20 越出窗口 估计完工周二 14:00
败 25 批内跳过 源20
败 30 越出窗口 估计完工周二 12:00
败 50 自动派工受阻
指标 部分已知 完工批1 未排批3 失败7 超期0 拖期0h 加权0h 跨度21h 换型0
范围 工序[10 45 80] 批[5] 已知=true 完整=false
`)
}

// TestGoldenDeadlineAttribution：解码期的越截止归因。工序 40 的固定后道（种子 45）周一 10:00 开工，日历上 08:00–10:00 可达；范围外
// 占用让三个配对都推迟：(机0,人0)、(机1,人0) 到 09:00 才能开工，(机1,人1) 到 08:30，三者都越截止且都已证，估计完工取最早的
// 10:30。
func TestGoldenDeadlineAttribution(t *testing.T) {
	w := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 1}, {0, 1, 2}, {1, 1, 1}}}
	req := w.request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+4)}
	req.SolveOps = []wire.SolveOpRow{internalOp(0, 40, 1, 0, 2*hourUs), seedOp(externalOp(0, 45, 2, hourUs))}
	req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(1, at(monday, 10), at(monday, 11))}
	req.SolveOutside = []wire.SolveOutsideRow{
		{OpID: 900, MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday, 8), EndUs: at(monday, 9)},
		{OpID: 901, MachineIdx: 1, OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 8) + 30*minuteUs},
	}
	expectRender(t, req, chain(&req), configured(&req), `
败 40 越截止 估计完工周一 10:30
指标 部分已知 完工批0 未排批0 失败1 超期0 拖期0h 加权0h 跨度1h 换型0
范围 工序[45] 批[] 已知=true 完整=false
`)
}

// TestGoldenEvaluation：评估口径。批次 0 只有一道跳过的工序（不是解码目标，未完工且没有失败证据，部分未知）；批次 1 完工恰在交期
// 排他时刻（周二 00:00），超期但拖期为 0；批次 2（critical）的种子完工周三 08:00 晚于本趟结果，批次完工取最晚者，拖期 32h、
// 加权 96h。没有工艺关系。
func TestGoldenEvaluation(t *testing.T) {
	req := world{}.request()
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityCritical, monday),
	}
	req.SolveOps = []wire.SolveOpRow{
		inactiveOp(externalOp(0, 5, 1, 0)),
		externalOp(1, 10, 1, 16*hourUs),
		seedOp(externalOp(2, 20, 1, hourUs)),
		externalOp(2, 30, 2, hourUs),
	}
	req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(2, at(monday, 8), at(monday+2, 8))}
	expectRender(t, req, nil, configured(&req), `
排 10 周一 08:00..周二 00:00
排 30 周一 08:00..周一 09:00
指标 部分未知 完工批2 未排批1 失败0 超期2 拖期32h 加权96h 跨度48h 换型0
范围 工序[10 20 30] 批[1 2] 已知=false 完整=false
`)
}

// TestGoldenChangeover：换型。自动派工的两个配对完工相同，机台 0 末尾是工种 0（范围外占用 900），机台 1 末尾是工种 1（901），
// 插入工种 1 的工序在机台 1 上换型增量为 0，入选。最终统计里纯换型背景与已有段 (OpID, 起, 止) 相同的去重；不同的背景插在工序
// 之前时，工序那一段记一次换型。
func TestGoldenChangeover(t *testing.T) {
	w := world{machines: 2, operators: 1, types: [][2]uint32{{0, 1}, {1, 1}}, auths: [][3]int32{{0, 0, 1}, {0, 1, 1}}}
	base := w.request()
	base.AutoAssign = true
	base.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+1)}
	base.SolveOps = []wire.SolveOpRow{internalOp(0, 10, 1, 1, 2*hourUs)}
	outside := func(machine uint32, opID int64, typ uint32) wire.SolveOutsideRow {
		return wire.SolveOutsideRow{OpID: opID, MachineIdx: machine, HasWorkType: true, WorkTypeIdx: typ,
			StartUs: at(monday, 6), EndUs: at(monday, 7)}
	}
	base.SolveOutside = []wire.SolveOutsideRow{outside(0, 900, 0), outside(1, 901, 1)}
	bg := func(opID int64, typ uint32, startUs int64) wire.SolveChangeoverBgRow {
		return wire.SolveChangeoverBgRow{MachineIdx: 1, HasWorkType: true, WorkTypeIdx: typ, OpID: opID, StartUs: startUs, EndUs: at(monday, 7)}
	}
	const scope = "\n范围 工序[10] 批[0] 已知=true 完整=true"
	for _, c := range []struct {
		bg   []wire.SolveChangeoverBgRow
		want string
	}{
		{nil, `
排 10 机1 人0 周一 08:00..周一 10:00
指标 完整 完工批1 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0` + scope},
		{[]wire.SolveChangeoverBgRow{bg(901, 1, at(monday, 6))}, `
排 10 机1 人0 周一 08:00..周一 10:00
指标 完整 完工批1 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型0` + scope},
		{[]wire.SolveChangeoverBgRow{bg(902, 0, at(monday, 6)+30*minuteUs)}, `
排 10 机1 人0 周一 08:00..周一 10:00
指标 完整 完工批1 未排批0 失败0 超期0 拖期0h 加权0h 跨度2h 换型1` + scope},
	} {
		req := base
		req.SolveChangeoverBg = c.bg
		expectRender(t, req, nil, configured(&req), c.want)
	}
}

// TestGoldenAutoAssignLoad：自动派工的四个配对完工、换型都相同时按负荷（设备与人员忙时之和）取舍，负荷先于授权秩：只有人员 0
// 还没有忙时，(机0,人0) 授权秩最差也入选。
func TestGoldenAutoAssignLoad(t *testing.T) {
	w := world{machines: 2, operators: 3, types: [][2]uint32{{0, 0}, {1, 0}},
		auths: [][3]int32{{0, 0, 2}, {1, 0, 1}, {1, 1, 1}, {2, 1, 1}}}
	req := w.request()
	req.DispatchMode, req.AutoAssign = wire.SolveDispatchBatchOrder, true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+1), batch(wire.SolvePriorityNormal, monday+1)}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, hourUs), 0, 1), fixed(internalOp(0, 20, 2, 0, hourUs), 1, 2),
		released(internalOp(1, 30, 1, 0, hourUs), at(monday, 10)),
	}
	expectRender(t, req, chain(&req), configured(&req), `
排 10 机0 人1 周一 08:00..周一 09:00
排 20 机1 人2 周一 09:00..周一 10:00
排 30 机0 人0 周一 10:00..周一 11:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度3h 换型0
范围 工序[10 20 30] 批[0 1] 已知=true 完整=true
`)
}

// TestWeightedDueScore：Weighted 的交期分按交期距排产起日的天数线性递减、封顶 100 天：交期 93 天后得 7 分，150 天后与 100 天后
// 同为 0 分（平局按批次下标）。
func TestWeightedDueScore(t *testing.T) {
	req := world{}.request()
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday+150), batch(wire.SolvePriorityNormal, monday+93), batch(wire.SolvePriorityNormal, monday+100),
	}
	req.SolveOps = []wire.SolveOpRow{externalOp(0, 10, 1, hourUs), externalOp(1, 20, 1, hourUs), externalOp(2, 30, 1, hourUs)}
	finalize(&req, nil)
	card := cardOf(t, &req)
	dec := Decision{Mode: wire.SolveDispatchBatchOrder, Sort: wire.SolveSortWeighted, DueWeight: 160}
	var got []int64
	for _, r := range decodeOnce(&card, dec).Results {
		got = append(got, req.SolveOps[r.OpIdx].OpID)
	}
	if want := []int64{20, 10, 30}; !slices.Equal(got, want) {
		t.Fatalf("派工次序 %v，应为 %v", got, want)
	}
}

// TestGoldenClosedBounds：完工恰在固定后道闭截止上、恰在排产窗口止点上都不算越界（自制与外协各一道），窗口止点周二 12:00。
// 工序 10、20 的闭截止是同批种子 11、21 的首开周一 12:00。
func TestGoldenClosedBounds(t *testing.T) {
	w := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}}, auths: [][3]int32{{0, 0, 1}, {1, 1, 1}}}
	req := w.request()
	req.WindowEndExclUs = at(monday+1, 12)
	for range 4 {
		req.SolveBatches = append(req.SolveBatches, batch(wire.SolvePriorityNormal, monday+3))
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, 4*hourUs), 0, 0),
		seedOp(externalOp(0, 11, 2, hourUs)),
		externalOp(1, 20, 1, 4*hourUs),
		seedOp(externalOp(1, 21, 2, hourUs)),
		fixed(internalOp(2, 30, 1, 0, 12*hourUs), 1, 1),
		released(externalOp(3, 40, 1, 4*hourUs), at(monday+1, 8)),
	}
	req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(1, at(monday, 12), at(monday, 13)), pinnedSeed(3, at(monday, 12), at(monday, 13))}
	expectRender(t, req, chain(&req), configured(&req), `
排 40 周二 08:00..周二 12:00
排 30 机1 人1 周一 08:00..周二 12:00
排 10 机0 人0 周一 08:00..周一 12:00
排 20 周一 08:00..周一 12:00
指标 完整 完工批4 未排批0 失败0 超期0 拖期0h 加权0h 跨度28h 换型0
范围 工序[10 11 20 21 30 40] 批[0 1 2 3] 已知=true 完整=true
`)
}

// TestGoldenLoadFromOccupancy：负荷只按设备与人员上的占用时长累计。工序 Q 只预设人员 0，候选是两台设备上的 (机,人0)，完工相同；
// 机台 0 上的占用 4h（种子）或 8h（本趟结果）长于机台 1 上的 1h，Q 选机台 1。
func TestGoldenLoadFromOccupancy(t *testing.T) {
	w := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {1, 0}},
		auths: [][3]int32{{0, 0, 1}, {0, 1, 1}, {1, 0, 1}, {1, 1, 1}}}
	q := released(internalOp(1, 30, 1, 0, hourUs), at(monday+2, 8))
	q.HasOperator = true
	t.Run("种子", func(t *testing.T) {
		req := w.request()
		req.AutoAssign = true
		req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+3), batch(wire.SolvePriorityNormal, monday+3)}
		req.SolveOps = []wire.SolveOpRow{seedOp(internalOp(0, 10, 1, 0, 0)), seedOp(internalOp(0, 20, 2, 0, 0)), q}
		req.SolveSeeds = []wire.SolveSeedRow{
			internalSeed(0, 0, 1, at(monday, 8), at(monday, 12)),
			internalSeed(1, 1, 1, at(monday+1, 8), at(monday+1, 9)),
		}
		expectRender(t, req, chain(&req), configured(&req), `
排 30 机1 人0 周三 08:00..周三 09:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度49h 换型0
范围 工序[10 20 30] 批[0 1] 已知=true 完整=true
`)
	})
	t.Run("本趟结果", func(t *testing.T) {
		req := w.request()
		req.DispatchMode, req.AutoAssign = wire.SolveDispatchBatchOrder, true
		req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+3), batch(wire.SolvePriorityNormal, monday+3)}
		req.SolveOps = []wire.SolveOpRow{fixed(internalOp(0, 10, 1, 0, 8*hourUs), 0, 1), fixed(internalOp(0, 20, 2, 0, hourUs), 1, 1), q}
		dec := configured(&req)
		dec.BatchOrder = []uint32{0, 1}
		expectRender(t, req, chain(&req), dec, `
排 10 机0 人1 周一 08:00..周一 16:00
排 20 机1 人1 周二 08:00..周二 09:00
排 30 机1 人0 周三 08:00..周三 09:00
指标 完整 完工批2 未排批0 失败0 超期0 拖期0h 加权0h 跨度49h 换型0
范围 工序[10 20 30] 批[0 1] 已知=true 完整=true
`)
	})
}

// TestGoldenUrgentCalendar：周一全局只许急件。normal 批次的工序推到周二；urgent 与 critical 都按急件许可推进，周一开工。
func TestGoldenUrgentCalendar(t *testing.T) {
	w := world{machines: 3, operators: 3, types: [][2]uint32{{0, 0}, {1, 0}, {2, 0}}, auths: [][3]int32{{0, 0, 1}, {1, 1, 1}, {2, 2, 1}}}
	req := w.request()
	req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: monday, AllowUrgent: true, EffBp: 10000}}
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday+3), batch(wire.SolvePriorityUrgent, monday+3), batch(wire.SolvePriorityCritical, monday+3),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, 2*hourUs), 0, 0), fixed(internalOp(1, 20, 1, 0, 2*hourUs), 1, 1), fixed(internalOp(2, 30, 1, 0, 2*hourUs), 2, 2),
	}
	expectRender(t, req, nil, configured(&req), `
排 30 机2 人2 周一 08:00..周一 10:00
排 20 机1 人1 周一 08:00..周一 10:00
排 10 机0 人0 周二 08:00..周二 10:00
指标 完整 完工批3 未排批0 失败0 超期0 拖期0h 加权0h 跨度26h 换型0
范围 工序[10 20 30] 批[0 1 2] 已知=true 完整=true
`)
}

// TestGoldenSlackSign：余量为负的批头（-1h，键 -6h）先于余量为小正数的批头（0.5h，键 3h）。
func TestGoldenSlackSign(t *testing.T) {
	req := world{}.request()
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday), batch(wire.SolvePriorityNormal, monday-1)}
	req.SolveOps = []wire.SolveOpRow{externalOp(0, 10, 1, 7*hourUs+30*minuteUs), externalOp(1, 20, 1, hourUs)}
	expectRender(t, req, nil, configured(&req), `
排 20 周一 08:00..周一 09:00
排 10 周一 08:00..周一 15:30
指标 完整 完工批2 未排批0 失败0 超期1 拖期9h 加权9h 跨度450m 换型0
范围 工序[10 20] 批[0 1] 已知=true 完整=true
`)
}
