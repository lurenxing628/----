package decode

import (
	"cmp"
	"math/big"
	"reflect"
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

func refCompareNormalizedBusy(a, b pairScore) int {
	ka, kb := big.NewInt(int64(a.operatorCap)), big.NewInt(int64(b.operatorCap))
	kab := new(big.Int).Mul(ka, kb)
	lhs := new(big.Int).Add(
		new(big.Int).Mul(big.NewInt(a.machineBusyUs), kab),
		new(big.Int).Mul(big.NewInt(a.operatorBusyUs), kb),
	)
	rhs := new(big.Int).Add(
		new(big.Int).Mul(big.NewInt(b.machineBusyUs), kab),
		new(big.Int).Mul(big.NewInt(b.operatorBusyUs), ka),
	)
	return lhs.Cmp(rhs)
}

func comparePairScore(a, b pairScore) int {
	return cmp.Or(cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.changeover, b.changeover),
		refCompareNormalizedBusy(a, b),
		cmp.Compare(a.rank, b.rank), cmp.Compare(a.pair.machine, b.pair.machine), cmp.Compare(a.pair.operator, b.pair.operator))
}

func (r *refDecoder) prefers(op uint32, a, b pairScore) bool {
	c := comparePairScore(a, b)
	if a.endUs == b.endUs && a.changeover == b.changeover && r.d.c.Request().AutoAssign && r.d.c.Request().SolveOps[op].WorkUs > 0 {
		c = cmp.Or(cmp.Compare(enumerateDemand(&r.d, op, a.pair), enumerateDemand(&r.d, op, b.pair)), c)
	}
	return c == -1
}

// refDecoder 是完全独立、无任何缓存与快路径的参考解码器：不共享 PairMemo、活跃记忆槽、上轮并列集优先、单一赢家复用、超界跳过换型、
// keyInput 派键复用或线性全罚尾段一次性收尾。每步全扫 ready、按候选原序逐对无界直调 slot.Place、每次重算换型与派键，并逐轮记录实际
// 派发出的 candidate 序列，供与生产 decoder 逐步按值差分对账。
type refDecoder struct {
	d          decoder
	dispatched []candidate
}

func newRefDecoder(c *model.CardEnv, dec *Decision) *refDecoder {
	r := &refDecoder{d: newDecoder(c)}
	r.d.reset(c, dec)
	r.d.inject()
	return r
}

// estimateInternal 按无缓存、无界、原序规则估算自制工序。
func (r *refDecoder) estimateInternal(op uint32, prevEndUs int64) estimate {
	d := &r.d
	machine, operator := d.c.OpResources(int(op))
	if k := d.pinOf[op]; k >= 0 {
		machine, operator = d.dec.Pins[k].Machine, d.dec.Pins[k].Operator
	}
	if machine != model.NoResource && operator != model.NoResource {
		pair := resourcePair{machine: machine, operator: operator}
		p := d.probe(op, pair, prevEndUs)
		s, _, _ := slot.Place(&d.c, p, slot.Bound{}, p.ReleaseUs, &d.timelines[machine], &d.timelines[operator])
		penalty, _ := d.changeoverOf(op, machine, s)
		return estimate{found: true, pair: pair, slot: s, changeover: penalty}
	}
	var best pairScore
	var bestSlot slot.Slot
	hasBest := false
	var block slot.Slot
	blockKind := blockNone
	for _, c := range d.c.Candidates(int(op)) {
		for _, ro := range c.Operators {
			pair := resourcePair{machine: c.Machine, operator: ro.Operator}
			p := d.probe(op, pair, prevEndUs)
			s, _, _ := slot.Place(&d.c, p, slot.Bound{}, p.ReleaseUs, &d.timelines[c.Machine], &d.timelines[ro.Operator])
			if kind := d.blockKindOf(op, s); kind != blockNone {
				block, blockKind = preferBlock(block, blockKind, s, kind)
				continue
			}
			penalty, _ := d.changeoverOf(op, c.Machine, s)
			score := pairScore{
				endUs: s.EndUs, changeover: penalty,
				machineBusyUs: d.busyUs[c.Machine], operatorBusyUs: d.busyUs[ro.Operator],
				operatorCap: d.c.Capacity(ro.Operator), rank: ro.Rank, pair: pair,
			}
			if !hasBest || r.prefers(op, score, best) {
				best, bestSlot, hasBest = score, s, true
			}
		}
	}
	if hasBest {
		return estimate{found: true, pair: best.pair, slot: bestSlot, changeover: best.changeover}
	}
	switch blockKind {
	case blockDeadline:
		return estimate{failCode: wire.SolveFailFixedSuccessorDeadline, hasEstEnd: block.EndProven, estEndUs: provenEnd(block)}
	case blockCalendar:
		return estimate{failCode: wire.SolveFailCalendarNoWorkingTime}
	case blockNone, blockWindow:
	}
	return estimate{failCode: wire.SolveFailAutoAssignWindowBlocked}
}

// scoreCandidate 按无缓存规则给单道就绪工序打分。
func (r *refDecoder) scoreCandidate(op uint32) candidate {
	d := &r.d
	row := d.c.Request().SolveOps[op]
	prevEndUs := d.prevEnd(op)
	c := candidate{op: op}
	in := keyInput{subject: model.NoResource}
	if row.External {
		c.extStart, c.extEnd = d.externalWindow(op, prevEndUs)
		in.startUs, in.endUs, in.fixedUs = c.extStart, c.extEnd, c.extEnd-c.extStart
		_, in.penalty = d.boundViolation(op, in.startUs, in.endUs)
	} else {
		c.internal = r.estimateInternal(op, prevEndUs)
		if !c.internal.found {
			in.startUs, in.endUs, in.fixedUs, in.penalty = prevEndUs, prevEndUs, row.WorkUs, true
		} else {
			s := c.internal.slot
			in.subject, in.startUs, in.endUs, in.changeover = c.internal.pair.operator, s.StartUs, s.EndUs, c.internal.changeover
			in.measured = s.EndProven
			in.penalty = d.blockKindOf(op, s) != blockNone
		}
	}
	c.key = d.dispatchKey(op, in)
	return c
}

// run 执行无缓存参考解码，返回最终 Outcome 与逐步派发的全部 candidate。
func (r *refDecoder) run() (Outcome, []candidate) {
	d := &r.d
	switch d.dec.Mode {
	case wire.SolveDispatchBatchOrder:
		ops := d.c.Request().SolveOps
		for _, b := range d.batchOrder {
			pending := d.c.PendingOps(b)
			for k, op := range pending {
				c := candidate{op: op}
				prevEndUs := d.prevEnd(op)
				if ops[op].External {
					c.extStart, c.extEnd = d.externalWindow(op, prevEndUs)
				} else {
					c.internal = r.estimateInternal(op, prevEndUs)
				}
				r.dispatched = append(r.dispatched, c)
				d.dispatch(c)
				if d.done[op] {
					continue
				}
				for _, s := range pending[k+1:] {
					d.failedOps++
					d.recordFailure(s, wire.SolveFailSkippedAfterBatchFailure, false, 0, true, op)
				}
				break
			}
		}
	case wire.SolveDispatchSgs:
		d.initReady()
		for len(d.ready) > 0 {
			best := r.scoreCandidate(d.ready[0])
			for _, op := range d.ready[1:] {
				if c := r.scoreCandidate(op); d.compareKeys(&c.key, &best.key) == -1 {
					best = c
				}
			}
			r.dispatched = append(r.dispatched, best)
			d.dispatch(best)
		}
	}
	return d.evaluate(), r.dispatched
}

// traceProdRun 复用生产 batchOrderCandidate / failBatchRemainder / linearPenaltyTailCandidates 原语逐步执行并记录实际派发序列。
func traceProdRun(d *decoder, c *model.CardEnv, dec *Decision) (Outcome, []candidate) {
	d.reset(c, dec)
	d.inject()
	var steps []candidate
	switch d.dec.Mode {
	case wire.SolveDispatchBatchOrder:
		for _, b := range d.batchOrder {
			pending := d.c.PendingOps(b)
			for k, op := range pending {
				cand := d.batchOrderCandidate(op)
				steps = append(steps, cand)
				d.dispatch(cand)
				if d.done[op] {
					continue
				}
				d.failBatchRemainder(b, op, pending[k+1:])
				break
			}
		}
	case wire.SolveDispatchSgs:
		d.initReady()
		for len(d.ready) > 0 {
			best := d.pickCandidate()
			if !d.graph && best.key.penalty {
				for _, cand := range d.linearPenaltyTailCandidates() {
					steps = append(steps, cand)
					d.dispatch(cand)
				}
				break
			}
			steps = append(steps, best)
			d.dispatch(best)
		}
	}
	return d.evaluate(), steps
}

// assertMatchesRef 同时校验逐步 candidate 序列、公开 Decode 入口与无缓存参考解码器逐字段一致，且结束后无活跃槽泄漏。
func assertMatchesRef(t *testing.T, c *model.CardEnv, dec *Decision, ws *Workspace) (Outcome, []candidate) {
	t.Helper()
	wantOut, wantSteps := newRefDecoder(c, dec).run()
	gotOut := Decode(c, dec, ws)
	if !reflect.DeepEqual(gotOut, wantOut) {
		t.Fatalf("公开 Decode 与无缓存参考解码器不符：\n决策 %+v\n生产 %+v\n参考 %+v", *dec, gotOut, wantOut)
	}
	if len(ws.d.freeSlots) != len(ws.d.activeOps) {
		t.Fatalf("解码结束后存在活跃槽泄漏：freeSlots=%d activeOps=%d", len(ws.d.freeSlots), len(ws.d.activeOps))
	}
	for op, ref := range ws.d.memoOf {
		if ref != 0 {
			t.Fatalf("解码结束后工序 %d 的 memoOf=%d 未清零", op, ref)
		}
	}
	tracedOut, gotSteps := traceProdRun(&ws.d, c, dec)
	if !reflect.DeepEqual(tracedOut, wantOut) {
		t.Fatalf("逐步追踪输出与无缓存参考解码器不符：\n生产 %+v\n参考 %+v", tracedOut, wantOut)
	}
	if len(gotSteps) != len(wantSteps) {
		t.Fatalf("派发步数不符：生产 %d，参考 %d", len(gotSteps), len(wantSteps))
	}
	for i := range wantSteps {
		if gotSteps[i] != wantSteps[i] {
			t.Fatalf("第 %d 步派发 candidate 不符：\n生产 %+v\n参考 %+v", i, gotSteps[i], wantSteps[i])
		}
	}
	return gotOut, gotSteps
}

// TestDecodeMatchesReferenceRandom：随机合法请求 × 多卡 × 多决策，逐趟与独立无缓存参考解码器按步比对 candidate 与最终 Outcome，
// 并核对同一 Workspace 连续复用后前一趟的 Outcome.Results 不被覆盖。
func TestDecodeMatchesReferenceRandom(t *testing.T) {
	r := splitMix{state: 20261219}
	totalSteps, tailDrains, reusedPasses := 0, 0, 0
	for range 450 {
		req := randomRequest(&r)
		frame, rejection, ok := model.AdmitFrame(&req)
		if !ok {
			t.Fatalf("随机请求被拒 %+v", rejection)
		}
		cards := randomCards(&r, &frame)
		firstCard := cards[0].build(&frame)
		ws := NewWorkspace(&firstCard)
		var prevResults, prevSnap []wire.SolveResultRow
		for _, cc := range cards {
			card := cc.build(&frame)
			for range 3 {
				dec := randomDecision(&r, &card)
				out, steps := assertMatchesRef(t, &card, &dec, &ws)
				totalSteps += len(steps)
				if dec.Mode == wire.SolveDispatchSgs && !card.PieceGraph() && dec.GraphRanks == nil {
					for _, s := range steps {
						if s.key.penalty {
							tailDrains++
							break
						}
					}
				}
				if prevSnap != nil && !slices.Equal(prevResults, prevSnap) {
					t.Fatalf("复用 Workspace 后上一趟 Outcome.Results 被覆盖：现 %+v，原 %+v", prevResults, prevSnap)
				}
				prevResults = out.Results
				prevSnap = slices.Clone(out.Results)
				reusedPasses++
			}
		}
	}
	t.Logf("随机差分通过：%d 趟，%d 步 candidate，其中线性全罚收尾 %d 趟", reusedPasses, totalSteps, tailDrains)
	if totalSteps < 5000 || tailDrains < 20 {
		t.Fatalf("覆盖不足：totalSteps=%d tailDrains=%d", totalSteps, tailDrains)
	}
}

// TestRefDiffTargetedScenarios 定向覆盖派工缓存边界：
// ① PrunedLB 界放宽、② 有截止旧槽失效、③ 同完工同换型需求变、④ 上轮赢家失效、⑤ 同派键换设备、
// ⑥ 图传播移除未评分工序、⑦ 线性全罚尾段收尾、⑧ batch_order 绕过缓存、⑨ 右邻历史段归属工序 0。
func TestRefDiffTargetedScenarios(t *testing.T) {
	// ① PrunedLB 界放宽：批次 1（低优）的自动派工工序在首轮探 (M0,O0) 得 09:00，剪掉 (M1,O1)（开工 10:00 > 09:00，写入 memoPrunedLB）；
	// 批次 0（高优）先占满 M0 到 14:00；次轮 (M0,O0) 推迟到 15:00 放宽早停界，(M1,O1) 从 memoPrunedLB 重算并胜出。
	t.Run("1_pruned_lb_relaxed", func(t *testing.T) {
		w := world{
			machines: 2, operators: 2,
			types: [][2]uint32{{0, 0}, {1, 0}},
			auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
		}
		req := w.request()
		req.AutoAssign = true
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday+1),
			batch(wire.SolvePriorityNormal, monday+4),
		}
		req.SolveOutside = []wire.SolveOutsideRow{
			{OpID: 9001, MachineIdx: 1, OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 10)},
		}
		req.SolveOps = []wire.SolveOpRow{
			fixed(internalOp(0, 10, 1, 0, 6*hourUs), 0, 0), // 首轮胜出，占 M0/O0 08:00..14:00
			internalOp(1, 20, 1, 0, hourUs),                // 自动派工：首轮 M1/O1 被 09:00 剪成 PrunedLB(10:00)，次轮放宽胜出
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 2 || out.Results[1].OpIdx != 1 || out.Results[1].MachineIdx != 1 || out.Results[1].StartUs != at(monday, 10) {
			t.Fatalf("场景①应由 (M1,O1) 在 10:00 胜出，实际 %+v", out.Results)
		}
	})

	// ② 有截止旧槽失效（DeadlineTrap）与 hardZero 等号抢救：
	//   - 种子钉在 u(14) 时 op2 完工恰等于闭截止 u(14)，触发 hardZero 抢先排出（0 失败）；
	//   - 种子钉在 u(15) 时 op2 留有 10 分钟硬余量不触发抢救，批次 0 先占满 [5, 11) 与 [12, 22)，次轮 op2 旧槽失效须从 u(0) 重算得未证越截止。
	t.Run("2_deadline_old_slot_invalidated", func(t *testing.T) {
		buildReq := func(seedStart int64) wire.SolveRequest {
			w := world{
				machines: 1, operators: 2,
				types: [][2]uint32{{0, 0}},
				auths: [][3]int32{{0, 0, 0}, {1, 0, 0}},
			}
			req := w.request()
			req.SolveBatches = []wire.SolveBatchRow{
				batch(wire.SolvePriorityCritical, monday-1),
				batch(wire.SolvePriorityNormal, monday+4),
			}
			u := func(k int64) int64 { return at(monday, 8) + k*10*minuteUs }
			req.SolveOutside = []wire.SolveOutsideRow{
				{OpID: 9001, MachineIdx: 0, OperatorIdx: 1, StartUs: u(0), EndUs: u(4)},
			}
			req.SolveOps = []wire.SolveOpRow{
				released(fixed(internalOp(0, 10, 1, 0, 60*minuteUs), 0, 1), u(5)),   // 占 M0 [5, 11)
				released(fixed(internalOp(0, 11, 2, 0, 100*minuteUs), 0, 1), u(12)), // 占 M0 [12, 22)
				fixed(internalOp(1, 20, 1, 0, 100*minuteUs), 0, 0),                  // 首轮放下 [4, 14)
				seedOp(externalOp(1, 21, 2, hourUs)),                                // 外协固定后道种子
			}
			req.SolveSeeds = []wire.SolveSeedRow{pinnedSeed(3, seedStart, seedStart+hourUs)}
			finalize(&req, chain(&req))
			return req
		}
		u := func(k int64) int64 { return at(monday, 8) + k*10*minuteUs }

		req14 := buildReq(u(14))
		card14 := cardOf(t, &req14)
		dec14 := configured(&req14)
		ws14 := NewWorkspace(&card14)
		out14, _ := assertMatchesRef(t, &card14, &dec14, &ws14)
		if len(out14.Failures) != 0 || len(out14.Results) != 3 || out14.Results[0].OpIdx != 2 {
			t.Fatalf("场景② u(14) 应由 hardZero 抢救 op2 且 0 失败，实际 results=%+v failures=%+v", out14.Results, out14.Failures)
		}

		req15 := buildReq(u(15))
		card15 := cardOf(t, &req15)
		dec15 := configured(&req15)
		ws15 := NewWorkspace(&card15)
		out15, _ := assertMatchesRef(t, &card15, &dec15, &ws15)
		if len(out15.Failures) != 1 || out15.Failures[0].Code != wire.SolveFailFixedSuccessorDeadline || out15.Failures[0].HasEstimatedEnd {
			t.Fatalf("场景② u(15) 应报未证越截止，实际 %+v", out15.Failures)
		}
	})

	// ③ 同完工同换型需求变 + 并列集经续扫乱序后下一轮再次续扫。
	t.Run("3_same_end_demand_changes", func(t *testing.T) {
		// 3a：op4 两对配对始终同完工同换型，链首先后新增 M1/O1、M0/O0 时与无缓存参考逐步一致。
		w := world{
			machines: 3, operators: 3,
			types: [][2]uint32{{0, 0}, {0, 1}, {1, 1}, {2, 0}},
			auths: [][3]int32{{0, 0, 1}, {1, 1, 0}, {2, 2, 0}},
		}
		req := w.request()
		req.AutoAssign = true
		req.DispatchRule = wire.SolveRuleCr
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday+2),
			batch(wire.SolvePriorityCritical, monday+2),
			batch(wire.SolvePriorityCritical, monday+2),
		}
		req.SolveOps = []wire.SolveOpRow{
			fixed(internalOp(0, 10, 1, 0, 4*hourUs), 2, 2), // op0：第 1 轮先排（M2/O2）
			fixed(internalOp(0, 11, 2, 1, hourUs), 1, 1),   // op1：op0 排出后成为批 0 链头，固定 M1/O1
			fixed(internalOp(1, 20, 1, 0, 3*hourUs), 2, 2), // op2：第 2 轮先排（M2/O2）
			fixed(internalOp(1, 21, 2, 1, hourUs), 0, 0),   // op3：op2 排出后成为批 1 链头，固定 M0/O0
			internalOp(2, 30, 1, 1, 2*hourUs),              // op4：自动派工，候选 (M0,O0) 秩 1 与 (M1,O1) 秩 0
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 5 || out.Results[2].OpIdx != 4 || out.Results[2].MachineIdx != 1 {
			t.Fatalf("场景③a 应按 op0、op2、op4(M1) 派工，实际 %+v", out.Results)
		}

		// 3b：op2 候选 (M0,O0)=0、(M1,O0)=1、(M2,O1)=2。第 1 轮 (M1,O0) 独占 08..09（并列集 [1]），op0 占去 M1 08..10；
		// 第 2 轮续扫补入并列 (M0,O0) 10..11，并列集乱序为 [1, 0]，op1 占去 (M0,O0) 10..12；
		// 第 3 轮 [1, 0] 均推至 12..13，触发再次续扫（须排序跳过 0、1）并由 (M2,O1) 在 11..12 胜出。
		w2 := world{
			machines: 3, operators: 4,
			types: [][2]uint32{{0, 0}, {1, 0}, {2, 0}},
			auths: [][3]int32{{0, 0, 0}, {0, 1, 0}, {1, 2, 0}},
		}
		req2 := w2.request()
		req2.AutoAssign = true
		req2.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday+1),
			batch(wire.SolvePriorityCritical, monday+1),
			batch(wire.SolvePriorityNormal, monday+4),
		}
		req2.SolveOutside = []wire.SolveOutsideRow{
			{OpID: 9001, MachineIdx: 0, OperatorIdx: 2, StartUs: at(monday, 8), EndUs: at(monday, 10)},
			{OpID: 9002, MachineIdx: 2, OperatorIdx: 3, StartUs: at(monday, 8), EndUs: at(monday, 11)},
		}
		req2.SolveOps = []wire.SolveOpRow{
			fixed(internalOp(0, 10, 1, 0, 2*hourUs), 1, 0),
			released(fixed(internalOp(1, 20, 1, 0, 2*hourUs), 0, 0), at(monday, 10)),
			internalOp(2, 30, 1, 0, hourUs),
		}
		finalize(&req2, chain(&req2))
		card2 := cardOf(t, &req2)
		dec2 := configured(&req2)
		ws2 := NewWorkspace(&card2)
		out2, _ := assertMatchesRef(t, &card2, &dec2, &ws2)
		if len(out2.Results) != 3 || out2.Results[2].OpIdx != 2 || out2.Results[2].MachineIdx != 2 || out2.Results[2].StartUs != at(monday, 11) {
			t.Fatalf("场景③b 并列集乱序后再次续扫应落到 (M2,O1) 11:00..12:00，实际 %+v", out2.Results)
		}
	})

	// ④ 上轮赢家失效：自动派工工序首轮赢家 (M0,O0)（唯一最早完工），次轮被高优工序占满 M0 超出窗口而失效，回退到备选 (M1,O1)。
	t.Run("4_prev_winner_invalidated", func(t *testing.T) {
		w := world{
			machines: 2, operators: 2,
			types: [][2]uint32{{0, 0}, {1, 0}},
			auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
		}
		req := w.request()
		req.AutoAssign = true
		req.WindowEndExclUs = at(monday+1, 0) // 仅周一 8h 窗口
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday+1),
			batch(wire.SolvePriorityNormal, monday+3),
		}
		req.SolveOutside = []wire.SolveOutsideRow{
			{OpID: 9001, MachineIdx: 1, OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 10)},
		}
		req.SolveOps = []wire.SolveOpRow{
			fixed(internalOp(0, 10, 1, 0, 8*hourUs), 0, 0), // 占满 M0 全天
			internalOp(1, 20, 1, 0, 2*hourUs),              // 首轮赢家 (M0,O0) 08..10 (唯一最早完工)，次轮 M0 满窗失效转 (M1,O1) 10..12
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 2 || out.Results[1].MachineIdx != 1 || out.Results[1].StartUs != at(monday, 10) {
			t.Fatalf("场景④应回退到 M1 10:00..12:00，实际 %+v", out.Results)
		}
	})

	// ⑤ 同派键换设备：O0 与 O1 均具备 M0/M1 授权；op0 仅预设人员 O1、op1 仅预设人员 O0。首轮 op1 选 (M0,O0) 08..09，随后 op0 自动派工
	// 选 (M0,O1) 占走 M0 08..10（O0 空闲）；次轮 op1 在完全相同的 keyInput 与 dispatchKey 下从 M0 切换到 M1。
	t.Run("5_same_key_switches_machine", func(t *testing.T) {
		w := world{
			machines: 2, operators: 2,
			types: [][2]uint32{{0, 0}, {1, 0}},
			auths: [][3]int32{{0, 0, 0}, {0, 1, 0}, {1, 0, 0}, {1, 1, 0}},
		}
		req := w.request()
		req.AutoAssign = true
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday+1),
			batch(wire.SolvePriorityNormal, monday+4),
		}
		op0 := internalOp(0, 10, 1, 0, 2*hourUs)
		op0.HasOperator, op0.OperatorIdx = true, 1
		op1 := internalOp(1, 20, 1, 0, hourUs)
		op1.HasOperator, op1.OperatorIdx = true, 0
		req.SolveOps = []wire.SolveOpRow{op0, op1}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 2 || out.Results[1].OpIdx != 1 || out.Results[1].MachineIdx != 1 || out.Results[1].OperatorIdx != 0 {
			t.Fatalf("场景⑤应同派键换机落到 (M1,O0)，实际 %+v", out.Results)
		}

		// 显式核对首轮 op1 选中 M0、次轮在完全相同 dispatchKey 下切换到 M1。
		d := newDecoder(&card)
		d.reset(&card, &dec)
		d.inject()
		d.initReady()
		best1 := d.pickCandidate()
		m1 := &d.activeOps[d.memoOf[1]-1]
		r1Machine, r1Key, r1KeyIn := m1.est.pair.machine, m1.lastKey, m1.lastKeyIn
		if best1.op != 0 || r1Machine != 0 {
			t.Fatalf("场景⑤首轮应派 op0、op1 暂选 M0，实际派 op%d、op1 选 M%d", best1.op, r1Machine)
		}
		d.dispatch(best1)
		best2 := d.pickCandidate()
		m1 = &d.activeOps[d.memoOf[1]-1]
		if best2.op != 1 || best2.internal.pair.machine != 1 || best2.key != r1Key || m1.lastKeyIn != r1KeyIn {
			t.Fatalf("场景⑤次轮应保持完全相同派键并切到 M1：实际 op%d M%d key同=%v keyIn同=%v",
				best2.op, best2.internal.pair.machine, best2.key == r1Key, m1.lastKeyIn == r1KeyIn)
		}
	})

	// ⑥ 图传播移除未评分工序：带图优先秩模式下，第 1 轮派 op0（秩 0）、第 2 轮派 op4（秩 0），两轮均在秩 0 早停使秩 1 的 op3 保持未评分；
	// 第 3 轮就绪集 {op1, op3} 全员越窗受罚，派 op1 失败触发 failGraph，一并移除已评分的就绪工序 op1/op3 与从未就绪未评分后继 op2
	// （memoOf[op2]==0），核对无槽泄漏。
	t.Run("6_graph_removes_unscored_ready", func(t *testing.T) {
		w := world{
			machines: 1, operators: 1,
			types: [][2]uint32{{0, 0}},
			auths: [][3]int32{{0, 0, 0}},
		}
		req := w.request()
		req.GraphSearchEnabled = true
		req.WindowEndExclUs = at(monday+1, 0)
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday+1),
			batch(wire.SolvePriorityNormal, monday+2),
		}
		req.SolveOps = []wire.SolveOpRow{
			fixed(internalOp(0, 10, 1, 0, 2*hourUs), 0, 0),  // op0 秩 0：第 1 轮排出
			fixed(internalOp(0, 11, 2, 0, 10*hourUs), 0, 0), // op1 秩 0：第 3 轮越窗失败
			fixed(internalOp(0, 12, 3, 0, hourUs), 0, 0),    // op2 秩 1：op1 后继，从未就绪/未评分，由 failGraph 经 removeReady 移除
			fixed(internalOp(0, 13, 1, 0, 10*hourUs), 0, 0), // op3 秩 1：前两轮未评分，第 3 轮评分后由 failGraph 移除并释放槽位
			fixed(internalOp(1, 20, 1, 0, hourUs), 0, 0),    // op4 秩 0：第 2 轮排出
		}
		req.SolveOps[0].HasPiece, req.SolveOps[0].PieceIdx = true, 0
		req.SolveOps[1].HasPiece, req.SolveOps[1].PieceIdx = true, 0
		req.SolveOps[2].HasPiece, req.SolveOps[2].PieceIdx = true, 0
		req.SolveOps[3].HasPiece, req.SolveOps[3].PieceIdx = true, 1
		finalize(&req, map[uint32][]uint32{1: {0}, 2: {1}})
		card := cardOf(t, &req)
		dec := configured(&req)
		dec.GraphRanks = []uint32{0, 0, 1, 1, 0}
		ws := NewWorkspace(&card)
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 2 || len(out.Failures) != 3 {
			t.Fatalf("场景⑥应排出 2 道并失败 3 道（op1 失败、op2 图阻塞、op3 连带跳过），实际 %+v", out)
		}
	})

	// ⑦ 线性全罚尾段收尾：线性 SGS 4 个批次同时进入全罚（单道外协越窗、合并外协越窗、固定自制越窗、自动派工无可行槽位），
	// 均带有批内后续待排工序，核对一次性收尾按派键序派发与连带跳过完全一致。
	t.Run("7_linear_all_penalty_tail_drain", func(t *testing.T) {
		w := world{
			machines: 1, operators: 1,
			types: [][2]uint32{{0, 0}},
			auths: [][3]int32{{0, 0, 0}},
		}
		req := w.request()
		req.AutoAssign = true
		req.WindowEndExclUs = at(monday+1, 0) // 仅周一 8h
		req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 30 * hourUs}}
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityNormal, monday+2),
			batch(wire.SolvePriorityUrgent, monday+3),
			batch(wire.SolvePriorityCritical, monday+4),
			batch(wire.SolvePriorityNormal, monday+1),
		}
		req.SolveOps = []wire.SolveOpRow{
			externalOp(0, 10, 1, 30*hourUs),                 // 批 0：单道外协越窗
			fixed(internalOp(0, 11, 2, 0, hourUs), 0, 0),    // 批 0 后续：连带跳过
			groupMember(1, 20, 1, 0),                        // 批 1：合并外协越窗
			fixed(internalOp(1, 21, 2, 0, hourUs), 0, 0),    // 批 1 后续：连带跳过
			fixed(internalOp(2, 30, 1, 0, 10*hourUs), 0, 0), // 批 2：双预设越窗
			fixed(internalOp(2, 31, 2, 0, hourUs), 0, 0),    // 批 2 后续：连带跳过
			internalOp(3, 40, 1, 0, 10*hourUs),              // 批 3：自动派工无可行槽位 (!found)
			fixed(internalOp(3, 41, 2, 0, hourUs), 0, 0),    // 批 3 后续：连带跳过
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, steps := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 0 || len(steps) != 4 || len(out.Failures) != 8 {
			t.Fatalf("场景⑦应 0 成功、4 步收尾、8 条失败，实际 results=%d steps=%d failures=%d", len(out.Results), len(steps), len(out.Failures))
		}
	})

	// ⑧ batch_order 绕过缓存与活跃槽：核对解码全程不借任何活跃槽（len(activeOps)==0）且结果与参考解码器一致。
	t.Run("8_batch_order_bypasses_memo", func(t *testing.T) {
		w := world{
			machines: 2, operators: 2,
			types: [][2]uint32{{0, 0}, {1, 0}},
			auths: [][3]int32{{0, 0, 0}, {1, 1, 10}},
		}
		req := w.request()
		req.DispatchMode = wire.SolveDispatchBatchOrder
		req.AutoAssign = true
		req.WindowEndExclUs = at(monday+2, 0)
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday+2),
			batch(wire.SolvePriorityNormal, monday+3),
		}
		req.SolveOps = []wire.SolveOpRow{
			internalOp(0, 10, 1, 0, 2*hourUs),
			fixed(internalOp(0, 11, 2, 0, 2*hourUs), 0, 0),
			externalOp(1, 20, 1, 4*hourUs),
			internalOp(1, 21, 2, 0, 20*hourUs), // 越窗失败
			internalOp(1, 22, 3, 0, hourUs),    // 连带跳过
		}
		finalize(&req, chain(&req))
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(ws.d.activeOps) != 0 {
			t.Fatalf("场景⑧ batch_order 不应借用任何活跃槽，实际 activeOps=%d", len(ws.d.activeOps))
		}
		if len(out.Results) != 3 || len(out.Failures) != 2 {
			t.Fatalf("场景⑧应排出 3 道、失败 2 道，实际 %+v", out)
		}
	})

	// 工序 0 在机 1 续排，机 0 上的历史段开始计费。两个同余量的批头由同工种的工序 2 胜出。
	t.Run("9_pending_right_owner_zero", func(t *testing.T) {
		req := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {0, 1}, {1, 1}},
			auths: [][3]int32{{0, 0, 0}, {1, 1, 0}}}.request()
		req.SolveBatches = []wire.SolveBatchRow{
			batch(wire.SolvePriorityCritical, monday),
			batch(wire.SolvePriorityNormal, monday+3), batch(wire.SolvePriorityNormal, monday+3),
		}
		req.SolveOutside = []wire.SolveOutsideRow{{OpID: 10, HasWorkType: true, WorkTypeIdx: 1, StartUs: at(monday, 10), EndUs: at(monday, 11)}}
		req.SolveOps = []wire.SolveOpRow{
			released(fixed(internalOp(0, 10, 1, 1, hourUs), 1, 1), at(monday, 11)),
			fixed(internalOp(1, 20, 1, 0, hourUs), 0, 0),
			fixed(internalOp(2, 30, 1, 1, hourUs), 0, 0),
		}
		finalize(&req, nil)
		card := cardOf(t, &req)
		dec := configured(&req)
		ws := NewWorkspace(&card)
		out, _ := assertMatchesRef(t, &card, &dec, &ws)
		if len(out.Results) != 3 || out.Results[0].OpIdx != 0 || out.Results[1].OpIdx != 2 {
			t.Fatalf("应按 0、2、1 派工，实际 %+v", out.Results)
		}
	})
}
