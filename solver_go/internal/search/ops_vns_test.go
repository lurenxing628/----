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

// TestVnsPlan：方向偏好的业务移动在前（超期、拖期先拖期窗、时间窗；加权先拖期窗；换型先换型块），其余按注册表序。
func TestVnsPlan(t *testing.T) {
	want := map[wire.SolveObjective][]vnsMove{
		wire.SolveObjMinOverdue:           {moveTardyWindow, moveTimeWindow, moveCriticalChain, moveBottleneck, moveChangeover},
		wire.SolveObjMinTardiness:         {moveTardyWindow, moveTimeWindow, moveCriticalChain, moveBottleneck, moveChangeover},
		wire.SolveObjMinWeightedTardiness: {moveTardyWindow, moveCriticalChain, moveBottleneck, moveChangeover, moveTimeWindow},
		wire.SolveObjMinChangeover:        {moveChangeover, moveCriticalChain, moveTardyWindow, moveBottleneck, moveTimeWindow},
	}
	for dir, w := range want {
		if got := vnsPlan(dir); !slices.Equal(got, w) {
			t.Errorf("方向 %d 的移动次序 %v，应为 %v", dir, got, w)
		}
	}
}

// TestBatchFactSelectors：拖期窗与时间窗按父解的批次完工事实只在可移动批次里选。流水车间各批的排他交期（离周一 0 时的小时）：批次 0
// 是 24、1 与 2 是 48、3 是 72、4 是 192，批次 5 没有交期；工序 0、1 属批次 0，2、3、4 属批次 1，5、6 属批次 2，7..10 属批次 3，
// 11..13 属批次 4，14、15 属批次 5。恰在排他交期上完工的批次是拖期 0 的逾期，两个选择都算它。混合流水车间的批次 1 是逾期 14h50m 的
// 种子批，不可移动，两个选择都跳过它。
func TestBatchFactSelectors(t *testing.T) {
	o, card := flowOps(t)
	movable := card.MovableBatches()
	facts := func(fail []uint32, rows ...wire.SolveResultRow) []batchFact {
		a := attempt{out: decode.Outcome{Results: rows}}
		for _, op := range fail {
			a.out.Failures = append(a.out.Failures, wire.SolveFailureRow{OpIdx: op})
		}
		return o.batchFacts(&a)
	}
	cases := []struct {
		name      string
		got, want int
	}{
		{"拖期最大，同拖期取批次大的", mostTardy(facts(nil, row(&card, 1, 1, 4, 20, 26), row(&card, 8, 2, 5, 70, 74), row(&card, 4, 1, 4, 40, 49)), movable), 3},
		{"拖期最大在批次 0", mostTardy(facts(nil, row(&card, 1, 1, 4, 20, 27), row(&card, 4, 1, 4, 40, 49)), movable), 0},
		{"批次的完工取它各行最晚的", mostTardy(facts(nil, row(&card, 1, 1, 4, 20, 27), row(&card, 0, 0, 3, 8, 9), row(&card, 4, 1, 4, 40, 50)), movable), 0},
		{"恰在交期上完工的以拖期 0 参选", mostTardy(facts(nil, row(&card, 1, 1, 4, 20, 24), row(&card, 6, 1, 4, 40, 47)), movable), 0},
		{"两个拖期 0 的逾期取批次大的", mostTardy(facts(nil, row(&card, 1, 1, 4, 20, 24), row(&card, 4, 1, 4, 40, 48)), movable), 1},
		{"早于交期完工的不算逾期", mostTardy(facts(nil, row(&card, 1, 1, 4, 20, 23), row(&card, 4, 1, 4, 40, 47)), movable), -1},
		{"失败工序不让批次逾期", mostTardy(facts([]uint32{2}, row(&card, 1, 1, 4, 20, 23)), movable), -1},
		{"有失败的批次与逾期批次里交期最早", earliestAtRisk(facts([]uint32{11}, row(&card, 4, 1, 4, 40, 49), row(&card, 1, 1, 4, 8, 10)), movable), 1},
		{"同交期取批次小的", earliestAtRisk(facts([]uint32{6}, row(&card, 4, 1, 4, 40, 49)), movable), 1},
		{"批次 0 交期最早", earliestAtRisk(facts([]uint32{0, 6}), movable), 0},
		{"恰在交期上完工算逾期", earliestAtRisk(facts(nil, row(&card, 4, 1, 4, 40, 48), row(&card, 1, 1, 4, 8, 10)), movable), 1},
		{"没有交期的批次不算", earliestAtRisk(facts([]uint32{14}), movable), -1},
		{"按期且没有失败", earliestAtRisk(facts(nil, row(&card, 1, 1, 4, 8, 10)), movable), -1},
	}
	for _, c := range cases {
		if c.got != c.want {
			t.Errorf("%s：选中批次 %d，应为 %d", c.name, c.got, c.want)
		}
	}
	seeded := fxCapShop()
	seeded.SolveSeeds[0].StartUs, seeded.SolveSeeds[0].EndUs = fxAt(fxMonday+1, 8), fxAt(fxMonday+1, 9)
	scard := fxCard(t, &seeded)
	so := newOps(&scard, fxConfigured(&scard))
	f := so.batchFacts(&attempt{})
	if b := mostTardy(f, scard.MovableBatches()); b != 0 || f[0].tardinessUs() != 9*fxHour || f[1].hasFinish {
		t.Fatalf("固定安排的完工也算进批次：选中 %d、批次 0 拖期 %d", b, f[0].tardinessUs())
	}
	mixed := fxMixedFlowShop()
	mcard := fxCard(t, &mixed)
	mo := newOps(&mcard, fxConfigured(&mcard))
	mf := mo.batchFacts(&attempt{out: decode.Outcome{Results: []wire.SolveResultRow{row(&mcard, 6, 1, 4, 40, 49)}}})
	if mf[1].tardinessUs() != 14*fxHour+50*fxMinute || mf[2].tardinessUs() != fxHour {
		t.Fatalf("混合流水车间：种子批 1 拖期 %d、批次 2 拖期 %d，应为 14h50m、1h", mf[1].tardinessUs(), mf[2].tardinessUs())
	}
	if tardy, risk := mostTardy(mf, mcard.MovableBatches()), earliestAtRisk(mf, mcard.MovableBatches()); tardy != 2 || risk != 2 {
		t.Errorf("混合流水车间：拖期窗选 %d、时间窗选 %d，都应跳过不可移动的批次 1 选批次 2", tardy, risk)
	}
}

// TestPullEarlier：选中批次前移两位，到队首为止；没有选中批次为 nil。
func TestPullEarlier(t *testing.T) {
	order := []uint32{4, 0, 3, 1, 2}
	cases := []struct {
		b    int
		want []uint32
	}{{1, []uint32{4, 1, 0, 3, 2}}, {0, []uint32{0, 4, 3, 1, 2}}, {4, []uint32{4, 0, 3, 1, 2}}, {-1, nil}}
	for _, c := range cases {
		if got := pullEarlier(order, c.b); !slices.Equal(got, c.want) {
			t.Errorf("前移批次 %d：%v，应为 %v", c.b, got, c.want)
		}
	}
}

// viewShop 是机台视图的车间：两台设备都做工种 1、2；批次 0 有种子工序 0（工种 1，设备 0 周一 [8,9)）与待排工序 1（工种 2），批次 1
// 只有种子工序 2（工种 2，设备 1 周一 [8,9)），批次 2..4 各一道待排：工序 3 工种 1、工序 4 工种 2、工序 5 工种 2 零工时。设备 1 周一
// [10,11) 有一段工种 2 的范围外占用，OpID 命中工序 4。可移动批次是 0、2、3、4（批次 1 不可移动，下标夹在可移动批次之间）。
func viewShop(t *testing.T) (ops, model.CardEnv) {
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
	fxFinalize(&req, fxChain(&req))
	card := fxCard(t, &req)
	return newOps(&card, fxConfigured(&card)), card
}

// TestMachineView：机台视图只收正长自制段（本趟结果、固定安排、范围外占用），按设备、时间序铺开。换型块只看同设备上紧邻的两段：
// 零工时的点事件不夹在中间，范围外占用隔开两侧且自身不移动（OpID 命中待排工序也不），没有待排工序的批次的固定段不作锚点，有待排的作
// 锚点。瓶颈设备只在有本趟结果的设备里按 (忙时, 段数, 设备) 取，忙时与段数算上固定安排与范围外占用。资源号：设备 0、1，人员 2、3。
func TestMachineView(t *testing.T) {
	o, card := viewShop(t)
	order := card.MovableBatches()
	if !slices.Equal(order, []uint32{0, 2, 3, 4}) {
		t.Fatalf("可移动批次 %v，应为 [0 2 3 4]", order)
	}
	view := func(rows ...wire.SolveResultRow) machineView {
		return o.machineView(&attempt{out: decode.Outcome{Results: rows}})
	}
	render := func(v machineView) string {
		var b strings.Builder
		for m, segs := range v.segs {
			if len(segs) == 0 {
				continue
			}
			fmt.Fprintf(&b, "m%d busy=%dh:", m, v.busy[m]/fxHour)
			for _, s := range segs {
				fmt.Fprintf(&b, " [%d,%d)", (s.startUs-fxAt(fxMonday, 0))/fxHour, (s.endUs-fxAt(fxMonday, 0))/fxHour)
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
	full := view(row(&card, 4, 0, 2, 9, 10), row(&card, 5, 0, 2, 10, 10), row(&card, 3, 1, 3, 9, 10))
	if got, want := render(full), "m0 busy=2h: [8,9)b0 [9,10)b3*\nm1 busy=3h: [8,9) [9,10)b2* [10,11)\n"; got != want {
		t.Fatalf("机台视图：\n%s应为：\n%s", got, want)
	}
	moves := []struct {
		name string
		v    machineView
		want []uint32
	}{
		{"有待排批次的固定段作锚点", view(row(&card, 4, 0, 2, 9, 10)), []uint32{3, 0, 2, 4}},
		{"没有待排工序的批次的固定段不作锚点", view(row(&card, 3, 1, 3, 9, 10)), nil},
		{"零工时点事件不夹在两段之间", view(row(&card, 5, 0, 2, 9, 9), row(&card, 3, 0, 2, 9, 10)), nil},
		{"范围外占用隔开两侧且不移动", view(row(&card, 3, 1, 3, 9, 10), row(&card, 4, 1, 3, 11, 12)), nil},
		{"没有范围外占用隔开时两段紧邻", view(row(&card, 3, 1, 3, 11, 12), row(&card, 4, 1, 3, 12, 13)), []uint32{0, 3, 2, 4}},
		{"同批次内的换型不算", view(row(&card, 1, 0, 2, 9, 10)), nil},
	}
	for _, c := range moves {
		if got := c.v.changeoverMove(order, len(card.Request().SolveBatches)); !slices.Equal(got, c.want) {
			t.Errorf("%s：换型移动 %v，应为 %v", c.name, got, c.want)
		}
	}
	bottlenecks := []struct {
		name string
		v    machineView
		want int
	}{
		{"忙时算上固定安排与范围外占用", view(rowAt(&card, 4, 0, 2, 9*60, 10*60+30), row(&card, 3, 1, 3, 9, 10)), 2},
		{"忙时相同取段数多的", view(row(&card, 1, 0, 2, 9, 11), rowAt(&card, 3, 1, 3, 11*60, 11*60+30), rowAt(&card, 4, 1, 3, 11*60+30, 12*60)), 3},
		{"忙时段数都相同取设备大的", view(row(&card, 1, 0, 2, 9, 10), row(&card, 4, 0, 2, 10, 11), row(&card, 3, 1, 3, 11, 12)), 2},
		{"零工时点事件不计段数", view(row(&card, 1, 0, 2, 9, 10), row(&card, 4, 0, 2, 10, 11), row(&card, 5, 0, 2, 11, 11),
			row(&card, 3, 1, 3, 11, 12)), 2},
		{"只有固定段的设备不是瓶颈", view(row(&card, 4, 0, 2, 9, 10)), 3},
		{"瓶颈设备上取最晚的本趟结果", view(row(&card, 4, 1, 3, 11, 12), row(&card, 3, 1, 3, 12, 13), row(&card, 1, 0, 2, 9, 10)), 2},
		{"没有本趟结果", view(), -1},
	}
	for _, c := range bottlenecks {
		if got := o.bottleneckBatch(&c.v); got != c.want {
			t.Errorf("%s：瓶颈批次 %d，应为 %d\n%s", c.name, got, c.want, render(c.v))
		}
	}
	if got := o.latestBatch([]wire.SolveResultRow{row(&card, 3, 0, 2, 8, 12), row(&card, 4, 1, 3, 9, 12)}); got != 3 {
		t.Errorf("最晚一行同完工取批次大的：%d", got)
	}
}

// TestVnsNeedsTwoMovableBatches：批次序当前解的业务移动与扰动只在可移动批次至少两个时才有；SGS 当前解照样换规则。三批小车间：
//   - 批次 1 是种子（可移动批次 0、2）：没有逾期的可移动批次，拖期窗与时间窗没有移动；最晚一行、瓶颈与换型块（同工种，退回最晚
//     一行）都把批次 2 前移；
//   - 批次 0、2 是逾期的种子（只有批次 1 可移动）：没有业务移动、没有扰动，一代零候选零复用；SGS 当前解只有换规则。
func TestVnsNeedsTwoMovableBatches(t *testing.T) {
	two := fxTrioShop(1)
	tcard := fxCard(t, &two)
	to := newOps(&tcard, fxConfigured(&tcard))
	tcur := fxAttempt(&tcard, fxConfigured(&tcard), 1)
	if got, want := renderDecisions(to.vnsMoves(wire.SolveObjMinOverdue, &tcur)), `mode=1 rule=1 k=0/0 order=[2 0]
mode=1 rule=1 k=0/0 order=[2 0]
mode=1 rule=1 k=0/0 order=[2 0]
`; got != want {
		t.Errorf("两个可移动批次的业务移动：\n%s应为：\n%s", got, want)
	}
	one := fxTrioShop(0, 2)
	card := fxCard(t, &one)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	sgs := base
	sgs.Mode = wire.SolveDispatchSgs
	for i, c := range []struct {
		name string
		dec  decode.Decision
		want int
	}{{"批次序当前解", base, 0}, {"SGS 当前解", sgs, len(rulePool) - 1}} {
		cur := fxAttempt(&card, c.dec, uint32(1+i))
		var reused uint32
		ps := fxPropose(&o, fxSeen(&card, c.dec), &reused, improveVns, wire.SolveObjMinOverdue, &cur, 0, 16)
		if len(ps) != c.want || reused != 0 || slices.ContainsFunc(ps, func(p proposal) bool { return p.dec.Rule == c.dec.Rule }) {
			t.Errorf("只有一个可移动批次时%s：收 %d 个、复用 %d 次，应只收 %d 个换规则候选", c.name, len(ps), reused, c.want)
		}
	}
}

// rowAt 是工序 op 在 (machine, 人员 p) 上 [s, e) 的结果行（时刻是离周一 0:00 的分钟数）。
func rowAt(card *model.CardEnv, op uint32, machine, p model.ResourceID, s, e int64) wire.SolveResultRow {
	return card.BuildSolveResultRow(op, machine, p, fxAt(fxMonday, 0)+s*fxMinute, fxAt(fxMonday, 0)+e*fxMinute)
}

// renderDecisions 把候选决策铺成文本：派工方式、规则与 k、批次次序，带秩与档案的标出来。
func renderDecisions(ps []proposal) string {
	var b strings.Builder
	for _, p := range ps {
		fmt.Fprintf(&b, "mode=%d rule=%d k=%d/%d order=%v", p.dec.Mode, p.dec.Rule, p.dec.AtcKNum, p.dec.AtcKDen, p.dec.BatchOrder)
		if p.dec.GraphRanks != nil || p.hasProfile {
			b.WriteString(" ranked")
		}
		b.WriteString("\n")
	}
	return b.String()
}

// TestVnsMoves：SGS 当前解的邻域是规则池里换掉当前规则的各条（带当前解的已解码批次次序）；批次序当前解按方向次序做业务移动，移动之间
// 排出同一次序的照列（由去重表认作同决策）。不论当前解带不带秩，候选都不带秩与档案。
//   - 流水车间批次序构造解（次序 3 1 0 2 4 5）没有逾期批次，拖期窗与时间窗没有移动；最晚一行与瓶颈设备（设备 1）上最晚一行都在
//     批次 5，把它前移两位；设备 1 上批次 1 的工种 1 紧接批次 0 的工种 2，换型块把批次 0 移到批次 1 之前。
//   - 剩余产能车间批次序构造解（次序 7 1 0 5 6 3 4 2）逾期的是批次 4（拖期 33h）、6（11.6h）、5（9h）：拖期窗前移批次 4；时间窗在
//     交期都是周一的批次 5、6 里取批次 5；最晚一行在批次 4；瓶颈是设备 1（批次 6 跨夜的 5h36m 计进忙时），其上最晚一行在批次 6；全部
//     段都是工种 1，换型块退回最晚一行。
func TestVnsMoves(t *testing.T) {
	o, card := flowOps(t)
	base := fxConfigured(&card)
	sgs := fxAttempt(&card, withRule(base, ruleSpec{rule: wire.SolveRuleAtc, kNum: 4, kDen: 1}), 1)
	if got, want := renderDecisions(o.vnsMoves(wire.SolveObjMinOverdue, &sgs)), `mode=2 rule=1 k=0/0 order=[3 1 0 2 4 5]
mode=2 rule=2 k=0/0 order=[3 1 0 2 4 5]
mode=2 rule=3 k=2/1 order=[3 1 0 2 4 5]
mode=2 rule=3 k=1/1 order=[3 1 0 2 4 5]
mode=2 rule=3 k=1/2 order=[3 1 0 2 4 5]
mode=2 rule=3 k=8/1 order=[3 1 0 2 4 5]
mode=2 rule=3 k=16/1 order=[3 1 0 2 4 5]
`; got != want {
		t.Errorf("SGS 当前解的换规则邻域：\n%s应为：\n%s", got, want)
	}
	bo := base
	bo.Mode = wire.SolveDispatchBatchOrder
	cur := fxAttempt(&card, bo, 2)
	creq := fxCapShop()
	ccard := fxCard(t, &creq)
	co := newOps(&ccard, fxConfigured(&ccard))
	cbo := fxConfigured(&ccard)
	cbo.Mode = wire.SolveDispatchBatchOrder
	ccur := fxAttempt(&ccard, cbo, 3)
	for _, c := range []struct {
		name string
		o    *ops
		cur  *attempt
		dir  wire.SolveObjective
		want string
	}{
		{"流水车间超期方向", &o, &cur, wire.SolveObjMinOverdue, `mode=1 rule=1 k=0/0 order=[3 1 0 5 2 4]
mode=1 rule=1 k=0/0 order=[3 1 0 5 2 4]
mode=1 rule=1 k=0/0 order=[3 0 1 2 4 5]
`},
		{"流水车间换型方向", &o, &cur, wire.SolveObjMinChangeover, `mode=1 rule=1 k=0/0 order=[3 0 1 2 4 5]
mode=1 rule=1 k=0/0 order=[3 1 0 5 2 4]
mode=1 rule=1 k=0/0 order=[3 1 0 5 2 4]
`},
		{"剩余产能车间超期方向", &co, &ccur, wire.SolveObjMinOverdue, `mode=1 rule=1 k=0/0 order=[7 1 0 5 4 6 3 2]
mode=1 rule=1 k=0/0 order=[7 5 1 0 6 3 4 2]
mode=1 rule=1 k=0/0 order=[7 1 0 5 4 6 3 2]
mode=1 rule=1 k=0/0 order=[7 1 6 0 5 3 4 2]
mode=1 rule=1 k=0/0 order=[7 1 0 5 4 6 3 2]
`},
	} {
		if got := renderDecisions(c.o.vnsMoves(c.dir, c.cur)); got != c.want {
			t.Errorf("%s的业务移动：\n%s应为：\n%s", c.name, got, c.want)
		}
	}
	preq := fxPieceShop()
	pcard := fxCard(t, &preq)
	pbase := fxConfigured(&pcard)
	po := newOps(&pcard, pbase)
	linear := fxAttempt(&pcard, pbase, 1)
	var none uint32
	p := fxPropose(&po, fxSeen(&pcard, pbase), &none, improveGraphReady, wire.SolveObjMinOverdue, &linear, 0, 1)[0]
	ranked := fxAttempt(&pcard, p.dec, 2)
	ranked.hasProfile, ranked.profile = true, p.profile
	moves := po.vnsMoves(wire.SolveObjMinOverdue, &ranked)
	order := decode.BatchSequence(&pcard, &ranked.dec)
	if len(moves) != len(rulePool)-1 || strings.Contains(renderDecisions(moves), "ranked") ||
		slices.ContainsFunc(moves, func(p proposal) bool { return !slices.Equal(p.dec.BatchOrder, order) }) {
		t.Fatalf("带秩当前解的 VNS 候选应是不带秩与档案、沿用已解码次序 %v 的换规则：\n%s", order, renderDecisions(moves))
	}
}

// TestVnsFillsWithShakesAfterNeighborhood：VNS 一代先沿确定性邻域推进，邻域尽了才用本代随机流做扰动，扰动只补本代余下的槽、至多补
// 余下槽数次，撞去重表的计复用、不补抽。
func TestVnsFillsWithShakesAfterNeighborhood(t *testing.T) {
	o, card := flowOps(t)
	base := fxConfigured(&card)
	cur := fxAttempt(&card, base, 1)
	seen := fxSeen(&card, base)
	var reused uint32
	swaps := len(rulePool) - 1
	first := fxPropose(&o, seen, &reused, improveVns, wire.SolveObjMinOverdue, &cur, 0, 5)
	rest := fxPropose(&o, seen, &reused, improveVns, wire.SolveObjMinOverdue, &cur, 1, 5)
	if len(first) != 5 || len(rest) != 5 || reused != 0 {
		t.Fatalf("两代各收 %d、%d 个（复用 %d 次），应各收满 5 个", len(first), len(rest), reused)
	}
	all := append(first, rest...)
	for i, p := range all {
		isSwap := p.dec.Rule != base.Rule
		if isSwap != (i < swaps) || !isSwap && slices.Equal(p.dec.BatchOrder, decode.BatchSequence(&card, &base)) {
			t.Fatalf("第 %d 个候选 %+v：前 %d 个应是换规则，其后是改了批次次序的扰动", i, p.dec, swaps)
		}
	}
	shakeSeen := fxSeen(&card, base)
	for _, p := range all[swaps:] {
		shakeSeen[decisionKey(&card, &p.dec)] = true
	}
	var again uint32
	replay := newOps(&card, base)
	fxPropose(&replay, shakeSeen, &again, improveVns, wire.SolveObjMinOverdue, &cur, 0, swaps)
	if got := fxPropose(&replay, shakeSeen, &again, improveVns, wire.SolveObjMinOverdue, &cur, 1, 5); len(got) != 2 || again != 3 {
		t.Fatalf("重放同一代时已见的 3 个扰动应计复用、不补抽：收 %d 个、复用 %d 次", len(got), again)
	}
}

// TestShakes：扰动强度按尝试递增（第 j 次做 j mod 8 + 1 次随机移动），黄金值钉住随机流的用法；批次不足两个时没有扰动，恰两个时有。
func TestShakes(t *testing.T) {
	o, card := flowOps(t)
	cur := fxAttempt(&card, fxConfigured(&card), 1)
	r := newRng(wire.SolveStageVns, wire.SolveObjMinOverdue, 5)
	g := gather{seen: map[string]bool{}, n: 10}
	o.shakes(&cur, &r, &g, 10)
	var got [][]uint32
	for _, p := range g.props {
		got = append(got, p.dec.BatchOrder)
	}
	want := [][]uint32{{3, 0, 2, 1, 4, 5}, {0, 1, 2, 3, 4, 5}, {1, 5, 3, 0, 2, 4}, {1, 4, 2, 0, 5, 3}, {1, 0, 2, 4, 3, 5},
		{2, 5, 0, 4, 1, 3}, {5, 2, 0, 3, 4, 1}, {5, 4, 3, 2, 1, 0}, {4, 1, 0, 2, 3, 5}, {3, 4, 0, 2, 5, 1}}
	if !slices.EqualFunc(got, want, slices.Equal[[]uint32]) {
		t.Fatalf("扰动 %v\n应为 %v", got, want)
	}
	for _, c := range []struct {
		batches, want int
	}{{1, 0}, {2, 1}} {
		small := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}.request()
		for b := range c.batches {
			small.SolveBatches = append(small.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday))
			small.SolveOps = append(small.SolveOps, fxInternal(uint32(b), int64(b+1), 1, 1, fxHour))
		}
		fxFinalize(&small, nil)
		sc := fxCard(t, &small)
		so := newOps(&sc, fxConfigured(&sc))
		scur := fxAttempt(&sc, fxConfigured(&sc), 1)
		sg := gather{seen: fxSeen(&sc, scur.dec), n: 4}
		so.shakes(&scur, &r, &sg, 4)
		if c.want == 0 && len(sg.props)+int(sg.reused) != 0 || c.want > 0 && (len(sg.props) != c.want || sg.reused != 3) {
			t.Errorf("%d 个批次：扰动收 %d 个、复用 %d 次", c.batches, len(sg.props), sg.reused)
		}
	}
}
