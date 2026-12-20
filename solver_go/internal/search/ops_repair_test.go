package search

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// TestCandidatePairs：候选配对按 (授权秩, 设备, 人员) 升序；只有一对时没有可改的资源；恰两对时两对都在。
func TestCandidatePairs(t *testing.T) {
	o := capOps(t)
	m0, m1, p0, p1 := model.ResourceID(0), model.ResourceID(1), model.ResourceID(2), model.ResourceID(3)
	want := []decode.Pin{{Op: 1, Machine: m0, Operator: p0}, {Op: 1, Machine: m1, Operator: p1}, {Op: 1, Machine: m0, Operator: p1}}
	if got := o.pairs[1]; !slices.Equal(got, want) {
		t.Errorf("工序 1 的候选配对 %v，应为 %v", got, want)
	}
	one := []model.MachineCandidate{{Machine: m1, Operators: []model.RankedOperator{{Operator: p1}}}}
	if got := candidatePairs(5, one); got != nil {
		t.Errorf("只有一对时应没有可改资源：%v", got)
	}
	two := []model.MachineCandidate{{Machine: m1, Operators: []model.RankedOperator{{Operator: p0, Rank: 3}, {Operator: p1, Rank: 2}}}}
	if got := candidatePairs(5, two); !slices.Equal(got, []decode.Pin{{Op: 5, Machine: m1, Operator: p1}, {Op: 5, Machine: m1, Operator: p0}}) {
		t.Errorf("两对时 %v", got)
	}
	if o.pairs[3] != nil || o.pairs[0] != nil {
		t.Error("外协与种子没有候选配对")
	}
}

// TestWithPin：单点 Pin 原语按 Op 升序插入或覆盖，不修改原决策切片。
func TestWithPin(t *testing.T) {
	base := decode.Decision{
		Pins: []decode.Pin{{Op: 2, Machine: 0, Operator: 2}, {Op: 5, Machine: 1, Operator: 3}},
	}
	ins := withPin(base, decode.Pin{Op: 3, Machine: 1, Operator: 2})
	if want := []decode.Pin{{Op: 2, Machine: 0, Operator: 2}, {Op: 3, Machine: 1, Operator: 2}, {Op: 5, Machine: 1, Operator: 3}}; !slices.Equal(ins.Pins, want) {
		t.Fatalf("插入后钉选 %v，应为 %v", ins.Pins, want)
	}
	ov := withPin(base, decode.Pin{Op: 2, Machine: 1, Operator: 3})
	if want := []decode.Pin{{Op: 2, Machine: 1, Operator: 3}, {Op: 5, Machine: 1, Operator: 3}}; !slices.Equal(ov.Pins, want) {
		t.Fatalf("覆盖后钉选 %v，应为 %v", ov.Pins, want)
	}
	if base.Pins[0].Machine != 0 || len(base.Pins) != 2 {
		t.Fatalf("withPin 不应改写原决策钉选：%v", base.Pins)
	}
}

// capResults 是剩余产能车间上手工排的结果：工序 1 在 (设备 0, 人员 0) 到 15:00，工序 4 在 (设备 0, 人员 1) 到 15:00，工序 2 在
// (设备 1, 人员 1) 到 12:00，外协 3 到周二。
func capResults(card *model.CardEnv) []wire.SolveResultRow {
	return []wire.SolveResultRow{
		card.BuildSolveResultRow(2, 1, 3, fxAt(fxMonday, 10), fxAt(fxMonday, 12)),
		card.BuildSolveResultRow(1, 0, 2, fxAt(fxMonday, 12), fxAt(fxMonday, 15)),
		card.BuildSolveResultRow(4, 0, 3, fxAt(fxMonday, 14), fxAt(fxMonday, 15)),
		card.BuildSolveResultRow(3, model.NoResource, model.NoResource, fxAt(fxMonday, 12), fxAt(fxMonday+1, 12)),
	}
}

// TestInheritedPins：继承钉选是可改工序在当前解里用的配对（按工序升序）。
func TestInheritedPins(t *testing.T) {
	req := fxCapShop()
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	cur := attempt{seq: 1, dec: fxConfigured(&card), out: decode.Outcome{Results: capResults(&card)}}
	pins := o.inheritedPins(&cur)
	if want := []decode.Pin{{Op: 1, Machine: 0, Operator: 2}, {Op: 2, Machine: 1, Operator: 3}, {Op: 4, Machine: 0, Operator: 3}}; !slices.Equal(pins, want) {
		t.Fatalf("继承钉选 %v，应为 %v", pins, want)
	}
}

// viewShop 是机台视图的车间：两台设备都做工种 1、2；批次 0 有种子工序 0（工种 1，设备 0 周一 [8,9)）与待排工序 1（工种 2），批次 1
// 只有种子工序 2（工种 2，设备 1 周一 [8,9)），批次 2..4 各一道待排：工序 3 工种 1、工序 4 工种 2、工序 5 工种 2 零工时。设备 1 周一
// [10,11) 有一段工种 2 的范围外占用，OpID 命中工序 4。extraBg 附加的纯换型背景由调用方注入。
func viewShop(t *testing.T, extraBg []wire.SolveChangeoverBgRow) (ops, model.CardEnv) {
	t.Helper()
	shop := fxShop{machines: 2, operators: 2, types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}, {0, 1, 11}, {1, 0, 11}}}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxNoDue(wire.SolvePriorityNormal), fxNoDue(wire.SolvePriorityNormal),
		fxNoDue(wire.SolvePriorityNormal), fxNoDue(wire.SolvePriorityNormal), fxNoDue(wire.SolvePriorityNormal)}
	seed := func(op wire.SolveOpRow) wire.SolveOpRow {
		op.Role = wire.SolveOpHardSeed
		return op
	}
	req.SolveOps = []wire.SolveOpRow{
		seed(fxInternal(0, 10, 1, 1, 0)), fxInternal(0, 20, 2, 2, fxHour), seed(fxInternal(1, 30, 1, 2, 0)),
		fxInternal(2, 40, 1, 1, fxHour), fxInternal(3, 50, 1, 2, fxHour), fxInternal(4, 60, 1, 2, 0),
	}
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 0, Kind: wire.SolveSeedPinned, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0,
			StartUs: fxAt(fxMonday, 8), EndUs: fxAt(fxMonday, 9)},
		{OpIdx: 2, Kind: wire.SolveSeedPinned, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1,
			StartUs: fxAt(fxMonday, 8), EndUs: fxAt(fxMonday, 9)},
	}
	req.SolveOutside = []wire.SolveOutsideRow{{OpID: 50, MachineIdx: 1, OperatorIdx: 1, HasWorkType: true, WorkTypeIdx: 2,
		StartUs: fxAt(fxMonday, 10), EndUs: fxAt(fxMonday, 11)}}
	req.SolveChangeoverBg = extraBg
	fxFinalize(&req, fxChain(&req))
	card := fxCard(t, &req)
	return newOps(&card, fxConfigured(&card)), card
}

// TestMachineViewWithChangeoverBg：机台视图仅对本趟结果、固定安排与范围外占用三类正长段累计忙时，再按 (开工, 完工, OpID)
// 线性归并纯换型背景 ChangeoverBg：独立纯背景仅入邻接序列不增忙时；同键背景保留已有段（不重复插段、不增忙时、不丢 result/anchored），
// 且不挤掉有效换型资源修补候选；从背景切入结果段时触发换型资源修补。
func TestMachineViewWithChangeoverBg(t *testing.T) {
	render := func(v machineView) string {
		var b strings.Builder
		for m, segs := range v.segs {
			if len(segs) == 0 {
				continue
			}
			fmt.Fprintf(&b, "m%d busy=%dh:", m, v.busy[m]/fxHour)
			for _, s := range segs {
				fmt.Fprintf(&b, " [%d,%d)t%d", (s.startUs-fxAt(fxMonday, 0))/fxHour, (s.endUs-fxAt(fxMonday, 0))/fxHour, s.workType)
				if s.anchored {
					fmt.Fprintf(&b, "b%d", s.batch)
				}
				if s.result {
					b.WriteString("*")
				}
			}
			b.WriteString("\n")
		}
		return b.String()
	}
	o, card := viewShop(t, nil)
	if !slices.Equal(card.MovableBatches(), []uint32{0, 2, 3, 4}) {
		t.Fatalf("可移动批次 %v，应为 [0 2 3 4]", card.MovableBatches())
	}
	full := o.machineView(&attempt{out: decode.Outcome{Results: []wire.SolveResultRow{
		row(&card, 4, 0, 2, 9, 10), row(&card, 5, 0, 2, 10, 10), row(&card, 3, 1, 3, 9, 10),
	}}})
	if got, want := render(full), "m0 busy=2h: [8,9)t1b0 [9,10)t2b3*\nm1 busy=3h: [8,9)t2 [9,10)t1b2* [10,11)t2\n"; got != want {
		t.Fatalf("无背景机台视图：\n%s应为：\n%s", got, want)
	}

	// 混合注入：独立前置背景 m0 [6,7)t2、同键重复种子 m0 [8,9) OpID=10、同键重复结果 m0 [9,12) OpID=50、
	// 同键重复范围外占用 m1 [10,11) OpID=50、独立后置背景 m0 [12,13)t1。
	// 让 m0 的 op4 占 [9,12)（m0 忙时 4h，OpIdx=4 较大）大于 m1（忙时 3h，OpIdx=3 较小），打破忙时降序与 OpIdx 升序重合：
	// 一次断言同时验证同键去重（含 SolveOutside）、纯背景不计忙时、且换型资源修补按忙时降序优先选 op4 而非 op3。
	bgs := []wire.SolveChangeoverBgRow{
		{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 2, OpID: 901, StartUs: fxAt(fxMonday, 6), EndUs: fxAt(fxMonday, 7)},
		{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 1, OpID: 10, StartUs: fxAt(fxMonday, 8), EndUs: fxAt(fxMonday, 9)},
		{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 2, OpID: 50, StartUs: fxAt(fxMonday, 9), EndUs: fxAt(fxMonday, 12)},
		{MachineIdx: 1, HasWorkType: true, WorkTypeIdx: 2, OpID: 50, StartUs: fxAt(fxMonday, 10), EndUs: fxAt(fxMonday, 11)},
		{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 1, OpID: 902, StartUs: fxAt(fxMonday, 12), EndUs: fxAt(fxMonday, 13)},
	}
	obg, bgCard := viewShop(t, bgs)
	curBg := attempt{seq: 1, dec: fxConfigured(&bgCard), out: decode.Outcome{Results: []wire.SolveResultRow{
		row(&bgCard, 4, 0, 2, 9, 12), row(&bgCard, 3, 1, 3, 9, 10),
	}}}
	bgView := obg.machineView(&curBg)
	wantBg := "m0 busy=4h: [6,7)t2 [8,9)t1b0 [9,12)t2b3* [12,13)t1\nm1 busy=3h: [8,9)t2 [9,10)t1b2* [10,11)t2\n"
	if got := render(bgView); got != wantBg {
		t.Fatalf("含独立与同键（含 SolveOutside）ChangeoverBg 的机台视图：\n%s应为：\n%s", got, wantBg)
	}
	if bgView.segs[0][0].anchored || bgView.segs[0][0].result || !bgView.segs[0][1].anchored || !bgView.segs[0][2].result {
		t.Fatalf("归并后背景与已有段身份不对：%+v", bgView.segs[0])
	}
	// 同键去重后 m0 busy=4h > m1 busy=3h，虽然 op4 > op3，换型资源修补必须按忙时降序先选 op4 再选 op3。
	rmBg := obg.changeoverResourceMoves(&curBg, &bgView)
	if len(rmBg) != 2 || rmBg[0].dec.Pins[0].Op != 4 || rmBg[1].dec.Pins[0].Op != 3 {
		t.Fatalf("换型资源修补应按忙时降序优先选 op4(m0 4h) 再选 op3(m1 3h)：%+v", rmBg)
	}

	// 左邻是纯背景，进入结果段的换型仍需修补。
	shop := fxShop{machines: 2, operators: 2, types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}}}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxNoDue(wire.SolvePriorityNormal)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour)}
	req.SolveChangeoverBg = []wire.SolveChangeoverBgRow{
		{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 2, OpID: 990, StartUs: fxAt(fxMonday, 6), EndUs: fxAt(fxMonday, 7)},
		{MachineIdx: 1, HasWorkType: true, WorkTypeIdx: 1, OpID: 991, StartUs: fxAt(fxMonday, 6), EndUs: fxAt(fxMonday, 7)},
	}
	fxFinalize(&req, nil)
	c2 := fxCard(t, &req)
	o2 := newOps(&c2, fxConfigured(&c2))
	cur2 := attempt{seq: 1, dec: fxConfigured(&c2), out: decode.Outcome{Results: []wire.SolveResultRow{
		row(&c2, 0, 0, 2, 8, 9),
	}}}
	v2 := o2.machineView(&cur2)
	if v2.busy[0] != fxHour || v2.busy[1] != 0 {
		t.Fatalf("纯换型背景不应增加设备忙时：busy=%v", v2.busy)
	}
	rm := o2.changeoverResourceMoves(&cur2, &v2)
	if len(rm) != 1 || len(rm[0].dec.Pins) != 1 || rm[0].dec.Pins[0].Machine != 1 {
		t.Fatalf("纯换型背景触发的换型资源修补应把工序 0 切到已跑同工种 1 的机台 1：%+v", rm)
	}
}

// 机台 0 的结果段后接异工种段，只有右邻属于已排工序时才计费和修补。
func TestChangeoverRepairRightOwner(t *testing.T) {
	shop := fxShop{machines: 2, operators: 2, types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}}}
	for _, tc := range []struct {
		name             string
		background, seed bool
		end, want        int
	}{
		{"纯背景", true, false, 12, 0},
		{"暂停后未排", false, false, 11, 0},
		{"暂停后续排", false, false, 12, 1},
		{"暂停后固定", false, true, 12, 1},
	} {
		req := shop.request()
		req.WindowEndExclUs = fxAt(fxMonday, int64(tc.end))
		req.SolveBatches = []wire.SolveBatchRow{fxNoDue(wire.SolvePriorityNormal)}
		req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour)}
		start, end := fxAt(fxMonday, 10), fxAt(fxMonday, 11)
		if tc.background {
			req.SolveChangeoverBg = []wire.SolveChangeoverBgRow{{OpID: 20, HasWorkType: true, WorkTypeIdx: 2, StartUs: start, EndUs: end}}
		} else {
			req.SolveOutside = []wire.SolveOutsideRow{{OpID: 20, HasWorkType: true, WorkTypeIdx: 2, StartUs: start, EndUs: end}}
			req.SolveBatches = append(req.SolveBatches, fxNoDue(wire.SolvePriorityNormal))
			op := fxInternal(1, 20, 1, 2, fxHour)
			op.HasExecRelease, op.ExecReleaseUs = true, end
			req.SolveOps = append(req.SolveOps, op)
			if tc.seed {
				fxSeedBatch(&req, 1, 1, 1, end)
			}
		}
		fxFinalize(&req, nil)
		card := fxCard(t, &req)
		base := fxConfigured(&card)
		o := newOps(&card, base)
		base.Pins = []decode.Pin{{Op: 0, Machine: 0, Operator: 2}}
		if !tc.background && !tc.seed {
			base.Pins = append(base.Pins, decode.Pin{Op: 1, Machine: 1, Operator: 3})
		}
		cur := fxAttempt(&card, base, 1)
		v := o.machineView(&cur)
		moves := o.changeoverResourceMoves(&cur, &v)
		if len(v.segs[0]) != 2 || int(cur.out.Metrics.ChangeoverCount) != tc.want || len(moves) != tc.want {
			t.Fatalf("%s：机台段 %v，换型 %d，修补 %d，应为 %d", tc.name, v.segs[0], cur.out.Metrics.ChangeoverCount, len(moves), tc.want)
		}
	}
}

// TestResourceMovesTimeShiftInvariant：所有时刻整体平移 Δ（+364 天 = 52 周，保持星期一致）不改变非换型方向资源修补的候选排序，
// 正拖期工序恒排在按期工序之前，且加权拖期与普通拖期方向按各自 primary 指标排序。
func TestResourceMovesTimeShiftInvariant(t *testing.T) {
	const shiftDays = 364
	const shiftUs = shiftDays * fxDay

	shiftReq := func(base wire.SolveRequest) wire.SolveRequest {
		r := base
		r.CalFirstDay += shiftDays
		r.CalLastDay += shiftDays
		r.WindowStartUs += shiftUs
		r.WindowEndExclUs += shiftUs
		r.Downtimes = slices.Clone(base.Downtimes)
		for i := range r.Downtimes {
			r.Downtimes[i].StartUs += shiftUs
			r.Downtimes[i].EndUs += shiftUs
		}
		r.SolveBatches = slices.Clone(base.SolveBatches)
		for i := range r.SolveBatches {
			r.SolveBatches[i].BaseUs += shiftUs
			if r.SolveBatches[i].HasDueDay {
				r.SolveBatches[i].DueDay += shiftDays
			}
		}
		r.SolveOps = slices.Clone(base.SolveOps)
		for i := range r.SolveOps {
			if r.SolveOps[i].HasExecRelease {
				r.SolveOps[i].ExecReleaseUs += shiftUs
			}
		}
		r.SolveSeeds = slices.Clone(base.SolveSeeds)
		for i := range r.SolveSeeds {
			r.SolveSeeds[i].StartUs += shiftUs
			r.SolveSeeds[i].EndUs += shiftUs
		}
		r.SolveOutside = slices.Clone(base.SolveOutside)
		for i := range r.SolveOutside {
			r.SolveOutside[i].StartUs += shiftUs
			r.SolveOutside[i].EndUs += shiftUs
		}
		r.SolveChangeoverBg = slices.Clone(base.SolveChangeoverBg)
		for i := range r.SolveChangeoverBg {
			r.SolveChangeoverBg[i].StartUs += shiftUs
			r.SolveChangeoverBg[i].EndUs += shiftUs
		}
		return r
	}

	reqA := fxCapShop()
	reqB := shiftReq(reqA)
	cardA, cardB := fxCard(t, &reqA), fxCard(t, &reqB)
	oA, oB := newOps(&cardA, fxConfigured(&cardA)), newOps(&cardB, fxConfigured(&cardB))
	curA, curB := fxAttempt(&cardA, fxConfigured(&cardA), 1), fxAttempt(&cardB, fxConfigured(&cardB), 1)
	fA := oA.parent(&curA).facts

	tardyOps, onTimeOps := 0, 0
	for _, r := range curA.out.Results {
		if len(oA.pairs[r.OpIdx]) == 0 {
			continue
		}
		if fA[reqA.SolveOps[r.OpIdx].BatchIdx].tardinessUs() > 0 {
			tardyOps++
		} else {
			onTimeOps++
		}
	}
	if tardyOps == 0 || onTimeOps == 0 {
		t.Fatalf("夹具需同时含正拖期与按期可改工序：tardy=%d onTime=%d", tardyOps, onTimeOps)
	}

	for _, dir := range []wire.SolveObjective{wire.SolveObjMinOverdue, wire.SolveObjMinTardiness, wire.SolveObjMinWeightedTardiness} {
		mA := oA.tardyResourceMoves(dir, &curA)
		mB := oB.tardyResourceMoves(dir, &curB)
		if len(mA) == 0 || len(mA) != len(mB) {
			t.Fatalf("方向 %d：平移前后资源修补数 %d vs %d", dir, len(mA), len(mB))
		}
		sawOnTime := false
		for i := range mA {
			if !slices.Equal(mA[i].dec.Pins, mB[i].dec.Pins) {
				t.Fatalf("方向 %d 第 %d 条：平移前后钉选不同 %v vs %v", dir, i, mA[i].dec.Pins, mB[i].dec.Pins)
			}
			op := mA[i].dec.Pins[0].Op
			isTardy := fA[reqA.SolveOps[op].BatchIdx].tardinessUs() > 0
			if sawOnTime && isTardy {
				t.Fatalf("方向 %d：正拖期工序 %d 排在按期工序之后", dir, op)
			}
			if !isTardy {
				sawOnTime = true
			}
		}
	}

	// 竞争性夹具：批 0（普通权重 1，拖期 5h -> primary=5h）vs 批 1（特急权重 3，拖期 2h -> weighted=6h）。
	// MinTardiness 必排 op0 在 op1 前；MinWeightedTardiness 必排 op1 在 op0 前。
	compShop := fxShop{machines: 2, operators: 2, types: [][2]uint32{{0, 1}, {1, 1}}, auths: [][3]int32{{0, 0, 0}, {1, 1, 0}}}
	creq := compShop.request()
	creq.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday),
		fxBatch(wire.SolvePriorityCritical, fxMonday),
	}
	creq.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour), fxInternal(1, 20, 1, 1, fxHour)}
	fxFinalize(&creq, nil)
	ccard := fxCard(t, &creq)
	co := newOps(&ccard, fxConfigured(&ccard))
	ccur := attempt{seq: 1, dec: fxConfigured(&ccard), out: decode.Outcome{Results: []wire.SolveResultRow{
		row(&ccard, 0, 0, 2, 24, 29), // 拖期 5h（普通权重 1）
		row(&ccard, 1, 1, 3, 24, 26), // 拖期 2h（特急权重 3 -> 加权 6h）
	}}}

	tdMoves := co.tardyResourceMoves(wire.SolveObjMinTardiness, &ccur)
	wtMoves := co.tardyResourceMoves(wire.SolveObjMinWeightedTardiness, &ccur)
	if len(tdMoves) != 2 || tdMoves[0].dec.Pins[0].Op != 0 || tdMoves[1].dec.Pins[0].Op != 1 {
		t.Fatalf("MinTardiness 应排 op0(5h) 在 op1(2h) 前：%+v", tdMoves)
	}
	if len(wtMoves) != 2 || wtMoves[0].dec.Pins[0].Op != 1 || wtMoves[1].dec.Pins[0].Op != 0 {
		t.Fatalf("MinWeightedTardiness 应排 op1(加权6h) 在 op0(加权5h) 前：%+v", wtMoves)
	}

	// 因果阻塞夹具：op0（按期，8h）在 (m0,o0) 上挡住 op1（3h，导致批 1 逾期），整体平移 +364 天后阻塞边与候选钉选完全一致。
	causalA := fxTrioShop()
	causalA.DispatchMode, causalA.GraphSearchEnabled = wire.SolveDispatchSgs, true
	causalA.SolveBatches[0].DueDay = fxMonday + 5
	causalA.SolveBatches[2].DueDay = fxMonday + 5
	causalA.SolveOps[0].WorkUs = 8 * fxHour
	causalA.SolveOps[1].WorkUs = 3 * fxHour
	causalB := shiftReq(causalA)
	cCardA, cCardB := fxCard(t, &causalA), fxCard(t, &causalB)
	coA, coB := newOps(&cCardA, fxConfigured(&cCardA)), newOps(&cCardB, fxConfigured(&cCardB))
	decA, decB := fxConfigured(&cCardA), fxConfigured(&cCardB)
	decA.GraphRanks, decB.GraphRanks = []uint32{0, 1, 2}, []uint32{0, 1, 2}
	pins := []decode.Pin{{Op: 0, Machine: 0, Operator: 2}, {Op: 1, Machine: 0, Operator: 2}}
	decA.Pins, decB.Pins = pins, pins
	cCurA, cCurB := fxAttempt(&cCardA, decA, 1), fxAttempt(&cCardB, decB, 1)
	for _, dir := range []wire.SolveObjective{wire.SolveObjMinOverdue, wire.SolveObjMinTardiness, wire.SolveObjMinWeightedTardiness} {
		chA, chB := coA.critical(dir, &cCurA), coB.critical(dir, &cCurB)
		if !slices.Equal(chA.edges, []blockerEdge{{0, 1}}) || !slices.Equal(chA.edges, chB.edges) {
			t.Fatalf("方向 %d：应命中真实因果阻塞边 {0->1} 且平移不变，实际 %v vs %v", dir, chA.edges, chB.edges)
		}
		mA := coA.tardyResourceMoves(dir, &cCurA)
		mB := coB.tardyResourceMoves(dir, &cCurB)
		if len(mA) < 2 || len(mA) != len(mB) {
			t.Fatalf("方向 %d：因果资源修补数 %d vs %d", dir, len(mA), len(mB))
		}
		for i := range mA {
			if !slices.Equal(mA[i].dec.Pins, mB[i].dec.Pins) {
				t.Fatalf("方向 %d 第 %d 条：因果资源修补平移后钉选漂移 %v vs %v", dir, i, mA[i].dec.Pins, mB[i].dec.Pins)
			}
		}
		if mA[0].dec.Pins[0].Op != 0 || mA[0].dec.Pins[0].Machine == 0 || mA[0].dec.Pins[0].Operator == 2 {
			t.Fatalf("方向 %d：首条因果卸载应释放阻塞者 op0 的机台与人员，实际 %+v", dir, mA[0].dec.Pins)
		}
	}
}

// TestChangeoverResourceMovesPriority：换型资源修补优先换向已跑同工种的异机台，即使普通异机台的授权秩更优。
func TestChangeoverResourceMovesPriority(t *testing.T) {
	// 3 台设备均做工种 1、2；工序 0（工种 1）在 m0 上被工种 2 背景引发换型。
	// 授权秩：m1 秩 0（更优，但只跑工种 2），m2 秩 11（较差，但已跑同工种 1）。换型修补必须优先选 m2。
	shop := fxShop{
		machines: 3, operators: 3,
		types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}, {2, 1}, {2, 2}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}, {2, 2, 11}},
	}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxNoDue(wire.SolvePriorityNormal)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour)}
	req.SolveChangeoverBg = []wire.SolveChangeoverBgRow{
		{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 2, OpID: 901, StartUs: fxAt(fxMonday, 6), EndUs: fxAt(fxMonday, 7)},
		{MachineIdx: 1, HasWorkType: true, WorkTypeIdx: 2, OpID: 902, StartUs: fxAt(fxMonday, 6), EndUs: fxAt(fxMonday, 7)},
		{MachineIdx: 2, HasWorkType: true, WorkTypeIdx: 1, OpID: 903, StartUs: fxAt(fxMonday, 6), EndUs: fxAt(fxMonday, 7)},
	}
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	if o.pairs[0][1].Machine != 1 || o.pairs[0][2].Machine != 2 {
		t.Fatalf("夹具期望 o.pairs[0] 中普通异机台 m1 排在同工种异机台 m2 之前：%v", o.pairs[0])
	}
	cur := attempt{seq: 1, dec: fxConfigured(&card), out: decode.Outcome{Results: []wire.SolveResultRow{
		row(&card, 0, 0, 3, 8, 9),
	}}}
	view := o.machineView(&cur)
	rm := o.changeoverResourceMoves(&cur, &view)
	if len(rm) != 1 || rm[0].dec.Pins[0].Machine != 2 {
		t.Fatalf("同工种异机台 m2 应优先于授权秩更优的异工种机台 m1：%+v", rm)
	}
}

// TestRepairSourceProfilePreservation：在 actualBatchOrder 与静态 BatchSequence 不同的带秩 SGS 父解上，
// repairMoves 的首条 BatchOrder 候选恰是 actualBatchOrder 的纯跨模式投影（非静态 BatchSequence），
// 仅改 Pin 的资源修补保留 hasProfile/profile，而投影、批次移动与图级前移一律清空来源档案。
func TestRepairSourceProfilePreservation(t *testing.T) {
	req := fxCapShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	linear := fxAttempt(&card, base, 1)
	if !slices.ContainsFunc(o.repairMoves(wire.SolveObjMinOverdue, &linear), func(m proposal) bool {
		return m.dec.Mode == wire.SolveDispatchSgs && m.dec.GraphRanks != nil
	}) {
		t.Fatal("图搜索启用时，无秩线性 SGS 父解也应产出拓扑前移候选")
	}
	var none uint32
	gp := fxPropose(&o, fxSeen(&card, base), &none, improveGraphReady, wire.SolveObjMinOverdue, &linear, 0, 1)[0]
	ranked := fxAttempt(&card, gp.dec, 2)
	ranked.hasProfile, ranked.profile = true, gp.profile

	// 确认 actualBatchOrder 与静态 BatchSequence 在该带秩解上不同，若相同则反演开工次序制造差异。
	staticOrder := decode.BatchSequence(&card, &ranked.dec)
	actualOrder := o.actualBatchOrder(&ranked)
	if slices.Equal(staticOrder, actualOrder) {
		t.Fatalf("夹具期望带秩 SGS 解的 actualBatchOrder(%v) 不同于静态 BatchSequence(%v)", actualOrder, staticOrder)
	}

	moves := o.repairMoves(wire.SolveObjMinOverdue, &ranked)
	firstBO := true
	resCount, projCount, batchMoveCount, graphCount := 0, 0, 0, 0
	for _, m := range moves {
		switch {
		case m.dec.Mode == wire.SolveDispatchBatchOrder:
			if m.hasProfile || m.profile != 0 || m.dec.GraphRanks != nil || m.dec.Pins != nil {
				t.Fatalf("批次序候选应清空来源档案、图秩与钉选：%+v", m)
			}
			if firstBO {
				firstBO = false
				if !slices.Equal(m.dec.BatchOrder, actualOrder) {
					t.Fatalf("首条批次序候选应为 actualBatchOrder 纯投影 %v，实际 %v（静态 %v）", actualOrder, m.dec.BatchOrder, staticOrder)
				}
				projCount++
			} else {
				batchMoveCount++
			}
		case !slices.Equal(m.dec.GraphRanks, ranked.dec.GraphRanks):
			graphCount++
			if m.hasProfile || m.profile != 0 {
				t.Fatalf("图级拓扑前移候选应清空来源档案：%+v", m)
			}
		default:
			resCount++
			if !m.hasProfile || m.profile != ranked.profile || len(m.dec.Pins) == 0 {
				t.Fatalf("仅改 Pin 的资源修补应保留父解来源档案：%+v", m)
			}
		}
	}
	if projCount != 1 || batchMoveCount == 0 || resCount == 0 || graphCount == 0 {
		t.Fatalf("各类修补均应命中：proj=%d batchMove=%d res=%d graph=%d", projCount, batchMoveCount, resCount, graphCount)
	}
}

// 分件卡换型修补继承全部钉选，候选数以一代槽数为上限。
func TestPieceGraphMinChangeoverRepairProtectsClustering(t *testing.T) {
	shop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
	}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday+2)}
	const n = genSlots + 2
	for i := range n {
		req.SolveOps = append(req.SolveOps, fxPiece(fxInternal(0, int64(10*(i+1)), int64(i+1), uint32(1+i%2), 20*fxMinute), uint32(i%2)))
	}
	fxFinalize(&req, fxChain(&req))
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	for i := range uint32(n) {
		base.Pins = append(base.Pins, decode.Pin{Op: i, Machine: 0, Operator: 2})
	}
	cur := fxAttempt(&card, base, 1)
	if cur.out.Metrics.ChangeoverCount != n-1 {
		t.Fatalf("单机交替工种应换型 %d 次，实际 %+v", n-1, cur.out.Metrics)
	}
	inherited := base.Pins
	moves := o.repairMoves(wire.SolveObjMinChangeover, &cur)
	if len(moves) != genSlots {
		t.Fatalf("%d 道可换机工序应只取 %d 条，实际 %d", n, genSlots, len(moves))
	}
	for i, m := range moves {
		if m.dec.Mode != wire.SolveDispatchSgs {
			t.Fatalf("第 %d 条：PieceGraph 绝不能切到 BatchOrder（mode=%d）", i, m.dec.Mode)
		}
		if m.dec.GraphRanks != nil {
			t.Fatalf("第 %d 条：PieceGraph + MinChangeover 不应产出图级前移", i)
		}
		if len(m.dec.Pins) != len(inherited) {
			t.Fatalf("第 %d 条：钉选数 %d != 继承钉选数 %d", i, len(m.dec.Pins), len(inherited))
		}
		diff := 0
		for k := range inherited {
			if m.dec.Pins[k] != inherited[k] {
				diff++
			}
		}
		if diff != 1 {
			t.Fatalf("第 %d 条：应恰改一道工序的资源钉选，实际改了 %d 道", i, diff)
		}
	}
}

// TestResourceMovesFallbackSameMachineDifferentOperator：当工序仅有同机台的不同人员候选时，资源修补回退选择不同人员。
func TestResourceMovesFallbackSameMachineDifferentOperator(t *testing.T) {
	shop := fxShop{machines: 1, operators: 2, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}, {1, 0, 1}}}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, 2*fxHour)}
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	cur := fxAttempt(&card, base, 1)
	curM, curP := card.ResultResources(cur.out.Results[0])
	rm := o.tardyResourceMoves(wire.SolveObjMinOverdue, &cur)
	if len(rm) != 1 || len(rm[0].dec.Pins) != 1 {
		t.Fatalf("单机双人应产出 1 条同机换人修补：%+v", rm)
	}
	pin := rm[0].dec.Pins[0]
	if pin.Machine != curM || pin.Operator == curP {
		t.Fatalf("同机换人应保持机台 %d 并更换人员（原 %d），实际 %+v", curM, curP, pin)
	}
}

// TestClusterChangeoverMoves：同工种 A-B-A 聚类严格要求两侧均为锚点、不同批、已知工种且 pb > pa+1，跳过非锚点/未知工种/同批，
// 上限 changeoverClusterLimit (8)。
func TestClusterChangeoverMoves(t *testing.T) {
	o, card := viewShop(t, nil)
	baseBO := withRule(fxConfigured(&card), ruleSpec{rule: wire.SolveRuleSlack})
	baseBO.Mode = wire.SolveDispatchBatchOrder
	altOrder := []uint32{0, 3, 4, 2}

	// 依次验证：非锚点 a、非锚点 b、同批 b0..b0、未知工种、pb==pa+1 均不产出候选。
	noMoveCases := []struct {
		name  string
		order []uint32
		segs  []machineSeg
	}{
		{"a非锚点", altOrder, []machineSeg{
			{hasType: true, workType: 1, anchored: false, batch: 0},
			{hasType: true, workType: 2, anchored: true, batch: 3},
			{hasType: true, workType: 1, anchored: true, batch: 2},
		}},
		{"b非锚点", altOrder, []machineSeg{
			{hasType: true, workType: 1, anchored: true, batch: 0},
			{hasType: true, workType: 2, anchored: true, batch: 3},
			{hasType: true, workType: 1, anchored: false, batch: 2},
		}},
		{"同批次A-B-A", altOrder, []machineSeg{
			{hasType: true, workType: 1, anchored: true, batch: 0},
			{hasType: true, workType: 2, anchored: true, batch: 3},
			{hasType: true, workType: 1, anchored: true, batch: 0},
		}},
		{"无异工种仅未知工种隔开", altOrder, []machineSeg{
			{hasType: true, workType: 1, anchored: true, batch: 0},
			{hasType: false, workType: 2, anchored: true, batch: 3},
			{hasType: true, workType: 1, anchored: true, batch: 2},
		}},
		{"pb==pa+1已紧邻", []uint32{0, 2, 3, 4}, []machineSeg{
			{hasType: true, workType: 1, anchored: true, batch: 0},
			{hasType: true, workType: 2, anchored: true, batch: 3},
			{hasType: true, workType: 1, anchored: true, batch: 2},
		}},
	}
	for _, c := range noMoveCases {
		v := machineView{segs: [][]machineSeg{c.segs}}
		if got := o.clusterChangeoverMoves(&v, c.order, baseBO); len(got) != 0 {
			t.Errorf("%s：不应产出聚类移动：%+v", c.name, got)
		}
	}

	// 有效 A-B-A：pa=0, pb=3 > pa+1，把 b2 拉到 b0 后得 [0, 2, 3, 4]。
	valid := machineView{segs: [][]machineSeg{{
		{hasType: true, workType: 1, anchored: true, batch: 0},
		{hasType: true, workType: 2, anchored: true, batch: 3},
		{hasType: true, workType: 1, anchored: true, batch: 2},
	}}}
	got := o.clusterChangeoverMoves(&valid, altOrder, baseBO)
	if len(got) != 1 || !slices.Equal(got[0].dec.BatchOrder, []uint32{0, 2, 3, 4}) {
		t.Fatalf("有效 A-B-A 聚类应得 [0 2 3 4]：%+v", got)
	}

	// 超过 changeoverClusterLimit (8) 对时截断在 8。
	big := machineView{segs: [][]machineSeg{{}}}
	for range 12 {
		big.segs[0] = append(big.segs[0],
			machineSeg{hasType: true, workType: 1, anchored: true, batch: 0},
			machineSeg{hasType: true, workType: 2, anchored: true, batch: 3},
			machineSeg{hasType: true, workType: 1, anchored: true, batch: 2},
		)
	}
	if capped := o.clusterChangeoverMoves(&big, altOrder, baseBO); len(capped) != changeoverClusterLimit {
		t.Fatalf("聚类上限应为 %d，实际 %d", changeoverClusterLimit, len(capped))
	}
}

// tardyFacts 是按批次拖期 tardy（微秒，0 为按期）的批次完工事实：按期批远早于交期（无逾期风险），逾期批超出交期 tardy 微秒。
func tardyFacts(tardy []int64) []batchFact {
	due := fxAt(fxMonday+5, 0)
	facts := make([]batchFact, len(tardy))
	for b, d := range tardy {
		if d > 0 {
			facts[b] = batchFact{hasDue: true, hasFinish: true, dueUs: due, finishUs: due + d}
		} else {
			facts[b] = batchFact{hasDue: true, hasFinish: true, dueUs: due, finishUs: fxAt(fxMonday, 10)}
		}
	}
	return facts
}

// TestTardyPullMoves：验证各方向逾期排序（MinOverdue 负拖期优先、MinTardiness 拖期降序、MinWeightedTardiness 加权拖期降序、
// 失败批次参选、真零逾期回退最晚完工）以及目标位 {0, max(pos-4,0), pos/2} 与上限截断。
func TestTardyPullMoves(t *testing.T) {
	o, card := flowOps(t)
	baseBO := withRule(fxConfigured(&card), ruleSpec{rule: wire.SolveRuleSlack})
	baseBO.Mode = wire.SolveDispatchBatchOrder
	order := []uint32{0, 1, 2, 3, 4, 5}
	// 批 4 拖期 2h（普通权重 1）、批 5 拖期 6h（普通权重 1）、批 3 拖期 4h（特急权重 3 -> 加权 12h）。
	facts := tardyFacts([]int64{0, 0, 0, 4 * fxHour, 2 * fxHour, 6 * fxHour})

	ov := o.tardyPullMoves(wire.SolveObjMinOverdue, facts, order, baseBO, changeoverTardyPullLimit)
	if len(ov) != 3 || ov[0].dec.BatchOrder[0] != 4 {
		t.Fatalf("MinOverdue 应优先拉拖期最小的批 4（前移至 0、2 等）：%+v", ov)
	}
	// MinTardiness 优先拉 pos=5 的批 5，目标位 {0, max(5-4,0)=1, 5/2=2} 三条顺序为移至 0、移至 1、移至 2。
	td := o.tardyPullMoves(wire.SolveObjMinTardiness, facts, order, baseBO, changeoverTardyPullLimit)
	if len(td) != 3 ||
		!slices.Equal(td[0].dec.BatchOrder, []uint32{5, 0, 1, 2, 3, 4}) ||
		!slices.Equal(td[1].dec.BatchOrder, []uint32{0, 5, 1, 2, 3, 4}) ||
		!slices.Equal(td[2].dec.BatchOrder, []uint32{0, 1, 5, 2, 3, 4}) {
		t.Fatalf("pos=5 的 3 个目标位应覆盖 {0, max(pos-4,0)=1, pos/2=2}：%+v", td)
	}
	wt := o.tardyPullMoves(wire.SolveObjMinWeightedTardiness, facts, order, baseBO, tardyPullLimit)
	if len(wt) == 0 || wt[0].dec.BatchOrder[0] != 3 {
		t.Fatalf("MinWeightedTardiness 应优先拉加权拖期最大的特急批 3 到队首：%+v", wt)
	}

	// 失败批次（不逾期但 failed=true）也应被选中前移。
	failOnly := tardyFacts([]int64{0, 0, 0, 0, 0, 0})
	failOnly[4].failed = true
	fm := o.tardyPullMoves(wire.SolveObjMinTardiness, failOnly, order, baseBO, changeoverTardyPullLimit)
	if len(fm) == 0 || fm[0].dec.BatchOrder[0] != 4 {
		t.Fatalf("仅有失败批次 4 时应前移批 4：%+v", fm)
	}

	// 真零逾期（先断言全部批次 !overdue() && !failed）回退按最晚完工降序：批 2 完工最晚（仍在交期前）。
	onTime := tardyFacts([]int64{0, 0, 0, 0, 0, 0})
	onTime[2].finishUs += 2 * fxHour
	for b, f := range onTime {
		if f.overdue() || f.failed {
			t.Fatalf("零逾期回退夹具批次 %d 意外逾期或失败：%+v", b, f)
		}
	}
	fb := o.tardyPullMoves(wire.SolveObjMinTardiness, onTime, order, baseBO, changeoverTardyPullLimit)
	if len(fb) != changeoverTardyPullLimit || fb[0].dec.BatchOrder[0] != 2 {
		t.Fatalf("真零逾期回退应优先拉最晚完工批 2：%+v", fb)
	}
}

// TestAdjacentSwapProposals：挨着风险批的相邻交换在前，按生产可达的剩余额度（如 18-10=8、18-11=7）截断。
func TestAdjacentSwapProposals(t *testing.T) {
	order := []uint32{5, 3, 7, 0, 1, 6, 2, 4, 8, 9}
	facts := tardyFacts([]int64{0, 0, 8, 0, 1, 8, 0, 3, 0, 0})
	base := decode.Decision{Mode: wire.SolveDispatchBatchOrder, Rule: wire.SolveRuleSlack}
	all := adjacentSwapProposals(order, facts, base, batchRepairCap)
	if len(all) != len(order)-1 {
		t.Fatalf("总相邻交换数 %d，应为 %d", len(all), len(order)-1)
	}
	// 风险批是下标 0(b5,8)、6(b2,8)、2(b7,3)，风险邻接交换 (5,6) 必须排在非风险交换 (3,4) 之前。
	idx56 := slices.IndexFunc(all, func(p proposal) bool { return slices.Equal(p.dec.BatchOrder, moved(order, 5, 6)) })
	idx34 := slices.IndexFunc(all, func(p proposal) bool { return slices.Equal(p.dec.BatchOrder, moved(order, 3, 4)) })
	if idx56 < 0 || idx34 < 0 || idx56 >= idx34 {
		t.Fatalf("风险邻接交换 (5,6)（位置 %d）必须排在普通交换 (3,4)（位置 %d）之前", idx56, idx34)
	}
	if !slices.Equal(all[0].dec.BatchOrder[:2], []uint32{3, 5}) ||
		!slices.Equal(all[len(all)-1].dec.BatchOrder[8:], []uint32{9, 8}) {
		t.Fatalf("相邻交换顺序不对：首=%v 末=%v", all[0].dec.BatchOrder, all[len(all)-1].dec.BatchOrder)
	}
	// 批次前移、聚类和相邻交换共用批次候选额度，资源修补另计。
	req := scenarioRequest(24, 1)
	req.DispatchMode = wire.SolveDispatchBatchOrder
	card := fxCard(t, &req)
	base = fxConfigured(&card)
	o := newOps(&card, base)
	cur := fxAttempt(&card, base, 1)
	for _, dir := range []wire.SolveObjective{wire.SolveObjMinTardiness, wire.SolveObjMinChangeover} {
		count := 0
		for _, move := range o.repairMoves(dir, &cur) {
			if move.dec.BatchOrder != nil {
				count++
			}
		}
		if count != batchRepairCap {
			t.Fatalf("方向 %d 批次修补候选共 %d，应为 %d", dir, count, batchRepairCap)
		}
	}
}

// TestLinearUnrankedSgsGraphPromote：带非空 Pins 与 SolveRuleAtc（含 AtcKNum/AtcKDen）的线性无秩 SGS 父解经 useOpSpace
// 升入 graphPromoteMoves 后，保留 Mode == SolveDispatchSgs 与 Rule/AtcK，hasProfile == false，解钉参与拓扑前移的工序，
// 且满足拓扑序。
func TestLinearUnrankedSgsGraphPromote(t *testing.T) {
	req := fxCapShop()
	card := fxCard(t, &req)
	if card.PieceGraph() || !card.GraphMode() {
		t.Fatal("夹具应为启用图搜索的线性工艺卡")
	}
	base := fxConfigured(&card)
	o := newOps(&card, base)
	parentDec := base
	parentDec.Mode = wire.SolveDispatchSgs
	parentDec.Rule, parentDec.AtcKNum, parentDec.AtcKDen = wire.SolveRuleAtc, 3, 2
	parentDec.GraphRanks = nil
	initCur := fxAttempt(&card, parentDec, 1)
	parentDec.Pins = o.inheritedPins(&initCur)
	if len(parentDec.Pins) < 2 {
		t.Fatalf("夹具需含至少 2 条钉选，实际 %d", len(parentDec.Pins))
	}
	cur := fxAttempt(&card, parentDec, 2)
	if cur.dec.GraphRanks != nil || !o.useOpSpace(&cur) {
		t.Fatalf("线性无秩 SGS 父解应命中 useOpSpace：ranks=%v", cur.dec.GraphRanks)
	}

	direct := o.graphPromoteMoves(&cur, o.critical(wire.SolveObjMinOverdue, &cur))
	var fromRepair []proposal
	for _, m := range o.repairMoves(wire.SolveObjMinOverdue, &cur) {
		if m.dec.GraphRanks != nil {
			fromRepair = append(fromRepair, m)
		}
	}
	if len(fromRepair) == 0 || !slices.EqualFunc(fromRepair, direct, sameProposal) {
		t.Fatalf("repairMoves 经 useOpSpace 产出的图级前移（%d 条）应非空且与 graphPromoteMoves（%d 条）一致", len(fromRepair), len(direct))
	}

	unpinned := 0
	for i, m := range fromRepair {

		if m.hasProfile || m.profile != 0 {
			t.Fatalf("第 %d 条图级前移不应带来源档案：%+v", i, m)
		}
		if m.dec.Mode != wire.SolveDispatchSgs || m.dec.Rule != wire.SolveRuleAtc || m.dec.AtcKNum != 3 || m.dec.AtcKDen != 2 {
			t.Fatalf("第 %d 条图级前移应保留 SGS 与 ATC(3/2)：%+v", i, m.dec)
		}
		checkTopological(t, &o, m.dec.GraphRanks, fmt.Sprintf("linear-graphPromote[%d]", i))
		if len(m.dec.Pins) < len(cur.dec.Pins) {
			unpinned++
		}
	}
	if unpinned == 0 {
		t.Fatal("夹具至少应有 1 条候选实际解钉了已钉选的被前移工序")
	}
}

// TestRepairNeedsTwoMovableBatches：批次修补只在可移动批次至少两个时才有，资源修补照常。
func TestRepairNeedsTwoMovableBatches(t *testing.T) {
	twoReq := fxTrioShop(1)
	twoCard := fxCard(t, &twoReq)
	twoBase := fxConfigured(&twoCard)
	twoOps := newOps(&twoCard, twoBase)
	twoCur := fxAttempt(&twoCard, twoBase, 1)
	var reused uint32
	twoPs := fxPropose(&twoOps, fxSeen(&twoCard, twoBase), &reused, improveRepair, wire.SolveObjMinOverdue, &twoCur, 0, 64)
	hasBatch, hasRes := false, false
	for _, p := range twoPs {
		if len(p.dec.Pins) > 0 {
			hasRes = true
		} else if p.dec.BatchOrder != nil {
			hasBatch = true
		}
	}
	if !hasBatch || !hasRes {
		t.Fatalf("两个可移动批次应同时产出批次修补与资源修补：hasBatch=%t hasRes=%t (%d 条)", hasBatch, hasRes, len(twoPs))
	}

	oneReq := fxTrioShop(0, 2)
	oneCard := fxCard(t, &oneReq)
	oneBase := fxConfigured(&oneCard)
	oneOps := newOps(&oneCard, oneBase)
	oneCur := fxAttempt(&oneCard, oneBase, 1)
	reused = 0
	onePs := fxPropose(&oneOps, fxSeen(&oneCard, oneBase), &reused, improveRepair, wire.SolveObjMinOverdue, &oneCur, 0, 64)
	if len(onePs) != 1 || len(onePs[0].dec.Pins) != 1 || onePs[0].dec.Pins[0].Op != 1 {
		t.Fatalf("仅一个可移动批次时应只有工序 1 的资源修补：%+v", onePs)
	}
}

// TestRepairCursorFollowsParent：修补游标绑定当前解：同一当前解上逐页接着推进，分页连起来与一次取完相同；换到另一当前解
// 就为它从头生成，已见的候选计复用、后面的照样补上；换回原当前解时从头生成，候选都已解码过，全部计复用。
func TestRepairCursorFollowsParent(t *testing.T) {
	req := fxFlowShop()
	req.DispatchMode = wire.SolveDispatchBatchOrder
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	curA := fxAttempt(&card, base, 1)
	dir := wire.SolveObjMinTardiness
	whole := func(cur *attempt) ([]proposal, uint32) {
		o := newOps(&card, base)
		var r uint32
		return fxPropose(&o, fxSeen(&card), &r, improveRepair, dir, cur, 0, 64), r
	}
	allA, reusedWholeA := whole(&curA)
	curB := fxAttempt(&card, allA[0].dec, 2)
	allB, reusedWholeB := whole(&curB)
	if len(allA) < 10 || len(allB) < 10 {
		t.Fatalf("两个当前解上的修补候选只有 %d、%d 条", len(allA), len(allB))
	}
	o := newOps(&card, base)
	seen := fxSeen(&card)
	var reused uint32
	var paged []proposal
	for k := uint32(0); ; k++ {
		page := fxPropose(&o, seen, &reused, improveRepair, dir, &curA, k, 3)
		if len(page) == 0 {
			break
		}
		paged = append(paged, page...)
	}
	if !slices.EqualFunc(paged, allA, sameProposal) || reused != reusedWholeA {
		t.Fatalf("逐页取 %d 条（复用 %d 次），应与一次取完的 %d 条（复用 %d 次）相同", len(paged), reused, len(allA), reusedWholeA)
	}
	for _, k := range []int{0, 2} {
		seen[decisionKey(&card, &allB[k].dec)] = true
	}
	var wantB []proposal
	for _, p := range allB {
		if !seen[decisionKey(&card, &p.dec)] {
			wantB = append(wantB, p)
		}
	}
	beforeB := reused
	onB := fxPropose(&o, seen, &reused, improveRepair, dir, &curB, 9, 64)
	wantReuseB := uint32(len(allB)-len(wantB)) + reusedWholeB
	if !slices.EqualFunc(onB, wantB, sameProposal) || reused-beforeB != wantReuseB {
		t.Fatalf("另一当前解上收 %d 条、新增复用 %d 次，应为 %d 条、新增复用 %d 次", len(onB), reused-beforeB, len(wantB), wantReuseB)
	}
	before := reused
	if back := fxPropose(&o, seen, &reused, improveRepair, dir, &curA, 10, 64); len(back) != 0 || int(reused-before) != len(allA)+int(reusedWholeA) {
		t.Fatalf("换回原当前解时收 %d 条、新增复用 %d 次，应全部计复用（%d 次）", len(back), reused-before, len(allA)+int(reusedWholeA))
	}
}

// 0 挡住 3，1 是 3 的前道，2 与它们无关。三种资源冲突都应把 [1,3] 整块提前，保留 2 的钉选。
func TestCausalRepair(t *testing.T) {
	req := fxTrioShop()
	req.DispatchMode, req.GraphSearchEnabled = wire.SolveDispatchSgs, true
	req.SolveOps[0].WorkUs = 4 * fxHour
	req.SolveOps = append(req.SolveOps, fxInternal(1, 40, 2, 1, fxHour))
	fxFinalize(&req, fxChain(&req))
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	const dir = wire.SolveObjMinOverdue
	for i, tc := range []struct {
		m, p model.ResourceID
		side uint8
	}{
		{0, 3, machineSide}, {1, 2, operatorSide}, {0, 2, machineSide | operatorSide},
	} {
		d := o.base
		d.GraphRanks = []uint32{0, 1, 2, 3}
		d.Pins = []decode.Pin{{Op: 0, Machine: 0, Operator: 2}, {Op: 1, Machine: 1, Operator: 3}, {Op: 2, Machine: 1, Operator: 3}, {Op: 3, Machine: tc.m, Operator: tc.p}}
		cur := fxAttempt(&card, d, uint32(i+1))
		c := o.critical(dir, &cur)
		if p := o.parent(&cur); p.blockers == nil {
			t.Fatalf("同序号 %d 应复用 parentView 缓存中的 blockers", cur.seq)
		}
		if c.risky || !slices.Equal(c.edges, []blockerEdge{{0, 3}}) || c.sides[0] != tc.side {
			t.Fatalf("跨度链 %v，边 %v，预期受阻侧 %d，实际 %v", c.anchors, c.edges, tc.side, c.sides)
		}
		promote := o.graphPromoteMoves(&cur, c)
		if len(promote) != 1 || !slices.Equal(promote[0].dec.GraphRanks, []uint32{2, 0, 3, 1}) || !slices.Equal(promote[0].dec.Pins, d.Pins[2:3]) {
			t.Fatalf("跨距前移未保持祖先闭包与无关钉选：%+v", promote)
		}
		child := fxAttempt(&card, promote[0].dec, 10)
		if !child.out.Scope.IsComplete || child.out.Results[1].OpIdx != 3 {
			t.Fatalf("前移后未能提前派出 3：%v", child.out.Results)
		}
		moves := o.tardyResourceMoves(dir, &cur)
		if len(moves) < 2 {
			t.Fatal("未产生两条卸载候选")
		}
		for j, m := range moves[:2] {
			pin := m.dec.Pins[0]
			if pin.Op != 0 || (tc.side == machineSide || tc.side == 3 && j == 0) && pin.Machine == 0 || (tc.side == operatorSide || tc.side == 3 && j == 0) && pin.Operator == 2 {
				t.Fatalf("受阻侧 %d 第 %d 条卸载不符：%v", tc.side, j, pin)
			}
		}
	}
}

func TestSeedAloneDeterminesSpan(t *testing.T) {
	req := fxTrioShop(2)
	for b := range req.SolveBatches {
		req.SolveBatches[b].DueDay = fxMonday + 2
	}
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	cur := fxAttempt(&card, o.base, 1)
	c := o.critical(wire.SolveObjMinOverdue, &cur)
	if len(cur.out.Results) != 2 || c.risky || len(c.anchors) != 0 {
		t.Fatalf("固定终点不应牵出待排工序：%v", c.anchors)
	}
}

// 分件卡两个独立工序只能用同一配对，唯一可行修补是将受阻者提到前面。
func TestGraphOnlyRepair(t *testing.T) {
	req := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}.request()
	req.SolveBatches = []wire.SolveBatchRow{fxNoDue(wire.SolvePriorityNormal)}
	req.SolveOps = []wire.SolveOpRow{fxPiece(fxInternal(0, 10, 1, 1, fxHour), 0), fxPiece(fxInternal(0, 20, 1, 1, fxHour), 1)}
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	cur := fxAttempt(&card, o.base, 1)
	moves := o.repairMoves(wire.SolveObjMinOverdue, &cur)
	if len(moves) != 1 || moves[0].dec.GraphRanks[cur.out.Results[1].OpIdx] != 0 {
		t.Fatalf("单配对分件图应仅前移受阻工序：%v", moves)
	}
}

// 纯固定批逾期不影响可移动批次的风险判定，跨度链仍从严格超出固定终点的可变工序出发。
func TestFixedBatchOverdueDoesNotMaskSpanChain(t *testing.T) {
	req := fxTrioShop(2) // 批 2 在周二 [10,11) 钉死且交期周一，纯固定批逾期
	req.SolveBatches[0].DueDay = fxMonday + 5
	req.SolveBatches[1].DueDay = fxMonday + 5
	req.SolveOps[0].HasExecRelease, req.SolveOps[0].ExecReleaseUs = true, fxAt(fxMonday+2, 8)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	cur := fxAttempt(&card, o.base, 1)
	c := o.critical(wire.SolveObjMinOverdue, &cur)
	if !c.facts[2].overdue() {
		t.Fatalf("夹具期望固定批 2 逾期：%+v", c.facts[2])
	}
	if c.risky || !slices.Equal(c.anchors, []uint32{0}) {
		t.Fatalf("纯固定批逾期不应置 risky 或令跨度链失明：risky=%v anchors=%v", c.risky, c.anchors)
	}
}

// 超过 36 条连带跳过失败归一到根失败，不撑爆锚点上限，关键链仍能经前道追出资源阻塞者。
func TestCascadeFailuresFoldToRootAnchor(t *testing.T) {
	shop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {1, 1}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}, {0, 1, 11}, {1, 0, 11}},
	}
	req := shop.request()
	req.DispatchMode = wire.SolveDispatchBatchOrder
	req.WindowEndExclUs = fxAt(fxMonday, 15)
	req.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		fxBatch(wire.SolvePriorityNormal, fxMonday),
	}
	req.SolveOps = append(req.SolveOps,
		fxInternal(0, 10, 1, 1, 4*fxHour),
		fxInternal(1, 20, 1, 1, fxHour),
		fxInternal(1, 30, 2, 1, 4*fxHour),
	)
	for k := range 40 {
		req.SolveOps = append(req.SolveOps, fxInternal(1, int64(40+10*k), int64(3+k), 1, fxHour))
	}
	fxFinalize(&req, fxChain(&req))
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	dec := o.base
	dec.BatchOrder = []uint32{0, 1}
	dec.Pins = []decode.Pin{{Op: 0, Machine: 0, Operator: 2}, {Op: 1, Machine: 0, Operator: 2}}
	cur := fxAttempt(&card, dec, 1)
	if len(cur.out.Failures) != 41 {
		t.Fatalf("夹具期望 1 条根失败 + 40 条连带跳过，实际 %d 条失败", len(cur.out.Failures))
	}
	c := o.critical(wire.SolveObjMinOverdue, &cur)
	if !slices.Contains(c.anchors, uint32(2)) || !slices.Contains(c.anchors, uint32(1)) ||
		!slices.Contains(c.edges, blockerEdge{0, 1}) {
		t.Fatalf("连带跳过归一后应保留根失败 2、前道 1 与阻塞边 0->1：anchors=%v edges=%v", c.anchors, c.edges)
	}
}

// 固定终点与可变终点并列时不误抓待排工序；严格超出固定终点时才抓可变终点。
func TestSeedTieDoesNotAnchorPending(t *testing.T) {
	for _, tc := range []struct {
		name    string
		workH   int64
		wantAnc []uint32
	}{
		{"并列固定终点不抓", 4, nil},
		{"严格超出固定终点必抓", 5, []uint32{0}},
	} {
		shop := fxShop{machines: 2, operators: 2, types: [][2]uint32{{0, 1}, {1, 1}}, auths: [][3]int32{{0, 0, 0}, {1, 1, 0}}}
		req := shop.request()
		req.SolveBatches = []wire.SolveBatchRow{
			fxBatch(wire.SolvePriorityNormal, fxMonday+5),
			fxBatch(wire.SolvePriorityNormal, fxMonday+5),
		}
		req.SolveOps = []wire.SolveOpRow{
			fxInternal(0, 10, 1, 1, tc.workH*fxHour),
			fxInternal(1, 20, 1, 1, 4*fxHour),
		}
		fxFinalize(&req, nil)
		fxSeedBatch(&req, 1, 0, 0, fxAt(fxMonday, 8))
		card := fxCard(t, &req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, o.base, 1)
		c := o.critical(wire.SolveObjMinOverdue, &cur)
		if c.risky || len(cur.out.Results) != 1 || !slices.Equal(c.anchors, tc.wantAnc) {
			t.Fatalf("%s：risky=%v resEnd=%d seedEnd=%d anchors=%v，期望 %v",
				tc.name, c.risky, cur.out.Results[0].EndUs, card.Seeds()[0].EndUs, c.anchors, tc.wantAnc)
		}
	}
}

// 因果阻塞边存在但阻塞者不可换配对（0 因果产出）时，带秩 SGS 仍严守 resourceRepairRanked(2)；
// 因果侧无解的阻塞者不标 offered，回退仍可为它换另一侧资源。
func TestTardyResourceMovesRankedLimitZeroCausal(t *testing.T) {
	shop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {1, 1}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}, {0, 1, 11}, {1, 0, 11}},
	}
	req := shop.request()
	req.DispatchMode, req.GraphSearchEnabled = wire.SolveDispatchSgs, true
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday+5)}
	op0 := fxInternal(0, 10, 1, 1, 8*fxHour)
	op0.HasMachine, op0.MachineIdx, op0.HasOperator, op0.OperatorIdx = true, 0, true, 0
	req.SolveOps = []wire.SolveOpRow{op0}
	for b := uint32(1); b <= 4; b++ {
		req.SolveBatches = append(req.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday))
		req.SolveOps = append(req.SolveOps, fxInternal(b, int64(10*(b+1)), 1, 1, 2*fxHour))
	}
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	dec := o.base
	dec.GraphRanks = []uint32{0, 1, 2, 3, 4}
	dec.Pins = []decode.Pin{{Op: 1, Machine: 0, Operator: 2}}
	cur := fxAttempt(&card, dec, 1)
	c := o.critical(wire.SolveObjMinTardiness, &cur)
	if len(c.edges) == 0 || len(o.pairs[0]) != 0 {
		t.Fatalf("夹具期望非空阻塞边且阻塞者 op0 无替代配对：edges=%v pairs0=%v", c.edges, o.pairs[0])
	}
	moves := o.tardyResourceMoves(wire.SolveObjMinTardiness, &cur)
	if len(moves) != resourceRepairRanked {
		t.Fatalf("0 因果产出时带秩 SGS 应严守 resourceRepairRanked=%d，实际 %d", resourceRepairRanked, len(moves))
	}

	// 同机双人且仅机台侧受阻：因果循环对 op0 无可换机台（0 产出），回退循环仍应允许 op0 同机换人。
	s2 := fxShop{machines: 1, operators: 2, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}, {1, 0, 1}}}
	r2 := s2.request()
	r2.DispatchMode, r2.GraphSearchEnabled = wire.SolveDispatchSgs, true
	r2.SolveBatches = []wire.SolveBatchRow{
		fxBatch(wire.SolvePriorityNormal, fxMonday),
		fxBatch(wire.SolvePriorityNormal, fxMonday),
	}
	r2.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, 8*fxHour), fxInternal(1, 20, 1, 1, 2*fxHour)}
	fxFinalize(&r2, nil)
	c2 := fxCard(t, &r2)
	o2 := newOps(&c2, fxConfigured(&c2))
	d2 := o2.base
	d2.GraphRanks = []uint32{0, 1}
	d2.Pins = []decode.Pin{{Op: 0, Machine: 0, Operator: 1}, {Op: 1, Machine: 0, Operator: 2}}
	cur2 := fxAttempt(&c2, d2, 1)
	ch2 := o2.critical(wire.SolveObjMinTardiness, &cur2)
	if ch2.sides[0] != machineSide {
		t.Fatalf("夹具期望 op0 仅机台侧阻塞 op1，实际 side=%d", ch2.sides[0])
	}
	m2 := o2.tardyResourceMoves(wire.SolveObjMinTardiness, &cur2)
	if !slices.ContainsFunc(m2, func(p proposal) bool {
		return slices.ContainsFunc(p.dec.Pins, func(pin decode.Pin) bool { return pin.Op == 0 && pin.Operator == 2 })
	}) {
		t.Fatalf("因果无产出的 op0 应由回退补出同机换人候选：%+v", m2)
	}
}

// 相邻异工种结果段 x -> y 中一侧预设固定单候选配对（len(o.pairs[op]) == 0）时，换型修补只产出可换资源那一侧的候选。
func TestChangeoverResourceMovesSkipsFixedSide(t *testing.T) {
	shop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
	}
	for _, tc := range []struct {
		name              string
		fixedOp, movableOp uint32
	}{
		{"leftFixed", 0, 1},
		{"rightFixed", 1, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := shop.request()
			req.SolveBatches = []wire.SolveBatchRow{
				fxNoDue(wire.SolvePriorityNormal),
				fxNoDue(wire.SolvePriorityNormal),
			}
			req.SolveOps = []wire.SolveOpRow{
				fxInternal(0, 10, 1, 1, fxHour),
				fxInternal(1, 20, 1, 2, fxHour),
			}
			req.SolveOps[tc.fixedOp].HasMachine, req.SolveOps[tc.fixedOp].MachineIdx = true, 0
			req.SolveOps[tc.fixedOp].HasOperator, req.SolveOps[tc.fixedOp].OperatorIdx = true, 0
			fxFinalize(&req, nil)
			card := fxCard(t, &req)
			base := fxConfigured(&card)
			o := newOps(&card, base)
			if len(o.pairs[tc.fixedOp]) != 0 || len(o.pairs[tc.movableOp]) == 0 {
				t.Fatalf("夹具期望固定侧 %d 无替代配对且活动侧 %d 可换资源：pairs=%v", tc.fixedOp, tc.movableOp, o.pairs)
			}
			base.Pins = []decode.Pin{{Op: tc.movableOp, Machine: 0, Operator: 2}}
			cur := fxAttempt(&card, base, 1)
			v := o.machineView(&cur)
			if len(v.segs[0]) != 2 || !v.segs[0][0].result || !v.segs[0][1].result ||
				v.segs[0][0].res.OpIdx != 0 || v.segs[0][1].res.OpIdx != 1 || cur.out.Metrics.ChangeoverCount != 1 {
				t.Fatalf("夹具期望 m0 上相邻异工种结果段 0->1 且计 1 次换型，实际 segs=%+v co=%d", v.segs[0], cur.out.Metrics.ChangeoverCount)
			}
			moves := o.changeoverResourceMoves(&cur, &v)
			if len(moves) != 1 || len(moves[0].dec.Pins) != 1 ||
				moves[0].dec.Pins[0].Op != tc.movableOp || moves[0].dec.Pins[0].Machine != 1 {
				t.Fatalf("换型修补应仅产出可换资源侧 %d 切向 m1 的 1 条候选，实际 %+v", tc.movableOp, moves)
			}
		})
	}
}
