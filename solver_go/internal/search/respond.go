package search

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// cardOut 是一张出卡：角色、发布状态、复用来源、B 卡切点结论与松弛、来源解码 found（Valid 是产出本卡安排的解码与它的三方向评分；
// Rejected 是最后一次被拒的解码或 undecoded 占位，不读评分）、产出 found 那张卡的求解前预隔离，以及只属于 Valid 卡的保留底盘、急单
// 未达标批次（只 B 卡）与 5 项内部资源事实：Rejected 卡没有底盘，这三项都为空。
type cardOut struct {
	role       wire.SolveCardRole
	status     wire.SolvePubStatus
	reused     bool
	reusedFrom wire.SolveCardRole
	cut        wire.SolveCutStatus
	relaxed    bool
	found      entry
	fills      []uint32
	rush       []wire.SolveCardRushBatchRow
	preExcl    []wire.SolveCardPreExclusionRow
	facts      model.ResourceFacts
}

// respond 组装 SolveResponse：推荐卡与统一过程 v2 的标量、A 卡底盘可行性问题（S0 的 held 与 S1～S4 的 fill）、各卡卡头与按卡序
// 连续铺满的子表、过程表。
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
	for k := range cards {
		appendCard(&resp, &cards[k])
	}
	s.process(&resp, cards, winners)
	return resp
}

// appendCard 写一张卡的卡头与子表：结果行、保留底盘、未达标急单与资源事实只有 Valid 卡有（Rejected 卡的这些计数与资源事实都为 0）；
// 失败、预隔离与拒绝行是 Rejected 卡的诊断依据，Valid 卡照样带它的失败与预隔离。
func appendCard(resp *wire.SolveResponse, c *cardOut) {
	a := &c.found.a
	m := &a.out.Metrics
	row := wire.SolveCardRow{
		Role: c.role, PubStatus: c.status, HasReusedFrom: c.reused, ReusedFrom: c.reusedFrom, CutStatus: c.cut,
		Relaxed: c.relaxed, FirstFoundSeq: a.seq, OriginStage: a.stage, OriginObjective: a.dir,
		DispatchMode: a.dec.Mode, SortStrategy: a.dec.Sort, DispatchRule: a.dec.Rule, AtcKNum: a.dec.AtcKNum,
		AtcKDen: a.dec.AtcKDen, HasProfile: a.hasProfile, ProfileIdx: a.profile, CompletionKind: m.CompletionKind,
		FailedOps: m.FailedOps, OverdueCount: m.OverdueCount, TotalTardinessHi: m.TotalTardiness.Hi,
		TotalTardinessLo: m.TotalTardiness.Lo, WeightedTardinessHi: m.WeightedTardiness.Hi,
		WeightedTardinessLo: m.WeightedTardiness.Lo, MakespanUs: m.MakespanUs, ChangeoverCount: m.ChangeoverCount,
		CompletedBatches: m.CompletedBatches, UnscheduledBatches: m.UnscheduledBatches,
		FillCount: uint32(len(c.fills)), RushCount: uint32(len(c.rush)), FailureCount: uint32(len(a.out.Failures)),
		PreExcludedCount: uint32(len(c.preExcl)), HasRejection: a.rejected,
	}
	switch c.status {
	case wire.SolvePubValid:
		row.ResultCount = uint32(len(a.out.Results))
		c.facts.Fill(&row)
		resp.SolveResults = append(resp.SolveResults, a.out.Results...)
	case wire.SolvePubRejected:
	}
	resp.SolveCards = append(resp.SolveCards, row)
	for _, f := range c.fills {
		resp.SolveCardFills = append(resp.SolveCardFills, wire.SolveCardFillRow{FillIdx: f})
	}
	resp.SolveCardRushBatches = append(resp.SolveCardRushBatches, c.rush...)
	resp.SolveFailures = append(resp.SolveFailures, a.out.Failures...)
	resp.SolveFailureConflicts = append(resp.SolveFailureConflicts, a.out.Conflicts...)
	resp.SolveCardPreExclusions = append(resp.SolveCardPreExclusions, c.preExcl...)
	if a.rejected {
		resp.SolveCardRejections = append(resp.SolveCardRejections, a.rejection)
	}
}
