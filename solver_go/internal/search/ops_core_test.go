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

// TestGraphReadyCursorPerDirection：GraphReady 每个方向沿自己的档案池逐档推进，候选沿用当前解的批次次序：每档恰被看一次——秩与先前
// 档案相同的（同决策）计复用，其余按池序收下，页收满即停在下一档；当前解换了而批次次序不变时接着推进，批次次序变了就从池首重来。
// 各方向的池是同一批档案换了次序，所以另一方向在同一批次次序上看到的全是已解码的决策。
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
	// walk 是一页的档案在池里的位置：须严格递增（按池序），且都带档案、沿用批次次序 order。
	walk := func(ps []proposal, pool []uint16, order []uint32) []int {
		var at []int
		for _, p := range ps {
			k := slices.Index(pool, p.profile)
			if !p.hasProfile || !slices.Equal(p.dec.BatchOrder, order) || len(at) > 0 && k <= at[len(at)-1] {
				t.Fatalf("GraphReady 候选应带档案、按池序、沿用批次次序 %v：%+v", order, p)
			}
			at = append(at, k)
		}
		return at
	}
	first := walk(fxPropose(&o, seen, &reused, improveGraphReady, ov, &cur, 0, 13), poolOf(ov), order)
	if len(first) != 13 || int(reused)+len(first) != first[12]+1 {
		t.Fatalf("超期方向首页 %v（复用 %d 次）应收满 13 档并停在第 13 档之后", first, reused)
	}
	sameOrder := fxAttempt(&card, cur.dec, 7)
	var rest []int
	for k := uint32(2); ; k++ {
		page := walk(fxPropose(&o, seen, &reused, improveGraphReady, ov, &sameOrder, k, 16), poolOf(ov), order)
		if len(page) == 0 {
			break
		}
		if len(rest) > 0 && page[0] <= rest[len(rest)-1] || page[0] <= first[12] {
			t.Fatalf("同一批次次序上应接着推进：%v 之后 %v", append(first, rest...), page)
		}
		rest = append(rest, page...)
	}
	if visited := len(first) + len(rest) + int(reused); visited != len(poolOf(ov)) || len(rest) == 0 {
		t.Fatalf("超期方向收 %d 档、复用 %d 次，应恰把池里 %d 档各看一次", len(first)+len(rest), reused, len(poolOf(ov)))
	}
	before := reused
	if other := fxPropose(&o, seen, &reused, improveGraphReady, td, &cur, 1, 16); len(other) != 0 || int(reused-before) != len(poolOf(td)) {
		t.Fatalf("拖期方向应从自己的池首起看完整池（档案在超期方向都解码过、全部计复用）：收 %d 档、新增复用 %d 次", len(other), reused-before)
	}
	moved := base
	moved.BatchOrder = slices.Clone(order)
	slices.Reverse(moved.BatchOrder)
	reversed := fxAttempt(&card, moved, 8)
	if got := walk(fxPropose(&o, seen, &reused, improveGraphReady, ov, &reversed, 9, 1), poolOf(ov), moved.BatchOrder); !slices.Equal(got, []int{0}) {
		t.Fatalf("批次次序变了应从池首重来：%v", got)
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
	if got+int(reused) != len(poolOf(ov)) {
		t.Fatalf("收 %d 档、复用 %d 次，应恰把池里 %d 档各看一次（交期当前解接着推进）", got, reused, len(poolOf(ov)))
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
