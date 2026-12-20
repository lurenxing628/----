package search

import (
	"reflect"
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// TestCutIndicesGolden 是 B 卡切点下标的可读黄金表：不超过 16 个规格全取；超过时等距取 16 个，两端（全保留、全释放）总在。
func TestCutIndicesGolden(t *testing.T) {
	cases := []struct {
		count int
		want  []int
	}{
		{2, []int{0, 1}},
		{5, []int{0, 1, 2, 3, 4}},
		{16, []int{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}},
		{17, []int{0, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15, 16}},
		{23, []int{0, 1, 3, 4, 6, 7, 9, 10, 12, 13, 15, 16, 18, 19, 21, 22}},
		{101, []int{0, 7, 13, 20, 27, 33, 40, 47, 53, 60, 67, 73, 80, 87, 93, 100}},
	}
	for _, c := range cases {
		if got := cutIndices(c.count, maxCutpoints); !slices.Equal(got, c.want) {
			t.Errorf("cutIndices(%d) = %v，期望 %v", c.count, got, c.want)
		}
	}
	// limit < maxCutpoints（含 limit=1 与 0 边界）：单名额取最晚切点 0，多名额覆盖首尾两端并严格递增。
	for _, c := range []struct {
		count, limit int
		want         []int
	}{
		{0, 5, []int{}},
		{5, 0, []int{}},
		{10, 1, []int{0}},
		{10, 2, []int{0, 9}},
		{10, 3, []int{0, 5, 9}},
		{15, 5, []int{0, 4, 7, 11, 14}},
	} {
		if got := cutIndices(c.count, c.limit); !slices.Equal(got, c.want) {
			t.Errorf("cutIndices(%d, %d) = %v，期望 %v", c.count, c.limit, got, c.want)
		}
	}
}

// TestCutIndicesRoundHalfFree 核切点下标与 round(i·last/15) 逐个相同：以 (2·i·last+15)/30（四舍五入的整数式）作独立对照，并核两
// 端、严格递增与个数。
func TestCutIndicesRoundHalfFree(t *testing.T) {
	for count := 2; count <= 400; count++ {
		got := cutIndices(count, maxCutpoints)
		last := count - 1
		var want []int
		for i := range maxCutpoints {
			k := (2*i*last + maxCutpoints - 1) / (2 * (maxCutpoints - 1))
			if len(want) == 0 || want[len(want)-1] != k {
				want = append(want, k)
			}
		}
		if !slices.Equal(got, want) {
			t.Fatalf("count=%d：%v，对照 %v", count, got, want)
		}
		if len(got) != min(count, maxCutpoints) || got[0] != 0 || got[len(got)-1] != last {
			t.Fatalf("count=%d：%v 个数或两端不对", count, got)
		}
		for i := 1; i < len(got); i++ {
			if got[i] <= got[i-1] {
				t.Fatalf("count=%d：%v 不严格递增", count, got)
			}
		}
	}
}

// TestCutStatusTable 是 B 卡切点结论的判定表：列出全部可达组合（松弛只发生在非复用的 B 卡上）。
func TestCutStatusTable(t *testing.T) {
	type in struct{ available, reused, rush, unmet, relaxed bool }
	cases := []struct {
		in   in
		want wire.SolveCutStatus
	}{
		{in{}, wire.SolveCutUnavailable},
		{in{rush: true}, wire.SolveCutUnavailable},
		{in{available: true, reused: true}, wire.SolveCutNoRushReusedInsertOnly},
		{in{available: true, reused: true, rush: true}, wire.SolveCutReusedInsertOnly},
		{in{available: true, reused: true, rush: true, unmet: true}, wire.SolveCutAllReleasedUnmet},
		{in{available: true}, wire.SolveCutNoRushRecomputed},
		{in{available: true, relaxed: true}, wire.SolveCutNoRushRecomputed},
		{in{available: true, rush: true}, wire.SolveCutLatestFeasible},
		{in{available: true, rush: true, relaxed: true}, wire.SolveCutRelaxedFeasible},
		{in{available: true, rush: true, unmet: true}, wire.SolveCutAllReleasedUnmet},
		{in{available: true, rush: true, unmet: true, relaxed: true}, wire.SolveCutAllReleasedUnmet},
	}
	for _, c := range cases {
		if got := cutStatus(c.in.available, c.in.reused, c.in.rush, c.in.unmet, c.in.relaxed); got != c.want {
			t.Errorf("%+v：cutStatus = %d，期望 %d", c.in, got, c.want)
		}
	}
}

// TestBKeyOrder 核挑 B 卡的键：按期急单越多越好，其后依次比无从判定数、已知拖期、挪动数、完工后移；全等时不算更小（平局取先试算
// 者）。
func TestBKeyOrder(t *testing.T) {
	base := bKey{onTime: 2, unknown: 1, tardinessUs: 100, moved: 3, shiftUs: 50}
	better := []bKey{
		{onTime: 3, unknown: 9, tardinessUs: 999, moved: 9, shiftUs: 999},
		{onTime: 2, unknown: 0, tardinessUs: 999, moved: 9, shiftUs: 999},
		{onTime: 2, unknown: 1, tardinessUs: 99, moved: 9, shiftUs: 999},
		{onTime: 2, unknown: 1, tardinessUs: 100, moved: 2, shiftUs: 999},
		{onTime: 2, unknown: 1, tardinessUs: 100, moved: 3, shiftUs: 49},
	}
	for _, k := range better {
		if !k.less(base) || base.less(k) {
			t.Errorf("%+v 应严格优于 %+v", k, base)
		}
	}
	if base.less(base) {
		t.Error("相等的键不应更小")
	}
}

// chassisCaseRequest 是 chassisCases 里名为 name 的样例请求。
func chassisCaseRequest(t *testing.T, name string) wire.SolveRequest {
	t.Helper()
	for _, c := range chassisCases() {
		if c.name == name {
			return c.req
		}
	}
	t.Fatalf("没有有底盘样例 %s", name)
	return wire.SolveRequest{}
}

// strategyCardsOf 准入样例 name 并出三张策略卡。
func strategyCardsOf(t *testing.T, name string) ([]cardOut, uint32, bool) {
	t.Helper()
	s, _ := chassisSolver(t, chassisCaseRequest(t, name))
	cards, _, _, selected, has, _ := s.strategyCards()
	return cards, selected, has
}

// TestRecommendFirstValidOfBC 核推荐卡：B 卡有效时推荐 B；B 被拒而 C 有效时推荐 C；三张都被拒时没有推荐。A 卡有效时 B 卡总有效
// （复用 A 或在含 A 的试算里取最优），所以不必再看 A。
func TestRecommendFirstValidOfBC(t *testing.T) {
	valid, rejected := wire.SolvePubValid, wire.SolvePubRejected
	cases := []struct {
		name   string
		status [3]wire.SolvePubStatus
		idx    uint32
		has    bool
	}{
		{"无急单复用", [3]wire.SolvePubStatus{valid, valid, valid}, 1, true},
		{"底盘不可行", [3]wire.SolvePubStatus{rejected, valid, valid}, 1, true},
		{"前道悬空", [3]wire.SolvePubStatus{rejected, rejected, valid}, 2, true},
		{"全拒", [3]wire.SolvePubStatus{rejected, rejected, rejected}, 0, false},
	}
	for _, c := range cases {
		cards, idx, has := strategyCardsOf(t, c.name)
		var status [3]wire.SolvePubStatus
		for k := range cards {
			status[k] = cards[k].status
		}
		if len(cards) != 3 || status != c.status {
			t.Fatalf("%s：卡的发布状态 %v，样例应是 %v", c.name, status, c.status)
		}
		if idx != c.idx || has != c.has {
			t.Errorf("%s：推荐 (%d, %t)，期望 (%d, %t)", c.name, idx, has, c.idx, c.has)
		}
	}
}

// sameArrangement 是两张出卡的安排、出处、保留集、预隔离与资源事实都相同。
func sameArrangement(a, b *cardOut) bool {
	return reflect.DeepEqual(a.found, b.found) && slices.Equal(a.fills, b.fills) && slices.Equal(a.preExcl, b.preExcl) &&
		a.facts == b.facts
}

// TestReuseKeepsArrangement 核复用卡：复用卡沿用来源卡的安排、出处、保留集、预隔离与（非零的）资源事实；B 卡专属的切点结论、松弛
// 与未达标急单不随复用转移（C 复用松弛后的 B、C 复用带未达标急单的 B），B 复用 A 时切点结论是 B 自己的。
func TestReuseKeepsArrangement(t *testing.T) {
	cases := []struct {
		name     string
		src, dst int
		dstCut   wire.SolveCutStatus
	}{
		{"松弛", 1, 2, wire.SolveCutNone},
		{"急单全不达标", 1, 2, wire.SolveCutNone},
		{"无急单复用", 0, 1, wire.SolveCutNoRushReusedInsertOnly},
	}
	roles := [3]wire.SolveCardRole{wire.SolveCardInsertOnly, wire.SolveCardRushMinimalShift, wire.SolveCardGlobalReoptimize}
	for _, c := range cases {
		cards, _, _ := strategyCardsOf(t, c.name)
		src, dst := &cards[c.src], &cards[c.dst]
		if src.status != wire.SolvePubValid || src.facts == (model.ResourceFacts{}) {
			t.Fatalf("%s：来源卡 %+v 应有效且有资源事实", c.name, *src)
		}
		if !dst.reused || dst.reusedFrom != roles[c.src] || dst.role != roles[c.dst] || dst.status != wire.SolvePubValid {
			t.Fatalf("%s：卡 %d 复用身份 %+v", c.name, c.dst, *dst)
		}
		if !sameArrangement(src, dst) {
			t.Errorf("%s：复用卡 %+v 没沿用来源卡 %+v", c.name, *dst, *src)
		}
		if dst.cut != c.dstCut || dst.relaxed || dst.rush != nil {
			t.Errorf("%s：复用卡的切点结论 %d、松弛 %t、未达标急单 %v", c.name, dst.cut, dst.relaxed, dst.rush)
		}
	}
	relaxed, _, _ := strategyCardsOf(t, "松弛")
	unmet, _, _ := strategyCardsOf(t, "急单全不达标")
	if !relaxed[1].relaxed || len(unmet[1].rush) == 0 {
		t.Fatalf("样例应让 B 卡松弛（%t）、带未达标急单（%v）", relaxed[1].relaxed, unmet[1].rush)
	}
}

// TestSetHelpers 核升序集合的包含与保留集查重。
func TestSetHelpers(t *testing.T) {
	if !isSubset(nil, []uint32{1}) || !isSubset([]uint32{2, 5}, []uint32{1, 2, 5, 9}) || isSubset([]uint32{2, 6}, []uint32{1, 2, 5, 9}) {
		t.Error("isSubset 判定不对")
	}
	seen := [][]uint32{{1, 2}, nil}
	if !containsSet(seen, []uint32{1, 2}) || !containsSet(seen, []uint32{}) || containsSet(seen, []uint32{1}) {
		t.Error("containsSet 判定不对")
	}
}

// TestCReplacesB 核独立 C 卡替换最终 B 卡，两卡都是真实解码（样例车间见 shops_test.go）：两卡同层时 C 的主目标评分须严格更优；C
// 层更高时完整即替换，不完整须保住 B 的全部按期急单；B 层更高或层内不可比时不替换。
func TestCReplacesB(t *testing.T) {
	s, r := chassisSolver(t, partialShop())
	four := decodeOrder(&s, &r, 2, 0, 3, 1, 4)
	mustScope(t, four, false, []uint32{0, 1, 4, 5}, []uint32{0, 2, 3})
	five := decodeOrder(&s, &r, 4, 1, 0, 3, 2)
	mustScope(t, five, false, []uint32{0, 1, 2, 3, 6}, []uint32{0, 1, 4})
	slow := decodeOrder(&s, &r, 4, 2, 1, 3, 0)
	mustScope(t, slow, false, []uint32{1, 2, 3, 4, 6}, []uint32{1, 2, 4})
	fast := decodeOrder(&s, &r, 2, 1, 4, 3, 0)
	fastAgain := decodeOrder(&s, &r, 4, 1, 2, 3, 0)
	for _, dc := range []decodedCard{fast, fastAgain} {
		mustScope(t, dc, false, slow.found.a.out.Scope.ScheduledOps, slow.found.a.out.Scope.CompleteBatches)
	}
	sc, rc := chassisSolver(t, completableShop())
	part := decodeOrder(&sc, &rc, 3, 2, 4, 1, 0)
	whole := decodeOrder(&sc, &rc, 2, 1, 0, 4, 3)
	if part.found.a.out.Scope.IsComplete || !whole.found.a.out.Scope.IsComplete {
		t.Fatal("completableShop 的两个次序应一个排不完、一个排完")
	}
	su, ru := chassisSolver(t, unknownShop())
	unknownFour := decodeOrder(&su, &ru, 2, 0, 3, 1, 4)
	unknownFive := decodeOrder(&su, &ru, 4, 2, 1, 3, 0)
	if unknownFive.found.a.out.Scope.ComponentsKnown {
		t.Fatal("unknownShop 的解码应分量未知")
	}
	cases := []struct {
		name string
		r    *chassisRun
		b, c decodedCard
		want bool
	}{
		{"同层 C 更优", &r, slow, fast, true},
		{"同层同分", &r, fast, fastAgain, false},
		{"同层 C 更差", &r, fast, slow, false},
		{"C 覆盖更多且保住 B 的按期急单", &r, four, five, true},
		{"C 覆盖更多但丢了 B 的按期急单", &r, four, slow, false},
		{"B 覆盖更多", &r, five, four, false},
		{"同层评分范围不同", &r, five, slow, false},
		{"C 完整、B 不完整", &rc, part, whole, true},
		{"C 层分量未知", &ru, unknownFour, unknownFive, false},
	}
	for _, c := range cases {
		bOnTime := c.r.assess(c.b).st.onTime
		if got := c.r.cReplacesB(&c.b.found, &c.c.found, bOnTime); got != c.want {
			t.Errorf("%s：cReplacesB = %t（B 的按期急单 %v）", c.name, got, bOnTime)
		}
	}
}

// TestDirectionWinners 核方向赢家，卡都是真实解码出的出卡（主目标最少超期，方向超期/拖期/换型）：只看有效卡的最高覆盖层（完整优
// 先，其次已排工序数、完整批次数），每个方向取本方向评分最小者、平局取卡序在前，与推荐卡无关；层内已排工序集合不止一种、或本帧分
// 量未知（优先报）时各方向都没有赢家并带原因；没有有效卡时各方向都没有赢家，原因是没有可比的评分分量。
func TestDirectionWinners(t *testing.T) {
	roles := [3]wire.SolveCardRole{wire.SolveCardInsertOnly, wire.SolveCardRushMinimalShift, wire.SolveCardGlobalReoptimize}
	out := func(r *chassisRun, dcs ...decodedCard) []cardOut {
		cards := make([]cardOut, len(dcs))
		for k, dc := range dcs {
			cards[k] = r.run(roles[k], dc).out
		}
		return cards
	}
	st, rt := chassisSolver(t, tradeoffShop())
	byOverdue := decodeOrder(&st, &rt, 2, 1, 0, 3)
	byTardiness := decodeOrder(&st, &rt, 3, 2, 1, 0)
	byChangeover := decodeOrder(&st, &rt, 1, 0, 3, 2)
	tie := out(&rt, byOverdue, byOverdue)
	unavailable := st.unavailable(wire.SolveCardInsertOnly, wire.SolveSortPriority, wire.SolveStageInsertOnly)
	tie = []cardOut{unavailable, tie[1], reuse(tie[1], wire.SolveCardGlobalReoptimize, wire.SolveCardRushMinimalShift)}

	sp, rp := chassisSolver(t, partialShop())
	five := decodeOrder(&sp, &rp, 4, 1, 0, 3, 2)
	other := decodeOrder(&sp, &rp, 4, 2, 1, 3, 0)
	fast := decodeOrder(&sp, &rp, 2, 1, 4, 3, 0)
	third := decodeOrder(&sp, &rp, 4, 2, 3, 1, 0)
	six := decodeOrder(&sp, &rp, 4, 3, 1, 2, 0)
	mustScope(t, six, false, []uint32{1, 2, 3, 4, 5, 6}, []uint32{1, 2, 3, 4})
	fourThree := decodeOrder(&sp, &rp, 2, 0, 3, 1, 4)
	mustScope(t, fourThree, false, []uint32{0, 1, 4, 5}, []uint32{0, 2, 3})
	fourFour := decodeOrder(&sp, &rp, 4, 2, 0, 3, 1)
	mustScope(t, fourFour, false, []uint32{0, 4, 5, 6}, []uint32{0, 2, 3, 4})

	sc, rc := chassisSolver(t, completableShop())
	part := decodeOrder(&sc, &rc, 3, 2, 4, 1, 0)
	whole := decodeOrder(&sc, &rc, 2, 1, 0, 4, 3)
	if part.found.a.out.Scope.IsComplete || !whole.found.a.out.Scope.IsComplete {
		t.Fatal("completableShop 的两个次序应一个排不完、一个排完")
	}

	sz, rz := chassisSolver(t, rejectingShop())
	rejected := decodeOrder(&sz, &rz, 3, 2, 5, 4, 1, 0)
	mustScope(t, rejected, true, []uint32{1, 2, 3, 4, 5, 6, 7}, []uint32{1, 2, 3, 4, 5})
	rejectedToo := decodeOrder(&sz, &rz, 5, 4, 3, 2, 1, 0)
	worse := decodeOrder(&sz, &rz, 4, 3, 2, 1, 0, 5)
	better := decodeOrder(&sz, &rz, 2, 1, 0, 4, 5, 3)
	for _, dc := range []decodedCard{worse, better} {
		mustScope(t, dc, false, []uint32{0, 1, 2, 3, 4, 5}, []uint32{0, 1, 2, 3, 4})
	}

	su, ru := chassisSolver(t, unknownShop())
	unknownFive := decodeOrder(&su, &ru, 4, 1, 0, 3, 2)
	unknownOther := decodeOrder(&su, &ru, 4, 2, 1, 3, 0)

	chosen := func(cards ...uint32) [dirCount]winner {
		var w [dirCount]winner
		for d, k := range cards {
			w[d] = winner{has: true, card: k, reason: wire.SolveWinnerChosen}
		}
		return w
	}
	none := func(reason wire.SolveWinnerReason) [dirCount]winner {
		return [dirCount]winner{{reason: reason}, {reason: reason}, {reason: reason}}
	}
	cases := []struct {
		name  string
		cards []cardOut
		want  [dirCount]winner
	}{
		{"三个方向各有赢家", out(&rt, byTardiness, byChangeover, byOverdue), chosen(2, 0, 1)},
		{"平局取卡序在前（C 复用 B）", tie, chosen(1, 1, 1)},
		{"被拒卡覆盖更大也不参评", out(&rz, rejected, worse, better), chosen(2, 2, 2)},
		{"只看最高覆盖层", out(&rp, fast, six, third), chosen(1, 1, 1)},
		{"工序数相同比完整批次数", out(&rp, fourThree, fourFour), chosen(1, 1, 1)},
		{"完整胜过不完整", out(&rc, part, whole), chosen(1, 1, 1)},
		{"层内评分范围不同", append(out(&rp, five, other), unavailable), none(wire.SolveWinnerPartialScopesIncomparable)},
		{"层内分量未知", append(out(&ru, unknownFive, unknownOther), unavailable), none(wire.SolveWinnerScoreComponentsUnavailable)},
		{"没有有效卡", append(out(&rz, rejected, rejectedToo), unavailable), none(wire.SolveWinnerScoreComponentsUnavailable)},
	}
	for _, c := range cases {
		if got := directionWinners(c.cards); got != c.want {
			t.Errorf("%s：directionWinners = %+v，期望 %+v", c.name, got, c.want)
		}
	}
}

// TestGainsPairs 核松弛带来的新候选配对，在真实卡上清掉一道工序的预设再证：预设设备而同工种另有设备时多出设备；只预设人员时同一设
// 备上多出别的授权人员也算；工种只有预设的那台设备、设备上的人员本就都是候选时没有新增。
func TestGainsPairs(t *testing.T) {
	req := chassisRequest([]chassisBatch{{wire.SolvePriorityNormal, 3, false, []chassisOp{{0, 1}, {1, 1}, {1, 1}}}})
	withResources(&req, [][]uint32{{0, 1}, {0}}, 2, [][2]uint32{{0, 0}, {0, 1}, {1, 1}})
	ops := req.SolveOps
	ops[0].HasMachine, ops[0].MachineIdx = true, 0   // 工种 0：机台 0、1 都做
	ops[1].HasOperator, ops[1].OperatorIdx = true, 0 // 工种 1：只有机台 0，人员 0、1 都授权
	ops[2].HasMachine, ops[2].MachineIdx = true, 0   // 工种 1：只有机台 0
	_, r := chassisSolver(t, req)
	for _, c := range []struct {
		op   uint32
		want bool
	}{{0, true}, {1, true}, {2, false}} {
		k := r.relax(0, []uint32{c.op})
		if got := gainsPairs(&r.cards[0], &r.cards[k], []uint32{c.op}); got != c.want {
			t.Errorf("工序 %d：gainsPairs = %t", c.op, got)
		}
	}
}

// 全局释放两道与只释放一道都能救回急单。把老批次 1 的交期提前后，窄释放会挤掉这批。
func TestNarrowBProtectsOldBatch(t *testing.T) {
	for _, c := range []struct {
		due  int32
		want int
	}{{3, 1}, {0, 2}} {
		req := chassisCaseRequest(t, "切点保留早开工候选")
		req.SolveBatches[1].DueDay = day0 + c.due
		s, r := chassisSolver(t, req)
		dec := s.configured(wire.SolveSortPriority)
		cut := func(kept ...uint32) trial {
			dc := s.decodeOn(&r, r.derive(&s.frame, kept), dec, wire.SolveStageCutpoints)
			if dc.found.a.rejected {
				t.Fatal("对照切点被拒")
			}
			return r.assess(dc)
		}
		base, narrow := cut(0), cut(0, 2)
		if len(base.st.unmet)+len(narrow.st.unmet) != 0 || s.bKeyOf(&r, &base).moved != 2 || s.bKeyOf(&r, &narrow).moved != 1 ||
			r.del.verdict(&base.t, 1).overdue || r.del.verdict(&narrow.t, 1).overdue != (c.due == 0) {
			t.Fatal("全局与定向切点的救急、挪动或老单交付不符合对照条件")
		}
		fills := s.frame.InsertOnlyFills()
		b, st := s.cardB(&r, s.cardA(&r, fills, false), fills, nil)
		moved, _ := s.disruption(&r.cards[b.dc.card], b.dc.found.a.out.Results)
		if !b.ok || len(st.unmet) != 0 || b.dc.found.a.out.Metrics.OverdueCount != 0 || moved != c.want {
			t.Errorf("交期 +%d 天，B 卡挪动 %d，未达 %v，指标 %+v", c.due, moved, st.unmet, b.dc.found.a.out.Metrics)
		}
	}
}

// 特急批保留在机台 1 时，释放 10:00 起的底盘即可救回急单。全释放会让特急批抢占急单唯一机台 0。
func TestNonMonotoneCut(t *testing.T) {
	req := chassisRequest([]chassisBatch{
		{wire.SolvePriorityCritical, 0, true, []chassisOp{{0, 4}}},
		{wire.SolvePriorityNormal, 3, true, []chassisOp{{0, 4}}},
		{wire.SolvePriorityUrgent, 0, false, []chassisOp{{0, 7}}},
		{wire.SolvePriorityNormal, 3, false, opsOf(1)},
	}, chassisFill(0, 1, 1, 8, 12), chassisFill(1, 0, 0, 10, 14))
	withResources(&req, [][]uint32{{0}, {0}}, 2, [][2]uint32{{0, 0}, {1, 1}})
	req.DispatchMode = wire.SolveDispatchBatchOrder
	req.SolveOps[2].HasMachine = true
	req.SolveOps[3].HasMachine, req.SolveOps[3].MachineIdx = true, 1
	s, r := chassisSolver(t, req)
	fills := s.frame.InsertOnlyFills()
	a := s.cardA(&r, fills, false)
	all := s.decodeOn(&r, 0, s.configured(wire.SolveSortPriority), wire.SolveStageCutpoints)
	if !a.ok || all.found.a.rejected || len(r.assess(a.dc).st.unmet) != 1 || len(r.assess(all).st.unmet) != 1 {
		t.Fatalf("全保留、全释放两端都应有一批急单未达，得到 %v / %v", r.assess(a.dc).st.unmet, r.assess(all).st.unmet)
	}
	b, st := s.cardB(&r, a, fills, nil)
	if !b.ok || len(st.unmet) != 0 || !slices.Equal(b.out.fills, []uint32{0}) {
		t.Fatalf("应命中中间切点，保留 %v，未达 %v", b.out.fills, st.unmet)
	}
}

// 急单在机台 0 加工、机台 1 只报一个点。N0 应保留机台 1 的老单。
func TestNarrowBPointDoesNotCompete(t *testing.T) {
	req := chassisRequest([]chassisBatch{
		{wire.SolvePriorityNormal, 3, true, []chassisOp{{0, 4}}},
		{wire.SolvePriorityNormal, 3, true, []chassisOp{{0, 4}}},
		{wire.SolvePriorityCritical, 0, false, []chassisOp{{0, 7}, {0, 0}}},
	}, chassisFill(0, 0, 0, 10, 14), chassisFill(1, 1, 1, 10, 14))
	withResources(&req, [][]uint32{{0}, {0}}, 2, [][2]uint32{{0, 0}, {1, 1}})
	point := &req.SolveOps[3]
	point.PointEligible, point.HasMachine, point.MachineIdx = true, true, 1
	s, r := chassisSolver(t, req)
	fills := s.frame.InsertOnlyFills()
	a := s.cardA(&r, fills, false)
	rows := a.dc.found.a.out.Results
	if !a.ok || len(rows) != 2 || rows[1].StartUs != rows[1].EndUs || len(r.assess(a.dc).st.unmet) != 1 {
		t.Fatalf("A 卡应排出点事件且急单逾期，实际 %v", rows)
	}
	b, st := s.cardB(&r, a, fills, nil)
	if !b.ok || len(st.unmet) != 0 || !slices.Equal(b.out.fills, []uint32{1}) {
		t.Fatalf("B 卡应只释放机台 0 的老单，保留 %v，未达 %v", b.out.fills, st.unmet)
	}
}

// N0 消耗剩余名额的一半后，N1 按剩余空位 maxCutpoints-len(seen) 等距采样，能命中早半区（全释放）切点并保留非争用机台老单胜出。
func TestNarrowBN1EarlyHalfCutWins(t *testing.T) {
	normal, urgent, critical := wire.SolvePriorityNormal, wire.SolvePriorityUrgent, wire.SolvePriorityCritical
	var batches []chassisBatch
	var fills []wire.SolveFillRow
	addFill := func(work uint32, due int32, m, o uint32, day, startH, durH int64) uint32 {
		op := uint32(len(batches))
		batches = append(batches, chassisBatch{normal, due, true, []chassisOp{{work, durH}}})
		fills = append(fills, wire.SolveFillRow{
			OpIdx: op, StartUs: dayBase + day*dayUs + startH*hourUs, EndUs: dayBase + day*dayUs + (startH+durH)*hourUs,
			HasMachine: true, MachineIdx: m, HasOperator: true, OperatorIdx: o,
		})
		return uint32(len(fills) - 1)
	}
	// day0=2026-09-09（周三），工作日为 0,1,2,5,6,7,8,9,12...
	// 机台 2（工种 1）：30 条早于 day 6 的底盘（撑开全局 starts，使全局扫描在初期即跨过 day 6 08:00）。
	for _, d := range []int64{0, 1, 2, 5} {
		for h := int64(8); h < 17 && len(fills) < 30; h++ {
			addFill(1, 18, 2, 2, d, h, 1)
		}
	}
	// 机台 1（工种 0）：day 6 08:00..17:00（9h），N1 最末早半区切点释放它即可救回急单 R2。
	addFill(0, 18, 1, 1, 6, 8, 9)
	// 机台 0（工种 0）：day 7..8 共 14 条 1h 底盘，A 卡急单 R2 落机台 0 使其成为 N0 资源池。
	for h := int64(8); h < 17; h++ {
		addFill(0, 18, 0, 0, 7, h, 1)
	}
	for h := int64(8); h < 13; h++ {
		addFill(0, 18, 0, 0, 8, h, 1)
	}
	// 机台 2（工种 1）：day 9 14:00..15:00，非 R2 争用资源，N1 切点应原样保留它。
	lateM2Fill := addFill(1, 18, 2, 2, 9, 14, 1)

	// 机台 0 硬底占满 day 0,1,2,5,6（无法在 day 6 内救回 R2）；机台 1 硬底占满 day 0,1,2,5 及 7,8,9（令 A 卡把 R2 派到机台 0）。
	type seedSpec struct {
		m, o uint32
		day  int64
	}
	var seedSpecs []seedSpec
	for _, d := range []int64{0, 1, 2, 5, 6} {
		seedSpecs = append(seedSpecs, seedSpec{0, 0, d})
	}
	for _, d := range []int64{0, 1, 2, 5, 7, 8, 9} {
		seedSpecs = append(seedSpecs, seedSpec{1, 1, d})
	}
	seedStartOp := uint32(len(batches))
	for range seedSpecs {
		batches = append(batches, chassisBatch{normal, 18, false, []chassisOp{{0, 9}}})
	}
	// R1：工种 1 急单，A 卡于 day 5 11:00 按期完成（只在全局争用资源中带入机台 2，不进 target）。
	r1Op := uint32(len(batches))
	batches = append(batches, chassisBatch{urgent, 5, false, []chassisOp{{1, 1}}})
	// R2：工种 0 急单（9h，交期 day 6），A 卡落机台 0 day 8 逾期，释放机台 1 day 6 底盘即可按期。
	r2Op := uint32(len(batches))
	batches = append(batches, chassisBatch{critical, 6, false, []chassisOp{{0, 9}}})
	// 竞争新单：工种 1 普通批（交期 day 9，放行 day 9 14:00），全局释放 lateM2Fill 时抢占其原槽位产生挪动。
	pushOp := uint32(len(batches))
	batches = append(batches, chassisBatch{normal, 9, false, []chassisOp{{1, 1}}})

	req := chassisRequest(batches, fills...)
	withResources(&req, [][]uint32{{0}, {0}, {1}}, 3, [][2]uint32{{0, 0}, {1, 1}, {2, 2}})
	for i, sp := range seedSpecs {
		op := seedStartOp + uint32(i)
		req.SolveOps[op].Role = wire.SolveOpHardSeed
		req.SolveSeeds = append(req.SolveSeeds, wire.SolveSeedRow{
			OpIdx: op, Kind: wire.SolveSeedPinned, HasMachine: true, MachineIdx: sp.m, HasOperator: true, OperatorIdx: sp.o,
			StartUs: dayBase + sp.day*dayUs + 8*hourUs, EndUs: dayBase + sp.day*dayUs + 17*hourUs,
		})
	}
	req.SolveOps[r1Op].HasExecRelease, req.SolveOps[r1Op].ExecReleaseUs = true, dayBase+5*dayUs+11*hourUs
	req.SolveOps[pushOp].HasExecRelease, req.SolveOps[pushOp].ExecReleaseUs = true, dayBase+9*dayUs+14*hourUs

	s, r := chassisSolver(t, req)
	allFills := s.frame.InsertOnlyFills()
	a := s.cardA(&r, allFills, false)
	aTrial := r.assess(a.dc)
	if !a.ok || len(aTrial.st.unmet) != 1 || aTrial.st.unmet[0].BatchIdx != r2Op {
		t.Fatalf("夹具期望 A 卡仅急单 R2(%d) 未达，实际 ok=%v unmet=%v", r2Op, a.ok, aTrial.st.unmet)
	}
	b, st := s.cardB(&r, a, allFills, nil)
	if !b.ok || len(st.unmet) != 0 {
		t.Fatalf("B 卡应救回全部急单，实际 ok=%v unmet=%v", b.ok, st.unmet)
	}
	if !slices.Contains(b.out.fills, lateM2Fill) {
		t.Fatalf("N1 早半区切点应保留非争用机台 2 底盘 %d，实际保留集 %v", lateM2Fill, b.out.fills)
	}
}

// A 卡按 FIFO 排序让普通新批排在急单前导致急单逾期；B 卡在首切点 k=0 切到优先级排序即全保留底盘并救回急单，
// 零挪动直接短路，不再继续 narrowCuts 试算。
func TestSearchBZeroMovedShortCircuit(t *testing.T) {
	req := chassisRequest([]chassisBatch{
		{wire.SolvePriorityNormal, 3, true, []chassisOp{{0, 2}}},
		{wire.SolvePriorityNormal, 3, false, []chassisOp{{0, 6}}},
		{wire.SolvePriorityCritical, 0, false, []chassisOp{{0, 6}}},
	}, chassisFill(0, 0, 0, 8, 10))
	withResources(&req, [][]uint32{{0}}, 1, [][2]uint32{{0, 0}})
	req.DispatchMode = wire.SolveDispatchBatchOrder
	req.SortStrategy = wire.SolveSortFifo

	s, r := chassisSolver(t, req)
	fills := s.frame.InsertOnlyFills()
	a := s.cardA(&r, fills, false)
	aTrial := r.assess(a.dc)
	if !a.ok || len(aTrial.st.unmet) != 1 || aTrial.st.unmet[0].BatchIdx != 2 {
		t.Fatalf("夹具期望 A 卡仅急单批 2 未达，实际 ok=%v unmet=%v", a.ok, aTrial.st.unmet)
	}
	b, st := s.cardB(&r, a, fills, nil)
	if !b.ok || len(st.unmet) != 0 || !slices.Equal(b.out.fills, fills) {
		t.Fatalf("B 卡应全保留底盘并救回急单，实际 ok=%v fills=%v unmet=%v", b.ok, b.out.fills, st.unmet)
	}
	var cutDecodes uint32
	for _, row := range s.led.dirs[0].stages {
		if row.Stage == wire.SolveStageCutpoints {
			cutDecodes = row.Decodes
		}
	}
	if cutDecodes != 1 {
		t.Fatalf("零挪动首切点命中后应短路，期望切点阶段解码 1 次，实际 %d 次", cutDecodes)
	}
}
