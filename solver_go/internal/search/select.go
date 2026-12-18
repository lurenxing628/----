package search

import (
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// archive 是按评分范围比较的档案：只留覆盖层（tierOf：完整、已排工序数、完整批次数）最高的那个评分范围，同层不同范围先到者留；ok
// 时 best 是它在各方向（目标序）上的选中条目，都在同一范围。同帧里已排工序集合唯一决定完整批次集，分量是否已知恒定：分量已知时范
// 围内按本方向评分取最优，未知时不比较、留首个解码。
type archive struct {
	ok   bool
	best [dirCount]entry
}

// add 收一次通过发布复核的解码，返回各方向的选中条目是否变成它、是否是严格改进：档案为空或 e 的覆盖层更高时各方向都换成它（不算
// 改进）；同一范围内分量已知时，本方向评分严格更小才替换（算改进）；其余（覆盖层更低、同层不同范围、同范围分量未知）不收。
func (ar *archive) add(e *entry) (changed, improved [dirCount]bool) {
	sc, top := &e.a.out.Scope, &ar.best[0].a.out.Scope
	switch c := compareTier(tierOf(sc), tierOf(top)); {
	case !ar.ok || c > 0:
		ar.ok = true
		for d := range dirCount {
			ar.best[d], changed[d] = *e, true
		}
	case c == 0 && sc.ComponentsKnown && slices.Equal(sc.ScheduledOps, top.ScheduledOps):
		for d := range dirCount {
			if e.scores[d].less(ar.best[d].scores[d]) {
				ar.best[d], changed[d], improved[d] = *e, true, true
			}
		}
	}
	return changed, improved
}

// selected 是方向 d 的选中条目；档案为空时 ok 为假。
func (ar *archive) selected(d int) (entry, bool) { return ar.best[d], ar.ok }

// winner 是一个方向的赢家卡：has 为假时 reason 说明没有赢家的原因。
type winner struct {
	has    bool
	card   uint32
	reason wire.SolveWinnerReason
}

// noWinners 是没有可比卡时三个方向的结论。
func noWinners() [dirCount]winner {
	var w [dirCount]winner
	for d := range dirCount {
		w[d].reason = wire.SolveWinnerScoreComponentsUnavailable
	}
	return w
}

// representatives 是无底盘求解：硬底卡上搜索，卡 = 各方向选中条目去重后的业务代表（按目标序首次出现），推荐 = 主目标代表；主目标
// 代表分量已知时各方向赢家是各自的代表，否则都没有赢家。求解前既无待排也无种子是空方案，一次都不解码；一次解码都没通过发布复核时
// 出最后一次被拒的解码作 Rejected 卡。两种情况都不推荐。
func (s *solver) representatives() ([]cardOut, uint32, bool, [dirCount]winner) {
	card := s.frame.Card(model.CardSpec{})
	preExcl := card.PreExclusions()
	if planEmpty(&card) {
		s.emptyRun()
		return []cardOut{s.emptyCard(wire.SolveCardBusinessRepresentative, preExcl)}, 0, false, noWinners()
	}
	r := s.searchCard(&card)
	if !r.found {
		return []cardOut{{
			role: wire.SolveCardBusinessRepresentative, status: wire.SolvePubRejected, found: r.lastRejected, preExcl: preExcl,
		}}, 0, false, noWinners()
	}
	var cards []cardOut
	var idx [dirCount]uint32
	for d, e := range r.byDir {
		k := slices.IndexFunc(cards, func(c cardOut) bool { return c.found.a.seq == e.a.seq })
		if k < 0 {
			k = len(cards)
			cards = append(cards, cardOut{
				role: wire.SolveCardBusinessRepresentative, status: wire.SolvePubValid, found: e, preExcl: preExcl,
				facts: card.ResourceFacts(e.a.out.Results),
			})
		}
		idx[d] = uint32(k)
	}
	winners := noWinners()
	if r.byDir[0].a.out.Scope.ComponentsKnown {
		for d := range dirCount {
			winners[d] = winner{has: true, card: idx[d], reason: wire.SolveWinnerChosen}
		}
	}
	return cards, idx[0], true, winners
}

// emptyRun 是空方案的过程口径，有底盘与无底盘共用：一次都不解码、不写进度帧，逻辑预算与各方向配额归 0（有底盘时 Run 先计入的
// A/B 结构解码数一并撤销），停止原因按算法模式取（贪心是配置单次构造，improve 是搜索穷尽）。
func (s *solver) emptyRun() {
	s.total = 0
	for d := range dirCount {
		s.led.dirs[d].allotted = 0
	}
	switch s.frame.Request().AlgoMode {
	case wire.SolveAlgoGreedy:
		s.stop = wire.SolveStopGreedySingleConstruction
	case wire.SolveAlgoImprove:
		s.stop = wire.SolveStopSearchExhausted
	}
}

// emptyCard 是空方案的 Rejected 卡（角色 role）：undecoded 占位（构造阶段、配置的排序策略）带 EmptyPlan 拒绝行，预隔离取硬底卡的
// preExcl。
func (s *solver) emptyCard(role wire.SolveCardRole, preExcl []wire.SolveCardPreExclusionRow) cardOut {
	f := s.undecoded(s.frame.Request().SortStrategy, wire.SolveStageConstruct)
	f.rejected, f.rejection = true, wire.SolveCardRejectionRow{Code: wire.SolveRejectEmptyPlan}
	return cardOut{role: role, status: wire.SolvePubRejected, found: entry{a: f}, preExcl: preExcl}
}
