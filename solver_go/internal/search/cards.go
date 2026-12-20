package search

// 有在用底盘时的 A/B/C 三张策略卡：卡派生账、A 卡（原计划不动）、C 卡（全厂重新统筹：严格优于 B 才独立出卡，否则复用 B）、B→C→A
// 推荐与方向赢家；B 卡（急单按期最小挪动）见 cards_b.go。逻辑预算下没有“预算耗尽”分支。

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// B、C 两张策略卡在出卡表里的固定下标（SolveCards 按 A、B、C 序，A 卡在下标 0）。
const (
	cardIdxB = 1
	cardIdxC = 2
)

// chassisRun 是一次有底盘求解的卡派生账与交付口径：cards[0] 是硬底卡（不保留底盘），同一保留集只派生一次；B 卡松弛卡追加在它的来
// 源卡之后，与来源卡保留集相同，按保留集查找总先命中来源卡。
type chassisRun struct {
	cards []model.CardEnv
	del   delivery
}

// derive 是保留集 fills 的卡在 cards 里的下标，没派生过就派生一张。
func (r *chassisRun) derive(f *model.Frame, fills []uint32) int {
	for k := range r.cards {
		if slices.Equal(r.cards[k].Spec().Fills, fills) {
			return k
		}
	}
	r.cards = append(r.cards, f.Card(model.CardSpec{Fills: fills}))
	return len(r.cards) - 1
}

// relax 在卡 src 上清掉 ops 的预设设备/人员再证，返回松弛卡的下标。
func (r *chassisRun) relax(src int, ops []uint32) int {
	r.cards = append(r.cards, r.cards[src].Relax(ops))
	return len(r.cards) - 1
}

// decodedCard 是卡 cards[card] 上的一次单卡解码。
type decodedCard struct {
	card  int
	found entry
}

// cardRun 是一张策略卡的编排结论：ok 时 dc 是产出本卡安排的有效解码（复用时是来源卡的解码），out 是本卡的出卡。
type cardRun struct {
	out cardOut
	dc  decodedCard
	ok  bool
}

func (s *solver) decodeOn(r *chassisRun, k int, dec decode.Decision, stage wire.SolveStage) decodedCard {
	return decodedCard{card: k, found: s.decodeSingle(&r.cards[k], dec, stage)}
}

// run 是卡 role 最终由解码 dc 出卡（试算中落选或被松弛取代的解码不出卡）：通过发布复核是 Valid，带产出卡的保留集与一次算好的资源
// 事实；被拒是 Rejected，没有底盘、结果与资源事实（失败、预隔离与拒绝行作诊断）。两者都带产出卡的预隔离。
func (r *chassisRun) run(role wire.SolveCardRole, dc decodedCard) cardRun {
	c := &r.cards[dc.card]
	out := cardOut{role: role, status: wire.SolvePubRejected, found: dc.found, preExcl: c.PreExclusions()}
	ok := !dc.found.a.rejected
	if ok {
		out.status = wire.SolvePubValid
		out.fills = c.Spec().Fills
		out.facts = c.ResourceFacts(dc.found.a.out.Results)
	}
	return cardRun{out: out, dc: dc, ok: ok}
}

// reuse 是卡 role 直接复用 src 的安排（0 次解码）：安排、出处、预隔离与资源事实沿用；B 卡专属的切点结论、松弛与急单统计不随复用转
// 移。
func reuse(src cardOut, role, from wire.SolveCardRole) cardOut {
	src.role, src.reused, src.reusedFrom = role, true, from
	src.cut, src.relaxed, src.rush = wire.SolveCutNone, false, nil
	return src
}

// unavailable 是没有解码的不可用卡：Rejected、无拒绝行，来源元数据取 sort 的配置决策。
func (s *solver) unavailable(role wire.SolveCardRole, sort wire.SolveSortStrategy, stage wire.SolveStage) cardOut {
	return cardOut{role: role, status: wire.SolvePubRejected, found: entry{a: s.undecoded(sort, stage)}}
}

// strategyCards 是有底盘求解的三张策略卡：A 卡保留集及其底盘原安排可行性复核（S0～S5 诊断与安全保留集）、硬底卡空方案判定，
// 再依次 A、B（直接消费安全保留集）、C；推荐 B→C→A 第一张有效卡，方向赢家独立于推荐卡。三张都无效时 hasSelected 为假，宿主按最
// 后一张带拒绝行的卡报错。
func (s *solver) strategyCards() (
	cards []cardOut, held []wire.HeldIssueRow, fill []wire.SolveFillIssueRow, selected uint32, hasSelected bool,
	winners [dirCount]winner,
) {
	f := &s.frame
	r := chassisRun{del: newDelivery(f)}
	r.derive(f, nil)
	aFills := f.InsertOnlyFills()
	assessment := f.AssessFills(aFills)
	if len(aFills) == 0 && planEmpty(&r.cards[0]) {
		cards = s.emptyPlanCards(&r)
	} else {
		a := s.cardA(&r, aFills, len(assessment.HeldIssues) > 0 || len(assessment.FillIssues) > 0)
		b, bStats := s.cardB(&r, a, assessment.Retained)
		cards = []cardOut{a.out, b.out, s.cardC(&r, b, bStats.onTime)}
	}
	selected, hasSelected = recommend(cards)
	return cards, assessment.HeldIssues, assessment.FillIssues, selected, hasSelected, directionWinners(cards)
}

// planEmpty 是卡上没有任何可排或已定安排：本卡待排（去掉预隔离）与固定安排都为空。
func planEmpty(c *model.CardEnv) bool {
	return !c.HasPending() && len(c.Seeds()) == 0
}

// emptyPlanCards 是求解前空方案：不解码（过程口径见 emptyRun），A、B 卡不可用，C 卡带空方案拒绝行与硬底卡的预隔离（宿主按它报
// 错）。
func (s *solver) emptyPlanCards(r *chassisRun) []cardOut {
	s.emptyRun()
	sort := s.frame.Request().SortStrategy
	b := s.unavailable(wire.SolveCardRushMinimalShift, wire.SolveSortPriority, wire.SolveStageCutpoints)
	b.cut = wire.SolveCutUnavailable
	return []cardOut{
		s.unavailable(wire.SolveCardInsertOnly, sort, wire.SolveStageInsertOnly), b,
		s.emptyCard(wire.SolveCardGlobalReoptimize, r.cards[0].PreExclusions()),
	}
}

// cardA 是原计划不动卡：保留集里有原安排不可行的候选时不可用，否则按配置排序在保留集派生的卡上单趟解码一次。
func (s *solver) cardA(r *chassisRun, fills []uint32, infeasible bool) cardRun {
	sort := s.frame.Request().SortStrategy
	if infeasible {
		return cardRun{out: s.unavailable(wire.SolveCardInsertOnly, sort, wire.SolveStageInsertOnly)}
	}
	return r.run(wire.SolveCardInsertOnly, s.decodeOn(r, r.derive(&s.frame, fills), s.configured(sort), wire.SolveStageInsertOnly))
}

func containsSet(sets [][]uint32, x []uint32) bool {
	for _, set := range sets {
		if slices.Equal(set, x) {
			return true
		}
	}
	return false
}

// isSubset 是升序集合 a 的每个元素都在升序集合 b 里。
func isSubset(a, b []uint32) bool {
	for _, x := range a {
		if _, ok := slices.BinarySearch(b, x); !ok {
			return false
		}
	}
	return true
}

// cardC 是全厂重新统筹卡：在硬底卡上完整搜索一次，取主目标选中条目；有有效 B 卡时只有严格优于 B 才独立出卡，否则复用 B 的安排。
// bOnTime 是最终 B 卡的按期急单批次。
func (s *solver) cardC(r *chassisRun, b cardRun, bOnTime []uint32) cardOut {
	res := s.searchCard(&r.cards[0])
	if res.found && (!b.ok || r.cReplacesB(&b.out.found, &res.byDir[0], bOnTime)) {
		return r.run(wire.SolveCardGlobalReoptimize, decodedCard{card: 0, found: res.byDir[0]}).out
	}
	if b.ok {
		return reuse(b.out, wire.SolveCardGlobalReoptimize, wire.SolveCardRushMinimalShift)
	}
	return r.run(wire.SolveCardGlobalReoptimize, decodedCard{card: 0, found: res.lastRejected}).out
}

// cReplacesB 是硬底卡上的独立 C 卡能否替换最终 B 卡：两卡的最高覆盖层可比且含 C；B 也在层内时 C 的主目标评分须严格更优，否则完整
// 的 C 直接替换，不完整的 C 须保住 B 的全部按期急单。
func (r *chassisRun) cReplacesB(b, c *entry, bOnTime []uint32) bool {
	members, reason := topScope([]decode.Scope{b.a.out.Scope, c.a.out.Scope})
	if reason != wire.SolveWinnerChosen || members[len(members)-1] != 1 {
		return false
	}
	if members[0] == 0 {
		return c.scores[0].less(b.scores[0])
	}
	if c.a.out.Scope.IsComplete {
		return true
	}
	return isSubset(bOnTime, r.assess(decodedCard{card: 0, found: *c}).st.onTime)
}

// tier 是评分范围的覆盖层：(完整, 已排工序数, 完整批次数)，complete 取 0/1。
type tier struct{ complete, ops, batches int }

func tierOf(sc *decode.Scope) tier {
	t := tier{ops: len(sc.ScheduledOps), batches: len(sc.CompleteBatches)}
	if sc.IsComplete {
		t.complete = 1
	}
	return t
}

func compareTier(a, b tier) int {
	return cmp.Or(cmp.Compare(a.complete, b.complete), cmp.Compare(a.ops, b.ops), cmp.Compare(a.batches, b.batches))
}

// topScope 是同帧一组有效卡评分范围的最高覆盖层：members 是覆盖层最大的卡在 scopes 里的下标（原序）。同帧里分量是否已知恒定、已排
// 工序集合唯一决定完整批次集：分量未知，或层内已排工序集合不止一种时层内不可比，reason 说明原因（分量未知优先），可比时是
// SolveWinnerChosen。
func topScope(scopes []decode.Scope) (members []int, reason wire.SolveWinnerReason) {
	tiers := make([]tier, len(scopes))
	for k := range scopes {
		tiers[k] = tierOf(&scopes[k])
	}
	best := slices.MaxFunc(tiers, compareTier)
	for k := range tiers {
		if tiers[k] == best {
			members = append(members, k)
		}
	}
	first := &scopes[members[0]]
	if !first.ComponentsKnown {
		return members, wire.SolveWinnerScoreComponentsUnavailable
	}
	for _, k := range members[1:] {
		if !slices.Equal(scopes[k].ScheduledOps, first.ScheduledOps) {
			return members, wire.SolveWinnerPartialScopesIncomparable
		}
	}
	return members, wire.SolveWinnerChosen
}

// directionWinners 是各搜索方向的赢家卡：有效卡的最高覆盖层可比时，每个方向取层内本方向评分最小者（平局取卡序在前），与推荐卡无
// 关；不可比时各方向都没有赢家并给出原因。没有有效卡时没有可比的评分分量。
func directionWinners(cards []cardOut) [dirCount]winner {
	var valid []int
	var scopes []decode.Scope
	for k := range cards {
		if cards[k].status == wire.SolvePubValid {
			valid = append(valid, k)
			scopes = append(scopes, cards[k].found.a.out.Scope)
		}
	}
	if len(valid) == 0 {
		return noWinners()
	}
	members, reason := topScope(scopes)
	var w [dirCount]winner
	for d := range dirCount {
		if reason != wire.SolveWinnerChosen {
			w[d].reason = reason
			continue
		}
		best := valid[members[0]]
		for _, m := range members[1:] {
			if k := valid[m]; cards[k].found.scores[d].less(cards[best].found.scores[d]) {
				best = k
			}
		}
		w[d] = winner{has: true, card: uint32(best), reason: wire.SolveWinnerChosen}
	}
	return w
}

// recommend 是推荐卡（取 B、C、A 中第一张有效卡）：A 卡有效时 B 卡总有效（复用 A 或在含 A 的试算里取最优），只需依次看 B、C。
func recommend(cards []cardOut) (uint32, bool) {
	for _, k := range [...]uint32{cardIdxB, cardIdxC} {
		if cards[k].status == wire.SolvePubValid {
			return k, true
		}
	}
	return 0, false
}

// chassisPlanDecodes 是 A、B 两卡单趟解码数的上界（有底盘进度分母里搜索预算之外的部分）：A 卡 1 次；B 卡有急单批次时至多 16 个切点，
// 否则 1 次；自动派工时再加受挤老批次松弛 1 次。
func (s *solver) chassisPlanDecodes() uint32 {
	req := s.frame.Request()
	b := uint32(1)
	for k := range uint32(len(req.SolveBatches)) {
		if s.frame.RushBatch(k) {
			b = maxCutpoints
			break
		}
	}
	if req.AutoAssign {
		b++
	}
	return 1 + b
}
