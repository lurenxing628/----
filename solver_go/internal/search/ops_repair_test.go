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
// 且不挤掉有效换型资源修补候选；独立纯背景紧邻结果段时触发换型资源修补。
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

	// 仅有独立纯换型背景紧邻结果段时，背景与结果段的工种切换触发换型资源修补。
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
	fA, fB := oA.batchFacts(&curA), oB.batchFacts(&curB)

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
		mA := oA.tardyResourceMoves(dir, &curA, fA)
		mB := oB.tardyResourceMoves(dir, &curB, fB)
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
	cf := co.batchFacts(&ccur)
	tdMoves := co.tardyResourceMoves(wire.SolveObjMinTardiness, &ccur, cf)
	wtMoves := co.tardyResourceMoves(wire.SolveObjMinWeightedTardiness, &ccur, cf)
	if len(tdMoves) != 2 || tdMoves[0].dec.Pins[0].Op != 0 || tdMoves[1].dec.Pins[0].Op != 1 {
		t.Fatalf("MinTardiness 应排 op0(5h) 在 op1(2h) 前：%+v", tdMoves)
	}
	if len(wtMoves) != 2 || wtMoves[0].dec.Pins[0].Op != 1 || wtMoves[1].dec.Pins[0].Op != 0 {
		t.Fatalf("MinWeightedTardiness 应排 op1(加权6h) 在 op0(加权5h) 前：%+v", wtMoves)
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

// TestPieceGraphMinChangeoverRepairProtectsClustering：PieceGraph + MinChangeover 存在超过 6 个换型目标工序时，
// 继承父解全量钉选（inheritedPins）保护聚类、上限达到 genSlots（严格大于普通换型上限 6），且绝不切 BatchOrder 或产图级前移。
func TestPieceGraphMinChangeoverRepairProtectsClustering(t *testing.T) {
	// 2 台设备 2 名人员均支持工种 1、2；单分件批含 8 道交替工种 1/2 的可改自制工序，全部排在设备 0 上产生 7 次换型、8 道换型目标工序。
	shop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {0, 2}, {1, 1}, {1, 2}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}},
	}
	req := shop.request()
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday+2)}
	for i := range 8 {
		wt := uint32(1 + i%2)
		req.SolveOps = append(req.SolveOps, fxPiece(fxInternal(0, int64(10*(i+1)), int64(i+1), wt, fxHour), uint32(i%2)))
	}
	fxFinalize(&req, map[uint32][]uint32{2: {0}, 4: {2}, 6: {4}, 3: {1}, 5: {3}, 7: {5}})
	card := fxCard(t, &req)
	if !card.PieceGraph() {
		t.Fatal("夹具应为 PieceGraph")
	}
	base := fxConfigured(&card)
	o := newOps(&card, base)
	// 手工构造 8 道交替工种全部落在设备 0 上的当前解（8 个换型目标 > 普通换型上限 resourceRepairChangeover=6）。
	var rows []wire.SolveResultRow
	for i := range 8 {
		rows = append(rows, row(&card, uint32(i), 0, 2, int64(8+i), int64(9+i)))
	}
	cur := attempt{seq: 1, dec: base, out: decode.Outcome{Results: rows}}
	inherited := o.inheritedPins(&cur)
	if len(inherited) != 8 {
		t.Fatalf("应有 8 道可改工序，实际 %d", len(inherited))
	}

	moves := o.repairMoves(wire.SolveObjMinChangeover, &cur)
	if len(moves) != 8 || len(moves) <= resourceRepairChangeover {
		t.Fatalf("PieceGraph + MinChangeover 在 8 个换型目标下应产出 8 条（突破普通上限 %d），实际 %d", resourceRepairChangeover, len(moves))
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
	rm := o.tardyResourceMoves(wire.SolveObjMinOverdue, &cur, o.batchFacts(&cur))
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
	// 生产可达剩余额度：换型方向 8 聚类 + 3 拖期后剩 batchRepairCap-11=7；非换型方向 10 拖期后剩 batchRepairCap-10=8。
	chgCap := batchRepairCap - changeoverClusterLimit - changeoverTardyPullLimit
	if got := adjacentSwapProposals(order, facts, base, chgCap); len(got) != chgCap {
		t.Fatalf("剩余额度 %d 应截断为 %d，实际 %d", chgCap, chgCap, len(got))
	}
	nonChgCap := batchRepairCap - tardyPullLimit
	if got := adjacentSwapProposals(order, facts, base, nonChgCap); len(got) != nonChgCap {
		t.Fatalf("剩余额度 %d 应截断为 %d，实际 %d", nonChgCap, nonChgCap, len(got))
	}
}

// TestGraphPromoteMoves：逾期与失败批次的待排工序均精确前移到最晚前道之后 lo（lo < p），保持拓扑合法、清空来源档案，
// 且仅解钉被前移工序、其余钉选原样保留。
func TestGraphPromoteMoves(t *testing.T) {
	req := fxPieceShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	cur := fxAttempt(&card, base, 1)
	cur.dec.Pins = o.inheritedPins(&cur)
	facts := o.batchFacts(&cur)
	seq := o.decodedOrder(&cur)

	moves := o.graphPromoteMoves(&cur, facts)
	if len(moves) == 0 || len(moves) > graphPromoteLimit {
		t.Fatalf("图级拓扑前移候选数 %d，应在 [1, %d]", len(moves), graphPromoteLimit)
	}
	// 计算期望的前移工序列表（按逾期拖期降序，且 lo < p）。
	var expectedOps []struct {
		op uint32
		lo int
	}
	var picks []int
	for _, k := range seq {
		b := req.SolveOps[o.pending[k]].BatchIdx
		if facts[b].overdue() || facts[b].failed {
			picks = append(picks, k)
		}
	}
	for _, k := range picks {
		p := slices.Index(seq, k)
		lo := 0
		for i := range p {
			if slices.Contains(o.flow.pred[k], seq[i]) {
				lo = i + 1
			}
		}
		if lo < p {
			expectedOps = append(expectedOps, struct {
				op uint32
				lo int
			}{op: o.pending[k], lo: lo})
		}
	}
	if len(moves) != len(expectedOps) {
		t.Fatalf("前移条数 %d != 期望 %d", len(moves), len(expectedOps))
	}
	for i, m := range moves {
		exp := expectedOps[i]
		if m.dec.Mode != wire.SolveDispatchSgs || m.dec.GraphRanks == nil || m.hasProfile {
			t.Fatalf("第 %d 条图级前移形态不对：%+v", i, m)
		}
		checkTopological(t, &o, m.dec.GraphRanks, fmt.Sprintf("graphPromote[%d]", i))
		order := rankedOrder(&o, m.dec.GraphRanks)
		if gotIdx := slices.Index(order, exp.op); gotIdx != exp.lo {
			t.Fatalf("第 %d 条：工序 %d 应精确移到最晚前道之后 lo=%d，实际在 %d", i, exp.op, exp.lo, gotIdx)
		}
		wantPins := slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(pin decode.Pin) bool { return pin.Op == exp.op })
		if !slices.Equal(m.dec.Pins, wantPins) {
			t.Fatalf("第 %d 条：应仅解钉被前移工序 %d 并保留其余钉选", i, exp.op)
		}
	}

	// 失败批次（非逾期但 failed=true）同样触发图级拓扑前移。
	failFacts := make([]batchFact, len(facts))
	failFacts[2].failed = true
	failMoves := o.graphPromoteMoves(&cur, failFacts)
	if len(failMoves) == 0 {
		t.Fatal("仅有失败批次 2 时也应产出图级拓扑前移候选")
	}
	for _, m := range failMoves {
		checkTopological(t, &o, m.dec.GraphRanks, "graphPromote(failed)")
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
