package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// hoursOf 把微秒表换成小时表（测试里读黄金值用），minutesFrom 换成离 base 的分钟数。
func hoursOf(xs []int64) []int64 {
	out := make([]int64, len(xs))
	for i, x := range xs {
		out[i] = x / fxHour
	}
	return out
}

func minutesFrom(base int64, xs []int64) []int64 {
	out := make([]int64, len(xs))
	for i, x := range xs {
		out[i] = (x - base) / fxMinute
	}
	return out
}

// pieceOps 是分件车间的改进算子与卡。
func pieceOps(t *testing.T) ops {
	t.Helper()
	req := fxPieceShop()
	card := fxCard(t, &req)
	return newOps(&card, fxConfigured(&card))
}

func TestFixedTailWithoutBatchDue(t *testing.T) {
	req := fixedTailShop([]chassisBatch{
		{wire.SolvePriorityNormal, 1, false, []chassisOp{{0, 6}}},
		{wire.SolvePriorityNormal, 0, false, []chassisOp{{0, 6}, {0, 1}}},
	}, 0)
	withResources(&req, [][]uint32{{0}}, 1, [][2]uint32{{0, 0}})
	req.SolveBatches[1].HasDueDay, req.SolveBatches[1].DueDay = false, 0
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	if rank := o.graphFeatures().ranks[basisSuccessor][featDueDeadline]; rank[1] >= rank[0] {
		t.Fatalf("固定后道截止应早于次日交期，实际秩 %v", rank)
	}
	for _, rule := range []wire.SolveDispatchRule{wire.SolveRuleSlack, wire.SolveRuleCr, wire.SolveRuleAtc} {
		req.DispatchRule = rule
		resp, _ := solveRun(t, req)
		if !resp.HasSelectedCard || !resp.ProcHasFirstComplete {
			t.Fatalf("规则 %d 应先排没有批次交期的固定链：%s", rule, renderSolve(&resp))
		}
	}
}

// TestWorkBuckets：合并外协组的成员共一个桶、工时取组总工时，其余各自一个桶，桶按首成员编号。流水车间批次 3 的两个成员（工序 9、10）
// 同属组 0，共桶 9（5h）；分件车间两件各带自己的组（组身份含分件），各自一个桶。
func TestWorkBuckets(t *testing.T) {
	flowReq := fxFlowShop()
	flowCard := fxCard(t, &flowReq)
	flow := newOps(&flowCard, fxConfigured(&flowCard))
	cases := []struct {
		name         string
		o            ops
		dur, work    []int64
		bucket, lead []int
	}{
		{"流水车间", flow,
			[]int64{60, 120, 120, 180, 110, 180, 100, 60, 90, 300, 300, 120, 180, 80, 180, 70},
			[]int64{60, 120, 120, 180, 110, 180, 100, 60, 90, 300, 120, 180, 80, 180, 70},
			[]int{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11, 12, 13, 14},
			[]int{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15}},
		{"分件车间", pieceOps(t),
			[]int64{120, 180, 60, 120, 60, 240, 1440, 60, 60, 360, 360, 180},
			[]int64{120, 180, 60, 120, 60, 240, 1440, 60, 60, 360, 360, 180},
			[]int{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11},
			[]int{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11}},
	}
	for _, c := range cases {
		dur, bucket, work, lead := c.o.workBuckets()
		if got := minutesFrom(0, dur); !slices.Equal(got, c.dur) {
			t.Errorf("%s：工时 %v 分钟，应为 %v", c.name, got, c.dur)
		}
		if !slices.Equal(bucket, c.bucket) || !slices.Equal(lead, c.lead) {
			t.Errorf("%s：工作桶 %v、桶首成员 %v，应为 %v、%v", c.name, bucket, lead, c.bucket, c.lead)
		}
		if got := minutesFrom(0, work); !slices.Equal(got, c.work) {
			t.Errorf("%s：桶工时 %v 分钟，应为 %v", c.name, got, c.work)
		}
	}
}

// TestGraphMetrics：分件车间的关键路径是批次 1 的 4→5→6（1h + 4h + 24h）；后继数按后代集合计；下游工时沿最长路径、合并外协组只计
// 一次（7→9→11 是 1h + 6h + 3h）；瓶颈机分是候选设备最小负荷 /√候选数（工种 1 的两台各分到 5.5h，工种 2 的设备 2 是 7h）。
func TestGraphMetrics(t *testing.T) {
	o := pieceOps(t)
	f := o.graphFeatures()
	const no = noCritRank
	if want := []int64{no, no, no, no, 0, 1, 2, no, no, no, no, no}; !slices.Equal(f.critRank, want) {
		t.Errorf("关键路径位次 %v，应为 %v", f.critRank, want)
	}
	if want := []int64{0, 0, 0, 0, 1, 1, 1, 0, 0, 0, 0, 0}; !slices.Equal(f.onPath, want) {
		t.Errorf("关键路径标记 %v，应为 %v", f.onPath, want)
	}
	if want := []int64{3, 1, 1, 0, 2, 1, 0, 2, 2, 1, 1, 0}; !slices.Equal(f.impact, want) {
		t.Errorf("后继数 %v，应为 %v", f.impact, want)
	}
	if want := []int64{7, 5, 3, 2, 29, 28, 24, 10, 10, 9, 9, 3}; !slices.Equal(hoursOf(f.down), want) {
		t.Errorf("下游工时 %v，应为 %v", hoursOf(f.down), want)
	}
	type1, type2 := int64(num.DivSqrt(uint64(11*fxHour/2), 2)), int64(7*fxHour)
	if want := []int64{type1, type1, type2, type2, type2, type1, 0, type1, type1, 0, 0, type2}; !slices.Equal(f.bott, want) {
		t.Errorf("瓶颈机分 %v，应为 %v", f.bott, want)
	}
}

// TestWorkloadViews：后继视图的剩余工作量是自身桶加全部可达桶，产能窗口起点沿桶图毛推进（工序 0 的 2h 推到 10:00 放行 1、2；
// 两件的组成员各自在前道完工 9:00 放行，外协按自然时长推 6h 到 15:00 放行共同末道 11）；整批视图是全批桶工时之和与批内按
// (Seq, OpIdx) 的累计起点（批次 2 的两个组各占一个桶：1h + 1h + 6h + 6h + 3h）。
func TestWorkloadViews(t *testing.T) {
	o := pieceOps(t)
	_, bucket, work, lead := o.workBuckets()
	monday := fxAt(fxMonday, 0)
	rem, start := o.successorWorkload(&o.flow, bucket, work, lead)
	if want := []int64{8, 5, 3, 2, 29, 28, 24, 10, 10, 9, 9, 3}; !slices.Equal(hoursOf(rem), want) {
		t.Errorf("后继视图剩余工作量 %v，应为 %v", hoursOf(rem), want)
	}
	if want := []int64{480, 600, 600, 780, 480, 540, 780, 480, 480, 540, 540, 900}; !slices.Equal(minutesFrom(monday, start), want) {
		t.Errorf("后继视图窗口起点 %v，应为 %v", minutesFrom(monday, start), want)
	}
	rem, start = o.batchWorkload(bucket, work)
	if want := []int64{8, 8, 8, 8, 29, 29, 29, 17, 17, 17, 17, 17}; !slices.Equal(hoursOf(rem), want) {
		t.Errorf("整批视图剩余工作量 %v，应为 %v", hoursOf(rem), want)
	}
	if want := []int64{480, 600, 780, 840, 480, 540, 780, 480, 540, 600, 960, 1320}; !slices.Equal(minutesFrom(monday, start), want) {
		t.Errorf("整批视图窗口起点 %v，应为 %v", minutesFrom(monday, start), want)
	}
	// 流水车间批次 3 的组 0 两个成员共一个桶：组工时 5h 在整批视图里只计一次，两个成员同一个起点 10:30。
	flowReq := fxFlowShop()
	flowCard := fxCard(t, &flowReq)
	flow := newOps(&flowCard, fxConfigured(&flowCard))
	_, bucket, work, _ = flow.workBuckets()
	rem, start = flow.batchWorkload(bucket, work)
	if want := []int64{180, 180, 410, 410, 410, 280, 280, 450, 450, 450, 450, 380, 380, 380, 250, 250}; !slices.Equal(minutesFrom(0, rem), want) {
		t.Errorf("流水车间整批视图剩余工作量 %v 分钟，应为 %v", minutesFrom(0, rem), want)
	}
	if want := []int64{480, 540, 480, 600, 780, 480, 660, 480, 540, 630, 630, 480, 600, 780, 480, 660}; !slices.Equal(minutesFrom(monday, start), want) {
		t.Errorf("流水车间整批视图窗口起点 %v，应为 %v", minutesFrom(monday, start), want)
	}
}

// capOps 是剩余产能车间的改进算子。
func capOps(t *testing.T) ops {
	t.Helper()
	req := fxCapShop()
	card := fxCard(t, &req)
	return newOps(&card, fxConfigured(&card))
}

// scaled 是 x 微秒在满效率下的缩放产能（µs·万分比）。
func scaled(x int64) uint64 { return uint64(x) * model.FullEffBp }

// TestCapacityViewBlocks：各资源的固定阻塞（设备停机、本卡固定安排与范围外实占在设备、人员两侧）归并成按起点升序的不相交段。
func TestCapacityViewBlocks(t *testing.T) {
	o := capOps(t)
	cv := o.newCapacityView()
	sp := func(lo, hi int64) span { return span{lo: fxAt(fxMonday, lo), hi: fxAt(fxMonday, hi)} }
	want := [][]span{{sp(8, 9), sp(10, 12)}, {sp(13, 14)}, {sp(8, 9)}, {sp(13, 14)}}
	for r := range want {
		if !slices.Equal(cv.blocks[r], want[r]) {
			t.Errorf("资源 %d 的阻塞 %v，应为 %v", r, cv.blocks[r], want[r])
		}
	}
}

// TestUnionSpans：两张按起点升序的表按起点归并，沿覆盖前沿切成不相交的正长段：交叠的后段从前段终点起，被覆盖的整段（含恰好收在
// 前沿上的）不输出，同起点先取第一张表；单表（b 为空）就是把一张排好的表归并成不相交段。
func TestUnionSpans(t *testing.T) {
	h := func(x int64) int64 { return fxAt(fxMonday, x) }
	sp := func(lo, hi int64) span { return span{lo: h(lo), hi: h(hi)} }
	cases := []struct {
		name string
		a, b []span
		want []span
	}{
		{"交叠", []span{sp(8, 10)}, []span{sp(9, 12)}, []span{sp(8, 10), sp(10, 12)}},
		{"第二张表在前", []span{sp(10, 11)}, []span{sp(8, 9)}, []span{sp(8, 9), sp(10, 11)}},
		{"包含", []span{sp(8, 16)}, []span{sp(9, 10), sp(11, 12)}, []span{sp(8, 16)}},
		{"恰好收在前沿上", []span{sp(8, 12)}, []span{sp(10, 12), sp(12, 13)}, []span{sp(8, 12), sp(12, 13)}},
		{"同起点先取第一张表", []span{sp(8, 9)}, []span{sp(8, 12)}, []span{sp(8, 9), sp(9, 12)}},
		{"交替", []span{sp(8, 9), sp(12, 13)}, []span{sp(10, 11), sp(14, 15)}, []span{sp(8, 9), sp(10, 11), sp(12, 13), sp(14, 15)}},
		{"单表归并", []span{sp(8, 10), sp(9, 11), sp(13, 14)}, nil, []span{sp(8, 10), sp(10, 11), sp(13, 14)}},
	}
	for _, c := range cases {
		if got := unionSpans(c.a, c.b); !slices.Equal(got, c.want) {
			t.Errorf("%s：并集 %v，应为 %v", c.name, got, c.want)
		}
	}
}

// TestBlockedCapacity：配对两侧阻塞的并集按人员日历在窗口里占去的缩放产能：重叠只计一次、窗口两端裁剪、窗口落在两段之间为 0，
// 越过已下发日历末日的阻塞没有产能可占。设备 0 / 人员 1 的并集是周一 8–9、10–12（设备）与 13–14（人员）；另加人员 1 在日历末日
// 之后的范围外实占。
func TestBlockedCapacity(t *testing.T) {
	req := fxCapShop()
	last := fxMonday + 45
	req.SolveOutside = append(req.SolveOutside, wire.SolveOutsideRow{OpID: 998, MachineIdx: 1, OperatorIdx: 1, HasWorkType: true,
		WorkTypeIdx: 1, StartUs: fxAt(last, 15), EndUs: fxAt(last+3, 0)})
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	cv := o.newCapacityView()
	const m0, m1, p1 = 0, 1, 3
	at := fxAt
	cases := []struct {
		name    string
		machine model.ResourceID
		s, e    int64
		want    int64
	}{
		{"整天：并集 4h", m0, at(fxMonday, 0), at(fxMonday+1, 0), 4 * fxHour},
		{"窗口两端裁进段", m0, at(fxMonday, 10) + 30*fxMinute, at(fxMonday, 13) + 30*fxMinute, 2 * fxHour},
		{"窗口落在两段之间", m0, at(fxMonday, 12), at(fxMonday, 13), 0},
		{"窗口恰从段终点开始", m0, at(fxMonday, 9), at(fxMonday, 10), 0},
		{"日历末日之后的阻塞只占到末日班末", m1, at(last, 8), at(last+3, 0), fxHour},
	}
	for _, c := range cases {
		if got := o.blocked(&cv, c.machine, p1, false, c.s, c.e); got != scaled(c.want) {
			t.Errorf("%s：占去 %d，应为 %d（缩放量）", c.name, got, scaled(c.want))
		}
	}
}

// TestResidualPicksBestPair：最优配对按 (剩余占比, 剩余, 窗口) 取最大，产能是缩放量。工序 1 在 [周一 9:00, 周二 0:00)：(设备 0, 人员 0)
// 扣停机剩 5/7，(设备 0, 人员 1) 再扣范围外 1h 剩 4/7，(设备 1, 人员 1) 只扣范围外剩 6/7。工序 2 在两天窗口里同理是 15/16。工序 9
// 的窗口封顶 30 天：视界贴合生产时是 22 个工作日 176h；视界只到第二周周日时越出日历的部分没有产能，只剩 10 个工作日 80h。外协与
// 空窗口没有配对。
func TestResidualPicksBestPair(t *testing.T) {
	o := capOps(t)
	cv := o.newCapacityView()
	short := fxCapShop()
	short.CalLastDay = fxMonday + 13
	shortCard := fxCard(t, &short)
	so := newOps(&shortCard, fxConfigured(&shortCard))
	scv := so.newCapacityView()
	cases := []struct {
		name       string
		o          *ops
		cv         *capacityView
		row        uint32
		start, due int64
		want       residualCapacity
	}{
		{"工序 1", &o, &cv, 1, fxAt(fxMonday, 9), fxAt(fxMonday+1, 0),
			residualCapacity{internal: true, has: true, window: scaled(7 * fxHour), rest: scaled(6 * fxHour)}},
		{"工序 2 急件", &o, &cv, 2, fxAt(fxMonday, 8), fxAt(fxMonday+2, 0),
			residualCapacity{internal: true, has: true, window: scaled(16 * fxHour), rest: scaled(15 * fxHour)}},
		{"工序 9 封顶 30 天", &o, &cv, 9, fxAt(fxMonday, 8), fxAt(fxMonday+41, 0),
			residualCapacity{internal: true, has: true, window: scaled(176 * fxHour), rest: scaled(175 * fxHour)}},
		{"工序 9 短视界", &so, &scv, 9, fxAt(fxMonday, 8), fxAt(fxMonday+41, 0),
			residualCapacity{internal: true, has: true, window: scaled(80 * fxHour), rest: scaled(79 * fxHour)}},
		{"外协", &o, &cv, 3, fxAt(fxMonday, 10), fxAt(fxMonday+2, 0), residualCapacity{}},
		{"窗口为空", &o, &cv, 1, fxAt(fxMonday+1, 0), fxAt(fxMonday+1, 0), residualCapacity{internal: true}},
	}
	for _, c := range cases {
		if got := c.o.residual(c.cv, c.row, c.start, c.due); got != c.want {
			t.Errorf("%s：%+v，应为 %+v", c.name, got, c.want)
		}
	}
}

// TestResidualScalesByOperatorEfficiency：产能按人员日历的效率折算。一台设备、两名同秩人员，人员 0 前三天效率 50%：两人都在时取
// 满效率的人员 1（同为不受阻塞的满占比，剩余更多），只有人员 0 时整窗产能只有一半——满效率人员不会被半效率人员压过，预算也不再把
// 半效率的班时当满效率计。
func TestResidualScalesByOperatorEfficiency(t *testing.T) {
	build := func(auths [][3]int32) ops {
		shop := fxShop{machines: 1, operators: 2, types: [][2]uint32{{0, 1}}, auths: auths}
		req := shop.request()
		req.GraphSearchEnabled = true
		for d := fxMonday; d <= fxMonday+2; d++ {
			req.CalPersonalDays = append(req.CalPersonalDays, wire.CalPersonalDayRow{OperatorIdx: 0, Day: d, AllowNormal: true,
				AllowUrgent: true, EffBp: 5000})
		}
		req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday+2)}
		req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour)}
		fxFinalize(&req, nil)
		card := fxCard(t, &req)
		return newOps(&card, fxConfigured(&card))
	}
	start, due := fxAt(fxMonday, 8), fxAt(fxMonday+3, 0)
	cases := []struct {
		name   string
		auths  [][3]int32
		window int64
	}{
		{"两人都可做", [][3]int32{{0, 0, 0}, {1, 0, 0}}, 24 * fxHour},
		{"只有半效率人员", [][3]int32{{0, 0, 0}}, 12 * fxHour},
	}
	for _, c := range cases {
		o := build(c.auths)
		cv := o.newCapacityView()
		want := residualCapacity{internal: true, has: true, window: scaled(c.window), rest: scaled(c.window)}
		if got := o.residual(&cv, 0, start, due); got != want {
			t.Errorf("%s：%+v，应为 %+v", c.name, got, want)
		}
		succ, whole := o.dueFeatures(&cv, 0, 0, fxHour, start, fxHour, start)
		if succ.budget != c.window || whole != succ {
			t.Errorf("%s：交期预算 %d 分钟（两视图 %+v / %+v），应为 %d 分钟", c.name, succ.budget/fxMinute, succ, whole, c.window/fxMinute)
		}
	}
}

// TestResidualSeparatesUrgency：同一人员同一窗口的急件与普通件产能分开量。人员 0 周一只许急件，同交期的普通批与急件批首道在
// [周一 8:00, 周二 0:00) 里的整窗产能分别是 0 与 8h，先量哪个都一样。
func TestResidualSeparatesUrgency(t *testing.T) {
	shop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	req := shop.request()
	req.GraphSearchEnabled = true
	req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 0, Day: fxMonday, AllowUrgent: true, EffBp: 10000}}
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday), fxBatch(wire.SolvePriorityUrgent, fxMonday)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour), fxInternal(1, 20, 1, 1, fxHour)}
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	start, due := fxAt(fxMonday, 8), fxAt(fxMonday+1, 0)
	want := []residualCapacity{
		{internal: true, has: true},
		{internal: true, has: true, window: scaled(8 * fxHour), rest: scaled(8 * fxHour)},
	}
	for _, order := range [][]uint32{{0, 1}, {1, 0}} {
		cv := o.newCapacityView()
		for _, row := range order {
			if got := o.residual(&cv, row, start, due); got != want[row] {
				t.Errorf("次序 %v 的工序 %d：%+v，应为 %+v", order, row, got, want[row])
			}
		}
	}
}

// TestBetterCapacity：先比剩余占比，再比剩余，再比窗口；窗口为 0 的配对占比按 0 计。
func TestBetterCapacity(t *testing.T) {
	cases := []struct {
		w, r, bw, br uint64
		want         bool
	}{
		{8, 8, 16, 8, true},
		{16, 8, 8, 8, false},
		{8, 4, 4, 2, true},
		{4, 2, 8, 4, false},
		{8, 0, 0, 0, true},
		{0, 0, 8, 0, false},
		{8, 1, 0, 0, true},
		{0, 0, 8, 1, false},
		{6, 3, 6, 3, false},
	}
	for _, c := range cases {
		if got := betterCapacity(c.w, c.r, c.bw, c.br); got != c.want {
			t.Errorf("betterCapacity(%d, %d, %d, %d) = %v，应为 %v", c.w, c.r, c.bw, c.br, got, c.want)
		}
	}
}

// TestDueFeaturesPerBasis：两个视图各按自己的产能窗口起点量剩余产能。工序 1 的后继视图从种子完工 9:00 起（窗口 7h），整批视图从
// 排产起点 8:00 起（窗口 8h），预算不同；外协工序 3 的预算是各视图的交期距离（后继视图从 10:00、整批视图从排产起点量到周三零点）。
func TestDueFeaturesPerBasis(t *testing.T) {
	o := capOps(t)
	cv := o.newCapacityView()
	cases := []struct {
		name             string
		k                int
		startS, startB   int64
		budgetS, budgetB int64
	}{
		{"工序 1", 0, fxAt(fxMonday, 9), fxAt(fxMonday, 8), 7 * fxHour, 8 * fxHour},
		{"外协工序 3", 2, fxAt(fxMonday, 10), fxAt(fxMonday, 10), 38 * fxHour, 40 * fxHour},
	}
	for _, c := range cases {
		succ, whole := o.dueFeatures(&cv, c.k, 0, 3*fxHour, c.startS, 3*fxHour, c.startB)
		if succ.budget != c.budgetS || whole.budget != c.budgetB {
			t.Errorf("%s：预算 (%d, %d) 分钟，应为 (%d, %d)", c.name, succ.budget/fxMinute, whole.budget/fxMinute,
				c.budgetS/fxMinute, c.budgetB/fxMinute)
		}
	}
}

// TestDueFeatureBranches：交期特征的各分支（时长按微秒、比值取精确有理数，门是 Q64 定点）。
func TestDueFeatureBranches(t *testing.T) {
	o := capOps(t)
	cv := o.newCapacityView()
	h, day := fxHour, int64(24*fxHour)
	u := func(x int64) uint64 { return uint64(x) }
	r := 5*fxHour + 36*fxMinute
	cases := []struct {
		name                        string
		k                           int
		bott, rem, start, due, wall int64
		known                       bool
		want                        dueFeature
	}{
		{"没有交期", 3, 0, 2 * h, fxAt(fxMonday, 8), 0, 0, false, dueFeature{
			budget: noDueHorizonUs, slack: noDueHorizonUs - 2*h, pressure: frac{0, 1}, save: frac{0, 1}, sacrifice: frac{2, 1},
			ratio: critRatio{class: ratioPosInf, d: 1}, weighted: frac{0, 1}}},
		{"窗口工时作预算", 0, 5 * h, 3 * h, fxAt(fxMonday, 9), fxAt(fxMonday+1, 0), 15 * h, true, dueFeature{
			budget: 7 * h, slack: 4 * h, pressure: frac{u(3 * h), u(7 * h)}, save: frac{u(3 * h), u(3 * h)},
			sacrifice: frac{0, u(3 * h)}, ratio: critRatio{class: ratioFinite, n: 7 * h, d: u(3 * h)},
			gate: num.U128{Hi: 0x1d518c5d9, Lo: 0xa907794700000000}, weighted: frac{u(3 * h), u(7 * h)}}},
		{"剩余恰为预算的 7/10 计长尾", 7, 2 * h, r, fxAt(fxMonday, 8), fxAt(fxMonday+1, 0), 16 * h, true, dueFeature{
			budget: 8 * h, slack: 8*h - r, pressure: frac{u(r), u(8 * h)}, save: frac{u(r), u(r)}, sacrifice: frac{u(r), u(r)},
			ratio: critRatio{class: ratioFinite, n: 8 * h, d: u(r)},
			gate:  num.U128{Hi: 0x139af04cb, Lo: 0x59937af900000000}, weighted: frac{u(r), u(8 * h)}}},
		{"窗口没有工作时间：预算 0", 5, 0, h, fxAt(fxMonday+5, 8), fxAt(fxMonday+6, 0), 16 * h, true, dueFeature{
			budget: 0, slack: -h, pressure: frac{u(day), u(day)}, save: frac{0, 1}, sacrifice: frac{1, 1},
			ratio: critRatio{class: ratioFinite, d: u(h)}, weighted: frac{u(day), u(day)}}},
		{"已过交期：窗口为空、预算是负的交期距离", 6, 0, h, fxAt(fxMonday+1, 8), fxAt(fxMonday+1, 0), -8 * h, true, dueFeature{
			budget: -8 * h, slack: -9 * h, pressure: frac{u(32 * h), u(day)}, save: frac{0, 1}, sacrifice: frac{1, 1},
			ratio: critRatio{class: ratioFinite, n: -8 * h, d: u(h)}, weighted: frac{u(32 * h), u(day)}}},
		{"整批视图起点恰在交期：窗口为空、预算取交期距离", 0, h, 3 * h, fxAt(fxMonday+1, 0), fxAt(fxMonday+1, 0), 16 * h, true, dueFeature{
			budget: 16 * h, slack: 13 * h, pressure: frac{u(3 * h), u(16 * h)}, save: frac{u(3 * h), u(3 * h)},
			sacrifice: frac{0, u(3 * h)}, ratio: critRatio{class: ratioFinite, n: 16 * h, d: u(3 * h)},
			gate: num.U128{Hi: 0x50775d80}, weighted: frac{u(3 * h), u(16 * h)}}},
		{"外协：预算是交期距离、没有产能压力", 2, 0, 24 * h, fxAt(fxMonday, 10), fxAt(fxMonday+2, 0), 38 * h, true, dueFeature{
			budget: 38 * h, slack: 14 * h, pressure: frac{u(24 * h), u(38 * h)}, save: frac{u(24 * h), u(24 * h)},
			sacrifice: frac{0, u(24 * h)}, ratio: critRatio{class: ratioFinite, n: 38 * h, d: u(24 * h)},
			weighted: frac{u(48 * h), u(38 * h)}}},
		{"零工时、预算为正", 4, 0, 0, fxAt(fxMonday, 8), fxAt(fxMonday+5, 0), 4*day + 16*h, true, dueFeature{
			budget: 40 * h, slack: 40 * h, pressure: frac{0, u(40 * h)}, save: frac{1, 1}, sacrifice: frac{0, 1},
			ratio: critRatio{class: ratioMax, d: 1}, weighted: frac{0, u(40 * h)}}},
		{"零工时、预算为 0", 4, 0, 0, fxAt(fxMonday+5, 8), fxAt(fxMonday+6, 0), 16 * h, true, dueFeature{
			pressure: frac{u(day), u(day)}, save: frac{0, 1}, sacrifice: frac{1, 1},
			ratio: critRatio{class: ratioFinite, d: 1}, weighted: frac{u(day), u(day)}}},
		{"零工时、已过交期", 4, 0, 0, fxAt(fxMonday+1, 8), fxAt(fxMonday+1, 0), -8 * h, true, dueFeature{
			budget: -8 * h, slack: -8 * h, pressure: frac{u(32 * h), u(day)}, save: frac{0, 1}, sacrifice: frac{1, 1},
			ratio: critRatio{class: ratioNegInf, d: 1}, weighted: frac{u(32 * h), u(day)}}},
		{"逾期压力封顶 11", 6, 0, h, fxAt(fxMonday+12, 8), fxAt(fxMonday+1, 0), -12 * day, true, dueFeature{
			budget: -12 * day, slack: -12*day - h, pressure: frac{u(11 * day), u(day)}, save: frac{0, 1}, sacrifice: frac{1, 1},
			ratio: critRatio{class: ratioFinite, n: -12 * day, d: u(h)}, weighted: frac{u(11 * day), u(day)}}},
	}
	for _, c := range cases {
		var rc residualCapacity
		if c.known {
			rc = o.residual(&cv, o.pending[c.k], c.start, c.due)
		}
		if got := o.dueFeatureOf(rc, c.k, c.bott, c.rem, c.wall, c.known); got != c.want {
			t.Errorf("%s：\n得到 %+v\n应为 %+v", c.name, got, c.want)
		}
	}
}

// TestSaturatedSpansOperatorCapacity：人员容量 K=2 时，单段固定/范围外占用不构成人员阻塞，两段叠加的饱和区间才构成阻塞并合并相邻满载段。
func TestSaturatedSpansOperatorCapacity(t *testing.T) {
	xs := []span{{10, 40}, {15, 25}, {25, 35}, {50, 60}}
	if got := saturatedSpans(xs, 1); !slices.Equal(got, []span{{10, 40}, {50, 60}}) {
		t.Fatalf("K=1 饱和段应合并为 [10,40) [50,60)，实际 %+v", got)
	}
	if got := saturatedSpans(xs, 2); !slices.Equal(got, []span{{15, 35}}) {
		t.Fatalf("K=2 饱和段应合并为 [15,35)，实际 %+v", got)
	}
	if got := saturatedSpans(xs, 3); len(got) != 0 {
		t.Fatalf("K=3 无 3 层并发应为空，实际 %+v", got)
	}
	if got := saturatedSpans(xs, 0); len(got) != 0 {
		t.Fatalf("K=0 应返回空，实际 %+v", got)
	}
	if got := saturatedSpans(nil, 2); len(got) != 0 {
		t.Fatalf("空输入应为空，实际 %+v", got)
	}
	req := fxCapShop()
	req.CalOperators[1].MaxMachines = 2
	// 人员 1 在 fxCapShop 中有 1 段范围外占用（周一 13:00-14:00），K=2 时不饱和、blocks 应为空；再追加 1 段范围外占用（周一 13:30-14:00）则仅 [13:30,14:00) 饱和。
	card1 := fxCard(t, &req)
	o1 := newOps(&card1, fxConfigured(&card1))
	cv1 := o1.newCapacityView()
	if op1 := model.ResourceID(req.MachineCount + 1); len(cv1.blocks[op1]) != 0 {
		t.Fatalf("K=2 单段范围外占用不应阻塞人员 1：%+v", cv1.blocks[op1])
	}
	req.SolveOutside = append(req.SolveOutside, wire.SolveOutsideRow{
		OpID: 9999, MachineIdx: 0, OperatorIdx: 1, StartUs: fxAt(fxMonday, 13) + fxHour/2, EndUs: fxAt(fxMonday, 14),
	})
	card2 := fxCard(t, &req)
	o2 := newOps(&card2, fxConfigured(&card2))
	cv2 := o2.newCapacityView()
	want := []span{{lo: fxAt(fxMonday, 13) + fxHour/2, hi: fxAt(fxMonday, 14)}}
	if op1 := model.ResourceID(req.MachineCount + 1); !slices.Equal(cv2.blocks[op1], want) {
		t.Fatalf("K=2 双段并发饱和段不符：got=%+v want=%+v", cv2.blocks[op1], want)
	}
}
