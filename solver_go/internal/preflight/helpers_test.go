package preflight

import (
	"testing"

	"aps/solver_go/internal/wire"
)

const (
	hourUs = int64(3_600_000_000)
	// probeDays 是统一日期预算：从排产起日起至多推算的自然日数，同宿主 MAX_CALENDAR_DATES。
	probeDays = 3660
	// monday 是 1970-01-05；测试日历视界是 monday-1 .. lastDay（覆盖完整的统一日期预算），工作日 08:00–16:00 上班、周末休息。
	monday  = int32(4)
	lastDay = monday + probeDays
)

func at(day int32, hour int64) int64 { return midnight(day) + hour*hourUs }

// world 拼一帧预检请求：机台都在用且能做工种 0，人员都在用、未声明技能、授权每台机台；按自动派工编码。工序按行号依次追加，OpID
// 与 Seq 随行号递增，两个名次都等于行号（于是追加顺序就是拓扑序）；对齐表随工序补一行默认值：链路行按宿主口径是没有预设设备、人员
// 的自制行（自动派工、带设备与人员缺失位）、工种 0、放行在排产起点，DiagnoseSkipped 的固定窗行为空。
type world struct{ req wire.PreflightRequest }

func newWorld(mode wire.PreflightMode, machines, operators int) *world {
	req := wire.PreflightRequest{
		Mode: mode, MachineCount: uint32(machines), OperatorCount: uint32(operators),
		CalFirstDay: monday - 1, CalLastDay: lastDay,
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 16 * 60}},
		QualOperators: make([]wire.RcOperatorInputRow, operators),
		WindowStartUs: at(monday, 0),
		AutoAssign:    true,
	}
	for m := range machines {
		req.CalMachines = append(req.CalMachines, wire.CalMachineRow{State: wire.CalResourceActive})
		req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: uint32(m)})
	}
	for o := range operators {
		req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 1})
		for m := range machines {
			req.QualAuthorizations = append(req.QualAuthorizations, wire.RcAuthorizationInputRow{OperatorIdx: uint32(o), MachineIdx: uint32(m)})
		}
	}
	return &world{req: req}
}

func (w *world) op(preds ...int) int {
	row := len(w.req.PfOps)
	w.req.PfOps = append(w.req.PfOps, wire.PfOpRow{
		OpID: int64(10 * (row + 1)), Seq: int64(row + 1), RefRank: uint32(row), OrderRank: uint32(row), PredCount: uint32(len(preds)),
	})
	for _, p := range preds {
		w.req.PfPreds = append(w.req.PfPreds, wire.PfIndexRow{Idx: uint32(p)})
	}
	w.req.PfChain = append(w.req.PfChain, wire.PfChainRow{
		Status: wire.PfAutoAssignRequired, IssueBits: wire.PfIssueMachineMissing | wire.PfIssueOperatorMissing,
		HasWorkType: true, ReleaseUs: w.req.WindowStartUs,
	})
	if w.req.Mode == wire.PreflightModeDiagnoseSkipped {
		w.req.PfFixed = append(w.req.PfFixed, wire.PfFixedRow{})
	}
	return row
}

// chainOps 追加 n 道串成一条链的工序，返回首行号。
func (w *world) chainOps(n int) int {
	first := w.op()
	for i := 1; i < n; i++ {
		w.op(first + i - 1)
	}
	return first
}

func (w *world) group(row int, g uint32) {
	w.req.PfOps[row].HasGroup, w.req.PfOps[row].GroupIdx = true, g
}

// external 把链路行改成外协：周期 cycleUs（合并外协组按整组周期，同组成员同值），不占槽；外协没有资源缺口，自动派工行转为待排。
func (w *world) external(row int, cycleUs int64) {
	c := &w.req.PfChain[row]
	c.External, c.ExtCycleUs, c.SlotWorkUs = true, cycleUs, 0
	c.IssueBits &^= resourceBits
	if c.Status == wire.PfAutoAssignRequired {
		c.Status = wire.PfEligible
	}
}

// internal 让链路行占槽 workUs，并带上预设设备、人员（-1 表示没有）：预设的一侧去掉对应缺失位，两侧都预设的自动派工行转为待排。
func (w *world) internal(row int, workUs int64, machine, operator int) {
	c := &w.req.PfChain[row]
	c.SlotWorkUs = workUs
	if machine >= 0 {
		c.HasMachine, c.MachineIdx = true, uint32(machine)
		c.IssueBits &^= wire.PfIssueMachineMissing
	}
	if operator >= 0 {
		c.HasOperator, c.OperatorIdx = true, uint32(operator)
		c.IssueBits &^= wire.PfIssueOperatorMissing
	}
	if c.Status == wire.PfAutoAssignRequired && c.IssueBits&resourceBits == 0 {
		c.Status = wire.PfEligible
	}
}

// status 设宿主分类的状态与非资源问题位；资源缺失位随预设资源而定（见 internal、external），保持不变——受保护行除外：宿主对已有
// 报工或合并外协实际周期的工序不再核预设资源，问题位只有分类给的这些。受保护与阻断行不占自制工时槽。
func (w *world) status(row int, status wire.PfStatus, bits uint8) {
	c := &w.req.PfChain[row]
	if status != wire.PfProtected {
		bits |= c.IssueBits & resourceBits
	}
	if status == wire.PfProtected || status == wire.PfBlocked {
		c.SlotWorkUs = 0
	}
	c.Status, c.IssueBits = status, bits
}

// mandatory 让行 row 按宿主口径成为受保护且必出的种子行：已有报工的已完工（数据有效）或续占工序（处置另行追加），或合并外协组按
// 实际周期推导的未报工成员（周期另行追加）。
func (w *world) mandatory(row int) {
	w.status(row, wire.PfProtected, wire.PfIssueOther)
	w.req.PfChain[row].Mandatory = true
}

// afterWindow 是不算产能概览（不带排产止日）的 Evaluate 帧里落在排产止日之后的一日，越窗跳过的齐套日、到料日取它。
const afterWindow = monday + 7

// readyAfterWindow 按宿主越窗口径改写行 row：核齐套时批次齐套日 day 晚于排产止日（ready_after_window），本序本次跳过、带越窗位
// （资源缺失位保留），自身放行抬到齐套日零点；Evaluate 的链路行同时带上这个有效齐套日（DiagnoseSkipped 的链路行不带齐套日）。
func (w *world) readyAfterWindow(row int, day int32) {
	c := w.skipAfterWindow(row, day)
	if w.req.Mode == wire.PreflightModeEvaluate {
		c.HasReadyDay, c.ReadyDay = true, day
	}
}

// materialAfterWindow 同 readyAfterWindow，越窗的是本序物料到齐日（material_after_window）。
func (w *world) materialAfterWindow(row int, day int32) {
	c := w.skipAfterWindow(row, day)
	if w.req.Mode == wire.PreflightModeEvaluate {
		c.HasMaterialDay, c.MaterialDay = true, day
	}
}

func (w *world) skipAfterWindow(row int, day int32) *wire.PfChainRow {
	w.status(row, wire.PfSkipped, wire.PfIssueWindowSkip)
	c := &w.req.PfChain[row]
	c.ReleaseUs = max(c.ReleaseUs, midnight(day))
	return c
}

// seed 追加一条自制保留种子：原安排 [start, end) 在机台 machine、人员 operator（自制原安排恒带设备与人员），工序现在是自制、工种 0、
// 目标数量标准工时 work（0 即零工时点事件）。种子只属 Evaluate，与链路行是同一道工序：占槽的自制行（宿主 occupies_slot）占槽工时
// 就是这份标准工时；种子的齐套日与物料到齐日取链路行此刻的值（先改链路行的齐套与到料，再追加种子），物料被拦另由用例设。
func (w *world) seed(row int, source wire.PfSeedSource, startUs, endUs, workUs int64, machine, operator int) int {
	s := wire.PfSeedRow{
		OpIdx: uint32(row), Source: source, StartUs: startUs, EndUs: endUs, WorkUs: workUs, HasWorkType: true,
		HasMachine: true, MachineIdx: uint32(machine), HasOperator: true, OperatorIdx: uint32(operator),
	}
	c := &w.req.PfChain[row]
	if !c.External && c.Status != wire.PfProtected && c.Status != wire.PfBlocked {
		c.SlotWorkUs = workUs
	}
	s.HasReadyDay, s.ReadyDay, s.HasMaterialDay, s.MaterialDay = c.HasReadyDay, c.ReadyDay, c.HasMaterialDay, c.MaterialDay
	w.req.PfSeeds = append(w.req.PfSeeds, s)
	return len(w.req.PfSeeds) - 1
}

// derivedSeed 追加一条落在合并外协组未报工派生成员上的保留种子（钉死批次与不重排时段种子都可能落在派生周期里）：原
// 安排 [start, end) 外协、不占本厂资源；内核只核它与组实际周期一致，宿主不为它算工时、不带资料与齐套事实。
func (w *world) derivedSeed(row int, source wire.PfSeedSource, startUs, endUs int64) int {
	w.req.PfSeeds = append(w.req.PfSeeds, wire.PfSeedRow{
		OpIdx: uint32(row), Source: source, StartUs: startUs, EndUs: endUs, External: true, HasWorkType: true,
	})
	return len(w.req.PfSeeds) - 1
}

// externalSeed 把种子 i 改成工序现在是外协的原安排：不占本厂资源，宿主不为外协种子算工时（WorkUs 为 0）；链路行随之改成周期
// cycleUs 的外协（见 external）。
func (w *world) externalSeed(i int, cycleUs int64) {
	s := &w.req.PfSeeds[i]
	s.External, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx, s.WorkUs = true, false, 0, false, 0, 0
	w.external(int(s.OpIdx), cycleUs)
}

// ledger 追加一条已完工、续占或暂停处置（按工序主键即行号升序追加）；续占带实际设备与人员，其余不带；暂停起止都为 0（宿主只编
// 首开，见 pause）。已完工与续占都已报工，按宿主口径带首次实开：已完工的实际开工就是首开；续占的首开是首段历史段起点（早于尾段
// 起点时），否则就是尾段起点。重排处置未证的行用 unresolved 追加。
func (w *world) ledger(row int, kind wire.PfLedgerKind, startUs, endUs int64, machine, operator int, segs ...wire.PfFrozenSegRow) {
	l := wire.PfLedgerRow{OpIdx: uint32(row), Kind: kind, StartUs: startUs, EndUs: endUs, SegCount: uint32(len(segs))}
	if kind == wire.PfLedgerCompleted || kind == wire.PfLedgerContinuation {
		l.HasFirstStart, l.FirstStartUs = true, startUs
		if len(segs) > 0 {
			l.FirstStartUs = min(startUs, segs[0].StartUs)
		}
	}
	if kind == wire.PfLedgerContinuation {
		l.HasMachine, l.MachineIdx, l.HasOperator, l.OperatorIdx = true, uint32(machine), true, uint32(operator)
	}
	w.req.PfLedger = append(w.req.PfLedger, l)
	w.req.PfFrozenSegs = append(w.req.PfFrozenSegs, segs...)
}

// unresolved 追加一条重排处置未证的处置（按工序主键即行号升序追加），行 row 按宿主口径受保护、首开 firstUs，不带机人：台账已确认
// 完工（PfLedgerConfirmedUnresolved，正工时同刻完工报工导致处置未证）另带确认完工 endUs，台账完工有效，受保护必出；在制已过预计
// 完工（PfLedgerUnresolved）起止都为 0，受保护不必出。
func (w *world) unresolved(row int, kind wire.PfLedgerKind, firstUs, endUs int64) {
	if kind == wire.PfLedgerConfirmedUnresolved {
		w.mandatory(row)
	} else {
		w.status(row, wire.PfProtected, wire.PfIssueOther)
	}
	w.req.PfLedger = append(w.req.PfLedger, wire.PfLedgerRow{
		OpIdx: uint32(row), Kind: kind, HasFirstStart: true, FirstStartUs: firstUs, EndUs: endUs,
	})
}

func (w *world) cycle(row int, startUs, endUs int64) {
	w.req.PfCycles = append(w.req.PfCycles, wire.PfCycleRow{OpIdx: uint32(row), StartUs: startUs, EndUs: endUs})
}

// outside 追加一条范围外已完工实占（工序主键 opID）[start, end) 在机台 machine、人员 operator 上。
func (w *world) outside(opID, startUs, endUs int64, machine, operator uint32) {
	w.req.PfOutside = append(w.req.PfOutside, wire.PfOutsideRow{
		OpID: opID, StartUs: startUs, EndUs: endUs, MachineIdx: machine, OperatorIdx: operator,
	})
}

func (w *world) unproven(machines []uint32, operators []uint32) {
	for _, m := range machines {
		w.req.PfUnprovenMachines = append(w.req.PfUnprovenMachines, wire.PfUnprovenMachineRow{MachineIdx: m})
	}
	for _, o := range operators {
		w.req.PfUnprovenOperators = append(w.req.PfUnprovenOperators, wire.PfUnprovenOperatorRow{OperatorIdx: o})
	}
}

// rest 让人员 operator 在 [from, to] 各日休息（个人日历行）。
func (w *world) rest(operator uint32, from, to int32) {
	for d := from; d <= to; d++ {
		w.req.CalPersonalDays = append(w.req.CalPersonalDays, wire.CalPersonalDayRow{OperatorIdx: operator, Day: d, EffBp: 10000})
	}
}

func run(t *testing.T, w *world) wire.PreflightResponse {
	t.Helper()
	resp, rejection, ok := Run(w.req)
	if !ok {
		t.Fatalf("合法请求被拒：%+v", rejection)
	}
	return resp
}
