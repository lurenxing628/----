package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// TestStagesFollowGraphMode：没有工艺图就绪派工图的卡没有 GraphReady 阶段；分件卡与启用图搜索的卡有。阶段码与过程表一致，绝不含已退役的 VNS。
func TestStagesFollowGraphMode(t *testing.T) {
	plain := []wire.SolveStage{wire.SolveStageProfiles, wire.SolveStageRepair, wire.SolveStageIteratedGreedy}
	graph := []wire.SolveStage{wire.SolveStageProfiles, wire.SolveStageGraphReady, wire.SolveStageRepair, wire.SolveStageIteratedGreedy}
	for _, c := range []struct {
		name string
		req  wire.SolveRequest
		want []wire.SolveStage
	}{{"流水车间", fxFlowShop(), plain}, {"分件车间", fxPieceShop(), graph}, {"启用图搜索", fxCapShop(), graph}} {
		card := fxCard(t, &c.req)
		o := newOps(&card, fxConfigured(&card))
		var got []wire.SolveStage
		for _, st := range o.stages() {
			got = append(got, st.solveStage())
		}
		if !slices.Equal(got, c.want) {
			t.Errorf("%s的阶段 %v，应为 %v", c.name, got, c.want)
		}
	}
}

// TestProfilesShareOneCursor：多起点规格与方向无关，三个方向轮流取页共用一个游标，逐条推进：页里撞去重表的规格计复用、不占槽，
// 后面未见的规格照样补满本页；各页连起来恰是规格表去掉已见的那些，取完为空。
func TestProfilesShareOneCursor(t *testing.T) {
	req := fxFlowShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	if len(o.starts) < 12 || !sameDecision(o.starts[0], base) {
		t.Fatalf("流水车间应有十多条规格、首条是构造决策：%d 条", len(o.starts))
	}
	seen := fxSeen(&card, base, o.starts[3], o.starts[4], o.starts[5])
	var reused uint32
	cur := fxAttempt(&card, base, 1)
	var got []decode.Decision
	dirs := []wire.SolveObjective{wire.SolveObjMinOverdue, wire.SolveObjMinTardiness, wire.SolveObjMinChangeover}
	sizes := []int{4, 3, 5}
	for k := 0; ; k++ {
		page := fxPropose(&o, seen, &reused, improveProfiles, dirs[k%3], &cur, uint32(k), sizes[k%3])
		if len(page) == 0 {
			break
		}
		if k == 0 && len(page) != 4 {
			t.Fatalf("首页撞了 4 条已见规格仍应补满 4 条：%d 条", len(page))
		}
		for _, p := range page {
			got = append(got, p.dec)
		}
	}
	want := append(slices.Clone(o.starts[1:3]), o.starts[6:]...)
	if !slices.EqualFunc(got, want, sameDecision) || reused != 4 {
		t.Fatalf("各页连起来 %d 条、复用 %d 次，应为规格表去掉已见的 %d 条、复用 4 次", len(got), reused, len(want))
	}
}

// 线性卡前四档里，拖期方向只比超期方向多一条新决策。
func TestGraphReadyCursorPerDirection(t *testing.T) {
	req := fxCapShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	seen := fxSeen(&card, base)
	var reused uint32
	ov, td := wire.SolveObjMinOverdue, wire.SolveObjMinTardiness
	cur := fxAttempt(&card, base, 1)
	order := decode.BatchSequence(&card, &cur.dec)
	page := func(dir wire.SolveObjective, n int, want ...uint16) {
		t.Helper()
		ps := fxPropose(&o, seen, &reused, improveGraphReady, dir, &cur, 0, n)
		var got []uint16
		for _, p := range ps {
			if !p.hasProfile || !slices.Equal(p.dec.BatchOrder, order) {
				t.Fatalf("GraphReady 候选应带档案、沿用批次次序 %v：%+v", order, p)
			}
			got = append(got, p.profile)
		}
		if !slices.Equal(got, want) {
			t.Fatalf("方向 %d 收到档案 %v，应为 %v", dir, got, want)
		}
	}
	page(ov, 2, 20, 22)
	cur = fxAttempt(&card, base, 7)
	page(ov, 16, 0, 9)
	page(td, 16, 21)
	if reused != 3 {
		t.Fatalf("两个方向共用 22、0、9，应复用三次，实际 %d", reused)
	}
	order = slices.Clone(order)
	slices.Reverse(order)
	base.BatchOrder = order
	cur = fxAttempt(&card, base, 8)
	page(ov, 1, 20)
}

func TestGraphReadyActivePools(t *testing.T) {
	for _, c := range []struct {
		name  string
		req   wire.SolveRequest
		obj   wire.SolveObjective
		sizes [dirCount]int
	}{
		{"线性", fxCapShop(), wire.SolveObjMinOverdue, [dirCount]int{4, 4, 31}},
		{"线性加权", fxCapShop(), wire.SolveObjMinWeightedTardiness, [dirCount]int{4, 4, 31}},
		{"分件", fxPieceShop(), wire.SolveObjMinOverdue, [dirCount]int{29, 29, 31}},
		{"换型", fxCapShop(), wire.SolveObjMinChangeover, [dirCount]int{31, 29, 29}},
	} {
		c.req.Objective = c.obj
		card := fxCard(t, &c.req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, o.base, 1)
		needed := make([]bool, len(profileSpecs))
		for i, dir := range specOf(c.obj).targets {
			var reused uint32
			ps := fxPropose(&o, fxSeen(&card, o.base), &reused, improveGraphReady, dir, &cur, 0, len(profileSpecs))
			if len(ps) == 0 || len(ps)+int(reused) != c.sizes[i] {
				t.Fatalf("%s方向 %d 收 %d 档、复用 %d 次，应合计 %d 档", c.name, dir, len(ps), reused, c.sizes[i])
			}
			for _, id := range poolOf(dir)[:c.sizes[i]] {
				needed[id] = true
			}
		}
		for id, want := range needed {
			if (o.graph.ranks[id] != nil) != want {
				t.Fatalf("%s档案 %d 建秩与方向池不符，期望建秩 %v", c.name, id, want)
			}
		}
	}
}

// TestGraphReadyCursorIgnoresEmptySlots：GraphReady 游标按已解码的批次次序（只排可移动批次）绑定当前解。只差空批位置的混合卡上，
// 当前解从优先级策略换成交期策略时批次次序不变，游标接着推进：两段连起来恰把池里每档看一次（收下或计复用）。
func TestGraphReadyCursorIgnoresEmptySlots(t *testing.T) {
	req := fxEmptySlotShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	o := newOps(&card, base)
	byDue := fxAttempt(&card, withSort(base, wire.SolveSortDue, card.Request()), 2)
	byPriority := fxAttempt(&card, base, 1)
	seen := fxSeen(&card, base)
	var reused uint32
	ov := wire.SolveObjMinOverdue
	got := len(fxPropose(&o, seen, &reused, improveGraphReady, ov, &byPriority, 0, 1))
	if got != 1 {
		t.Fatalf("优先级当前解上应收下首档：%d 个", got)
	}
	for k := uint32(1); ; k++ {
		page := fxPropose(&o, seen, &reused, improveGraphReady, ov, &byDue, k, 1)
		if len(page) == 0 {
			break
		}
		got += len(page)
	}
	if got+int(reused) != 4 {
		t.Fatalf("收 %d 档、复用 %d 次，应恰把池里 %d 档各看一次（交期当前解接着推进）", got, reused, 4)
	}
}

// TestActualBatchOrder：批次序父解沿用 decode.BatchSequence；SGS 父解把可移动批次按首道已排工序开工升序（未排排在最后，同开工按
// 批次下标升序）投影；可移动批次不足两个时原样返回。
func TestActualBatchOrder(t *testing.T) {
	o, card := flowOps(t)
	bo := fxConfigured(&card)
	bo.Mode = wire.SolveDispatchBatchOrder
	bo.BatchOrder = []uint32{5, 4, 3, 2, 1, 0}
	boCur := fxAttempt(&card, bo, 1)
	if got := o.actualBatchOrder(&boCur); !slices.Equal(got, bo.BatchOrder) {
		t.Fatalf("批次序父解 actualBatchOrder = %v，应为 %v", got, bo.BatchOrder)
	}
	sgs := fxConfigured(&card)
	sgs.Mode = wire.SolveDispatchSgs
	// 手工构造各批首道开工：批 4 最早 (8h)、批 2 与批 5 并列 (10h，下标小的批 2 在前)、批 0 (12h)、批 1 与批 3 未排（按下标 1, 3 在末）。
	sgsCur := attempt{
		seq: 2,
		dec: sgs,
		out: decode.Outcome{Results: []wire.SolveResultRow{
			row(&card, 11, 0, 3, 8, 9),
			row(&card, 12, 1, 4, 15, 16), // 批 4 晚一道，不应覆盖批 4 首道 8h
			row(&card, 5, 0, 3, 10, 11),
			row(&card, 14, 1, 4, 10, 11),
			row(&card, 0, 0, 3, 12, 13),
		}},
	}
	want := []uint32{4, 2, 5, 0, 1, 3}
	if got := o.actualBatchOrder(&sgsCur); !slices.Equal(got, want) {
		t.Fatalf("SGS 父解 actualBatchOrder = %v，应为 %v", got, want)
	}
	// 恰两个可移动批次时（边界 len(movable) == 2）仍按首开排序而不是直接返 movable。
	twoReq := fxTrioShop(1)
	twoCard := fxCard(t, &twoReq)
	twoOps := newOps(&twoCard, fxConfigured(&twoCard))
	twoSgs := fxConfigured(&twoCard)
	twoSgs.Mode = wire.SolveDispatchSgs
	twoCur := attempt{
		seq: 3,
		dec: twoSgs,
		out: decode.Outcome{Results: []wire.SolveResultRow{
			row(&twoCard, 0, 0, 2, 12, 13),
			row(&twoCard, 2, 1, 3, 8, 9),
		}},
	}
	if got := twoOps.actualBatchOrder(&twoCur); !slices.Equal(got, []uint32{2, 0}) {
		t.Fatalf("两批 SGS 父解 actualBatchOrder = %v，应为 [2 0]", got)
	}
	// 仅一个可移动批次时原样返回。
	oneReq := fxTrioShop(0, 2)
	oneCard := fxCard(t, &oneReq)
	oneOps := newOps(&oneCard, fxConfigured(&oneCard))
	oneCur := fxAttempt(&oneCard, fxConfigured(&oneCard), 4)
	if got := oneOps.actualBatchOrder(&oneCur); !slices.Equal(got, []uint32{1}) {
		t.Fatalf("单批父解 actualBatchOrder = %v，应为 [1]", got)
	}
}

// sameProposal 是两个候选的决策与来源档案都相同。
func sameProposal(a, b proposal) bool {
	return sameDecision(a.dec, b.dec) && a.hasProfile == b.hasProfile && a.profile == b.profile
}
