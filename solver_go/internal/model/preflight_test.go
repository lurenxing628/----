package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// preflightCalendar 是一帧只带日历与资质目录的预检请求：日历同 calendarFrame，人员资质行每人一行（未声明技能）。
func preflightCalendar(mode wire.PreflightMode, machines, operators []wire.CalResourceState) wire.PreflightRequest {
	cal := calendarFrame(wire.EvalModeValidateOnly, machines, operators)
	return wire.PreflightRequest{
		Mode: mode, MachineCount: cal.MachineCount, OperatorCount: cal.OperatorCount,
		CalFirstDay: cal.CalFirstDay, CalLastDay: cal.CalLastDay, CalPeriodSets: cal.CalPeriodSets, CalPeriods: cal.CalPeriods,
		CalMachines: cal.CalMachines, CalOperators: cal.CalOperators, QualOperators: cal.QualOperators,
		WindowStartUs: at(monday, 0),
	}
}

// preflightOps 是一批分件工序：主线行 0 → 行 1 → 行 2 → 行 3；合并外协组 7 的行 4 → 行 5 是另一支，在行 3 汇合（行 3 的前道是
// 行 2 与行 5）。排序名次按 (批次, 工序号, 工序主键) 是拓扑序。
func preflightOps(req *wire.PreflightRequest) {
	req.PfOps = []wire.PfOpRow{
		{OpID: 10, Seq: 1, RefRank: 0, OrderRank: 0},
		{OpID: 20, Seq: 2, RefRank: 1, OrderRank: 1, PredCount: 1},
		{OpID: 30, Seq: 3, RefRank: 2, OrderRank: 2, PredCount: 1},
		{OpID: 40, Seq: 6, RefRank: 3, OrderRank: 5, PredCount: 2},
		{OpID: 50, Seq: 4, RefRank: 4, OrderRank: 3, HasGroup: true, GroupIdx: 7},
		{OpID: 60, Seq: 5, RefRank: 5, OrderRank: 4, PredCount: 1, HasGroup: true, GroupIdx: 7},
	}
	req.PfPreds = []wire.PfIndexRow{{Idx: 0}, {Idx: 1}, {Idx: 2}, {Idx: 5}, {Idx: 4}}
}

// preflightChain 是排产检查各行的链路行（宿主口径）：行 0 已完工、行 1 在制续占，都受保护必出（宿主对已开工工序不再核资料，行 1
// 的工序没填工种与预设设备人员）；行 2、行 3 是待排自制，行 2 预设的设备已不在目录（带设备缺失位、按自动派工待派），行 3 预设齐全；
// 行 4 已外协回厂完工、行 5 未报工，同属合并外协组 7，都受保护必出（行 5 按组实际周期）。
func preflightChain() []wire.PfChainRow {
	protected := wire.PfChainRow{Status: wire.PfProtected, IssueBits: wire.PfIssueOther, Mandatory: true, ReleaseUs: at(monday, 0)}
	done := protected
	done.HasWorkType, done.WorkTypeIdx, done.HasMachine, done.HasOperator, done.OperatorIdx = true, 5, true, true, 3
	member := protected
	member.External, member.ExtCycleUs = true, 24*hourUs
	return []wire.PfChainRow{
		done,
		protected,
		{
			Status: wire.PfAutoAssignRequired, IssueBits: wire.PfIssueMachineMissing, HasWorkType: true, WorkTypeIdx: 5,
			HasMachine: true, MachineIdx: catalogM - 1, HasOperator: true, OperatorIdx: catalogP - 1, SlotWorkUs: hourUs,
			ReleaseUs: at(monday, 0),
		},
		{HasWorkType: true, WorkTypeIdx: 5, HasMachine: true, HasOperator: true, SlotWorkUs: hourUs, ReleaseUs: at(monday, 0)},
		member,
		member,
	}
}

// evaluateFrame 是一帧带齐 Evaluate 全部表的合法请求；预检各表（周期表除外）有行时至少两行且都合法，机人下标用到目录末位。各表是同一份
// 事实：行 0、行 4 已完工，行 1 在制续占；合并外协组 7 的实际周期就是行 4 的实际开完工，周期表只有未报工的派生成员行 5 一行；行 2、
// 行 3 带钉死种子（种子工时就是占槽工时）；另一批的行 6 是在制已过预计完工的自制工序，处置未定，受保护但不必出（宿主对已开工工序不再
// 核资料）；范围外报工核对得了，所以有范围外占用、未证集合并做资源准入。
func evaluateFrame() wire.PreflightRequest {
	req := preflightCalendar(wire.PreflightModeEvaluate, catalogMachines, catalogOperators)
	preflightOps(&req)
	req.PfOps = append(req.PfOps, wire.PfOpRow{OpID: 70, Seq: 1, RefRank: 6, OrderRank: 6})
	req.WindowEndExclUs = at(monday+3, 0)
	req.AutoAssign, req.ResourceAdmission, req.EvaluateCapacity = true, true, true
	req.Downtimes = []wire.DowntimeInputRow{
		{MachineIdx: 0, StartUs: at(monday, 10), EndUs: at(monday, 11), RowID: 1},
		{MachineIdx: catalogM - 1, StartUs: at(monday, 12), EndUs: at(monday, 13), RowID: 2},
	}
	req.QualMachineTypes = []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 5}}
	req.QualAuthorizations = []wire.RcAuthorizationInputRow{{OperatorIdx: 0, MachineIdx: 0}}
	req.PfChain = append(preflightChain(), wire.PfChainRow{Status: wire.PfProtected, IssueBits: wire.PfIssueOther, ReleaseUs: at(monday, 0)})
	req.PfLedger = []wire.PfLedgerRow{
		{OpIdx: 0, Kind: wire.PfLedgerCompleted, HasFirstStart: true, FirstStartUs: at(monday, 7), StartUs: at(monday, 7), EndUs: at(monday, 8), SegCount: 1},
		{
			OpIdx: 1, Kind: wire.PfLedgerContinuation, HasFirstStart: true, FirstStartUs: at(monday, 8), StartUs: at(monday, 9),
			EndUs: at(monday, 10), HasMachine: true, MachineIdx: catalogM - 1, HasOperator: true, OperatorIdx: catalogP - 1, SegCount: 1,
		},
		{
			OpIdx: 4, Kind: wire.PfLedgerCompleted, HasFirstStart: true, FirstStartUs: at(monday, 8), StartUs: at(monday, 8),
			EndUs: at(monday+1, 8),
		},
		{OpIdx: 6, Kind: wire.PfLedgerUnresolved, HasFirstStart: true, FirstStartUs: at(monday, 8)},
	}
	req.PfFrozenSegs = []wire.PfFrozenSegRow{
		{StartUs: at(monday, 7), EndUs: at(monday, 8), OperatorIdx: 3},
		{StartUs: at(monday, 8), EndUs: at(monday, 9), MachineIdx: catalogM - 1, OperatorIdx: catalogP - 1},
	}
	req.PfCycles = []wire.PfCycleRow{{OpIdx: 5, StartUs: at(monday, 8), EndUs: at(monday+1, 8)}}
	req.PfSeeds = []wire.PfSeedRow{
		{
			OpIdx: 2, StartUs: at(monday, 11), EndUs: at(monday, 12), HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 3,
			HasWorkType: true, WorkTypeIdx: 5, WorkUs: hourUs,
		},
		{
			OpIdx: 3, StartUs: at(monday+1, 9), EndUs: at(monday+1, 10), HasMachine: true, MachineIdx: 0, HasOperator: true,
			OperatorIdx: catalogP - 1, HasWorkType: true, WorkTypeIdx: 5, WorkUs: hourUs,
		},
	}
	req.PfOutside = []wire.PfOutsideRow{
		{OpID: 99, StartUs: at(monday, 6), EndUs: at(monday, 7)},
		{OpID: 98, StartUs: at(monday, 6), EndUs: at(monday, 7), MachineIdx: catalogM - 1, OperatorIdx: catalogP - 1},
	}
	req.PfUnprovenMachines = []wire.PfUnprovenMachineRow{{MachineIdx: 0}, {MachineIdx: catalogM - 1}}
	req.PfUnprovenOperators = []wire.PfUnprovenOperatorRow{{OperatorIdx: 1}, {OperatorIdx: catalogP - 1}}
	return req
}

// diagnoseFrame 是一帧合法的跳过硬因诊断请求：这批齐套越窗，待排的行 2、行 3 跳过（行 3 另带前道排除位）、自次日零点放行；已开工
// 与合并外协组的工序按执行种子定型，待排行的固定放行取可达前道的最晚固定完工；未证集合同排产检查。
func diagnoseFrame() wire.PreflightRequest {
	full := evaluateFrame()
	req := preflightCalendar(wire.PreflightModeDiagnoseSkipped, catalogMachines, catalogOperators)
	preflightOps(&req)
	req.AutoAssign = true
	req.PfChain = preflightChain()
	for _, row := range []int{2, 3} {
		c := &req.PfChain[row]
		c.Status, c.IssueBits, c.ReleaseUs = wire.PfSkipped, c.IssueBits|wire.PfIssueWindowSkip, at(monday+1, 0)
	}
	req.PfChain[3].IssueBits |= wire.PfIssuePredecessorExcluded
	done, eta, cycleEnd := full.PfLedger[0].EndUs, full.PfLedger[1].EndUs, full.PfCycles[0].EndUs
	req.PfFixed = []wire.PfFixedRow{
		{Seeded: true, SeedEndUs: done}, {Seeded: true, SeedEndUs: eta},
		{HasRelease: true, ReleaseUs: eta}, {HasRelease: true, ReleaseUs: cycleEnd},
		{Seeded: true, SeedEndUs: cycleEnd}, {Seeded: true, SeedEndUs: cycleEnd},
	}
	req.PfUnprovenMachines, req.PfUnprovenOperators = full.PfUnprovenMachines, full.PfUnprovenOperators
	return req
}

func mustAdmitPreflight(t *testing.T, req wire.PreflightRequest) PreflightEnv {
	t.Helper()
	env, rejection, ok := AdmitPreflight(req)
	if !ok {
		t.Fatalf("合法请求被拒：%+v", rejection)
	}
	return env
}

func expectPreflightRejection(t *testing.T, req wire.PreflightRequest, code wire.RejectCode, idx uint32) {
	t.Helper()
	_, rejection, ok := AdmitPreflight(req)
	if ok {
		t.Fatalf("应拒绝 %v（行 %d），却通过了", code, idx)
	}
	if want := (wire.AdmissionRejection{Code: code, SubjectIdx: idx}); rejection != want {
		t.Fatalf("拒绝 %+v，期望 %+v", rejection, want)
	}
}

func TestAdmitPreflightAcceptsEveryModeFrame(t *testing.T) {
	// 纯外协的跳过诊断帧：一批两道外协齐套越窗跳过，后道另带前道排除位；没有自制链路行，不带人员资质行。
	pureExternal := preflightCalendar(wire.PreflightModeDiagnoseSkipped, catalogMachines, catalogOperators)
	pureExternal.PfOps = []wire.PfOpRow{{OpID: 10, Seq: 1}, {OpID: 20, Seq: 2, RefRank: 1, OrderRank: 1, PredCount: 1}}
	pureExternal.PfPreds = []wire.PfIndexRow{{Idx: 0}}
	skipped := wire.PfChainRow{Status: wire.PfSkipped, IssueBits: wire.PfIssueWindowSkip, External: true, ExtCycleUs: 24 * hourUs, ReleaseUs: at(monday+1, 0)}
	excluded := skipped
	excluded.IssueBits |= wire.PfIssuePredecessorExcluded
	pureExternal.PfChain = []wire.PfChainRow{skipped, excluded}
	pureExternal.PfFixed = make([]wire.PfFixedRow, 2)
	pureExternal.AutoAssign, pureExternal.QualOperators = true, nil
	noCapacity := evaluateFrame()
	noCapacity.EvaluateCapacity, noCapacity.WindowEndExclUs = false, 0
	noSeeds := evaluateFrame()
	noSeeds.PfSeeds = nil
	// 行 6 正工时却在 09:00 同刻完工报工，台账完工有效而重排处置未证：受保护必出，只带确认完工（首开即这一刻），不带机人。
	confirmed := evaluateFrame()
	confirmed.PfChain[6].Mandatory = true
	confirmed.PfLedger[3] = wire.PfLedgerRow{
		OpIdx: 6, Kind: wire.PfLedgerConfirmedUnresolved, HasFirstStart: true, FirstStartUs: at(monday, 9), EndUs: at(monday, 9),
	}
	for name, req := range map[string]wire.PreflightRequest{
		"Evaluate": evaluateFrame(), "DiagnoseSkipped": diagnoseFrame(), "纯外协不带人员资质行": pureExternal,
		"Evaluate 不算产能": noCapacity, "Evaluate 没有种子、仍带周期": noSeeds, "Evaluate 带确认完工而处置未证的台账行": confirmed,
	} {
		t.Run(name, func(t *testing.T) { mustAdmitPreflight(t, req) })
	}
}

// 模式外的表塞进一行、或模式外的标量非零，都按模式越界拒绝：执行处置、历史段、范围外占用、周期、种子、停机、资源准入与产能概览
// 只属 Evaluate，固定窗只属 DiagnoseSkipped；排产止日只在要算产能概览时非零。
func TestAdmitPreflightRejectsTablesOutsideMode(t *testing.T) {
	cases := []struct {
		name  string
		frame func() wire.PreflightRequest
		fill  func(r *wire.PreflightRequest)
	}{
		{"DiagnoseSkipped 带周期", diagnoseFrame, func(r *wire.PreflightRequest) { r.PfCycles = []wire.PfCycleRow{{}} }},
		{"DiagnoseSkipped 带种子", diagnoseFrame, func(r *wire.PreflightRequest) { r.PfSeeds = []wire.PfSeedRow{{}} }},
		{"DiagnoseSkipped 带停机", diagnoseFrame, func(r *wire.PreflightRequest) { r.Downtimes = evaluateFrame().Downtimes }},
		{"DiagnoseSkipped 带处置", diagnoseFrame, func(r *wire.PreflightRequest) { r.PfLedger = []wire.PfLedgerRow{{}} }},
		{"DiagnoseSkipped 带历史段", diagnoseFrame, func(r *wire.PreflightRequest) { r.PfFrozenSegs = []wire.PfFrozenSegRow{{}} }},
		{"DiagnoseSkipped 带范围外占用", diagnoseFrame, func(r *wire.PreflightRequest) { r.PfOutside = []wire.PfOutsideRow{{}} }},
		{"DiagnoseSkipped 要资源准入", diagnoseFrame, func(r *wire.PreflightRequest) { r.ResourceAdmission = true }},
		{"DiagnoseSkipped 要产能", diagnoseFrame, func(r *wire.PreflightRequest) { r.EvaluateCapacity = true }},
		{"DiagnoseSkipped 带排产止日", diagnoseFrame, func(r *wire.PreflightRequest) { r.WindowEndExclUs = 1 }},
		{"Evaluate 不算产能却带排产止日", evaluateFrame, func(r *wire.PreflightRequest) { r.EvaluateCapacity = false }},
		{"Evaluate 带固定窗", evaluateFrame, func(r *wire.PreflightRequest) { r.PfFixed = make([]wire.PfFixedRow, 3) }},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := c.frame()
			c.fill(&req)
			expectPreflightRejection(t, req, wire.RejectInvalidMode, 0)
		})
	}
}

func TestAdmitPreflightRejectsMalformedCounts(t *testing.T) {
	cases := []struct {
		name  string
		frame func() wire.PreflightRequest
		spoil func(r *wire.PreflightRequest)
	}{
		{"Evaluate 链路少一行", evaluateFrame, func(r *wire.PreflightRequest) { r.PfChain = r.PfChain[:2] }},
		{"Evaluate 只有种子不带链路", evaluateFrame, func(r *wire.PreflightRequest) { r.PfChain = nil }},
		{"DiagnoseSkipped 链路多一行", diagnoseFrame, func(r *wire.PreflightRequest) { r.PfChain = append(r.PfChain, wire.PfChainRow{}) }},
		{"DiagnoseSkipped 固定窗少一行", diagnoseFrame, func(r *wire.PreflightRequest) { r.PfFixed = r.PfFixed[:2] }},
		{"前道计数多于前道表", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[2].PredCount = 2 }},
		{"前道计数少于前道表", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[2].PredCount = 0 }},
		{"历史段计数多于历史段表", evaluateFrame, func(r *wire.PreflightRequest) { r.PfLedger[1].SegCount = 2 }},
		{"历史段计数少于历史段表", evaluateFrame, func(r *wire.PreflightRequest) { r.PfLedger[1].SegCount = 0 }},
		{"人员资质行少一行", evaluateFrame, func(r *wire.PreflightRequest) { r.QualOperators = r.QualOperators[1:] }},
		{"人员资质行多一行", evaluateFrame, func(r *wire.PreflightRequest) {
			r.QualOperators = append(r.QualOperators, wire.RcOperatorInputRow{})
		}},
		{"有自制链路行却没有人员资质行", diagnoseFrame, func(r *wire.PreflightRequest) { r.QualOperators = nil }},
		{"链路行都外协却有自制种子而没有人员资质行", evaluateFrame, func(r *wire.PreflightRequest) {
			r.QualOperators = nil
			for i := range r.PfChain {
				r.PfChain[i].External = true
			}
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := c.frame()
			c.spoil(&req)
			expectPreflightRejection(t, req, wire.RejectMalformedBody, 0)
		})
	}
	// 全厂目录的 Evaluate 帧里链路行与保留种子都是外协：本帧没有自制行，宿主不编资质四表；没有续占与自制占机种子，也就没有停机表、
	// 没有计划段可扫，历史段与范围外占用都不编（未证集合与资源准入照常）。从 evaluateFrame 出发只改必须是自制才合法的行：各链路行
	// 改为外协（不带预设设备人员与资源缺失位、不占槽，自动派工行转待排）；行 0 是外协已完工，外协报工没有历史段；行 1 的在制续占只属
	// 自制，改为已发外协未回厂（处置未定、不带机人、不必出）；行 6 同样是外协未回厂；行 2、行 3 的种子是不带设备人员的外协原安排。
	t.Run("链路行与保留种子都是外协时可以不带人员资质行", func(t *testing.T) {
		req := evaluateFrame()
		req.Downtimes, req.QualMachineTypes, req.QualAuthorizations, req.QualOperators = nil, nil, nil, nil
		for i := range req.PfChain {
			c := &req.PfChain[i]
			c.External, c.HasMachine, c.MachineIdx, c.HasOperator, c.OperatorIdx, c.SlotWorkUs = true, false, 0, false, 0, 0
			c.IssueBits &^= gapMachine | gapOperator | gapSkill | gapAuth
			if c.ExtCycleUs == 0 {
				c.ExtCycleUs = hourUs
			}
			if c.Status == wire.PfAutoAssignRequired {
				c.Status = wire.PfEligible
			}
		}
		req.PfChain[1].Mandatory = false
		req.PfLedger[0].SegCount = 0
		req.PfLedger[1] = wire.PfLedgerRow{OpIdx: 1, Kind: wire.PfLedgerUnresolved, HasFirstStart: true, FirstStartUs: at(monday, 8)}
		req.PfFrozenSegs, req.PfOutside = nil, nil
		for i := range req.PfSeeds {
			s := &req.PfSeeds[i]
			s.External, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx = true, false, 0, false, 0
		}
		mustAdmitPreflight(t, req)
	})
}

func TestAdmitPreflightPassesCatalogRejections(t *testing.T) {
	req := evaluateFrame()
	req.Downtimes[1].MachineIdx = catalogM
	expectPreflightRejection(t, req, wire.RejectInvalidDowntimeRow, 1)
	req = evaluateFrame()
	req.QualAuthorizations = []wire.RcAuthorizationInputRow{{OperatorIdx: 1}, {OperatorIdx: 0}}
	expectPreflightRejection(t, req, wire.RejectInvalidRcAuthorization, 1)
}

// 每条用例从合法帧出发只改坏下标 1 的行（或第 1 条前道；周期表只有一行，周期用例追加一条坏行作下标 1），拒绝码与 SubjectIdx 都要
// 对上。
func TestAdmitPreflightRejectsRows(t *testing.T) {
	cases := []struct {
		name  string
		frame func() wire.PreflightRequest
		spoil func(r *wire.PreflightRequest)
		code  wire.RejectCode
	}{
		{"工序引用名次越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[1].RefRank = uint32(len(r.PfOps)) }, wire.RejectInvalidPfOp},
		{"工序引用名次重复", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[1].RefRank = 0 }, wire.RejectInvalidPfOp},
		{"工序排序名次越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[1].OrderRank = uint32(len(r.PfOps)) }, wire.RejectInvalidPfOp},
		{"工序排序名次重复", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[1].OrderRank = 0 }, wire.RejectInvalidPfOp},
		{"无组却带组号", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[1].GroupIdx = 7 }, wire.RejectInvalidPfOp},
		{"前道越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfPreds[1].Idx = uint32(len(r.PfOps)) }, wire.RejectInvalidPfPred},
		{"前道是自己", evaluateFrame, func(r *wire.PreflightRequest) { r.PfPreds[1].Idx = 2 }, wire.RejectInvalidPfPred},
		{"前道名次在后", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[1].OrderRank, r.PfOps[2].OrderRank = 2, 1 }, wire.RejectInvalidPfPred},
		{"链路设备越界", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfChain[1] = wire.PfChainRow{HasMachine: true, MachineIdx: catalogM}
		}, wire.RejectInvalidPfChain},
		{"链路无设备却带下标", evaluateFrame, func(r *wire.PreflightRequest) { r.PfChain[1].MachineIdx = 1 }, wire.RejectInvalidPfChain},
		{"链路人员越界", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfChain[1] = wire.PfChainRow{HasOperator: true, OperatorIdx: catalogP}
		}, wire.RejectInvalidPfChain},
		{"链路无工种却带工种号", evaluateFrame, func(r *wire.PreflightRequest) { r.PfChain[1].WorkTypeIdx = 5 }, wire.RejectInvalidPfChain},
		{"处置工序越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfLedger[1].OpIdx = uint32(len(r.PfOps)) }, wire.RejectInvalidPfLedger},
		{"处置工序主键不升序", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOps[1].OpID = 10 }, wire.RejectInvalidPfLedger},
		{"续占缺实际人员", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfLedger[1].HasOperator, r.PfLedger[1].OperatorIdx = false, 0
		}, wire.RejectInvalidPfLedger},
		{"续占尾段零长", evaluateFrame, func(r *wire.PreflightRequest) { r.PfLedger[1].EndUs = r.PfLedger[1].StartUs }, wire.RejectInvalidPfLedger},
		{"续占实际设备越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfLedger[1].MachineIdx = catalogM }, wire.RejectInvalidPfLedger},
		{"续占实际人员越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfLedger[1].OperatorIdx = catalogP }, wire.RejectInvalidPfLedger},
		{"非续占带实际设备", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfLedger[1].Kind = wire.PfLedgerPaused
		}, wire.RejectInvalidPfLedger},
		{"确认完工而处置未证带实际设备人员", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfLedger[1].Kind = wire.PfLedgerConfirmedUnresolved
		}, wire.RejectInvalidPfLedger},
		{"历史段设备越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfFrozenSegs[1].MachineIdx = catalogM }, wire.RejectInvalidPfFrozenSegment},
		{"历史段人员越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfFrozenSegs[1].OperatorIdx = catalogP }, wire.RejectInvalidPfFrozenSegment},
		{"周期工序越界", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfCycles = append(r.PfCycles, wire.PfCycleRow{OpIdx: uint32(len(r.PfOps))})
		}, wire.RejectInvalidPfCycle},
		{"周期工序重复", evaluateFrame, func(r *wire.PreflightRequest) { r.PfCycles = append(r.PfCycles, r.PfCycles[0]) }, wire.RejectInvalidPfCycle},
		{"种子工序越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfSeeds[1].OpIdx = uint32(len(r.PfOps)) }, wire.RejectInvalidPfSeed},
		{"种子工序重复", evaluateFrame, func(r *wire.PreflightRequest) { r.PfSeeds[1].OpIdx = r.PfSeeds[0].OpIdx }, wire.RejectInvalidPfSeed},
		{"种子设备越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfSeeds[1].MachineIdx = catalogM }, wire.RejectInvalidPfSeed},
		{"种子人员越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfSeeds[1].OperatorIdx = catalogP }, wire.RejectInvalidPfSeed},
		{"种子无工种却带工种号", evaluateFrame, func(r *wire.PreflightRequest) { r.PfSeeds[1].HasWorkType = false }, wire.RejectInvalidPfSeed},
		{"自制种子缺设备", evaluateFrame, func(r *wire.PreflightRequest) { r.PfSeeds[1].HasMachine = false }, wire.RejectInvalidPfSeed},
		{"自制种子缺人员", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfSeeds[1].HasOperator, r.PfSeeds[1].OperatorIdx = false, 0
		}, wire.RejectInvalidPfSeed},
		{"自制种子倒置", evaluateFrame, func(r *wire.PreflightRequest) { r.PfSeeds[1].EndUs = r.PfSeeds[1].StartUs - 1 }, wire.RejectInvalidPfSeed},
		{"外协种子带设备人员", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfChain[r.PfSeeds[1].OpIdx].External, r.PfSeeds[1].External = true, true
		}, wire.RejectInvalidPfSeed},
		{"外协种子带设备号", evaluateFrame, func(r *wire.PreflightRequest) {
			externalSeed(r, 1)
			r.PfSeeds[1].MachineIdx = 1
		}, wire.RejectInvalidPfSeed},
		{"外协种子带人员", evaluateFrame, func(r *wire.PreflightRequest) {
			externalSeed(r, 1)
			r.PfSeeds[1].HasOperator = true
		}, wire.RejectInvalidPfSeed},
		{"外协种子零长", evaluateFrame, func(r *wire.PreflightRequest) {
			externalSeed(r, 1)
			r.PfSeeds[1].EndUs = r.PfSeeds[1].StartUs
		}, wire.RejectInvalidPfSeed},
		{"自制链路行上的外协种子", evaluateFrame, func(r *wire.PreflightRequest) {
			externalSeed(r, 1)
			r.PfChain[r.PfSeeds[1].OpIdx].External = false
		}, wire.RejectInvalidPfSeed},
		{"外协链路行上的自制种子", evaluateFrame, func(r *wire.PreflightRequest) {
			r.PfChain[r.PfSeeds[1].OpIdx].External = true
		}, wire.RejectInvalidPfSeed},
		{"范围外占用设备越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOutside[1].MachineIdx = catalogM }, wire.RejectInvalidPfOutside},
		{"范围外占用人员越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfOutside[1].OperatorIdx = catalogP }, wire.RejectInvalidPfOutside},
		{"未证设备越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfUnprovenMachines[1].MachineIdx = catalogM }, wire.RejectInvalidPfUnproven},
		{"未证设备重复", evaluateFrame, func(r *wire.PreflightRequest) { r.PfUnprovenMachines[1].MachineIdx = 0 }, wire.RejectInvalidPfUnproven},
		{"未证人员越界", evaluateFrame, func(r *wire.PreflightRequest) { r.PfUnprovenOperators[1].OperatorIdx = catalogP }, wire.RejectInvalidPfUnproven},
		{"未证人员重复", evaluateFrame, func(r *wire.PreflightRequest) { r.PfUnprovenOperators[1].OperatorIdx = 1 }, wire.RejectInvalidPfUnproven},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := c.frame()
			c.spoil(&req)
			expectPreflightRejection(t, req, c.code, 1)
		})
	}
	// 安排形态的边界：自制点种子、外协 1µs 种子与目录末位机人都合法。
	for _, c := range []struct {
		name  string
		spoil func(r *wire.PreflightRequest)
	}{
		{"自制点种子", func(r *wire.PreflightRequest) { r.PfSeeds[1].EndUs = r.PfSeeds[1].StartUs }},
		{"外协种子 1µs", func(r *wire.PreflightRequest) { externalSeed(r, 1); r.PfSeeds[1].EndUs = r.PfSeeds[1].StartUs + 1 }},
		{"种子机人恰为目录末位", func(r *wire.PreflightRequest) {
			r.PfSeeds[1].MachineIdx, r.PfSeeds[1].OperatorIdx = catalogM-1, catalogP-1
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			req := evaluateFrame()
			c.spoil(&req)
			mustAdmitPreflight(t, req)
		})
	}
}

// externalSeed 把种子 i 与它的链路行改成工序现在是外协：外协原安排不带设备与人员。
func externalSeed(r *wire.PreflightRequest, i int) {
	s := &r.PfSeeds[i]
	r.PfChain[s.OpIdx].External = true
	s.External, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx = true, false, 0, false, 0
}

// poolFrame 的资质目录：机台 0 在用（工种 5）、1 在用（工种 5、6、7）、2 停用（工种 5、8）；人员 0 在用、技能 {5, 7}、授权机台 0
// 与 1；人员 1 在用、技能 {5}、授权机台 1；人员 2 在用、技能 {}、授权机台 0；人员 3 停用、授权机台 0；人员 4 在用未声明技能、
// 授权机台 0，且有个人日历行（单独一个日历桶）。工种 6 只有机台 1 做，但机台 1 的授权人员都没有工种 6 的资格。
func poolFrame(unprovenMachines []uint32, unprovenOperators []uint32) wire.PreflightRequest {
	req := preflightCalendar(wire.PreflightModeEvaluate,
		[]wire.CalResourceState{active, active, inactive},
		[]wire.CalResourceState{active, active, active, inactive, active})
	req.QualMachineTypes = []wire.RcMachineTypeInputRow{
		{MachineIdx: 0, WorkTypeIdx: 5}, {MachineIdx: 1, WorkTypeIdx: 5}, {MachineIdx: 1, WorkTypeIdx: 6}, {MachineIdx: 1, WorkTypeIdx: 7},
		{MachineIdx: 2, WorkTypeIdx: 5}, {MachineIdx: 2, WorkTypeIdx: 8},
	}
	req.QualAuthorizations = []wire.RcAuthorizationInputRow{
		{OperatorIdx: 0, MachineIdx: 0}, {OperatorIdx: 0, MachineIdx: 1}, {OperatorIdx: 1, MachineIdx: 1},
		{OperatorIdx: 2, MachineIdx: 0}, {OperatorIdx: 3, MachineIdx: 0}, {OperatorIdx: 4, MachineIdx: 0},
	}
	for _, o := range []int{0, 1, 2} {
		req.QualOperators[o].SkillsDeclared = true
	}
	req.QualSkills = []wire.RcSkillInputRow{{OperatorIdx: 0, WorkTypeIdx: 5}, {OperatorIdx: 0, WorkTypeIdx: 7}, {OperatorIdx: 1, WorkTypeIdx: 5}}
	req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 4, Day: monday, AllowNormal: true, AllowUrgent: true, EffBp: 10000}}
	for _, m := range unprovenMachines {
		req.PfUnprovenMachines = append(req.PfUnprovenMachines, wire.PfUnprovenMachineRow{MachineIdx: m})
	}
	for _, o := range unprovenOperators {
		req.PfUnprovenOperators = append(req.PfUnprovenOperators, wire.PfUnprovenOperatorRow{OperatorIdx: o})
	}
	return req
}

const poolM = 3

func edge(machine, operator uint32) Edge {
	return Edge{Machine: ResourceID(machine), Operator: ResourceID(poolM + operator)}
}

func combo(workType int, machine, operator int) Combo {
	c := Combo{Machine: NoResource, Operator: NoResource}
	if workType >= 0 {
		c.HasWorkType, c.WorkType = true, uint32(workType)
	}
	if machine >= 0 {
		c.Machine = ResourceID(machine)
	}
	if operator >= 0 {
		c.Operator = ResourceID(poolM + operator)
	}
	return c
}

// link 是配对池查询所在的一行自制链路：工序资料的工种（-1 为没有）、预设设备与人员（-1 为没有），以及宿主按 preflight_checks.resources
// 对这组预设核出的资源缺失位。
func link(workType, machine, operator int, bits uint8) wire.PfChainRow {
	c := wire.PfChainRow{IssueBits: bits}
	if workType >= 0 {
		c.HasWorkType, c.WorkTypeIdx = true, uint32(workType)
	}
	if machine >= 0 {
		c.HasMachine, c.MachineIdx = true, uint32(machine)
	}
	if operator >= 0 {
		c.HasOperator, c.OperatorIdx = true, uint32(operator)
	}
	return c
}

const (
	gapMachine  = wire.PfIssueMachineMissing
	gapOperator = wire.PfIssueOperatorMissing
	gapSkill    = wire.PfIssueOperatorSkillMissing
	gapAuth     = wire.PfIssueMachineAuthorizationMissing
)

// TestPreflightPool：配对查询取自链路行按缺口位归约后的有效预设（ChainCombo），口径同宿主。配对池的边按（人员、设备）升序，只留在用
// 设备做得了该工种、在用人员有该工种资格（未声明技能视为合格）且有授权的；有效预设设备、人员各自收窄，失效的预设（停用、做不了该
// 工种、缺资格或缺授权）先被缺口位去掉；排除未证资源后没有边而排除前有边是被占用耗尽；没有有效预设设备且无在用设备能做该工种是缺
// 设备池；其余是无人机组合。候选是各日历桶下标最小的人员。
func TestPreflightPool(t *testing.T) {
	cases := []struct {
		name       string
		unprovenM  []uint32
		unprovenO  []uint32
		link       wire.PfChainRow
		edges      []Edge
		candidates []ResourceID
		diag       PoolDiag
	}{
		{name: "全部合格边，同桶人员只留一个候选", link: link(5, -1, -1, gapMachine|gapOperator),
			edges:      []Edge{edge(0, 0), edge(1, 0), edge(1, 1), edge(0, 4)},
			candidates: []ResourceID{poolM + 0, poolM + 4}},
		{name: "已声明技能的人员缺该工种不合格", link: link(7, -1, -1, gapMachine|gapOperator), edges: []Edge{edge(1, 0)}, candidates: []ResourceID{poolM}},
		{name: "预设设备收窄，同桶人员只留一个候选", link: link(5, 1, -1, gapOperator), edges: []Edge{edge(1, 0), edge(1, 1)}, candidates: []ResourceID{poolM}},
		{name: "预设设备的人员跨桶各留一个候选", link: link(5, 0, -1, gapOperator),
			edges: []Edge{edge(0, 0), edge(0, 4)}, candidates: []ResourceID{poolM, poolM + 4}},
		{name: "预设人员收窄", link: link(5, -1, 1, gapMachine), edges: []Edge{edge(1, 1)}, candidates: []ResourceID{poolM + 1}},
		{name: "预设末位人员", link: link(5, -1, 4, gapMachine), edges: []Edge{edge(0, 4)}, candidates: []ResourceID{poolM + 4}},
		{name: "两侧预设只核这一对", link: link(5, 1, 0, 0), edges: []Edge{edge(1, 0)}, candidates: []ResourceID{poolM}},
		{name: "预设人员缺授权时只按预设设备配人员", link: link(5, 0, 1, gapAuth),
			edges: []Edge{edge(0, 0), edge(0, 4)}, candidates: []ResourceID{poolM, poolM + 4}},
		{name: "预设人员缺该工种资格时由池配人员", link: link(7, -1, 1, gapMachine|gapSkill), edges: []Edge{edge(1, 0)}, candidates: []ResourceID{poolM}},
		{name: "预设设备已停用时由池配设备", link: link(5, 2, -1, gapMachine|gapOperator),
			edges:      []Edge{edge(0, 0), edge(1, 0), edge(1, 1), edge(0, 4)},
			candidates: []ResourceID{poolM + 0, poolM + 4}},
		{name: "预设人员已停用时由池配人员", link: link(5, 0, 3, gapOperator),
			edges: []Edge{edge(0, 0), edge(0, 4)}, candidates: []ResourceID{poolM, poolM + 4}},
		{name: "在用设备做得了的工种没有合格人员", link: link(6, -1, -1, gapMachine|gapOperator), diag: PoolNoOperatorCombination},
		{name: "预设设备的授权人员都缺该工种资格", link: link(6, 1, -1, gapOperator), diag: PoolNoOperatorCombination},
		{name: "没有设备做得了的工种", link: link(9, -1, -1, gapMachine|gapOperator), diag: PoolMissingMachines},
		{name: "只有停用设备做得了的工种", link: link(8, -1, -1, gapMachine|gapOperator), diag: PoolMissingMachines},
		{name: "预设设备做不了该工种时按工种配设备", link: link(9, 0, -1, gapMachine|gapOperator), diag: PoolMissingMachines},
		{name: "没有工种", link: link(-1, -1, -1, gapMachine|gapOperator), diag: PoolMissingMachines},
		{name: "排除未证资源", unprovenM: []uint32{0}, unprovenO: []uint32{4}, link: link(5, -1, -1, gapMachine|gapOperator),
			edges: []Edge{edge(1, 0), edge(1, 1)}, candidates: []ResourceID{poolM}},
		{name: "未证资源排完了全部边", unprovenM: []uint32{1}, link: link(7, -1, -1, gapMachine|gapOperator), diag: PoolOutsideExhausted},
		{name: "预设设备的合格人员都未证", unprovenO: []uint32{0}, link: link(7, 1, -1, gapOperator), diag: PoolOutsideExhausted},
		{name: "预设人员的合格设备都未证", unprovenM: []uint32{1}, link: link(5, -1, 1, gapMachine), diag: PoolOutsideExhausted},
		{name: "有未证资源但排除前也没有边", unprovenM: []uint32{1}, link: link(9, -1, -1, gapMachine|gapOperator), diag: PoolMissingMachines},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := poolFrame(c.unprovenM, c.unprovenO)
			req.PfOps, req.PfChain = []wire.PfOpRow{{OpID: 1}}, []wire.PfChainRow{c.link}
			env := mustAdmitPreflight(t, req)
			for range 2 {
				p := env.Pool(env.ChainCombo(0, c.link.IssueBits))
				if !slices.Equal(p.Edges, c.edges) || !slices.Equal(p.Candidates, c.candidates) || p.Diag != c.diag {
					t.Fatalf("配对池 %+v，期望边 %v 候选 %v 诊断 %v", p, c.edges, c.candidates, c.diag)
				}
			}
		})
	}
}

// TestPreflightPoolSharedAcrossCopies：按值复制的副本共用配对池缓存与索引；同一环境上接连查询不同组合、穿插着从副本查询，每次的
// 边、候选与诊断都与新环境上单独查询相同（候选按桶去重逐次重新计，前一次见过的桶这一次照样收）。
func TestPreflightPoolSharedAcrossCopies(t *testing.T) {
	env := mustAdmitPreflight(t, poolFrame(nil, nil))
	early := env
	queries := []Combo{combo(5, -1, -1), combo(5, 0, -1), combo(7, -1, -1), combo(9, -1, -1), combo(5, -1, 4), combo(5, 1, -1)}
	withCandidates := 0
	for k, q := range queries {
		copied := &env
		if k%2 == 1 {
			copied = &early
		}
		fresh := mustAdmitPreflight(t, poolFrame(nil, nil))
		got, want := copied.Pool(q), fresh.Pool(q)
		if !slices.Equal(got.Edges, want.Edges) || !slices.Equal(got.Candidates, want.Candidates) || got.Diag != want.Diag {
			t.Fatalf("第 %d 次查询 %+v：接连查询得 %+v，单独查询得 %+v", k, q, got, want)
		}
		if len(want.Candidates) > 0 {
			withCandidates++
		}
	}
	if withCandidates != len(queries)-1 {
		t.Fatalf("除缺设备池外每次查询都应交出候选，实际 %d 次", withCandidates)
	}
}

// TestPreflightChainCombo：有效预设资源按问题位归约。
func TestPreflightChainCombo(t *testing.T) {
	req := evaluateFrame()
	req.PfChain[0] = wire.PfChainRow{HasWorkType: true, WorkTypeIdx: 5, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 2}
	env := mustAdmitPreflight(t, req)
	m1, o2 := ResourceID(1), ResourceID(catalogM+2)
	cases := []struct {
		name     string
		bits     uint8
		machine  ResourceID
		operator ResourceID
	}{
		{"没有问题位原样保留", 0, m1, o2},
		{"无关问题位原样保留", wire.PfIssueWindowSkip | wire.PfIssuePredecessorExcluded | wire.PfIssueOther, m1, o2},
		{"设备缺失去掉设备", wire.PfIssueMachineMissing, NoResource, o2},
		{"人员缺失去掉人员", wire.PfIssueOperatorMissing, m1, NoResource},
		{"技能缺失去掉人员", wire.PfIssueOperatorSkillMissing, m1, NoResource},
		{"缺授权去掉人员", wire.PfIssueMachineAuthorizationMissing, m1, NoResource},
		{"设备缺失且人员技能缺失两侧都去掉", wire.PfIssueMachineMissing | wire.PfIssueOperatorSkillMissing, NoResource, NoResource},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			want := Combo{HasWorkType: true, WorkType: 5, Machine: c.machine, Operator: c.operator}
			if got := env.ChainCombo(0, c.bits); got != want {
				t.Fatalf("配对查询 %+v，期望 %+v", got, want)
			}
		})
	}
}

// TestPreflightSeedLookups：种子、处置、历史段与范围外占用交出按 ResourceID 编号的资源；工序现在是自制的种子按工序现在的工种
// 核出计划资质问题位，工序现在是外协的种子不核、为 0。
func TestPreflightSeedLookups(t *testing.T) {
	env := mustAdmitPreflight(t, evaluateFrame())
	lastM, lastO := ResourceID(catalogM-1), ResourceID(catalogM+catalogP-1)
	if m, o := env.SeedResources(0); m != 0 || o != ResourceID(catalogM+3) {
		t.Errorf("种子 0 资源 %d %d", m, o)
	}
	if m, o := env.LedgerResources(0); m != NoResource || o != NoResource {
		t.Errorf("已完工处置不带资源，得 %d %d", m, o)
	}
	if m, o := env.LedgerResources(1); m != lastM || o != lastO {
		t.Errorf("续占资源 %d %d", m, o)
	}
	if m, o := env.FrozenSegResources(1); m != lastM || o != lastO {
		t.Errorf("历史段资源 %d %d", m, o)
	}
	if m, o := env.OutsideResources(0); m != 0 || o != ResourceID(catalogM) {
		t.Errorf("范围外占用资源 %d %d", m, o)
	}
	// 种子 1 原安排机台 0（在用、能做工种 5）；人员只有 0 有机台 0 的授权，人员 1 停用。
	for _, c := range []struct {
		operator uint32
		gaps     uint8
	}{{catalogP - 1, 1 << wire.ViolationMachineAuthorizationMissing}, {0, 0}, {1, 1 << wire.ViolationOperatorMissing}} {
		req := evaluateFrame()
		req.PfSeeds[1].OperatorIdx = c.operator
		seedEnv := mustAdmitPreflight(t, req)
		if g := seedEnv.SeedQualGaps(1); g != c.gaps {
			t.Errorf("人员 %d 的种子问题位 %b，期望 %b", c.operator, g, c.gaps)
		}
	}
	// 工序现在是外协时原安排不带设备与人员，也不核计划资质（照自制核就是缺设备、缺人员）。
	external := evaluateFrame()
	externalSeed(&external, 1)
	externalEnv := mustAdmitPreflight(t, external)
	if m, o := externalEnv.SeedResources(1); m != NoResource || o != NoResource {
		t.Errorf("外协种子资源 %d %d", m, o)
	}
	if g := externalEnv.SeedQualGaps(1); g != 0 {
		t.Errorf("工序现在是外协的种子问题位 %b", g)
	}
	if env.Unproven(NoResource) || !env.Unproven(0) || env.Unproven(1) || !env.Unproven(lastM) {
		t.Error("未证设备集合不对")
	}
	if !env.Unproven(ResourceID(catalogM+1)) || env.Unproven(ResourceID(catalogM)) || !env.Unproven(lastO) {
		t.Error("未证人员集合不对")
	}
}

// TestPreflightUnproven：未证位按 ResourceID 分设备、人员两段（设备多于人员时人员段整体排在设备段之后）；没有资源不算未证。
func TestPreflightUnproven(t *testing.T) {
	req := preflightCalendar(wire.PreflightModeEvaluate, []wire.CalResourceState{active, active, active}, []wire.CalResourceState{active})
	req.PfUnprovenMachines = []wire.PfUnprovenMachineRow{{MachineIdx: 2}}
	req.PfUnprovenOperators = []wire.PfUnprovenOperatorRow{{OperatorIdx: 0}}
	env := mustAdmitPreflight(t, req)
	for r, want := range []bool{false, false, true, true} {
		if got := env.Unproven(ResourceID(r)); got != want {
			t.Errorf("资源 %d 未证 %v，期望 %v", r, got, want)
		}
	}
	if env.Unproven(NoResource) {
		t.Error("没有资源不算未证")
	}
}

// TestPreflightTailDowntimes：只核续占，正尾段与实际设备停机并集严格相交的首段；首尾相接不算相交。
func TestPreflightTailDowntimes(t *testing.T) {
	req := evaluateFrame()
	req.Downtimes = []wire.DowntimeInputRow{
		{MachineIdx: 0, StartUs: at(monday, 8), EndUs: at(monday, 9), RowID: 1},
		{MachineIdx: catalogM - 1, StartUs: at(monday, 9), EndUs: at(monday, 9) + 1, RowID: 2},
		{MachineIdx: catalogM - 1, StartUs: at(monday, 9) + 1, EndUs: at(monday, 9) + 5, RowID: 3},
	}
	env := mustAdmitPreflight(t, req)
	got := env.Verdicts()
	want := wire.PreflightResponse{TailDowntimes: []wire.PfTailDowntimeRow{{RowIdx: 1, StartUs: at(monday, 9), EndUs: at(monday, 9) + 5}}}
	if !slices.Equal(got.TailDowntimes, want.TailDowntimes) {
		t.Fatalf("尾段停机 %+v，期望 %+v", got.TailDowntimes, want.TailDowntimes)
	}
	req.PfLedger[1].StartUs = at(monday, 9) + 5
	env = mustAdmitPreflight(t, req)
	if got := env.Verdicts(); len(got.TailDowntimes) != 0 {
		t.Fatalf("尾段从停机止点起不相交，得 %+v", got.TailDowntimes)
	}
}

// TestPreflightCalendarForwarding：人员日历按 ResourceID 取，NoResource 按全局日历；同桶人员共用一个日历桶。
func TestPreflightCalendarForwarding(t *testing.T) {
	req := poolFrame(nil, nil)
	req.CalPersonalDays[0] = wire.CalPersonalDayRow{OperatorIdx: 4, Day: monday, EffBp: 10000}
	env := mustAdmitPreflight(t, req)
	o0, o4 := ResourceID(poolM), ResourceID(poolM+4)
	if env.OperatorBucket(o0) != env.OperatorBucket(poolM+1) || env.OperatorBucket(o0) != env.OperatorBucket(NoResource) ||
		env.OperatorBucket(o4) == env.OperatorBucket(o0) {
		t.Fatal("日历桶划分不对")
	}
	if _, end, status := env.ForwardBounded(NoResource, false, at(monday, 8), hourUs, monday, false, 0); status != calendar.ForwardOK || end != at(monday, 9) {
		t.Errorf("全局日历推进 %d %v", end, status)
	}
	if _, end, status := env.ForwardBounded(o4, false, at(monday, 8), hourUs, monday+1, false, 0); status != calendar.ForwardOK || end != at(monday+1, 9) {
		t.Errorf("人员 4 周一休息应推到周二，得 %d %v", end, status)
	}
	if _, _, status := env.ForwardBounded(o4, false, at(monday, 8), hourUs, monday, false, 0); status != calendar.ForwardCalendarExhausted {
		t.Errorf("人员 4 视界只到周一时推不出，得 %v", status)
	}
	days := env.Days(o4, monday)
	if first := days.Next(); len(first) != 0 {
		t.Errorf("人员 4 周一休假，日游标交出 %+v", first)
	}
	if second := days.Next(); len(second) != 1 || second[0].StartUs != at(monday+1, 8) {
		t.Errorf("人员 4 周二班段 %+v", second)
	}
	if v := env.DurationVerdict(o4, false, at(monday, 8), at(monday, 9), hourUs); v != wire.DurConflict {
		t.Errorf("休假日的一小时安排应对不上，得 %v", v)
	}
	if v := env.DurationVerdict(NoResource, false, at(monday, 8), at(monday, 9), hourUs); v != wire.DurMatches {
		t.Errorf("全局日历的一小时安排应对得上，得 %v", v)
	}
	if span, hit := env.DowntimeHit(0, at(monday, 8), at(monday, 9)); hit {
		t.Errorf("没有停机却命中 %+v", span)
	}
}
