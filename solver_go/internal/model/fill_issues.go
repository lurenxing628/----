package model

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 本文件是底盘原安排可行性复核（S0～S5）：逐条底盘候选先按 S0 种子判定链、S1 纯历史执行实占满载、S2 资源可用时刻不明、
// S3 历史与硬底联合满载、S4 硬底固定端点前后顺序核出个体不可行根并传播释放闭包，再在静态深度基底上按 FillIdx（(StartUs, OpIdx)）
// 升序执行 S5 集合容量扫描并增量传播释放闭包，交出全部诊断行与安全保留集 Retained。

// FillAssessment 是底盘候选复核 S0～S5 的完整结论：HeldIssues 是 S0 保留原安排问题，FillIssues 依次包含 S1（按工序行序）、
// S2～S4（按候选原序）与 S5（按候选原序），Retained 是经全部释放闭包后的安全保留集（FillIdx 升序）。
type FillAssessment struct {
	HeldIssues []wire.HeldIssueRow
	FillIssues []wire.SolveFillIssueRow
	Retained   []uint32
}

// AssessFills 对保留集 fills（FillIdx 升序）执行 S0～S5 复核并产出安全保留集。
func (f *Frame) AssessFills(fills []uint32) FillAssessment {
	if len(fills) == 0 {
		return FillAssessment{}
	}
	req := f.Request()
	bad := make([]bool, len(req.SolveFills))
	var held []wire.HeldIssueRow
	finishes, basis := f.fillPredFinishes()
	for _, k := range fills {
		if row, found := f.fillSeedIssue(k, finishes, basis); found {
			held, bad[k] = append(held, row), true
		}
	}
	issues := f.fillHistoryIssues(fills, bad)
	for _, row := range issues {
		bad[row.FillIdx] = true
	}
	profiles := f.fillStaticProfiles()
	for _, k := range fills {
		if bad[k] {
			continue
		}
		if row, found := f.fillLateIssue(profiles, k); found {
			issues, bad[k] = append(issues, row), true
		}
	}
	var roots []int
	for _, k := range fills {
		if bad[k] {
			roots = append(roots, int(req.SolveFills[k].OpIdx))
		}
	}
	released := make([]bool, f.OpCount())
	expanded := make([]bool, len(req.SolveExtGroups))
	f.propagateRelease(released, expanded, roots, nil)
	var singleRoot [1]int
	for _, k := range fills {
		fill := req.SolveFills[k]
		if released[fill.OpIdx] {
			continue
		}
		op := req.SolveOps[fill.OpIdx]
		if op.External || fill.EndUs <= fill.StartUs {
			continue
		}
		machine, operator := f.FillResources(int(k))
		if span, hit := profiles[machine].firstFull(fill.StartUs, fill.EndUs, 1); hit {
			issues = append(issues, f.fillSpanIssueRow(k, wire.SolveFillCapacityExceeded, machine, span))
			singleRoot[0] = int(fill.OpIdx)
			f.propagateRelease(released, expanded, singleRoot[:], nil)
			continue
		}
		if span, hit := profiles[operator].firstFull(fill.StartUs, fill.EndUs, int32(f.Capacity(operator))); hit {
			issues = append(issues, f.fillSpanIssueRow(k, wire.SolveFillCapacityExceeded, operator, span))
			singleRoot[0] = int(fill.OpIdx)
			f.propagateRelease(released, expanded, singleRoot[:], nil)
			continue
		}
		profiles[machine].add(fill.StartUs, fill.EndUs)
		profiles[operator].add(fill.StartUs, fill.EndUs)
	}
	return FillAssessment{
		HeldIssues: held,
		FillIssues: issues,
		Retained:   f.fillRemaining(fills, released),
	}
}

// fillPredFinishes 是各行经直接前道可达的异组自身完工两槽与各行自身完工依据（S0 前道完工下界，口径同 CMD_PREFLIGHT 的
// seedIssues）：确认完工取实际完工、在制续占取预计完工、合并外协组未报工派生成员取组实际周期止点，其余行没有自身完工。
func (f *Frame) fillPredFinishes() ([]TopTwo, []wire.PfFinishBasis) {
	req := f.Request()
	own := make([]MaybeEndpoint, f.OpCount())
	basis := make([]wire.PfFinishBasis, f.OpCount())
	for _, s := range req.SolveSeeds {
		row := int(s.OpIdx)
		switch s.Kind {
		case wire.SolveSeedCompleted:
			basis[row] = wire.PfFinishCompleted
		case wire.SolveSeedContinuation:
			basis[row] = wire.PfFinishContinuation
		case wire.SolveSeedGroupDerived:
			basis[row] = wire.PfFinishMergedExternal
		case wire.SolveSeedPinned, wire.SolveSeedHoldWindow:
			continue
		}
		own[row] = MaybeEndpoint{OK: true, E: Endpoint{At: s.EndUs, Seq: req.SolveOps[row].Seq, Row: row, Group: f.Group(row)}}
	}
	return Reachable(f.TopoOrder(), f.PredLists(), own, LaterFinish), basis
}

// fillSeedIssue 是底盘候选 k 的 S0：按保留原安排的唯一判定链（catalog.HeldProblem）复核。
func (f *Frame) fillSeedIssue(k uint32, finishes []TopTwo, basis []wire.PfFinishBasis) (wire.HeldIssueRow, bool) {
	req := f.Request()
	fill := req.SolveFills[k]
	row := int(fill.OpIdx)
	op := req.SolveOps[row]
	machine, operator := f.FillResources(int(k))
	a := HeldArrangement{
		Row: row, Group: f.Group(row), StartUs: fill.StartUs, EndUs: fill.EndUs,
		External: op.External, Machine: machine, Operator: operator,
		HasMaterialAt: op.HasMaterialDay, MaterialAtUs: int64(op.MaterialDay) * DayUs,
		HasReadyAt: true, ReadyAtUs: req.SolveBatches[op.BatchIdx].BaseUs,
		Urgent: f.RushBatch(op.BatchIdx), WorkUs: op.WorkUs,
	}
	if !op.External {
		a.QualGaps = f.plannedGaps(op.HasWorkType, op.WorkTypeIdx, fill.HasMachine, fill.MachineIdx, fill.HasOperator, fill.OperatorIdx)
	}
	issue, found := f.HeldProblem(a, req.WindowStartUs, finishes, basis)
	return issue.Row(k), found
}

// fillHistoryIssues 是 S0 之后仍可行的正长自制候选与纯历史实占（全部硬底种子的已闭合历史段与全部范围外占用）并发深度 >= K 的首个
// 满载相交段，按工序编号序；设备先于人员。
func (f *Frame) fillHistoryIssues(fills []uint32, bad []bool) []wire.SolveFillIssueRow {
	req := f.Request()
	var placed []capPlaced
	for s := range req.SolveSeeds {
		for _, o := range f.SeedHistory(s) {
			placed = append(placed, capPlaced{o.Machine, o.StartUs, o.EndUs}, capPlaced{o.Operator, o.StartUs, o.EndUs})
		}
	}
	for j, o := range req.SolveOutside {
		machine, operator := f.OutsideResources(j)
		placed = append(placed, capPlaced{machine, o.StartUs, o.EndUs}, capPlaced{operator, o.StartUs, o.EndUs})
	}
	history := buildSaturatedSpans(f.ResourceCount(), placed, f.Capacity)
	var out []wire.SolveFillIssueRow
	for _, k := range fills {
		fill := req.SolveFills[k]
		op := req.SolveOps[fill.OpIdx]
		if bad[k] || op.External || fill.EndUs <= fill.StartUs {
			continue
		}
		machine, operator := f.FillResources(int(k))
		for _, r := range [...]ResourceID{machine, operator} {
			if span, hit := history.firstHit(r, fill.StartUs, fill.EndUs); hit {
				out = append(out, f.fillSpanIssueRow(k, wire.SolveFillExecutionOverlap, r, span))
				break
			}
		}
	}
	slices.SortFunc(out, func(a, b wire.SolveFillIssueRow) int {
		return cmp.Compare(req.SolveFills[a.FillIdx].OpIdx, req.SolveFills[b.FillIdx].OpIdx)
	})
	return out
}

// fillSpanIssueRow 是候选 k 在资源 r 上命中满载段 span 的问题行（用于 S1 与 S5）。
func (f *Frame) fillSpanIssueRow(k uint32, code wire.SolveFillIssueCode, r ResourceID, span calendar.Span) wire.SolveFillIssueRow {
	row := wire.SolveFillIssueRow{FillIdx: k, Code: code, AtUs: span.StartUs, UntilUs: span.EndUs}
	if f.IsMachine(r) {
		row.ResourceIdx = uint32(r)
	} else {
		row.IsOperator, row.ResourceIdx = true, uint32(r)-f.machineCount
	}
	return row
}

// fillStaticProfiles 是全部硬底种子占用（历史段与未来硬底段）与范围外占用合并后的静态并发深度剖面，供 S3 与 S5 共用。
func (f *Frame) fillStaticProfiles() []capProfile {
	req := f.Request()
	var placed []capPlaced
	for s := range req.SolveSeeds {
		for _, o := range f.SeedOccupancies(s) {
			placed = append(placed, capPlaced{o.Machine, o.StartUs, o.EndUs}, capPlaced{o.Operator, o.StartUs, o.EndUs})
		}
	}
	for j, o := range req.SolveOutside {
		machine, operator := f.OutsideResources(j)
		placed = append(placed, capPlaced{machine, o.StartUs, o.EndUs}, capPlaced{operator, o.StartUs, o.EndUs})
	}
	return buildCapProfiles(f.ResourceCount(), placed)
}

// fillLateIssue 是 S0、S1 之后仍可行的候选 k 的 S2～S4 首个问题：用了可用时刻不明的资源（S2）；正长自制候选落在（历史 + 硬底）联合
// 深度 >= K 的区间（S3）；越过硬底固定端点的前后顺序（S4，violatesOrder）。
func (f *Frame) fillLateIssue(profiles []capProfile, k uint32) (wire.SolveFillIssueRow, bool) {
	req := f.Request()
	fill := req.SolveFills[k]
	machine, operator := f.FillResources(int(k))
	if f.Unproven(machine) || f.Unproven(operator) {
		return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillResourceIntervalUnknown}, true
	}
	if !req.SolveOps[fill.OpIdx].External && fill.StartUs < fill.EndUs {
		if _, hit := profiles[machine].firstFull(fill.StartUs, fill.EndUs, 1); hit {
			return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillHardSeedOverlap}, true
		}
		if _, hit := profiles[operator].firstFull(fill.StartUs, fill.EndUs, int32(f.Capacity(operator))); hit {
			return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillHardSeedOverlap}, true
		}
	}
	if f.hard.violatesOrder(int(fill.OpIdx), fill.StartUs, fill.EndUs) {
		return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillPredecessorOrder}, true
	}
	return wire.SolveFillIssueRow{}, false
}
