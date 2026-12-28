package search

import (
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// cardOut 是一张出卡：角色、发布状态、复用来源、B 卡切点结论、来源解码 found（Valid 是产出本卡安排的解码与它的三方向评分；
// Rejected 是最后一次被拒的解码或零值占位，不读评分）、产出 found 那张卡的求解前预隔离，以及只属于 Valid 卡的保留底盘、急单
// 未达标批次（只 B 卡）与 7 项内部资源事实：Rejected 卡没有底盘，这三项都为空。
type cardOut struct {
	role       wire.SolveCardRole
	status     wire.SolvePubStatus
	reused     bool
	reusedFrom wire.SolveCardRole
	cut        wire.SolveCutStatus
	found      entry
	fills      []uint32
	rush       []wire.SolveCardRushBatchRow
	preExcl    []wire.SolveCardPreExclusionRow
	facts      model.ResourceFacts
}

// respond 组装 SolveResponse：推荐卡与统一过程 v2 的标量、A 卡底盘可行性问题（S0 的 held 与 S1～S5 的 fill）、去重有效方案表
// SolvePlans、薄卡头表 SolveCards、被拒卡拒绝行表与过程表。流顺序硬不变量（由 [TestChassisCardsGolden]、
// [TestChassisDiagnosticStreamsGolden] 与 [FuzzSearchDeterminismAndValidity] 锁死）：SolveFailures 与 SolveCardPreExclusions
// 先按 SolvePlans 序铺满，再按 SolveCardRejections 序铺满（不可用卡恒 0）。
func (s *solver) respond(
	cards []cardOut, held []wire.HeldIssueRow, fill []wire.SolveFillIssueRow, selected uint32, hasSelected bool,
	winners [dirCount]winner,
) wire.SolveResponse {
	resp := wire.SolveResponse{
		HasSelectedCard: hasSelected, SelectedCardIdx: selected, ProcBudgetDecodes: s.total,
		ProcConsumedDecodes: s.led.consumed, ProcReusedDecodes: s.led.reused, ProcStopReason: s.stop,
		ProcHasFirstComplete: s.led.hasFirstComplete, ProcFirstCompleteSeq: s.led.firstComplete, HeldIssues: held,
		SolveFillIssues: fill,
	}
	scopes := scopeTable{index: map[string]uint32{}}
	var planSeqs []uint32
	planIdx := make([]uint32, len(cards))
	for k := range cards {
		c := &cards[k]
		if c.status != wire.SolvePubValid {
			continue
		}
		if idx := slices.Index(planSeqs, c.found.a.seq); idx >= 0 {
			planIdx[k] = uint32(idx)
			continue
		}
		planIdx[k] = uint32(len(planSeqs))
		planSeqs = append(planSeqs, c.found.a.seq)
		appendPlan(&resp, &scopes, c)
	}
	for k := range cards {
		appendCard(&resp, &cards[k], planIdx[k])
	}
	s.process(&resp, cards, winners, &scopes)
	return resp
}

// appendPlan 写一条唯一有效方案及它的子表（保留底盘、结果行与方案段的失败、预隔离），并与过程表共享评分范围表 scopes。
func appendPlan(resp *wire.SolveResponse, scopes *scopeTable, c *cardOut) {
	a := &c.found.a
	m := &a.out.Metrics
	plan := wire.SolvePlanRow{
		FirstFoundSeq: a.seq, OriginStage: a.stage, OriginObjective: a.dir, DispatchMode: a.dec.Mode,
		SortStrategy: a.dec.Sort, DispatchRule: a.dec.Rule, AtcKNum: a.dec.AtcKNum, AtcKDen: a.dec.AtcKDen,
		CompletionKind: m.CompletionKind, ScopeIdx: scopes.ref(resp, m.CompletionKind, &a.out.Scope),
		FailedOps: m.FailedOps, OverdueCount: m.OverdueCount, TotalTardinessHi: m.TotalTardiness.Hi,
		TotalTardinessLo: m.TotalTardiness.Lo, WeightedTardinessHi: m.WeightedTardiness.Hi,
		WeightedTardinessLo: m.WeightedTardiness.Lo, MakespanUs: m.MakespanUs, ChangeoverCount: m.ChangeoverCount,
		FillCount: uint32(len(c.fills)), ResultCount: uint32(len(a.out.Results)),
		FailureCount: uint32(len(a.out.Failures)), PreExcludedCount: uint32(len(c.preExcl)),
	}
	c.facts.Fill(&plan)
	resp.SolvePlans = append(resp.SolvePlans, plan)
	for _, f := range c.fills {
		resp.SolveCardFills = append(resp.SolveCardFills, wire.SolveCardFillRow{FillIdx: f})
	}
	resp.SolveResults = append(resp.SolveResults, a.out.Results...)
	resp.SolveFailures = append(resp.SolveFailures, a.out.Failures...)
	resp.SolveCardPreExclusions = append(resp.SolveCardPreExclusions, c.preExcl...)
}

// appendCard 写一张薄卡头、它的未达标急单批次，以及被拒卡的拒绝行与诊断段失败、预隔离（不可用卡无拒绝行，诊断恒 0）。
func appendCard(resp *wire.SolveResponse, c *cardOut, planIdx uint32) {
	a := &c.found.a
	hasPlan := c.status == wire.SolvePubValid
	resp.SolveCards = append(resp.SolveCards, wire.SolveCardRow{
		Role: c.role, PubStatus: c.status, HasPlan: hasPlan, PlanIdx: planIdx,
		HasReusedFrom: c.reused, ReusedFrom: c.reusedFrom, CutStatus: c.cut,
		RushCount: uint32(len(c.rush)), HasRejection: a.rejected,
	})
	resp.SolveCardRushBatches = append(resp.SolveCardRushBatches, c.rush...)
	if a.rejected {
		rej := a.rejection
		rej.FailureCount = uint32(len(a.out.Failures))
		rej.PreExcludedCount = uint32(len(c.preExcl))
		resp.SolveCardRejections = append(resp.SolveCardRejections, rej)
		resp.SolveFailures = append(resp.SolveFailures, a.out.Failures...)
		resp.SolveCardPreExclusions = append(resp.SolveCardPreExclusions, c.preExcl...)
	}
}
