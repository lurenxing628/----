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
		if got := cutIndices(c.count); !slices.Equal(got, c.want) {
			t.Errorf("cutIndices(%d) = %v，期望 %v", c.count, got, c.want)
		}
	}
}

// TestCutIndicesRoundHalfFree 核切点下标与 round(i·last/15) 逐个相同：以 (2·i·last+15)/30（四舍五入的整数式）作独立对照，并核两
// 端、严格递增与个数。
func TestCutIndicesRoundHalfFree(t *testing.T) {
	for count := 2; count <= 400; count++ {
		got := cutIndices(count)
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
