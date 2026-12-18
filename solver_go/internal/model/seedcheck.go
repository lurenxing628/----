package model

import "aps/solver_go/internal/wire"

// 本文件是保留原安排逐行复核的唯一判定链：CMD_PREFLIGHT 的保留种子与 CMD_SOLVE 的 A 卡底盘候选（S0）共用，两条命令都按
// wire.HeldIssueRow 交出问题，两条命令共有的问题码由宿主同一个纯函数（retained_seed_validation.held_problem）写成文案，预检专属的
// 问题码留在 retained_seed_validation.RetainedSeedCheck.issues。调用方各自把本命令的行解析成 HeldArrangement，并沿直接前道用
// Reachable(…, LaterFinish) 预先算好前道完工下界。

// HeldArrangement 是一条待复核的保留原安排：工序行与它的合并外协组、原安排时段与它占用的设备人员（没有为 NoResource）、工序现在
// 的资料与齐套事实。
type HeldArrangement struct {
	Row            int
	Group          GroupRef
	StartUs, EndUs int64
	// FreezeWindow：不重排时段的原安排保留止点晚于排产起点，开工可以早于起点，不核排产起点。
	FreezeWindow bool
	// InCycle：本行是合并外协组未报工派生成员，原安排只核与组实际周期 [CycleStartUs, CycleEndUs) 一致。
	InCycle                  bool
	CycleStartUs, CycleEndUs int64
	// External 是工序现在为外协：外协安排只核起日、前道、资料、物料与齐套；否则另按自制核资质、停机与日历。
	External          bool
	Machine, Operator ResourceID
	// FieldGaps 是工序资料有缺口；QualGaps 是原安排设备人员按工序现在的工种核出的计划资质问题位集（1 << ViolationCode，外协为 0）。
	FieldGaps bool
	QualGaps  uint8
	// MaterialBlocked 是齐套检查有阶段问题；HasMaterialAt 时原安排不得早于物料到齐时刻 MaterialAtUs，HasReadyAt 时不得早于齐套
	// 时刻 ReadyAtUs。
	MaterialBlocked bool
	HasMaterialAt   bool
	MaterialAtUs    int64
	HasReadyAt      bool
	ReadyAtUs       int64
	// Urgent 是按急件许可推日历；WorkUs 是自制必需工时（0 是零工时点事件），外协不读。
	Urgent bool
	WorkUs int64
}

// HeldIssue 是一条保留原安排的首个问题：Gaps 只在资源资料不符时非 0；RelatedRow 与 PredBasis 只在前道完工冲突时有意义；AtUs 是
// 前道完工下界、点事件最早可开工时刻或停机起点，UntilUs 是停机止点。
type HeldIssue struct {
	Code       wire.PfSeedCode
	Gaps       uint8
	RelatedRow int
	AtUs       int64
	UntilUs    int64
	PredBasis  wire.PfFinishBasis
}

// Row 是保留原安排 held（本命令保留原安排表的下标）的这个问题在线上的问题行；RelatedRow 是本命令工序表下标。
func (h HeldIssue) Row(held uint32) wire.HeldIssueRow {
	return wire.HeldIssueRow{
		HeldIdx: held, Code: h.Code, Gaps: h.Gaps, RelatedOpIdx: uint32(h.RelatedRow), AtUs: h.AtUs, UntilUs: h.UntilUs,
		PredBasis: h.PredBasis,
	}
}

// HeldProblem 是原安排 a 的首个问题：合并外协组派生成员只核与组实际周期一致；其余按优先链——早于排产起点 startUs、早于异组前道
// 完工下界（finishes 是各行经直接前道可达的自身完工两槽，basis 是各行自身完工依据）、资源资料不符、物料、齐套；外协原安排只核到
// 这里，自制原安排再核停机与日历（零时长核点事件）。
func (e *catalog) HeldProblem(a HeldArrangement, startUs int64, finishes []TopTwo, basis []wire.PfFinishBasis) (HeldIssue, bool) {
	if a.InCycle {
		return HeldIssue{Code: wire.PfSeedCycleConflict}, a.StartUs != a.CycleStartUs || a.EndUs != a.CycleEndUs
	}
	if !a.FreezeWindow && a.StartUs < startUs {
		return HeldIssue{Code: wire.PfSeedBeforeRunStart}, true
	}
	if pred, ok := finishes[a.Row].Other(a.Group); ok && a.StartUs < pred.At {
		return HeldIssue{Code: wire.PfSeedPredecessorFinish, RelatedRow: pred.Row, AtUs: pred.At, PredBasis: basis[pred.Row]}, true
	}
	if a.FieldGaps || a.QualGaps != 0 {
		return HeldIssue{Code: wire.PfSeedResourceInvalid, Gaps: a.QualGaps}, true
	}
	if a.MaterialBlocked || a.HasMaterialAt && a.StartUs < a.MaterialAtUs {
		return HeldIssue{Code: wire.PfSeedMaterialLate}, true
	}
	if a.HasReadyAt && a.StartUs < a.ReadyAtUs {
		return HeldIssue{Code: wire.PfSeedBeforeReadyDate}, true
	}
	if a.External {
		return HeldIssue{}, false
	}
	if a.StartUs < a.EndUs {
		if span, hit := e.DowntimeHit(a.Machine, a.StartUs, a.EndUs); hit {
			return HeldIssue{Code: wire.PfSeedDowntimeConflict, AtUs: span.StartUs, UntilUs: span.EndUs}, true
		}
	}
	if a.StartUs == a.EndUs {
		return e.heldPointProblem(a)
	}
	switch e.DurationVerdict(a.Operator, a.Urgent, a.StartUs, a.EndUs, a.WorkUs) {
	case wire.DurUnproven:
		return HeldIssue{Code: wire.PfSeedCalendarUnproven}, true
	case wire.DurConflict:
		return HeldIssue{Code: wire.PfSeedCalendarConflict}, true
	case wire.DurMatches:
	}
	return HeldIssue{}, false
}

// heldPointProblem 核零时长自制原安排：按人员日历这一刻就能开工。
func (e *catalog) heldPointProblem(a HeldArrangement) (HeldIssue, bool) {
	slot, _, ok := e.Forward(a.Operator, a.Urgent, a.StartUs, 0)
	if !ok {
		return HeldIssue{Code: wire.PfSeedCalendarUnproven}, true
	}
	return HeldIssue{Code: wire.PfSeedPointConflict, AtUs: slot}, slot != a.StartUs
}
