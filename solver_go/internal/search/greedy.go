package search

import (
	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// configured 是配置的构造决策（按排序策略 sort）：批次序派工不读派工规则、规则取 SLACK，SGS 取配置规则
// （configuredRule：ATC 取默认 k），排序策略按 withSort 规范化。A 卡与构造用配置的排序策略，B 卡切点与松弛用优先级策略。
func (s *solver) configured(sort wire.SolveSortStrategy) decode.Decision {
	req := s.frame.Request()
	d := decode.Decision{Mode: req.DispatchMode}
	rule := configuredRule(req.DispatchRule)
	if d.Mode == wire.SolveDispatchBatchOrder {
		rule = ruleSpec{rule: wire.SolveRuleSlack}
	}
	return withSort(withRule(d, rule), sort, req)
}

// attemptOn 在卡 card 上用解码槽 ws 解码一次并做三项结果相关发布复核；并发槽与单趟共用。
func attemptOn(card *model.CardEnv, ws *decode.Workspace, dec decode.Decision, stage wire.SolveStage, dir wire.SolveObjective) attempt {
	a := attempt{dec: dec, stage: stage, dir: dir}
	a.out = decode.Decode(card, &a.dec, ws)
	a.rejection, a.rejected = card.CheckPublication(a.out.Results)
	return a
}

// decodeSingle 是一次单趟解码（A 卡、B 卡切点、松弛）：解码、发布复核、记进过程（方向为主目标）并按进度写帧，交出带三方向评分的条目。
func (s *solver) decodeSingle(card *model.CardEnv, dec decode.Decision, stage wire.SolveStage) entry {
	ws := decode.NewWorkspace(card)
	e := s.commit(attemptOn(card, &ws, dec, stage, s.targets[0]))
	s.progress()
	return e
}

// searchResult 是一张卡的搜索结论：found 时 byDir 是各方向（目标序）的选中条目；否则 lastRejected 是最后一次被拒的解码（被拒卡不读
// 评分）。
type searchResult struct {
	found        bool
	byDir        [dirCount]entry
	lastRejected entry
}

// searchCard 是一张卡上的完整搜索（无底盘与 C 卡共用，一次求解至多一次，并定下停止原因）：贪心只做配置的单趟构造，improve 是构造
// 加确定性多核批搜索。只有通过发布复核的解码进档案。
func (s *solver) searchCard(card *model.CardEnv) searchResult {
	req := s.frame.Request()
	base := s.configured(req.SortStrategy)
	var x explorer
	switch req.AlgoMode {
	case wire.SolveAlgoGreedy:
		s.led.dirs[0].allotted++
		ws := decode.NewWorkspace(card)
		x.construct(s, card, &ws, base)
		s.stop = wire.SolveStopGreedySingleConstruction
	case wire.SolveAlgoImprove:
		x = s.improve(card, base)
	}
	r := searchResult{lastRejected: entry{a: x.last}}
	_, r.found = x.ar.selected(0)
	for d := range dirCount {
		r.byDir[d], _ = x.ar.selected(d)
	}
	return r
}
