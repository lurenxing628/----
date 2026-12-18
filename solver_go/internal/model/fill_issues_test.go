package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// issues 准入请求后对全部底盘候选做 A 卡可行性复核。
func (c *fillCase) issues(t *testing.T) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow, []uint32) {
	t.Helper()
	f := c.frame(t)
	all := make([]uint32, len(c.req.SolveFills))
	for k := range all {
		all[k] = uint32(k)
	}
	return f.FillIssues(all)
}

// external 追加一道批次 0 的待排单道外协工序（周期 workUs）。
func (c *fillCase) external(workUs int64, preds ...uint32) uint32 {
	return c.add(wire.SolveOpRow{Role: wire.SolveOpPending, External: true, WorkUs: workUs}, preds...)
}

// point 追加一道批次 0 的待排零工时自制工序。
func (c *fillCase) point(preds ...uint32) uint32 {
	return c.add(wire.SolveOpRow{Role: wire.SolveOpPending, HasWorkType: true, PointEligible: true}, preds...)
}

// checkIssues 核 S0 保留原安排问题行与 S1～S4 问题行各自逐行相同，个体不可行候选是两表候选并集的升序。
func checkIssues(t *testing.T, name string, c *fillCase, wantHeld []wire.HeldIssueRow, wantFill []wire.SolveFillIssueRow) {
	t.Helper()
	held, fill, infeasible := c.issues(t)
	if !slices.Equal(held, wantHeld) {
		t.Errorf("%s：保留原安排问题行\n  得 %+v\n  期望 %+v", name, held, wantHeld)
	}
	if !slices.Equal(fill, wantFill) {
		t.Errorf("%s：底盘问题行\n  得 %+v\n  期望 %+v", name, fill, wantFill)
	}
	var wantBad []uint32
	for _, row := range wantHeld {
		wantBad = append(wantBad, row.HeldIdx)
	}
	for _, row := range wantFill {
		wantBad = append(wantBad, row.FillIdx)
	}
	slices.Sort(wantBad)
	if !slices.Equal(infeasible, wantBad) {
		t.Errorf("%s：不可行候选 = %v，期望 %v", name, infeasible, wantBad)
	}
}

// TestFillSeedIssueGolden 是 S0 的可读黄金：逐项核 HeldArrangement 从请求组装的每个字段（排产起点、前道完工两槽与依据、计划资质、
// 物料、齐套、停机、点事件、日历、急件许可）与保留原安排问题行的各列；外协与合并外协组成员只核到齐套为止。默认候选是批次 0 待排
// 自制工序在设备 1、人员 1 上的周一 09:00–10:00（工时 1h）；首行总放一道无关工序，使相关工序行不为 0。
func TestFillSeedIssueGolden(t *testing.T) {
	const half = hourUs / 2
	cases := []struct {
		name  string
		build func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow)
	}{
		{"基准候选没有问题", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.fill(c.pending(), at(monday, 9), at(monday, 10), 1, 1)
			return nil, nil
		}},
		{"早于排产起点", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.fill(c.pending(), at(monday, 7), at(monday, 8), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedBeforeRunStart}}, nil
		}},
		{"早于经待排行可达的确认完工前道", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			done := c.seed(wire.SolveSeedCompleted, 0, 0, at(monday, 9), at(monday, 10)+half,
				[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 9), at(monday, 10)+half)})
			c.fill(c.pending(c.pending(done)), at(monday, 10), at(monday, 11), 1, 1)
			return []wire.HeldIssueRow{{
				Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: done, PredBasis: wire.PfFinishCompleted, AtUs: at(monday, 10) + half,
			}}, nil
		}},
		{"早于在制续占前道的预计完工", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			cont := c.seed(wire.SolveSeedContinuation, 0, 0, at(monday, 9), at(monday, 11),
				[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 9), at(monday, 11))})
			c.fill(c.pending(cont), at(monday, 10), at(monday, 11), 1, 1)
			return []wire.HeldIssueRow{{
				Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: cont, PredBasis: wire.PfFinishContinuation, AtUs: at(monday, 11),
			}}, nil
		}},
		{"早于合并外协组派生成员的组周期止点", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			derived := c.member(c.group(2*hourUs), wire.SolveOpHardSeed, wire.SolveSeedGroupDerived, at(monday, 8), at(monday, 10))
			c.fill(c.pending(derived), at(monday, 9), at(monday, 10), 1, 1)
			return []wire.HeldIssueRow{{
				Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: derived, PredBasis: wire.PfFinishMergedExternal, AtUs: at(monday, 10),
			}}, nil
		}},
		{"钉死前道没有自身完工，交 S4 核前后顺序", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			pin := c.seed(wire.SolveSeedPinned, 0, 0, at(monday, 9), at(monday, 11), nil)
			c.fill(c.pending(pin), at(monday, 9), at(monday, 10), 1, 1)
			return nil, []wire.SolveFillIssueRow{{Code: wire.SolveFillPredecessorOrder}}
		}},
		{"人机未授权", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.req.SolveAuthorizations = slices.DeleteFunc(c.req.SolveAuthorizations, func(a wire.SolveAuthorizationRow) bool {
				return a.MachineIdx == 1 && a.OperatorIdx == 1
			})
			c.fill(c.pending(), at(monday, 9), at(monday, 10), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedResourceInvalid, Gaps: 1 << wire.ViolationMachineAuthorizationMissing}}, nil
		}},
		{"按工序现在的工种核设备", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.req.QualMachineTypes = slices.Insert(c.req.QualMachineTypes, 2, wire.RcMachineTypeInputRow{MachineIdx: 1, WorkTypeIdx: 1})
			op := c.pending()
			c.req.SolveOps[op].WorkTypeIdx = 1
			c.fill(op, at(monday, 9), at(monday, 10), 0, 0)
			ok := c.pending()
			c.req.SolveOps[ok].WorkTypeIdx = 1
			c.fill(ok, at(monday, 9), at(monday, 10), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedResourceInvalid, Gaps: 1 << wire.ViolationMachineMissing}}, nil
		}},
		{"早于物料到齐日零点", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			op := c.pending()
			c.req.SolveOps[op].HasMaterialDay, c.req.SolveOps[op].MaterialDay = true, monday+1
			c.fill(op, at(monday, 9), at(monday, 10), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedMaterialLate}}, nil
		}},
		{"物料到齐日当天开工", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			op := c.pending()
			c.req.SolveOps[op].HasMaterialDay, c.req.SolveOps[op].MaterialDay = true, monday
			c.fill(op, at(monday, 9), at(monday, 10), 1, 1)
			return nil, nil
		}},
		{"早于批次进度起点", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.req.SolveBatches[0].BaseUs = at(monday, 9) + 1
			c.fill(c.pending(), at(monday, 9), at(monday, 10), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedBeforeReadyDate}}, nil
		}},
		{"恰在批次进度起点", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.req.SolveBatches[0].BaseUs = at(monday, 9)
			c.fill(c.pending(), at(monday, 9), at(monday, 10), 1, 1)
			return nil, nil
		}},
		{"压上停机交出停机时段", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 2, StartUs: at(monday, 9) + half, EndUs: at(monday, 11), RowID: 1}}
			c.fill(c.pending(), at(monday, 9), at(monday, 10), 1, 1)
			c.fill(c.pending(), at(monday, 9), at(monday, 10), 2, 2)
			return []wire.HeldIssueRow{{
				HeldIdx: 1, Code: wire.PfSeedDowntimeConflict, AtUs: at(monday, 9) + half, UntilUs: at(monday, 11),
			}}, nil
		}},
		{"零工时点事件在班内", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.fill(c.point(), at(monday, 9), at(monday, 9), 1, 1)
			return nil, nil
		}},
		{"零工时点事件在班外", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.fill(c.point(), at(monday, 17), at(monday, 17), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedPointConflict, AtUs: at(monday+1, 8)}}, nil
		}},
		{"日历重算对不上", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.fill(c.pending(), at(monday, 9), at(monday, 11), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedCalendarConflict}}, nil
		}},
		{"视界内推不完工时", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			op := c.pending()
			c.req.SolveOps[op].WorkUs = 100 * hourUs
			c.fill(op, at(monday, 9), at(monday, 10), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedCalendarUnproven}}, nil
		}},
		{"普通批次撞人员只许急件的个人日", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 1, Day: monday + 1, AllowUrgent: true, EffBp: 10000}}
			c.fill(c.pending(), at(monday+1, 9), at(monday+1, 10), 1, 1)
			return []wire.HeldIssueRow{{Code: wire.PfSeedCalendarConflict}}, nil
		}},
		{"急件批次可用人员只许急件的个人日", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 1, Day: monday + 1, AllowUrgent: true, EffBp: 10000}}
			op := c.pending()
			c.req.SolveOps[op].BatchIdx = 1
			c.fill(op, at(monday+1, 9), at(monday+1, 10), 1, 1)
			return nil, nil
		}},
		{"外协候选只核到齐套：按标准周期落在班外也没有问题", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.extFill(c.external(hourUs), at(monday, 17), at(monday, 18))
			return nil, nil
		}},
		{"外协候选也核物料", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			op := c.external(hourUs)
			c.req.SolveOps[op].HasMaterialDay, c.req.SolveOps[op].MaterialDay = true, monday+1
			c.extFill(op, at(monday, 9), at(monday, 10))
			return []wire.HeldIssueRow{{Code: wire.PfSeedMaterialLate}}, nil
		}},
		{"合并外协组成员与组周期不符也没有 S0 问题", func(c *fillCase) ([]wire.HeldIssueRow, []wire.SolveFillIssueRow) {
			c.extFill(c.member(c.group(3*hourUs), wire.SolveOpPending, 0, 0, 0), at(monday, 10), at(monday, 11))
			return nil, nil
		}},
	}
	for _, tc := range cases {
		c := newFillCase()
		c.inactive()
		held, fill := tc.build(c)
		checkIssues(t, tc.name, c, held, fill)
	}
}

// TestFillHistoryIssuesGolden 是 S1 的可读黄金：执行实占是全部硬底种子的已闭合历史段（确认完工是它的全部分段、在制续占不含未来
// 尾段）与全部范围外占用；设备先于人员；问题行按工序行序（与候选序不同）；S0 已判出问题的（单列在保留原安排问题表，仍计入个体
// 不可行候选）、外协与零时长候选不核；S1 判出问题的不再核 S3。
func TestFillHistoryIssuesGolden(t *testing.T) {
	const half = hourUs / 2
	c := newFillCase()
	late := c.pending() // 行 0：候选排在 11:00，候选序在后、工序行序在前
	c.seed(wire.SolveSeedCompleted, 0, 0, at(monday, 9), at(monday, 10),
		[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 9), at(monday, 10))})
	c.seed(wire.SolveSeedCompleted, 2, 0, at(monday, 12), at(monday, 15),
		[]wire.SolveSeedSegRow{fillSeg1(2, 0, at(monday, 12), at(monday, 13)), fillSeg1(2, 0, at(monday, 14), at(monday, 15))})
	c.seed(wire.SolveSeedContinuation, 1, 1, at(monday, 14), at(monday, 15),
		[]wire.SolveSeedSegRow{fillSeg1(1, 1, at(monday, 12), at(monday, 13)), fillSeg1(1, 1, at(monday, 14), at(monday, 15))})
	c.seed(wire.SolveSeedPinned, 0, 1, at(monday, 11), at(monday, 11)+half, nil)
	c.req.SolveOutside = []wire.SolveOutsideRow{
		{OpID: 900, MachineIdx: 1, OperatorIdx: 2, StartUs: at(monday, 9) + half, EndUs: at(monday, 10) + half},
		{OpID: 901, MachineIdx: 2, OperatorIdx: 2, StartUs: at(monday, 11), EndUs: at(monday, 12)},
		{OpID: 902, MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday, 7), EndUs: at(monday, 8)},
	}
	mOnly, oOnly, both, early, pt, ext := c.pending(), c.pending(), c.pending(), c.pending(), c.point(), c.external(hourUs)
	gap, histSeg, tail := c.pending(), c.pending(), c.pending()
	c.req.SolveOps[tail].WorkUs = half
	c.fill(early, at(monday, 7), at(monday, 8), 0, 0)        // 0：S0 早于排产起点，不再核实占
	c.fill(mOnly, at(monday, 9), at(monday, 10), 0, 1)       // 1：设备 0 撞确认完工整段
	c.fill(oOnly, at(monday, 9), at(monday, 10), 2, 2)       // 2：人员 2 撞范围外占用
	c.fill(both, at(monday, 9), at(monday, 10), 1, 0)        // 3：设备 1 撞范围外占用、人员 0 撞确认完工，取设备
	c.extFill(ext, at(monday, 9), at(monday, 10))            // 4：外协不核
	c.fill(pt, at(monday, 9)+half, at(monday, 9)+half, 0, 0) // 5：零时长不核
	c.fill(late, at(monday, 11), at(monday, 12), 2, 1)       // 6：设备 2 撞范围外占用（人员 1 还压着钉死种子）
	c.fill(histSeg, at(monday, 12), at(monday, 13), 1, 2)    // 7：设备 1 撞续占的已闭合段
	c.fill(gap, at(monday, 13), at(monday, 14), 2, 1)        // 8：落在确认完工两段之间、与各段首尾相接
	c.fill(tail, at(monday, 14)+half, at(monday, 15), 1, 2)  // 9：续占尾段不是实占，而是硬底占用
	overlap := func(k uint32, operator bool, r uint32, s, e int64) wire.SolveFillIssueRow {
		return wire.SolveFillIssueRow{FillIdx: k, Code: wire.SolveFillExecutionOverlap, IsOperator: operator, ResourceIdx: r, AtUs: s, UntilUs: e}
	}
	checkIssues(t, "执行实占", c, []wire.HeldIssueRow{{HeldIdx: 0, Code: wire.PfSeedBeforeRunStart}}, []wire.SolveFillIssueRow{
		overlap(6, false, 2, at(monday, 11), at(monday, 12)),
		overlap(1, false, 0, at(monday, 9), at(monday, 10)),
		overlap(2, true, 2, at(monday, 9)+half, at(monday, 10)+half),
		overlap(3, false, 1, at(monday, 9)+half, at(monday, 10)+half),
		overlap(7, false, 1, at(monday, 12), at(monday, 13)),
		{FillIdx: 9, Code: wire.SolveFillHardSeedOverlap},
	})
}

// TestFillLateIssuesGolden 是 S2～S4 的可读黄金：用了可用时刻不明的资源（先于硬底重叠）；与非确认完工的正长自制硬底占用严格相交（续占
// 按尾段；首尾相接、零时长候选与零时长硬底都不算）；越过可达固定前道完工或固定后道首开。与组硬底周期相同的合并外协组成员候选没有
// 问题（与之不同的候选在准入就被拒绝，见 TestAdmitFrameFillGroupSpans）。
func TestFillLateIssuesGolden(t *testing.T) {
	const half = hourUs / 2
	c := newFillCase()
	c.req.SolveUnproven = []wire.SolveUnprovenRow{{ResourceIdx: 2}, {IsOperator: true, ResourceIdx: 2}}
	pin := c.seed(wire.SolveSeedPinned, 0, 0, at(monday, 10), at(monday, 12), nil)
	c.seed(wire.SolveSeedContinuation, 1, 1, at(monday, 13), at(monday, 15),
		[]wire.SolveSeedSegRow{fillSeg1(1, 1, at(monday, 9), at(monday, 10)), fillSeg1(1, 1, at(monday, 13), at(monday, 15))})
	g := c.group(2 * hourUs)
	c.member(g, wire.SolveOpHardSeed, wire.SolveSeedPinned, at(monday, 9), at(monday, 11))
	c.seed(wire.SolveSeedPinned, 0, 0, at(monday, 12)+half, at(monday, 12)+half, nil)
	unM, unO, unFirst, hitM, hitO, touchS, touchE := c.pending(), c.pending(), c.pending(), c.pending(), c.pending(), c.pending(), c.pending()
	pt := c.point()
	sameSpan := c.member(g, wire.SolveOpPending, 0, 0, 0)
	afterPin, afterPinOK, beforeLater := c.pending(pin), c.pending(pin), c.pending()
	c.seed(wire.SolveSeedPinned, 0, 0, at(monday+1, 9), at(monday+1, 10), nil, beforeLater)
	c.fill(unM, at(monday, 8), at(monday, 9), 2, 0)                       // 0：设备 2 可用时刻不明
	c.fill(unO, at(monday, 8), at(monday, 9), 0, 2)                       // 1：人员 2 可用时刻不明
	c.fill(touchS, at(monday, 9), at(monday, 10), 0, 0)                   // 2：与钉死种子开工首尾相接
	c.extFill(sameSpan, at(monday, 9), at(monday, 11))                    // 3：与组硬底周期相同
	c.fill(hitM, at(monday, 10), at(monday, 11), 0, 1)                    // 4：设备 0 压上钉死种子
	c.fill(hitO, at(monday, 10), at(monday, 11), 1, 0)                    // 5：人员 0 压上钉死种子
	c.fill(pt, at(monday, 11), at(monday, 11), 0, 0)                      // 6：零时长候选
	c.fill(afterPin, at(monday, 11), at(monday, 12), 1, 1)                // 7：早于钉死前道完工
	c.fill(touchE, at(monday, 12), at(monday, 13), 0, 0)                  // 8：与钉死种子完工首尾相接，跨过零时长硬底
	c.fill(afterPinOK, at(monday, 12), at(monday, 13), 1, 1)              // 9：恰在钉死前道完工，与续占尾段首尾相接
	c.fill(unFirst, at(monday, 13), at(monday, 14), 1, 2)                 // 10：人员 2 不明，先于设备 1 压上续占尾段
	c.fill(beforeLater, at(monday+1, 8)+half, at(monday+1, 9)+half, 1, 1) // 11：晚于钉死后道开工
	checkIssues(t, "硬底复核", c, nil, []wire.SolveFillIssueRow{
		{FillIdx: 0, Code: wire.SolveFillResourceIntervalUnknown},
		{FillIdx: 1, Code: wire.SolveFillResourceIntervalUnknown},
		{FillIdx: 4, Code: wire.SolveFillHardSeedOverlap},
		{FillIdx: 5, Code: wire.SolveFillHardSeedOverlap},
		{FillIdx: 7, Code: wire.SolveFillPredecessorOrder},
		{FillIdx: 10, Code: wire.SolveFillResourceIntervalUnknown},
		{FillIdx: 11, Code: wire.SolveFillPredecessorOrder},
	})
}
