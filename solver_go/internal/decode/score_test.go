package decode

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// TestSoftDueExclusiveMinusOneNightShift：周一班段 08:00-17:00，周二零点开班 00:00-06:00。
// 批次 0（交期周一，排他交期周二 00:00）是 1h 自制 → 7h 外协 → 0h 自制点事件；批次 1（同交期周一）是单道 2h 自制。
// 软交期以 dueUs-1（周一 23:59:59.999999）起逆推，点事件落周一 16:59:59.999999、首道软截止周一 09:59:59.999999（余量约 1h），
// 先于批次 1（余量 7h）派出，两批均按期（0 超期）；若漏减 1µs 则点事件落周二 00:00、首道虚高 7h 晚排致批次 0 逾期。
func TestSoftDueExclusiveMinusOneNightShift(t *testing.T) {
	w := world{
		machines: 1, operators: 1,
		types: [][2]uint32{{0, 0}},
		auths: [][3]int32{{0, 0, 0}},
	}
	req := w.request()
	req.CalPeriodSets = []wire.CalPeriodSetRow{{Count: 1}, {Count: 1}}
	req.CalPeriods = []wire.CalPeriodRow{
		{LowMin: 8 * 60, HighMin: 17 * 60},
		{LowMin: 0, HighMin: 6 * 60},
	}
	req.CalGlobalDays = []wire.CalGlobalDayRow{
		{Day: monday + 1, AllowNormal: true, AllowUrgent: true, EffBp: 10000, PeriodSet: 1},
	}
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityNormal, monday),
		batch(wire.SolvePriorityNormal, monday),
	}
	req.SolveOps = []wire.SolveOpRow{
		fixed(internalOp(0, 10, 1, 0, hourUs), 0, 0),
		externalOp(0, 11, 2, 7*hourUs),
		fixed(internalOp(0, 12, 3, 0, 0), 0, 0),
		fixed(internalOp(1, 20, 1, 0, 2*hourUs), 0, 0),
	}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	if got, ok := card.SoftDueFinish(0); !ok || got != at(monday, 10)-1 {
		t.Fatalf("op0 SoftDueFinish=(%d, %t)，应为 周一 10:00 - 1µs (%d)", got, ok, at(monday, 10)-1)
	}
	dec := configured(&req)
	ws := NewWorkspace(&card)
	out, _ := assertMatchesRef(t, &card, &dec, &ws)
	if !out.Scope.IsComplete || out.Metrics.OverdueCount != 0 || out.Results[0].OpIdx != 0 {
		t.Fatalf("应先排 op0 且两批均按期（0 超期），实际 metrics=%+v results=%+v", out.Metrics, out.Results)
	}
}

// TestHardZeroRescueBoundaries 核收窄版 hardZero 抢救资格的反例与正对照：
//   - 反例 A（endUs > lf）：已越过中间逆推最迟完工但未越本道 FinishBy 的失守工序不触发抢救，让位给真正命中闭截止的工序；
//   - 反例 B（周五→周一双候选 / 单机双人 / 外协）：非单配对自制工序在 endUs < lf 跨周末零工时时不触发抢救，保住整卡可行；
//   - 正对照 C（周五→周一单候选与钉选）：单配对自制工序与被钉选工序在 endUs < lf 跨周末零工时时触发抢救，压过无固定后道的高优批次保住整卡可行。
func TestHardZeroRescueBoundaries(t *testing.T) {
	// 反例 A：op0(2h)→op1(2h)→种子 op2(12:00) 使 op0 LatestFinish=10:00、FinishBy=12:00；范围外占 M0 08:00..09:00 后
	// op0 落 09:00..11:00（!penalty 且 endUs=11:00 > lf=10:00）。批 1 的 op3(2h)→种子 op4(11:00) 命中 endUs==lf==11:00。
	// op0 不得触发 hardZero，op3 抢先占 M0 09:00..11:00 完成批 1。
	t.Run("counterexample_A_end_after_lf_no_rescue", func(t *testing.T) {
		w := world{
			machines: 1, operators: 1,
			types: [][2]uint32{{0, 0}},
			auths: [][3]int32{{0, 0, 0}},
		}
		req := w.request()
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday),
			batch(wire.SolvePriorityNormal, monday+4),
		}
		req.SolveOutside = []wire.SolveOutsideRow{
			{OpID: 9001, MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday, 8), EndUs: at(monday, 9)},
		}
		req.SolveOps = []wire.SolveOpRow{
			fixed(internalOp(0, 10, 1, 0, 2*hourUs), 0, 0),
			fixed(internalOp(0, 11, 2, 0, 2*hourUs), 0, 0),
			seedOp(externalOp(0, 12, 3, hourUs)),
			fixed(internalOp(1, 20, 1, 0, 2*hourUs), 0, 0),
			seedOp(externalOp(1, 21, 2, hourUs)),
		}
		req.SolveSeeds = []wire.SolveSeedRow{
			pinnedSeed(2, at(monday, 12), at(monday, 13)),
			pinnedSeed(4, at(monday, 11), at(monday, 12)),
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, steps := assertMatchesRef(t, &card, &dec, &ws)
		if steps[0].op != 3 || !steps[0].key.hardZero {
			t.Fatalf("应由 op3 触发 hardZero 先派，实际首步 %+v", steps[0])
		}
		if out.Metrics.CompletedBatches != 1 || out.Results[0].OpIdx != 3 {
			t.Fatalf("批 1 应完整排出，实际 metrics=%+v results=%+v", out.Metrics, out.Results)
		}
		// 显式核 op0 在 09:00..11:00（endUs > lf）时 hardZero=false。
		d := newDecoder(&card)
		d.reset(&card, &dec)
		d.inject()
		c0 := d.scoreCandidate(0)
		if c0.key.penalty || c0.key.hardZero {
			t.Fatalf("op0(endUs=11:00 > lf=10:00) 应为 !penalty && !hardZero，实际 %+v", c0.key)
		}
	})

	// 周五 12:00 起点、跨周末到下周一的公共请求底座（两周日历，周一至周五 08:00..16:00）。
	weekendReq := func(w world) wire.SolveRequest {
		req := w.request()
		req.AutoAssign = true
		req.CalLastDay = monday + 13
		req.WindowStartUs = at(monday+4, 12)
		req.WindowEndExclUs = at(monday+10, 0)
		return req
	}

	// 反例 A 补充：跨周末零工时点工序（endUs > lf 但 dueSpan(endUs, lf) == 0 且 !penalty）。
	// 周五 12:00 放行，范围外占 M0/O0 周五 12:00..15:00；同批 op0(1h 自制)→op1(0h 自制点工序)→op2(64h 外协)→op3(下周一 08:00 固定种子)。
	// op1 LatestFinish=周五 16:00、FinishBy=下周一 08:00；op0 落周五 15:00..16:00 后，op1 排在下周一 08:00（endUs > lf 且 !penalty），
	// 跨周末 dueSpan(周一 08:00, 周五 16:00) == 0，须由 in.endUs < lf 守卫保住 hardZero == false。
	t.Run("counterexample_A_point_op_after_lf_zero_weekend_span", func(t *testing.T) {
		w := world{
			machines: 1, operators: 1,
			types: [][2]uint32{{0, 0}},
			auths: [][3]int32{{0, 0, 0}},
		}
		req := weekendReq(w)
		req.SolveBatches = []wire.SolveBatchRow{
			{Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: monday + 9, BaseUs: at(monday+4, 12)},
		}
		req.SolveOutside = []wire.SolveOutsideRow{
			{OpID: 9002, MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday+4, 12), EndUs: at(monday+4, 15)},
		}
		req.SolveOps = []wire.SolveOpRow{
			fixed(internalOp(0, 10, 1, 0, hourUs), 0, 0),
			fixed(internalOp(0, 11, 2, 0, 0), 0, 0),
			externalOp(0, 12, 3, 64*hourUs),
			seedOp(externalOp(0, 13, 4, hourUs)),
		}
		req.SolveSeeds = []wire.SolveSeedRow{
			pinnedSeed(3, at(monday+7, 8), at(monday+7, 9)),
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		lf, ok := card.LatestFinish(1)
		if !ok || lf != at(monday+4, 16) {
			t.Fatalf("op1 LatestFinish=(%d, %t)，应为周五 16:00 (%d)", lf, ok, at(monday+4, 16))
		}
		dec := configured(&req)
		d := newDecoder(&card)
		d.reset(&card, &dec)
		d.inject()
		d.initReady()
		d.dispatch(d.pickCandidate())
		c1 := d.scoreCandidate(1)
		if !c1.internal.found || c1.internal.slot.StartUs != at(monday+7, 8) || c1.internal.slot.EndUs != at(monday+7, 8) {
			t.Fatalf("op1 点工序应落在下周一 08:00，实际 %+v", c1.internal)
		}
		if span := d.dueSpan(c1.internal.pair.operator, false, c1.internal.slot.EndUs, lf); span != 0 {
			t.Fatalf("跨周末 dueSpan(周一08:00, 周五16:00) 应为 0，实际 %d", span)
		}
		if c1.key.penalty || c1.key.hardZero {
			t.Fatalf("op1(endUs=周一08:00 > lf=周五16:00, dueSpan==0) 应为 !penalty && !hardZero，实际 %+v", c1.key)
		}
		ws := NewWorkspace(&card)
		assertMatchesRef(t, &card, &dec, &ws)
	})

	// 反例 B：周五 12:00 起，op0（特急，双候选 M0/O0 与 M1/O1，受换型偏好 M0）后道种子钉下周一 08:00（周五 16:00..周一 08:00 零工时）；
	// op2（普通，固定 M0/O0）后道种子钉周五 16:00（endUs == lf）。op0 多候选不触发 hardZero，op2 先占 M0，op0 退走 M1，整卡 0 失败。
	t.Run("counterexample_B_multi_candidate_weekend_no_rescue", func(t *testing.T) {
		w := world{
			machines: 2, operators: 2,
			types: [][2]uint32{{0, 0}, {1, 0}},
			auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
		}
		req := weekendReq(w)
		req.SolveBatches = []wire.SolveBatchRow{
			{Priority: wire.SolvePriorityCritical, HasDueDay: true, DueDay: monday + 8, BaseUs: at(monday+4, 12)},
			{Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: monday + 8, BaseUs: at(monday+4, 12)},
		}
		req.SolveChangeoverBg = []wire.SolveChangeoverBgRow{
			{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 0, OpID: 901, StartUs: at(monday+4, 8), EndUs: at(monday+4, 9)},
			{MachineIdx: 1, HasWorkType: true, WorkTypeIdx: 1, OpID: 902, StartUs: at(monday+4, 8), EndUs: at(monday+4, 9)},
		}
		req.SolveOps = []wire.SolveOpRow{
			internalOp(0, 10, 1, 0, 4*hourUs),
			seedOp(externalOp(0, 11, 2, hourUs)),
			fixed(internalOp(1, 20, 1, 0, 4*hourUs), 0, 0),
			seedOp(externalOp(1, 21, 2, hourUs)),
		}
		req.SolveSeeds = []wire.SolveSeedRow{
			pinnedSeed(1, at(monday+7, 8), at(monday+7, 9)),
			pinnedSeed(3, at(monday+4, 16), at(monday+4, 17)),
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, steps := assertMatchesRef(t, &card, &dec, &ws)
		if !out.Scope.IsComplete || len(out.Failures) != 0 || steps[0].op != 2 || !steps[0].key.hardZero {
			t.Fatalf("双候选 op0 不应误抢 M0，应由 op2 先派并整卡可行，实际 step0=%+v out=%+v", steps[0], out)
		}
		d := newDecoder(&card)
		d.reset(&card, &dec)
		d.inject()
		if c0 := d.scoreCandidate(0); c0.key.hardZero {
			t.Fatalf("双候选 op0 在 endUs<lf 时 hardZero 应为 false，实际 %+v", c0.key)
		}
	})

	// 反例 B 补充：单机双人候选与外协工序在 endUs < lf 跨周末零工时时同样不触发 hardZero。
	t.Run("counterexample_B_single_machine_two_ops_and_external", func(t *testing.T) {
		w := world{
			machines: 1, operators: 2,
			types: [][2]uint32{{0, 0}},
			auths: [][3]int32{{0, 0, 0}, {1, 0, 0}},
		}
		req := weekendReq(w)
		req.SolveBatches = []wire.SolveBatchRow{
			{Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: monday + 8, BaseUs: at(monday+4, 12)},
			{Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: monday + 8, BaseUs: at(monday+4, 12)},
		}
		req.SolveOps = []wire.SolveOpRow{
			internalOp(0, 10, 1, 0, 4*hourUs), // 1 台机 2 名人：!singleInternalPair
			seedOp(externalOp(0, 11, 2, hourUs)),
			externalOp(1, 20, 1, 4*hourUs), // 外协：!singleInternalPair
			seedOp(externalOp(1, 21, 2, hourUs)),
		}
		req.SolveSeeds = []wire.SolveSeedRow{
			pinnedSeed(1, at(monday+7, 8), at(monday+7, 9)),
			pinnedSeed(3, at(monday+7, 8), at(monday+7, 9)),
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		d := newDecoder(&card)
		d.reset(&card, &dec)
		d.inject()
		if c0 := d.scoreCandidate(0); c0.key.hardZero {
			t.Fatalf("单机双人候选 op0 不应触发 hardZero：%+v", c0.key)
		}
		if c2 := d.scoreCandidate(2); c2.key.hardZero {
			t.Fatalf("外协 op2 在 endUs<lf 时不应触发 hardZero：%+v", c2.key)
		}
	})

	// 正对照 C：周五 12:00 起，普通批 0 的 op0（后道种子钉下周一 08:00）仅有一对可选资源（单候选或钉选），
	// 特急批 1 的 op2（无固定后道，交期周五）同争 M0/O0。op0 在 endUs=周五16:00 < lf=周一08:00 且零工作余量时触发 hardZero，
	// 压过特急批 1 保住整卡 0 失败。
	for _, tc := range []struct {
		name string
		pin  bool
	}{
		{"positive_C_single_candidate_weekend_rescue", false},
		{"positive_C_pinned_weekend_rescue", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := world{
				machines: 1, operators: 1,
				types: [][2]uint32{{0, 0}},
				auths: [][3]int32{{0, 0, 0}},
			}
			if tc.pin {
				w = world{
					machines: 2, operators: 2,
					types: [][2]uint32{{0, 0}, {1, 0}},
					auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
				}
			}
			req := weekendReq(w)
			req.SolveBatches = []wire.SolveBatchRow{
				{Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: monday + 9, BaseUs: at(monday+4, 12)},
				{Priority: wire.SolvePriorityCritical, HasDueDay: true, DueDay: monday + 4, BaseUs: at(monday+4, 12)},
			}
			req.SolveOps = []wire.SolveOpRow{
				internalOp(0, 10, 1, 0, 4*hourUs),
				seedOp(externalOp(0, 11, 2, hourUs)),
				fixed(internalOp(1, 20, 1, 0, 4*hourUs), 0, 0),
			}
			req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(1, at(monday+7, 8), at(monday+7, 9))}
			finalize(&req, chain(&req))
			card := cardOf(t, &req)
			dec := configured(&req)
			if tc.pin {
				dec.Pins = []Pin{{Op: 0, Machine: 0, Operator: 2}}
			}
			ws := NewWorkspace(&card)
			out, steps := assertMatchesRef(t, &card, &dec, &ws)
			if !out.Scope.IsComplete || len(out.Failures) != 0 || steps[0].op != 0 || !steps[0].key.hardZero {
				t.Fatalf("%s：应由 op0 触发 hardZero 先派并整卡 0 失败，实际 step0=%+v out=%+v", tc.name, steps[0], out)
			}
		})
	}
}

// TestAutoAssignSkipsSlowPairsWhenPrevTieHolds：首轮自动派工并列集 {(M0,O0),(M1,O1)} 在 09:00 完工，慢配对 (M2,O2) 在 08:30..09:30
// 落入缓存；次轮 op0 占去 M2 08:30..10:30，因并列集长度为 2 须重进 autoAssign，而并列集仍维持 09:00 完工，须跳过重探慢配对 (M2,O2)。
func TestAutoAssignSkipsSlowPairsWhenPrevTieHolds(t *testing.T) {
	w := world{
		machines: 3, operators: 3,
		types: [][2]uint32{{0, 0}, {1, 0}, {2, 0}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}, {2, 2, 0}},
	}
	req := w.request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{
		batch(wire.SolvePriorityCritical, monday),
		batch(wire.SolvePriorityNormal, monday+4),
	}
	req.SolveOutside = []wire.SolveOutsideRow{
		{OpID: 9001, MachineIdx: 2, OperatorIdx: 2, StartUs: at(monday, 8), EndUs: at(monday, 8) + 30*minuteUs},
	}
	req.SolveOps = []wire.SolveOpRow{
		released(fixed(internalOp(0, 10, 1, 0, 2*hourUs), 2, 2), at(monday, 8)+30*minuteUs), // 首派占 M2/O2 08:30..10:30
		internalOp(1, 20, 1, 0, hourUs),                                                     // 自动派工：并列 (M0,O0),(M1,O1) 08..09，慢配对 (M2,O2) 08:30..09:30
	}
	finalize(&req, chain(&req))
	card := cardOf(t, &req)
	dec := configured(&req)
	d := newDecoder(&card)
	d.reset(&card, &dec)
	d.inject()
	d.initReady()
	d.dispatch(d.pickCandidate())
	m1MemoBefore := d.activeOps[d.memoOf[1]-1].pairs[2]
	best := d.pickCandidate()
	m1 := &d.activeOps[d.memoOf[1]-1]
	if best.op != 1 || best.internal.pair.machine != 0 || m1.pairs[2] != m1MemoBefore {
		t.Fatalf("应命中并列快路径选 M0 且跳过慢配对 M2 重扫：op=%d m=%d memo现=%+v 原=%+v",
			best.op, best.internal.pair.machine, m1.pairs[2], m1MemoBefore)
	}
	ws := NewWorkspace(&card)
	assertMatchesRef(t, &card, &dec, &ws)
}

// TestDemandWindowExactCap64：超过 64 条活链时需求窗口精确封顶 64 条，第 65 条链只在前面的链完成后才滑入窗口。
func TestDemandWindowExactCap64(t *testing.T) {
	w := world{
		machines: 3, operators: 3,
		types: [][2]uint32{{0, 0}, {1, 0}, {2, 0}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 1}, {2, 2, 0}},
	}
	req := w.request()
	req.AutoAssign = true
	req.DispatchMode = wire.SolveDispatchBatchOrder
	const totalBatches = demandWindow + 2
	for b := range uint32(totalBatches) {
		req.SolveBatches = append(req.SolveBatches, batch(wire.SolvePriorityNormal, monday+4))
		switch b {
		case 0, 1:
			req.SolveOps = append(req.SolveOps, internalOp(b, int64(10*(b+1)), 1, 0, hourUs))
		case demandWindow, demandWindow + 1:
			req.SolveOps = append(req.SolveOps, fixed(internalOp(b, int64(10*(b+1)), 1, 0, hourUs), 0, 0))
		default:
			req.SolveOps = append(req.SolveOps, fixed(internalOp(b, int64(10*(b+1)), 1, 0, hourUs), 2, 2))
		}
	}
	finalize(&req, nil)
	card := cardOf(t, &req)
	dec := configured(&req)
	d := newDecoder(&card)
	d.reset(&card, &dec)
	d.inject()
	d.refreshDemand()
	if len(d.demand.window) != demandWindow || d.demand.next != demandWindow || d.demand.headBit[demandWindow] != 0 {
		t.Fatalf("初始需求窗口应恰为 %d 条且第 65 条未入窗：window=%d next=%d bit64=%d",
			demandWindow, len(d.demand.window), d.demand.next, d.demand.headBit[demandWindow])
	}
	d.demand.complete(0)
	d.refreshDemand()
	if len(d.demand.window) != demandWindow || d.demand.headBit[demandWindow] == 0 || d.demand.headBit[demandWindow+1] != 0 {
		t.Fatalf("完成 1 条后窗口应保持 %d 条、第 65 条入窗且第 66 条未入窗：window=%d bit64=%d bit65=%d",
			demandWindow, len(d.demand.window), d.demand.headBit[demandWindow], d.demand.headBit[demandWindow+1])
	}
	ws := NewWorkspace(&card)
	assertMatchesRef(t, &card, &dec, &ws)
}
