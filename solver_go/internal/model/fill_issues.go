package model

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// 本文件是 A 卡底盘原安排可行性复核：逐条底盘候选按 S0 种子判定链、S1 执行实占重叠、S2 资源可用时刻不明、S3 硬底占用重叠、
// S4 硬底固定端点前后顺序五段复核，每条候选至多一条问题。前后顺序沿准入的未裁剪工艺图核对；候选的安排形态与合并外协组周期一致
// 已由准入保证（自制候选恒有设备与人员、外协候选没有资源，同组候选与硬底种子起止相同）。

// FillIssues 是保留集 fills（FillIdx 升序）的 A 卡底盘原安排可行性问题与个体不可行候选（FillIdx 升序）：S0 问题按候选原序是
// 保留原安排问题行；S1～S4 问题先是 S1（按工序编号序），再是 S2～S4（同一遍按候选原序，每条取首个命中者）。
func (f *Frame) FillIssues(fills []uint32) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow, []uint32) {
	if len(fills) == 0 {
		return nil, nil, nil
	}
	bad := make([]bool, len(f.Request().SolveFills))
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
	hard := f.fillHardTimelines()
	for _, k := range fills {
		if bad[k] {
			continue
		}
		if row, found := f.fillLateIssue(&hard, k); found {
			issues, bad[k] = append(issues, row), true
		}
	}
	var infeasible []uint32
	for _, k := range fills {
		if bad[k] {
			infeasible = append(infeasible, k)
		}
	}
	return held, issues, infeasible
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

// fillSeedIssue 是底盘候选 k 的 S0：按保留原安排的唯一判定链（catalog.HeldProblem）复核。底盘候选是本次待排工序（不是不重排
// 时段、不是合并外协组派生成员），工序资料与齐套已过分类（资料缺口、齐套阻断恒假），齐套下界取批次进度起点 BaseUs（排产起点
// 检查在前，“早于 BaseUs”与“早于齐套日零点”等价）。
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

// fillHistoryIssues 是 S0 之后仍可行的正长自制候选与执行实占（全部硬底种子的已闭合历史段与全部范围外占用）的首个重叠，按工序编号
// 序；设备先于人员。
func (f *Frame) fillHistoryIssues(fills []uint32, bad []bool) []wire.SolveFillIssueRow {
	req := f.Request()
	var placed []fillPlaced
	for s, seed := range req.SolveSeeds {
		opID := req.SolveOps[seed.OpIdx].OpID
		for _, o := range f.SeedHistory(s) {
			seg := fillSeg{startUs: o.StartUs, endUs: o.EndUs, opID: opID}
			placed = append(placed, fillPlaced{o.Machine, seg}, fillPlaced{o.Operator, seg})
		}
	}
	for j, o := range req.SolveOutside {
		machine, operator := f.OutsideResources(j)
		seg := fillSeg{startUs: o.StartUs, endUs: o.EndUs, opID: o.OpID}
		placed = append(placed, fillPlaced{machine, seg}, fillPlaced{operator, seg})
	}
	history := fillTimelinesOf(f.ResourceCount(), placed)
	var out []wire.SolveFillIssueRow
	for _, k := range fills {
		fill := req.SolveFills[k]
		op := req.SolveOps[fill.OpIdx]
		if bad[k] || op.External || fill.EndUs <= fill.StartUs {
			continue
		}
		machine, operator := f.FillResources(int(k))
		for _, r := range [...]ResourceID{machine, operator} {
			if seg, hit := history.historyHit(r, fill.StartUs, fill.EndUs, op.OpID); hit {
				out = append(out, f.fillOverlapRow(k, r, seg))
				break
			}
		}
	}
	slices.SortFunc(out, func(a, b wire.SolveFillIssueRow) int {
		return cmp.Compare(req.SolveFills[a.FillIdx].OpIdx, req.SolveFills[b.FillIdx].OpIdx)
	})
	return out
}

// fillOverlapRow 是候选 k 在资源 r 上与执行实占段 seg 重叠的问题行。
func (f *Frame) fillOverlapRow(k uint32, r ResourceID, seg fillSeg) wire.SolveFillIssueRow {
	row := wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillExecutionOverlap, AtUs: seg.startUs, UntilUs: seg.endUs}
	if f.IsMachine(r) {
		row.ResourceIdx = uint32(r)
	} else {
		row.IsOperator, row.ResourceIdx = true, uint32(r)-f.machineCount
	}
	return row
}

// fillHardTimelines 是硬底种子占用里已闭合历史实占之后的部分（S3）：续占的未来尾段与正长自制钉死、不重排时段的整段，即非确认
// 完工的正长自制种子按原安排时段占用的设备与人员。
func (f *Frame) fillHardTimelines() fillTimelines {
	var placed []fillPlaced
	for s := range f.seedHistHi {
		for _, o := range f.seedOccs[f.seedHistHi[s]:f.seedOccLo[s+1]] {
			seg := fillSeg{startUs: o.StartUs, endUs: o.EndUs}
			placed = append(placed, fillPlaced{o.Machine, seg}, fillPlaced{o.Operator, seg})
		}
	}
	return fillTimelinesOf(f.ResourceCount(), placed)
}

// fillLateIssue 是 S0、S1 之后仍可行的候选 k 的 S2～S4 首个问题：用了可用时刻不明的资源（S2，外协候选两侧都是 NoResource、不算
// 未证）；正长自制候选与硬底占用严格相交（S3）；越过硬底固定端点的前后顺序（S4，violatesOrder）。
func (f *Frame) fillLateIssue(hard *fillTimelines, k uint32) (wire.SolveFillIssueRow, bool) {
	req := f.Request()
	fill := req.SolveFills[k]
	machine, operator := f.FillResources(int(k))
	switch {
	case f.Unproven(machine) || f.Unproven(operator):
		return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillResourceIntervalUnknown}, true
	case !req.SolveOps[fill.OpIdx].External && fill.StartUs < fill.EndUs &&
		(hard.overlaps(machine, fill.StartUs, fill.EndUs) || hard.overlaps(operator, fill.StartUs, fill.EndUs)):
		return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillHardSeedOverlap}, true
	}
	if f.hard.violatesOrder(int(fill.OpIdx), fill.StartUs, fill.EndUs) {
		return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillPredecessorOrder}, true
	}
	return wire.SolveFillIssueRow{}, false
}
