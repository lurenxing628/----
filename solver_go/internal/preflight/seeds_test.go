package preflight

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// seedWorld 是保留种子复核的基准帧：行 0 → 行 1，行 0 已完工、受保护必出（处置是周一 09:00–10:00 的实际开完工）；行 1 是待排
// 自制工序，钉死种子在机台 0、人员 0 上周一 10:00–11:00、工时 1h——它本身没有任何问题。
func seedWorld() *world {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	a := w.op()
	b := w.op(a)
	w.internal(a, hourUs, 0, 0)
	w.mandatory(a)
	w.ledger(a, wire.PfLedgerCompleted, at(monday, 9), at(monday, 10), 0, 0)
	w.internal(b, hourUs, 0, 0)
	w.seed(b, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11), hourUs, 0, 0)
	return w
}

func issue(code wire.PfSeedCode) wire.HeldIssueRow { return wire.HeldIssueRow{Code: code} }

// unreported 让行 0 成为没有报工的前道：去掉它的处置，按待排自制行分类。
func unreported(w *world) {
	w.req.PfLedger = nil
	w.status(0, wire.PfEligible, 0)
	w.req.PfChain[0].Mandatory = false
}

// TestSeedIssuePriority：每个问题码至少一例，并锁定 model.HeldProblem 的优先链与各比较的相等边界；前道完工下界取前道处置的确认
// 完工、续占预计完工或未报工派生成员的组实际周期止点（派生成员的种子只核周期见 TestSeedMergedExternalCycle，钉死批次与不重排时段
// 种子按来源核排产起点见 TestSeedRunStartBySource）。
func TestSeedIssuePriority(t *testing.T) {
	const us = int64(1)
	// atMidnight 改成全天班，让种子在周二零点开工 1h。
	atMidnight := func(w *world, s *wire.PfSeedRow) {
		w.req.CalPeriods = []wire.CalPeriodRow{{LowMin: 0, HighMin: 24 * 60}}
		s.StartUs, s.EndUs = midnight(monday+1), midnight(monday+1)+hourUs
	}
	cases := []struct {
		name  string
		spoil func(w *world, s *wire.PfSeedRow)
		want  []wire.HeldIssueRow
	}{
		{"基准种子没有问题", func(w *world, s *wire.PfSeedRow) {}, nil},
		{"钉死种子早于排产起点", func(w *world, s *wire.PfSeedRow) {
			atMidnight(w, s)
			s.StartUs, s.EndUs = s.StartUs-us, s.EndUs-us
			w.req.WindowStartUs = midnight(monday + 1)
		}, []wire.HeldIssueRow{issue(wire.PfSeedBeforeRunStart)}},
		{"钉死种子恰在排产起点", func(w *world, s *wire.PfSeedRow) {
			atMidnight(w, s)
			w.req.WindowStartUs = midnight(monday + 1)
		}, nil},
		{"早于前道完工", func(w *world, s *wire.PfSeedRow) { w.req.PfLedger[0].EndUs = s.StartUs + us }, []wire.HeldIssueRow{
			{Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: 0, AtUs: at(monday, 10) + us, PredBasis: wire.PfFinishCompleted},
		}},
		{"前道正在加工按预计完工", func(w *world, s *wire.PfSeedRow) {
			w.req.PfLedger = nil
			w.ledger(0, wire.PfLedgerContinuation, at(monday, 9), at(monday, 10)+30*minuteUs, 0, 0)
		}, []wire.HeldIssueRow{{Code: wire.PfSeedPredecessorFinish, AtUs: at(monday, 10) + 30*minuteUs, PredBasis: wire.PfFinishContinuation}}},
		{"前道没有报工不设下界", func(w *world, s *wire.PfSeedRow) { unreported(w) }, nil},
		{"前道是未报工派生成员按组实际周期止点设下界", func(w *world, s *wire.PfSeedRow) {
			unreported(w)
			w.external(0, 2*hourUs+us)
			w.group(0, 3)
			w.mandatory(0)
			w.cycle(0, at(monday, 8), at(monday, 10)+us)
		}, []wire.HeldIssueRow{{Code: wire.PfSeedPredecessorFinish, AtUs: at(monday, 10) + us, PredBasis: wire.PfFinishMergedExternal}}},
		{"派生周期止点恰在开工时不算", func(w *world, s *wire.PfSeedRow) {
			unreported(w)
			w.external(0, 2*hourUs)
			w.group(0, 3)
			w.mandatory(0)
			w.cycle(0, at(monday, 8), at(monday, 10))
		}, nil},
		{"异组合并外协前道照设下界", func(w *world, s *wire.PfSeedRow) {
			w.externalSeed(0, hourUs)
			w.external(0, hourUs)
			w.group(0, 3)
			w.group(1, 4)
			w.req.PfLedger[0].EndUs = at(monday, 12)
		}, []wire.HeldIssueRow{{Code: wire.PfSeedPredecessorFinish, AtUs: at(monday, 12)}}},
		// 自制原安排所在批次在正式计划里、工序资料改不动，只有外协原安排会有资料缺口（如供应商停用）；宿主按资料缺口把
		// 链路行分类为阻断。
		{"外协原安排资料缺口", func(w *world, s *wire.PfSeedRow) {
			w.externalSeed(0, hourUs)
			s.FieldGaps = true
			w.status(int(s.OpIdx), wire.PfBlocked, wire.PfIssueOther)
		}, []wire.HeldIssueRow{issue(wire.PfSeedResourceInvalid)}},
		{"计划资质缺授权", func(w *world, s *wire.PfSeedRow) { w.req.QualAuthorizations = nil }, []wire.HeldIssueRow{
			{Code: wire.PfSeedResourceInvalid, Gaps: 1 << wire.ViolationMachineAuthorizationMissing},
		}},
		{"物料被拦", func(w *world, s *wire.PfSeedRow) { s.MaterialBlocked = true }, []wire.HeldIssueRow{issue(wire.PfSeedMaterialLate)}},
		{"早于物料到齐日", func(w *world, s *wire.PfSeedRow) { s.HasMaterialDay, s.MaterialDay = true, monday+1 }, []wire.HeldIssueRow{issue(wire.PfSeedMaterialLate)}},
		{"物料到齐日当天可以", func(w *world, s *wire.PfSeedRow) { s.HasMaterialDay, s.MaterialDay = true, monday }, nil},
		{"物料到齐日零点开工可以", func(w *world, s *wire.PfSeedRow) {
			atMidnight(w, s)
			s.HasMaterialDay, s.MaterialDay = true, monday+1
		}, nil},
		{"齐套日零点开工可以", func(w *world, s *wire.PfSeedRow) {
			atMidnight(w, s)
			s.HasReadyDay, s.ReadyDay = true, monday+1
		}, nil},
		{"早于齐套日", func(w *world, s *wire.PfSeedRow) { s.HasReadyDay, s.ReadyDay = true, monday+1 }, []wire.HeldIssueRow{issue(wire.PfSeedBeforeReadyDate)}},
		{"物料先于齐套", func(w *world, s *wire.PfSeedRow) {
			s.HasReadyDay, s.ReadyDay, s.MaterialBlocked = true, monday+1, true
		}, []wire.HeldIssueRow{issue(wire.PfSeedMaterialLate)}},
		{"资质先于物料", func(w *world, s *wire.PfSeedRow) {
			w.req.QualAuthorizations = nil
			s.MaterialBlocked = true
		}, []wire.HeldIssueRow{{Code: wire.PfSeedResourceInvalid, Gaps: 1 << wire.ViolationMachineAuthorizationMissing}}},
		{"前道先于资质", func(w *world, s *wire.PfSeedRow) {
			w.req.QualAuthorizations = nil
			w.req.PfLedger[0].EndUs = at(monday, 12)
		}, []wire.HeldIssueRow{{Code: wire.PfSeedPredecessorFinish, AtUs: at(monday, 12)}}},
		{"起日前先于前道", func(w *world, s *wire.PfSeedRow) {
			w.req.WindowStartUs = midnight(monday + 1)
			w.req.PfLedger[0].EndUs = at(monday, 12)
		}, []wire.HeldIssueRow{issue(wire.PfSeedBeforeRunStart)}},
		{"压上停机", func(w *world, s *wire.PfSeedRow) {
			w.req.Downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 10) + us, EndUs: at(monday, 12)}}
		}, []wire.HeldIssueRow{{Code: wire.PfSeedDowntimeConflict, AtUs: at(monday, 10) + us, UntilUs: at(monday, 12)}}},
		{"停机首尾相接不算", func(w *world, s *wire.PfSeedRow) {
			w.req.Downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 11), EndUs: at(monday, 12)}}
		}, nil},
		{"停机先于日历", func(w *world, s *wire.PfSeedRow) {
			s.EndUs += us
			w.req.Downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 9), EndUs: at(monday, 10) + us}}
		}, []wire.HeldIssueRow{{Code: wire.PfSeedDowntimeConflict, AtUs: at(monday, 9), UntilUs: at(monday, 10) + us}}},
		{"日历重算对不上", func(w *world, s *wire.PfSeedRow) { s.EndUs += us }, []wire.HeldIssueRow{issue(wire.PfSeedCalendarConflict)}},
		{"人员绑定失效班次时日历推不出", func(w *world, s *wire.PfSeedRow) {
			w.req.CalOperators[0].Shift = wire.CalShiftInvalid
		}, []wire.HeldIssueRow{issue(wire.PfSeedCalendarUnproven)}},
		{"零工时点事件成立", func(w *world, s *wire.PfSeedRow) { s.EndUs, s.WorkUs = s.StartUs, 0 }, nil},
		{"零工时点事件班外吸附", func(w *world, s *wire.PfSeedRow) {
			s.StartUs, s.EndUs, s.WorkUs = at(monday, 17), at(monday, 17), 0
		}, []wire.HeldIssueRow{{Code: wire.PfSeedPointConflict, AtUs: at(monday+1, 8)}}},
		{"默认时段集为空时零工时点事件推不出", func(w *world, s *wire.PfSeedRow) {
			w.req.CalPeriodSets, w.req.CalPeriods = []wire.CalPeriodSetRow{{Count: 0}}, nil
			s.EndUs, s.WorkUs = s.StartUs, 0
		}, []wire.HeldIssueRow{issue(wire.PfSeedCalendarUnproven)}},
		{"零时长安排不核停机", func(w *world, s *wire.PfSeedRow) {
			s.EndUs, s.WorkUs = s.StartUs, 0
			w.req.Downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 9), EndUs: at(monday, 12)}}
		}, nil},
		{"外协原安排过了齐套即无问题：按标准周期跨过下班、压着停机也不核计划资质与本厂日历", func(w *world, s *wire.PfSeedRow) {
			w.externalSeed(0, 2*hourUs)
			w.req.QualAuthorizations = nil
			s.StartUs, s.EndUs = at(monday, 15), at(monday, 17)
			w.req.Downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 9), EndUs: at(monday, 18)}}
		}, nil},
		{"外协原安排也核齐套", func(w *world, s *wire.PfSeedRow) {
			w.externalSeed(0, hourUs)
			s.HasReadyDay, s.ReadyDay = true, monday+1
		}, []wire.HeldIssueRow{issue(wire.PfSeedBeforeReadyDate)}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w := seedWorld()
			c.spoil(w, &w.req.PfSeeds[0])
			if got := run(t, w).SeedIssues; !slices.Equal(got, c.want) {
				t.Fatalf("种子问题 %+v，期望 %+v", got, c.want)
			}
		})
	}
}

// TestSeedPredecessorConfirmedUnresolved：前道台账已确认完工而重排处置未证（正工时同刻完工报工）时，它的确认完工仍是同批后道保留
// 种子的前道完工下界，依据是确认完工。行 0 是无关工序；前道 pred 正工时却在周一 10:00 同刻完工报工（首开与确认完工都是 10:00），
// 台账完工有效，受保护必出；后道的不重排时段原安排在周一 09:00–09:45。
func TestSeedPredecessorConfirmedUnresolved(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	w.op()
	pred := w.op()
	succ := w.op(pred)
	w.internal(pred, hourUs, 0, 0)
	w.unresolved(pred, wire.PfLedgerConfirmedUnresolved, at(monday, 10), at(monday, 10))
	w.internal(succ, 45*minuteUs, 0, 0)
	w.seed(succ, wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 9)+45*minuteUs, 45*minuteUs, 0, 0)
	want := []wire.HeldIssueRow{{
		Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(pred), AtUs: at(monday, 10), PredBasis: wire.PfFinishCompleted,
	}}
	if got := run(t, w).SeedIssues; !slices.Equal(got, want) {
		t.Fatalf("种子问题 %+v，期望 %+v", got, want)
	}
}

// TestSeedRunStartBySource：Evaluate 的保留种子只来自钉死批次与不重排时段。钉死批次的原安排早于排产起点 1µs 即报起日前未报工、
// 恰在起点不报；不重排时段保留止点晚于排产起点的原安排，开工可以早于起点，不核排产起点。排产起点是起日零点，日历改成全天班。
func TestSeedRunStartBySource(t *testing.T) {
	start := midnight(monday + 1)
	cases := []struct {
		name    string
		source  wire.PfSeedSource
		startUs int64
		want    []wire.HeldIssueRow
	}{
		{"钉死批次早于排产起点", wire.PfSeedBatchPinned, start - 1, []wire.HeldIssueRow{issue(wire.PfSeedBeforeRunStart)}},
		{"钉死批次恰在排产起点", wire.PfSeedBatchPinned, start, nil},
		{"不重排时段跨过排产起点", wire.PfSeedFreezeWindow, start - 30*minuteUs, nil},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w := newWorld(wire.PreflightModeEvaluate, 1, 1)
			w.req.CalPeriods = []wire.CalPeriodRow{{LowMin: 0, HighMin: 24 * 60}}
			w.req.WindowStartUs = start
			row := w.op()
			w.internal(row, hourUs, 0, 0)
			w.seed(row, c.source, c.startUs, c.startUs+hourUs, hourUs, 0, 0)
			if got := run(t, w).SeedIssues; !slices.Equal(got, c.want) {
				t.Fatalf("种子问题 %+v，期望 %+v", got, c.want)
			}
		})
	}
}

// TestSeedPredecessorBoundTopTwo：线性工艺链上前道完工下界取可达异组最晚完工（(完工, 工序序号) 更大者），同组前道跳过并改取
// 次晚异组端点，同刻完工时工序序号大者胜（同组合并周期破平见 TestSeedPredecessorMergedExternalGroup）。
func TestSeedPredecessorBoundTopTwo(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	a := w.op()
	b := w.op(a)
	c := w.op(b)
	d := w.op(c)
	for _, row := range []int{a, b} {
		w.internal(row, hourUs, 0, 0)
		w.mandatory(row)
	}
	w.ledger(a, wire.PfLedgerCompleted, at(monday, 8), at(monday, 11), 0, 0)
	w.ledger(b, wire.PfLedgerCompleted, at(monday, 8), at(monday, 10), 0, 0)
	w.internal(c, hourUs, 0, 0)
	w.internal(d, hourUs, 0, 0)
	w.seed(c, wire.PfSeedBatchPinned, at(monday, 9), at(monday, 10), hourUs, 0, 0)
	w.seed(d, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11), hourUs, 0, 0)
	want := []wire.HeldIssueRow{
		{HeldIdx: 0, Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(a), AtUs: at(monday, 11)},
		{HeldIdx: 1, Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(a), AtUs: at(monday, 11)},
	}
	if got := run(t, w).SeedIssues; !slices.Equal(got, want) {
		t.Fatalf("种子问题 %+v，期望 %+v", got, want)
	}
	// 同刻完工时工序序号大者更晚：b（序号 2）压过 a（序号 1）。
	w.req.PfLedger[a].EndUs = at(monday, 10)
	want = []wire.HeldIssueRow{{HeldIdx: 0, Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(b), AtUs: at(monday, 10)}}
	if got := run(t, w).SeedIssues; !slices.Equal(got, want) {
		t.Fatalf("同刻完工 %+v，期望 %+v", got, want)
	}
	// 异组 TopTwo：线性链 a(无组 11:00) → b(组 7 正工时同刻确认完工、重排处置未证 12:00，宿主不给同组未报工成员派生组周期) →
	// c(组 7 种子 09:00–13:00，与 b 共享组周期 4h) → d(无组 种子 10:00–11:00)；c 跳过同组 b 取异组次槽 a(11:00)，d 取首槽 b(12:00)。
	w = newWorld(wire.PreflightModeEvaluate, 1, 1)
	a = w.op()
	b = w.op(a)
	c = w.op(b)
	d = w.op(c)
	w.internal(a, hourUs, 0, 0)
	w.mandatory(a)
	w.ledger(a, wire.PfLedgerCompleted, at(monday, 8), at(monday, 11), 0, 0)
	w.external(b, 4*hourUs)
	w.group(b, 7)
	w.unresolved(b, wire.PfLedgerConfirmedUnresolved, at(monday, 12), at(monday, 12))
	w.external(c, 4*hourUs)
	w.group(c, 7)
	w.externalSeed(w.seed(c, wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 13), 0, 0, 0), 4*hourUs)
	w.internal(d, hourUs, 0, 0)
	w.seed(d, wire.PfSeedFreezeWindow, at(monday, 10), at(monday, 11), hourUs, 0, 0)
	want = []wire.HeldIssueRow{
		{HeldIdx: 0, Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(a), AtUs: at(monday, 11), PredBasis: wire.PfFinishCompleted},
		{HeldIdx: 1, Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(b), AtUs: at(monday, 12), PredBasis: wire.PfFinishCompleted},
	}
	if got := run(t, w).SeedIssues; !slices.Equal(got, want) {
		t.Fatalf("异组较晚端点 %+v，期望 %+v", got, want)
	}
}

// TestSeedPredecessorMergedExternalGroup 是同组报工的黄金帧：合并外协组第 10、20 道只有第 10 道报工完工（确认完工即组实际周期止点
// 周一 12:00），第 20 道是未报工派生成员、只由周期承载组实际周期；第 30、40 道的钉死原安排早于组完工。两道前道同刻完工，序号
// 大的第 20 道是下界，完工依据是合并外协组实际周期，而不是“第 20 道实际完工”。
func TestSeedPredecessorMergedExternalGroup(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	g10 := w.op()
	g20 := w.op(g10)
	s30 := w.op(g20)
	s40 := w.op(s30)
	for row, seq := range []int64{10, 20, 30, 40} {
		w.req.PfOps[row].Seq = seq
	}
	for _, row := range []int{g10, g20} {
		w.external(row, 4*hourUs)
		w.group(row, 0)
		w.mandatory(row)
	}
	w.ledger(g10, wire.PfLedgerCompleted, at(monday, 8), at(monday, 12), 0, 0)
	w.cycle(g20, at(monday, 8), at(monday, 12))
	w.internal(s30, hourUs, 0, 0)
	w.internal(s40, hourUs, 0, 0)
	w.seed(s30, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11), hourUs, 0, 0)
	w.seed(s40, wire.PfSeedBatchPinned, at(monday, 11), at(monday, 12), hourUs, 0, 0)
	want := []wire.HeldIssueRow{
		{HeldIdx: 0, Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(g20), AtUs: at(monday, 12), PredBasis: wire.PfFinishMergedExternal},
		{HeldIdx: 1, Code: wire.PfSeedPredecessorFinish, RelatedOpIdx: uint32(g20), AtUs: at(monday, 12), PredBasis: wire.PfFinishMergedExternal},
	}
	if got := run(t, w).SeedIssues; !slices.Equal(got, want) {
		t.Fatalf("种子问题\n%+v\n期望\n%+v", got, want)
	}
}

// TestSeedMergedExternalCycle：Evaluate 的钉死种子落在合并外协组未报工派生成员上时只核与组实际周期一致：一致即放过（不再核起日前
// 与前道完工——原安排早于排产起日，已完工的前道到周一 12:00 才完工），起点或止点差 1µs 即周期冲突。
func TestSeedMergedExternalCycle(t *testing.T) {
	const us = int64(1)
	cases := []struct {
		name           string
		startUs, endUs int64
		want           []wire.HeldIssueRow
	}{
		{"周期一致即放过", at(monday, 10), at(monday, 11), nil},
		{"周期止点不一致", at(monday, 10), at(monday, 11) + us, []wire.HeldIssueRow{issue(wire.PfSeedCycleConflict)}},
		{"周期起点不一致", at(monday, 10) - us, at(monday, 11), []wire.HeldIssueRow{issue(wire.PfSeedCycleConflict)}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w := newWorld(wire.PreflightModeEvaluate, 1, 1)
			w.req.WindowStartUs = midnight(monday + 1)
			done := w.op()
			member := w.op(done)
			w.internal(done, hourUs, 0, 0)
			w.mandatory(done)
			w.ledger(done, wire.PfLedgerCompleted, at(monday, 8), at(monday, 12), 0, 0)
			w.external(member, hourUs)
			w.group(member, 3)
			w.mandatory(member)
			w.cycle(member, c.startUs, c.endUs)
			w.derivedSeed(member, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11))
			if got := run(t, w).SeedIssues; !slices.Equal(got, c.want) {
				t.Fatalf("种子问题 %+v，期望 %+v", got, c.want)
			}
		})
	}
}

// TestSeedOperationExcluded：Evaluate 的第二段——第一段没出问题、输入状态为跳过的种子原安排无法保留。钉死批次里资料有缺口而阻断的
// 前道（后补工序，上一版没排过、没有种子）让后道带前道排除位跳过，后道的钉死种子本身成立，只出第二段；齐套越窗跳过的钉死种子先报
// 第一段的早于齐套日，不重复报；合并外协组派生成员受保护，只核周期。
func TestSeedOperationExcluded(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	gap := w.op()
	excluded := w.op(gap)
	late, member, held := w.op(), w.op(), w.op()
	w.status(gap, wire.PfBlocked, wire.PfIssueOther)
	for _, row := range []int{excluded, late, held} {
		w.internal(row, hourUs, 0, 0)
	}
	w.status(excluded, wire.PfSkipped, wire.PfIssuePredecessorExcluded)
	w.readyAfterWindow(late, afterWindow)
	w.external(member, hourUs)
	w.group(member, 0)
	w.mandatory(member)
	w.cycle(member, at(monday, 9), at(monday, 10))
	excludedSeed := w.seed(excluded, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11), hourUs, 0, 0)
	lateSeed := w.seed(late, wire.PfSeedBatchPinned, at(monday, 11), at(monday, 12), hourUs, 0, 0)
	memberSeed := w.derivedSeed(member, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11))
	w.seed(held, wire.PfSeedBatchPinned, at(monday, 13), at(monday, 14), hourUs, 0, 0)
	want := []wire.HeldIssueRow{
		{HeldIdx: uint32(lateSeed), Code: wire.PfSeedBeforeReadyDate},
		{HeldIdx: uint32(memberSeed), Code: wire.PfSeedCycleConflict},
		{HeldIdx: uint32(excludedSeed), Code: wire.PfSeedOperationExcluded},
	}
	resp := run(t, w)
	if !slices.Equal(resp.SeedIssues, want) || resp.RowStates[held] != (wire.PfRowStateRow{Status: wire.PfEligible, Held: true}) {
		t.Fatalf("种子问题 %+v，期望 %+v；行终态 %+v", resp.SeedIssues, want, resp.RowStates)
	}
}
