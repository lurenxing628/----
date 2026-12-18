package preflight

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// seedIssues 是保留种子逐行复核的第一段：按种子顺序每条至多一个问题，判定链在 model.HeldProblem。前道完工下界取各工序自身的
// 完工依据：合并外协组未报工派生成员的组实际周期止点，处置里的确认完工（已完工，与台账已确认完工而重排处置未证）与在制续占预计
// 完工；暂停与其余未定处置没有自身完工。派生成员都没有报工，不在处置表里。
func (f *frame) seedIssues(env *model.PreflightEnv) []wire.HeldIssueRow {
	if len(f.seeds) == 0 {
		return nil
	}
	own := make([]model.MaybeEndpoint, len(f.ops))
	ownBasis := make([]wire.PfFinishBasis, len(f.ops))
	finish := func(row int, at int64, basis wire.PfFinishBasis) {
		own[row] = model.MaybeEndpoint{OK: true, E: model.Endpoint{At: at, Seq: f.ops[row].Seq, Row: row, Group: f.group(row)}}
		ownBasis[row] = basis
	}
	for _, c := range f.cycles {
		finish(int(c.OpIdx), c.EndUs, wire.PfFinishMergedExternal)
	}
	for _, l := range f.ledger {
		switch l.Kind {
		case wire.PfLedgerCompleted, wire.PfLedgerConfirmedUnresolved:
			finish(int(l.OpIdx), l.EndUs, wire.PfFinishCompleted)
		case wire.PfLedgerContinuation:
			finish(int(l.OpIdx), l.EndUs, wire.PfFinishContinuation)
		case wire.PfLedgerUnresolved, wire.PfLedgerPaused:
		}
	}
	finishes := model.Reachable(f.order, f.preds, own, model.LaterFinish)
	var out []wire.HeldIssueRow
	for i := range f.seeds {
		if issue, found := env.HeldProblem(f.arrangement(env, i), f.startUs, finishes, ownBasis); found {
			out = append(out, issue.Row(uint32(i)))
		}
	}
	return out
}

// arrangement 是种子 i 的原安排事实：资源与计划资质问题位经 model 解析；物料到齐日与齐套日取零点；在合并外协周期里的行带组实际
// 周期；不重排时段的种子不核排产起点。
func (f *frame) arrangement(env *model.PreflightEnv, i int) model.HeldArrangement {
	s := f.seeds[i]
	row := int(s.OpIdx)
	machine, operator := env.SeedResources(i)
	a := model.HeldArrangement{
		Row: row, Group: f.group(row), StartUs: s.StartUs, EndUs: s.EndUs, FreezeWindow: s.Source == wire.PfSeedFreezeWindow,
		External: s.External, Machine: machine, Operator: operator, FieldGaps: s.FieldGaps, QualGaps: env.SeedQualGaps(i),
		MaterialBlocked: s.MaterialBlocked, HasMaterialAt: s.HasMaterialDay, MaterialAtUs: midnight(s.MaterialDay),
		HasReadyAt: s.HasReadyDay, ReadyAtUs: midnight(s.ReadyDay), Urgent: s.Urgent, WorkUs: s.WorkUs,
	}
	if c := f.cycleOf[row]; c >= 0 {
		a.InCycle, a.CycleStartUs, a.CycleEndUs = true, f.cycles[c].StartUs, f.cycles[c].EndUs
	}
	return a
}

// excludedSeeds 追加 Evaluate 的第二段：第一段没出问题、而输入状态为跳过的种子，原安排无法保留（合并外协周期成员由宿主分类为
// 受保护或阻断，不会是跳过）。
func (f *frame) excludedSeeds(states []rowState, issues []wire.HeldIssueRow) []wire.HeldIssueRow {
	flagged := make([]bool, len(f.seeds))
	for _, issue := range issues {
		flagged[issue.HeldIdx] = true
	}
	for i, s := range f.seeds {
		if !flagged[i] && states[s.OpIdx].status == wire.PfSkipped {
			issues = append(issues, wire.HeldIssueRow{HeldIdx: uint32(i), Code: wire.PfSeedOperationExcluded})
		}
	}
	return issues
}
