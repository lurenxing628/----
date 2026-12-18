package preflight

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

func hard(row int, reason wire.PfHardReason) wire.PfHardReasonRow {
	return wire.PfHardReasonRow{RowIdx: uint32(row), Reason: reason}
}

// diagnoseDay 是跳过诊断帧里越窗行的齐套日：排产窗口只有周一，越窗行从周二零点放行。
const diagnoseDay = monday + 1

// diagnoseWorld：机台 0 做工种 0 与 7、机台 1 做工种 0 与 6，机台 1 有范围外未证占用；机台 2 已停用（预设到它的行带设备缺失位），
// 也有未证占用。两名人员都声明了技能 0 与 6（没人有工种 7），人员 1 绑定失效班次、视界内没有班段。除注明外各行都是齐套越窗跳过、
// 自周二零点放行、没有预设资源的自制行、占槽 1h。
func diagnoseWorld() (*world, map[string]int) {
	w := newWorld(wire.PreflightModeDiagnoseSkipped, 3, 2)
	w.req.QualMachineTypes = []wire.RcMachineTypeInputRow{
		{MachineIdx: 0}, {MachineIdx: 0, WorkTypeIdx: 7}, {MachineIdx: 1}, {MachineIdx: 1, WorkTypeIdx: 6},
	}
	w.req.CalMachines[2].State = wire.CalResourceInactive
	for o := range uint32(2) {
		w.req.QualOperators[o].SkillsDeclared = true
		w.req.QualSkills = append(w.req.QualSkills, wire.RcSkillInputRow{OperatorIdx: o}, wire.RcSkillInputRow{OperatorIdx: o, WorkTypeIdx: 6})
	}
	w.req.CalOperators[1].Shift = wire.CalShiftInvalid
	w.unproven([]uint32{1, 2}, nil)
	r := map[string]int{}
	other := func(name string, preds ...int) int {
		row := w.op(preds...)
		w.internal(row, hourUs, -1, -1)
		r[name] = row
		return row
	}
	add := func(name string, preds ...int) int {
		row := other(name, preds...)
		w.readyAfterWindow(row, diagnoseDay)
		return row
	}
	add("预设设备未证")
	w.internal(r["预设设备未证"], hourUs, 1, -1)
	w.req.PfChain[add("缺设备池")].WorkTypeIdx = 9
	w.req.PfChain[add("无人机组合")].WorkTypeIdx = 7
	w.req.PfFixed[add("赶不上固定后道")] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 9)}
	w.internal(r["赶不上固定后道"], 2*hourUs, 0, 0)
	w.internal(add("班段不够"), hourUs, -1, 1)
	// 无班段后道与前道同批齐套越窗，前道被跳过，宿主再给它前道排除位；它预设班段正常的人员 0、占槽 2h，自己从周二 08:00 推到 10:00
	// 也越过周二 09:00 的固定后道上界，只因前道视界内无班段、不可证被隔离才不记硬因。
	noShiftSucc := add("无班段后道", r["班段不够"])
	w.internal(noShiftSucc, 2*hourUs, -1, 0)
	w.status(noShiftSucc, wire.PfSkipped, wire.PfIssueWindowSkip|wire.PfIssuePredecessorExcluded)
	w.req.PfFixed[noShiftSucc] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 9)}
	w.req.PfChain[add("被占用耗尽")].WorkTypeIdx = 6
	// 带其他问题的跳过行不可排：它周二 08:00–09:00 本会越过周二 08:30 的固定后道上界，也不记硬因。
	otherIssue := add("带其他问题")
	w.status(otherIssue, wire.PfSkipped, wire.PfIssueWindowSkip|wire.PfIssueOther)
	w.req.PfFixed[otherIssue] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 8) + 30*minuteUs}
	// 有种子的行是仍保留的钉死安排（预设齐全的待排行）；它的后道以种子完工定型下界。
	seeded := other("有种子")
	w.internal(seeded, hourUs, 0, 0)
	w.req.PfFixed[seeded] = wire.PfFixedRow{Seeded: true, SeedEndUs: at(diagnoseDay, 10)}
	w.req.PfFixed[add("种子后道", seeded)] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 10) + 30*minuteUs}
	// 冲突后道与前道同批齐套越窗，前道被跳过，宿主再给它前道排除位；它预设齐全、占槽 2h，自己从周二 08:00 推到 10:00 也越过固定
	// 后道上界（与前道同一个固定后道，周二 09:00），只因前道冲突被隔离才不记硬因。
	conflictSucc := add("冲突后道", r["赶不上固定后道"])
	w.internal(conflictSucc, 2*hourUs, 0, 0)
	w.status(conflictSucc, wire.PfSkipped, wire.PfIssueWindowSkip|wire.PfIssuePredecessorExcluded)
	w.req.PfFixed[conflictSucc] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 9)}
	for _, name := range []string{"组首", "组尾"} {
		w.external(add(name), 24*hourUs)
		w.group(r[name], 4)
	}
	// 组尾的固定放行（周二 13:00）晚于整组自身放行：没有它时整组周三 00:00 完工就能赶上组尾周三 12:00 的上界。
	w.req.PfFixed[r["组尾"]] = wire.PfFixedRow{
		HasRelease: true, ReleaseUs: at(diagnoseDay, 13), HasFinishBy: true, FinishByUs: at(diagnoseDay+1, 12),
	}
	// 固定放行（周三 08:00）晚于自身放行：没有它时周二 08:00–09:00 就能赶上周三 08:30 的上界。
	w.req.PfFixed[add("固定放行")] = wire.PfFixedRow{
		HasRelease: true, ReleaseUs: at(diagnoseDay+1, 8), HasFinishBy: true, FinishByUs: at(diagnoseDay+1, 8) + 30*minuteUs,
	}
	auto := add("自动派工放过缺设备")
	w.internal(auto, hourUs, 2, -1)
	w.status(auto, wire.PfSkipped, wire.PfIssueWindowSkip|wire.PfIssueMachineMissing)
	w.req.PfFixed[auto] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 8) + 30*minuteUs}
	w.internal(other("受保护"), hourUs, 0, 0)
	w.mandatory(r["受保护"])
	return w, r
}

// TestDiagnoseSkippedHardReasons：五种硬因按发现先后——第一遍沿拓扑定静态可排时的资源硬因（范围外占用耗尽也归未证），第二遍推进
// 时的固定后道冲突与无班段；组节点赶不上组内最早的固定后道时每个成员各记一条；冲突与不可证只向后道隔离、不另记硬因；有种子的行
// 以种子完工定型，固定放行（单道工序与合并外协组）抬高下界；带其他问题的跳过行不可排；设备缺失位去掉预设设备（停用且未证的机台 2）
// 后按配对池推进。
func TestDiagnoseSkippedHardReasons(t *testing.T) {
	w, r := diagnoseWorld()
	want := []wire.PfHardReasonRow{
		hard(r["预设设备未证"], wire.PfHardIntervalUnknown),
		hard(r["缺设备池"], wire.PfHardMissingMachinePool),
		hard(r["无人机组合"], wire.PfHardNoOperatorCombination),
		hard(r["被占用耗尽"], wire.PfHardIntervalUnknown),
		hard(r["赶不上固定后道"], wire.PfHardFixedSuccessorDeadline),
		hard(r["班段不够"], wire.PfHardCalendarNoWorkingTime),
		hard(r["种子后道"], wire.PfHardFixedSuccessorDeadline),
		hard(r["组首"], wire.PfHardFixedSuccessorDeadline),
		hard(r["组尾"], wire.PfHardFixedSuccessorDeadline),
		hard(r["固定放行"], wire.PfHardFixedSuccessorDeadline),
		hard(r["自动派工放过缺设备"], wire.PfHardFixedSuccessorDeadline),
	}
	resp := run(t, w)
	if !slices.Equal(resp.HardReasons, want) {
		t.Fatalf("硬因\n%+v\n期望\n%+v", resp.HardReasons, want)
	}
	if resp.RowStates != nil || resp.SeedIssues != nil || resp.CapHasSerialMinEnd {
		t.Fatalf("DiagnoseSkipped 只出硬因：%+v", resp)
	}
	// 不自动派工时，带资源缺失位的跳过行不可排，也就不记硬因；预设齐全的自制行与外协行照常诊断，冲突后道照样被前道冲突隔离。
	w.req.AutoAssign = false
	wantExclude := []wire.PfHardReasonRow{
		hard(r["赶不上固定后道"], wire.PfHardFixedSuccessorDeadline),
		hard(r["组首"], wire.PfHardFixedSuccessorDeadline),
		hard(r["组尾"], wire.PfHardFixedSuccessorDeadline),
	}
	if got := run(t, w).HardReasons; !slices.Equal(got, wantExclude) {
		t.Fatalf("不自动派工的硬因 %+v，期望 %+v", got, wantExclude)
	}
}

// TestDiagnoseCandidateEarliestFinish：候选人员里任一人能在上界内完工即健康；全员都越过上界才是固定后道冲突。越窗行自周二零点放行。
func TestDiagnoseCandidateEarliestFinish(t *testing.T) {
	w := newWorld(wire.PreflightModeDiagnoseSkipped, 1, 2)
	w.rest(0, diagnoseDay, diagnoseDay)
	row := w.op()
	w.internal(row, hourUs, -1, -1)
	w.readyAfterWindow(row, diagnoseDay)
	w.req.PfFixed[row] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 9)}
	if got := run(t, w).HardReasons; len(got) != 0 {
		t.Fatalf("人员 1 周二能在 09:00 完工：%+v", got)
	}
	w.rest(1, diagnoseDay, diagnoseDay)
	if got := run(t, w).HardReasons; !slices.Equal(got, []wire.PfHardReasonRow{hard(row, wire.PfHardFixedSuccessorDeadline)}) {
		t.Fatalf("两人周二都休息、周三完工越过上界：%+v", got)
	}
	w.req.PfFixed[row].HasFinishBy = false
	w.req.CalPeriodSets, w.req.CalPeriods = []wire.CalPeriodSetRow{{Count: 0}}, nil
	if got := run(t, w).HardReasons; !slices.Equal(got, []wire.PfHardReasonRow{hard(row, wire.PfHardCalendarNoWorkingTime)}) {
		t.Fatalf("默认时段集为空、视界内没有班段：%+v", got)
	}
}

// TestDiagnoseFinishByEquality：外协恰在固定后道上界完工不算冲突，晚 1µs 才是；合并外协组按整组周期推进，上界取组内最早。越窗行
// 自周二零点放行。
func TestDiagnoseFinishByEquality(t *testing.T) {
	w := newWorld(wire.PreflightModeDiagnoseSkipped, 1, 1)
	single, first, second := w.op(), w.op(), w.op()
	for _, row := range []int{single, first, second} {
		w.external(row, 6*hourUs)
		w.readyAfterWindow(row, diagnoseDay)
	}
	w.req.PfChain[single].ExtCycleUs = 4 * hourUs
	w.req.PfFixed[single] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 4)}
	w.group(first, 2)
	w.group(second, 2)
	w.req.PfFixed[first] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 7)}
	w.req.PfFixed[second] = wire.PfFixedRow{HasFinishBy: true, FinishByUs: at(diagnoseDay, 6)}
	if got := run(t, w).HardReasons; len(got) != 0 {
		t.Fatalf("恰在上界完工：%+v", got)
	}
	for _, row := range []int{single, first, second} {
		w.req.PfChain[row].ExtCycleUs++
	}
	want := []wire.PfHardReasonRow{
		hard(single, wire.PfHardFixedSuccessorDeadline), hard(first, wire.PfHardFixedSuccessorDeadline), hard(second, wire.PfHardFixedSuccessorDeadline),
	}
	if got := run(t, w).HardReasons; !slices.Equal(got, want) {
		t.Fatalf("晚 1µs：%+v，期望 %+v", got, want)
	}
}
