package preflight

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// admissionWorld：机台 0、人员 2 有范围外未证占用；人员 3 已停用（预设到它的行带人员缺失位），也有未证占用。人员都声明了技能 0
// 与 6；机台 0 还能做工种 6，机台 2 还能做工种 7（没有人员有工种 7 的资格），没有机台做工种 9。各行的输入状态按宿主首轮分类与
// 前道排除：原跳过（齐套越窗）、原阻断行的后道入帧前已是带前道排除位的跳过；受保护的是已完工与续占的工序。
func admissionWorld() (*world, []int) {
	w := newWorld(wire.PreflightModeEvaluate, 3, 4)
	w.req.QualMachineTypes = []wire.RcMachineTypeInputRow{
		{MachineIdx: 0}, {MachineIdx: 0, WorkTypeIdx: 6}, {MachineIdx: 1}, {MachineIdx: 2}, {MachineIdx: 2, WorkTypeIdx: 7},
	}
	for o := range uint32(4) {
		w.req.QualOperators[o].SkillsDeclared = true
		w.req.QualSkills = append(w.req.QualSkills, wire.RcSkillInputRow{OperatorIdx: o}, wire.RcSkillInputRow{OperatorIdx: o, WorkTypeIdx: 6})
	}
	w.req.CalOperators[3].State = wire.CalResourceInactive
	w.unproven([]uint32{0}, []uint32{2, 3})
	r := make([]int, 21)
	// 链 1（新增阻断 → 原待排带保留种子 → 原待排）
	r[0] = w.op()
	r[1] = w.op(r[0])
	r[2] = w.op(r[1])
	// 链 2（新增阻断 → 原已跳过 → 原前道排除已跳过）
	r[3] = w.op()
	r[4] = w.op(r[3])
	r[5] = w.op(r[4])
	// 链 3（新增阻断 → 原阻断 → 原前道排除已跳过）
	r[6] = w.op()
	r[7] = w.op(r[6])
	r[8] = w.op(r[7])
	// 链 4（新增阻断 → 受保护已完工）
	r[9] = w.op()
	r[10] = w.op(r[9])
	for i := 11; i < 21; i++ {
		r[i] = w.op()
	}
	for _, root := range []int{r[0], r[3], r[6], r[9]} {
		w.internal(root, hourUs, 0, -1)
	}
	w.seed(r[1], wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11), hourUs, 1, 1)
	w.readyAfterWindow(r[4], afterWindow)
	w.status(r[5], wire.PfSkipped, wire.PfIssuePredecessorExcluded)
	w.status(r[7], wire.PfBlocked, wire.PfIssueOther)
	w.status(r[8], wire.PfSkipped, wire.PfIssuePredecessorExcluded)
	w.mandatory(r[10])
	w.mandatory(r[11])
	w.ledger(r[10], wire.PfLedgerCompleted, at(monday, 8), at(monday, 9), 0, 0)
	w.ledger(r[11], wire.PfLedgerContinuation, at(monday, 8), at(monday, 9), 1, 2)
	w.external(r[12], hourUs)
	w.internal(r[12], 0, 0, -1)
	w.req.PfChain[r[13]].WorkTypeIdx = 9
	w.req.PfChain[r[14]].WorkTypeIdx = 7
	w.internal(r[15], hourUs, -1, 2)
	w.internal(r[16], hourUs, -1, 3)
	w.status(r[16], wire.PfAutoAssignRequired, wire.PfIssueOperatorMissing)
	w.req.PfChain[r[17]].WorkTypeIdx = 6
	w.internal(r[18], hourUs, 1, 0)
	w.seed(r[19], wire.PfSeedFreezeWindow, at(monday, 12), at(monday, 13), hourUs, 1, 2)
	w.internal(r[20], hourUs, 0, 1)
	w.seed(r[20], wire.PfSeedFreezeWindow, at(monday, 12), at(monday, 13), hourUs, 1, 1)
	return w, r
}

func blocker(row int, kind wire.PfAdmitKind) wire.PfAdmitIssueRow {
	return wire.PfAdmitIssueRow{RowIdx: uint32(row), Kind: kind}
}

func excluded(row, pred int) wire.PfAdmitIssueRow {
	return wire.PfAdmitIssueRow{RowIdx: uint32(row), Kind: wire.PfAdmitPredecessorExcluded, RelatedIdx: uint32(pred)}
}

// TestResourceAdmissionAndPropagation：资源阻断按工序表顺序在前（受保护续占只报不改状态，外协不核，待排行只核预设资源、自动派工
// 行再核配对池，人员缺失位清掉的预设人员不核，有种子只看种子资源），前道排除按拓扑序在后、只传本帧新增阻断：阻断行与原待排行
// 向后道传播，原已跳过行只记一条、不再往后传；原阻断、原跳过行入帧前已由宿主传播过，不再重传；受保护行不受影响；被阻断或被传播
// 跳过的待排行去掉保留标记。
func TestResourceAdmissionAndPropagation(t *testing.T) {
	w, r := admissionWorld()
	resp := run(t, w)
	wantIssues := []wire.PfAdmitIssueRow{
		blocker(r[0], wire.PfAdmitIntervalUnknown),
		blocker(r[3], wire.PfAdmitIntervalUnknown),
		blocker(r[6], wire.PfAdmitIntervalUnknown),
		blocker(r[9], wire.PfAdmitIntervalUnknown),
		blocker(r[11], wire.PfAdmitIntervalUnknown),
		blocker(r[13], wire.PfAdmitMissingMachinePool),
		blocker(r[14], wire.PfAdmitNoOperatorCombination),
		blocker(r[15], wire.PfAdmitIntervalUnknown),
		blocker(r[17], wire.PfAdmitIntervalUnknown),
		blocker(r[19], wire.PfAdmitIntervalUnknown),
		excluded(r[1], r[0]),
		excluded(r[2], r[1]),
		excluded(r[4], r[3]),
	}
	if !slices.Equal(resp.AdmitIssues, wantIssues) {
		t.Fatalf("准入问题\n%+v\n期望\n%+v", resp.AdmitIssues, wantIssues)
	}
	type state = wire.PfRowStateRow
	skipped, blocked := state{Status: wire.PfSkipped}, state{Status: wire.PfBlocked}
	eligible, auto, protected := state{Status: wire.PfEligible}, state{Status: wire.PfAutoAssignRequired}, state{Status: wire.PfProtected}
	wantStates := []wire.PfRowStateRow{
		blocked, skipped, skipped,
		blocked, skipped, skipped,
		blocked, blocked, skipped,
		blocked, protected,
		protected, eligible, blocked, blocked, blocked, auto, blocked, eligible, blocked,
		{Status: wire.PfEligible, Held: true},
	}
	if !slices.Equal(resp.RowStates, wantStates) {
		t.Fatalf("行终态\n%+v\n期望\n%+v", resp.RowStates, wantStates)
	}
}

// TestResourceAdmissionLinearPropagation：按线性单前驱分开验证已有排除、新增排除、保留标记和后道传播：
//   - 已有阻断前道 b → 原已跳过带保留种子 s0 → 原前道排除 t0：入帧前已由宿主传播，本帧不重传、保留标记不动；
//   - 新增阻断前道 a1 → 本序物料越窗原已跳过带保留种子 s1 → 原前道排除 t1：只补记 a1 一条前道排除，保留标记与后道 t1 都不动；
//   - 新增阻断前道 a2 → 原待排带保留种子 s2 → 原待排 t2：记前道排除、转为跳过、去掉保留标记并继续传给后道 t2。
func TestResourceAdmissionLinearPropagation(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 2, 2)
	w.unproven([]uint32{0}, nil)
	b := w.op()
	s0 := w.op(b)
	t0 := w.op(s0)
	a1 := w.op()
	s1 := w.op(a1)
	t1 := w.op(s1)
	a2 := w.op()
	s2 := w.op(a2)
	t2 := w.op(s2)

	w.status(b, wire.PfBlocked, wire.PfIssueOther)
	w.status(s0, wire.PfSkipped, wire.PfIssuePredecessorExcluded)
	w.seed(s0, wire.PfSeedBatchPinned, at(monday, 8), at(monday, 9), hourUs, 1, 1)
	w.status(t0, wire.PfSkipped, wire.PfIssuePredecessorExcluded)

	w.internal(a1, hourUs, 0, -1)
	w.materialAfterWindow(s1, afterWindow)
	w.seed(s1, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11), hourUs, 1, 1)
	w.status(t1, wire.PfSkipped, wire.PfIssuePredecessorExcluded)

	w.internal(a2, hourUs, 0, -1)
	w.seed(s2, wire.PfSeedBatchPinned, at(monday, 12), at(monday, 13), hourUs, 1, 1)

	resp := run(t, w)
	wantIssues := []wire.PfAdmitIssueRow{
		blocker(a1, wire.PfAdmitIntervalUnknown),
		blocker(a2, wire.PfAdmitIntervalUnknown),
		excluded(s1, a1),
		excluded(s2, a2),
		excluded(t2, s2),
	}
	if !slices.Equal(resp.AdmitIssues, wantIssues) {
		t.Fatalf("准入问题\n%+v\n期望\n%+v", resp.AdmitIssues, wantIssues)
	}
	skipped, blocked := wire.PfRowStateRow{Status: wire.PfSkipped}, wire.PfRowStateRow{Status: wire.PfBlocked}
	heldSkipped := wire.PfRowStateRow{Status: wire.PfSkipped, Held: true}
	wantStates := []wire.PfRowStateRow{
		blocked, heldSkipped, skipped,
		blocked, heldSkipped, skipped,
		blocked, skipped, skipped,
	}
	if !slices.Equal(resp.RowStates, wantStates) {
		t.Fatalf("行终态\n%+v\n期望\n%+v", resp.RowStates, wantStates)
	}
}

// TestResourceAdmissionFirstSeed：第 0 条种子同样只看种子原安排的资源——预设机台未证、种子原安排在已证机台上的行照常待排并保留；
// 反过来预设机台已证、种子原安排在未证机台上的行被阻断。
func TestResourceAdmissionFirstSeed(t *testing.T) {
	for _, c := range []struct {
		name           string
		preset, seeded int
		wantIssues     []wire.PfAdmitIssueRow
		wantState      wire.PfRowStateRow
	}{
		{"种子资源已证", 0, 1, nil, wire.PfRowStateRow{Status: wire.PfEligible, Held: true}},
		{"种子资源未证", 1, 0, []wire.PfAdmitIssueRow{blocker(0, wire.PfAdmitIntervalUnknown)}, wire.PfRowStateRow{Status: wire.PfBlocked}},
	} {
		w := newWorld(wire.PreflightModeEvaluate, 2, 1)
		w.unproven([]uint32{0}, nil)
		row := w.op()
		w.internal(row, hourUs, c.preset, 0)
		w.seed(row, wire.PfSeedBatchPinned, at(monday, 10), at(monday, 11), hourUs, c.seeded, 0)
		resp := run(t, w)
		if !slices.Equal(resp.AdmitIssues, c.wantIssues) || resp.RowStates[0] != c.wantState {
			t.Fatalf("%s：准入问题 %+v、行终态 %+v", c.name, resp.AdmitIssues, resp.RowStates)
		}
	}
}

// TestResourceAdmissionFirstLedger：处置表第 0 行同样核受保护续占的实际资源——实际人员未证时报未证占用、不改状态，已证时不报；受保护行
// 的预设资源（这里是未证的人员 0）不核。
func TestResourceAdmissionFirstLedger(t *testing.T) {
	for _, c := range []struct {
		name     string
		operator int
		want     []wire.PfAdmitIssueRow
	}{
		{"续占实际人员已证", 1, nil},
		{"续占实际人员未证", 0, []wire.PfAdmitIssueRow{blocker(0, wire.PfAdmitIntervalUnknown)}},
	} {
		w := newWorld(wire.PreflightModeEvaluate, 1, 2)
		w.unproven(nil, []uint32{0})
		row := w.op()
		w.internal(row, hourUs, 0, 0)
		w.mandatory(row)
		w.ledger(row, wire.PfLedgerContinuation, at(monday, 8), at(monday, 9), 0, c.operator)
		resp := run(t, w)
		if !slices.Equal(resp.AdmitIssues, c.want) || resp.RowStates[0] != (wire.PfRowStateRow{Status: wire.PfProtected}) {
			t.Fatalf("%s：准入问题 %+v、行终态 %+v", c.name, resp.AdmitIssues, resp.RowStates)
		}
	}
}
