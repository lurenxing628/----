package model

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// proveHoliday 是人员 o 在 [from, to] 各日的个人休息日（整日替换为 0 分钟、两类许可都关）。
func proveHoliday(o uint32, from, to int32) []wire.CalPersonalDayRow {
	var rows []wire.CalPersonalDayRow
	for d := from; d <= to; d++ {
		rows = append(rows, wire.CalPersonalDayRow{OperatorIdx: o, Day: d, Holiday: true, EffBp: 10000})
	}
	return rows
}

// proveCandidates 是测试用的候选：预设了人员的自制待排行只有该人员（设备取预设或机台 0），其余自制待排行是机台 0 上的全部三名人员。
func proveCandidates(f *Frame) [][]MachineCandidate {
	ops := f.Request().SolveOps
	out := make([][]MachineCandidate, len(ops))
	for i, op := range ops {
		if op.External || op.Role != wire.SolveOpPending {
			continue
		}
		if op.HasOperator {
			out[i] = proveCand(f, op.MachineIdx, op.OperatorIdx)
		} else {
			out[i] = proveCand(f, 0, 0, 1, 2)
		}
	}
	return out
}

// proveCand 是机台 machine 上按给定人员下标的一台候选设备。
func proveCand(f *Frame, machine uint32, operators ...uint32) []MachineCandidate {
	mc := MachineCandidate{Machine: ResourceID(machine)}
	for _, o := range operators {
		mc.Operators = append(mc.Operators, RankedOperator{Operator: f.operatorID(o)})
	}
	return []MachineCandidate{mc}
}

// proveRun 按保留底盘 fills 的固定端点证明一张卡：待排是 Pending 行去掉保留底盘。
func proveRun(f *Frame, fills []uint32, candidates [][]MachineCandidate, prior proveResult) proveResult {
	windows := f.boundWindows(fills)
	pending := make([]bool, f.OpCount())
	for i, op := range f.Request().SolveOps {
		pending[i] = op.Role == wire.SolveOpPending && !windows.rows[i].seeded
	}
	res, _ := f.proveCard(proveInput{pending: pending, candidates: candidates, windows: windows, prior: prior})
	return res
}

// proveFormat 是证明结论的可读快照：预隔离行按结论顺序，之后是有排除人员的行（人员写人员下标）。
func proveFormat(f *Frame, res proveResult) string {
	var lines []string
	for _, r := range res.rows {
		var s string
		switch r.Code {
		case wire.SolvePreExcludeCalendarNoWorkingTime:
			s = fmt.Sprintf("行%d 视界内无工作时间", r.OpIdx)
		case wire.SolvePreExcludeFixedSuccessorDeadline:
			s = fmt.Sprintf("行%d 越过截止%s", r.OpIdx, boundClock(r.DeadlineUs))
			if r.HasEstimatedEnd {
				s += " 估算完工" + boundClock(r.EstimatedEndUs)
			}
		case wire.SolvePreExcludePredecessorExcluded:
			s = fmt.Sprintf("行%d 前道已隔离 源头行%d", r.OpIdx, r.RootOpIdx)
		}
		if r.HasDeadline != (r.Code == wire.SolvePreExcludeFixedSuccessorDeadline) ||
			r.HasRootOp != (r.Code == wire.SolvePreExcludePredecessorExcluded) {
			s += " 字段有无不符"
		}
		lines = append(lines, s)
	}
	for i, people := range res.exhausted {
		if len(people) > 0 {
			var idx []uint32
			for _, o := range people {
				idx = append(idx, uint32(o)-f.machineCount)
			}
			lines = append(lines, fmt.Sprintf("行%d 排除人员%v", i, idx))
		}
	}
	return strings.Join(lines, "\n")
}

// proveChainRequest：批次 0（普通）行0→1→2→3→4：行0 自制预设人员 1（两周全休），行1 自制自动派工，行2 外协 2 小时，行3 是钉死外协
// 种子 [d1 08:00, d1 10:00)，行4 自制预设人员 0。批次 1（急件）：行5 自制自动派工；行6 自制预设人员 0、3 小时，后道行7 是钉死外协
// 种子 [d0 10:00, d0 12:00)，另一后道行8 待排外协。
func proveChainRequest() wire.SolveRequest {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs, HasMachine: true, HasOperator: true, OperatorIdx: 1},
		{Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs},
		{Role: wire.SolveOpPending, External: true, Seq: 3, WorkUs: 2 * hourUs},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 4},
		{Role: wire.SolveOpPending, Seq: 5, WorkUs: hourUs, HasMachine: true, HasOperator: true},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 2, WorkUs: 3 * hourUs, HasMachine: true, MachineIdx: 1, HasOperator: true},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, External: true, Seq: 3},
		{BatchIdx: 1, Role: wire.SolveOpPending, External: true, Seq: 4, WorkUs: hourUs},
	}, [][]uint32{nil, {0}, {1}, {2}, {3}, nil, nil, {6}, {6}})
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 3, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 8), EndUs: at(monday+1, 10)},
		{OpIdx: 7, Kind: wire.SolveSeedPinned, StartUs: at(monday, 10), EndUs: at(monday, 12)},
	}
	req.CalPersonalDays = proveHoliday(1, monday-1, monday+13)
	return req
}

// TestProveChain：自身失败的行沿必经后道级联隔离（源头是首个失败者），固定种子不受前道隔离影响、照常给后道下界；自动派工工序
// 只记视界内无班段的人员；预隔离行按名次最小优先的拓扑推进顺序，与工序行号无关。
func TestProveChain(t *testing.T) {
	f := boundAdmit(t, proveChainRequest())
	res := proveRun(&f, nil, proveCandidates(&f), proveResult{})
	boundExpect(t, "按工序名次", proveFormat(&f, res), strings.Join([]string{
		"行0 视界内无工作时间",
		"行1 前道已隔离 源头行0",
		"行2 前道已隔离 源头行0",
		"行6 越过截止d0 10:00 估算完工d0 11:00",
		"行8 前道已隔离 源头行6",
		"行5 排除人员[1]",
	}, "\n"))
	want := []bool{true, true, true, false, false, false, true, false, true}
	if !slices.Equal(res.excluded, want) {
		t.Fatalf("隔离集 %v，应为 %v", res.excluded, want)
	}
	req := proveChainRequest()
	for i := range req.SolveOps {
		req.SolveOps[i].RefRank = uint32((i + 4) % len(req.SolveOps))
	}
	f = boundAdmit(t, req)
	boundExpect(t, "批次 1 名次在前", proveFormat(&f, proveRun(&f, nil, proveCandidates(&f), proveResult{})), strings.Join([]string{
		"行6 越过截止d0 10:00 估算完工d0 11:00",
		"行8 前道已隔离 源头行6",
		"行0 视界内无工作时间",
		"行1 前道已隔离 源头行0",
		"行2 前道已隔离 源头行0",
		"行5 排除人员[1]",
	}, "\n"))
}

// TestProveRelaxedOnPrior：松弛卡在已证结论上再证。松弛只清预设人员，候选人员只会扩大（行4 从预设人员 0 扩到三名人员），各行最早完工
// 只会提前，于是不新增隔离：已隔离的行不再参与、预隔离行原样保留，排除人员按本次候选重算（行4 记上全休的人员 1）；同一份已证结论
// 上的两次再证互不串扰，也不改写原结论。
func TestProveRelaxedOnPrior(t *testing.T) {
	f := boundAdmit(t, proveChainRequest())
	first := proveRun(&f, nil, proveCandidates(&f), proveResult{})
	before := proveFormat(&f, first)
	relaxed := proveCandidates(&f)
	relaxed[4] = proveCand(&f, 0, 0, 1, 2)
	second := proveRun(&f, nil, relaxed, first)
	third := proveRun(&f, nil, proveCandidates(&f), first)
	prefix := strings.Join([]string{
		"行0 视界内无工作时间",
		"行1 前道已隔离 源头行0",
		"行2 前道已隔离 源头行0",
		"行6 越过截止d0 10:00 估算完工d0 11:00",
		"行8 前道已隔离 源头行6",
	}, "\n")
	boundExpect(t, "松弛行4 再证", proveFormat(&f, second), prefix+"\n行4 排除人员[1]\n行5 排除人员[1]")
	boundExpect(t, "不松弛再证", proveFormat(&f, third), prefix+"\n行5 排除人员[1]")
	boundExpect(t, "原结论不变", proveFormat(&f, first), before)
	if !slices.Equal(second.excluded, first.excluded) || !slices.Equal(third.excluded, first.excluded) {
		t.Fatalf("再证隔离集 %v、%v，应同原结论 %v", second.excluded, third.excluded, first.excluded)
	}
}

// proveCandidateRequest：行0 是待排自制自动派工（工时 work），后道行1 是钉死外协种子 [deadline, +1h)（deadline 为 0 时行1 改成待排
// 外协，没有截止）；行2 是行0 后预设人员 2、75 小时的待排自制，用来观察行0 的最早完工（人员 2 从 d0 09:00 起还有 79 个工时、从
// d1 09:00 起只有 71 个）。人员 0 周一休息，人员 1 两周全休，人员 2 全勤；两周共 80 个工时，人员 0 只有 72 个。
func proveCandidateRequest(work, deadline int64) wire.SolveRequest {
	succ := wire.SolveOpRow{Role: wire.SolveOpHardSeed, External: true, Seq: 2}
	if deadline == 0 {
		succ = wire.SolveOpRow{Role: wire.SolveOpPending, External: true, Seq: 2, WorkUs: hourUs}
	}
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpPending, Seq: 1, WorkUs: work},
		succ,
		{Role: wire.SolveOpPending, Seq: 3, WorkUs: 75 * hourUs, HasMachine: true, HasOperator: true, OperatorIdx: 2},
	}, [][]uint32{nil, {0}, {0}})
	if deadline != 0 {
		req.SolveSeeds = []wire.SolveSeedRow{{OpIdx: 1, Kind: wire.SolveSeedPinned, StartUs: deadline, EndUs: deadline + hourUs}}
	}
	req.CalPersonalDays = append(proveHoliday(0, monday, monday), proveHoliday(1, monday-1, monday+13)...)
	return req
}

// TestProveCandidates：自动派工工序在候选人员间取视界与截止内最早的完工；全都排不了时，有人因真实班段越过截止即按截止隔离（估算
// 完工取已推出完工里最早的），否则按视界内无工作时间隔离。
func TestProveCandidates(t *testing.T) {
	cases := []struct {
		name     string
		work     int64
		deadline int64
		people   []uint32
		want     string
	}{
		{"后一位候选更早完工", hourUs, at(monday+4, 16), []uint32{0, 1, 2}, "行0 排除人员[1]"},
		{"都越过截止取更早的估算完工", hourUs, at(monday, 8) + hourUs/2, []uint32{0, 1, 2},
			"行0 越过截止d0 08:30 估算完工d0 09:00\n行2 前道已隔离 源头行0"},
		{"只有全休人员", hourUs, at(monday+4, 16), []uint32{1}, "行0 视界内无工作时间\n行2 前道已隔离 源头行0"},
		{"推不完的越界不给估算完工", 76 * hourUs, at(monday, 10), []uint32{0, 2},
			"行0 越过截止d0 10:00 估算完工d11 12:00\n行2 前道已隔离 源头行0"},
		{"只有推不完的越界", 76 * hourUs, at(monday, 10), []uint32{0, 1}, "行0 越过截止d0 10:00\n行2 前道已隔离 源头行0"},
		{"没有截止时推不完即无工作时间", 76 * hourUs, 0, []uint32{0, 1},
			"行0 视界内无工作时间\n行1 前道已隔离 源头行0\n行2 前道已隔离 源头行0"},
		{"没有截止时只记推不完的人员", 76 * hourUs, 0, []uint32{0, 2}, "行2 视界内无工作时间\n行0 排除人员[0]"},
	}
	for _, c := range cases {
		f := boundAdmit(t, proveCandidateRequest(c.work, c.deadline))
		candidates := proveCandidates(&f)
		candidates[0] = proveCand(&f, 0, c.people...)
		boundExpect(t, c.name, proveFormat(&f, proveRun(&f, nil, candidates, proveResult{})), c.want)
	}
}

// TestProveCandidateDedup：同一人员出现在多台候选设备上只推一次，排除人员不重复。
func TestProveCandidateDedup(t *testing.T) {
	f := boundAdmit(t, proveCandidateRequest(hourUs, at(monday+4, 16)))
	candidates := proveCandidates(&f)
	candidates[0] = append(proveCand(&f, 0, 1, 2), proveCand(&f, 1, 1)...)
	boundExpect(t, "人员 1 在两台设备上", proveFormat(&f, proveRun(&f, nil, candidates, proveResult{})), "行0 排除人员[1]")
}

// 行2、3 合并外协，只有行3 通向固定后道。行1 预设的人员周二休息，松弛后可换人周二开工。
func TestLatestFinishAcrossGroupAndRelax(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpPending, Seq: 1, External: true, WorkUs: hourUs},
		{Role: wire.SolveOpPending, Seq: 2, HasOperator: true, WorkUs: 2 * hourUs},
		{Role: wire.SolveOpPending, Seq: 3, External: true, HasExtGroup: true},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 1, External: true, HasExtGroup: true},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 2, External: true, WorkUs: hourUs},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, Seq: 3, External: true},
	}, [][]uint32{nil, {0}, {1}, nil, {3}, {4}})
	req.SolveBatches[1].HasDueDay, req.SolveBatches[1].DueDay = true, monday+1
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 2 * hourUs}}
	req.SolveSeeds = []wire.SolveSeedRow{{OpIdx: 5, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 13), EndUs: at(monday+1, 14)}}
	req.CalPersonalDays = proveHoliday(0, monday+1, monday+1)
	f := boundAdmit(t, req)
	card := f.Card(CardSpec{})
	relaxed := card.Relax([]uint32{1})
	for i, want := range []int64{at(monday, 14), at(monday+1, 10), at(monday+1, 12), at(monday+1, 12), at(monday+1, 13)} {
		if got, ok := card.LatestFinish(i); !ok || got != want {
			t.Fatalf("行%d 最迟完工 %s (%t)，应为 %s", i, boundClock(got), ok, boundClock(want))
		}
	}
	if got, ok := relaxed.LatestFinish(0); !ok || got != at(monday+1, 8) {
		t.Fatalf("松弛后行0 最迟完工 %s (%t)，应为 d1 08:00", boundClock(got), ok)
	}
	// 有限交期下 Relax 重算 SoftDueFinish（行1 可换周二出勤人员），且原卡切片不受改写。
	if got, ok := card.SoftDueFinish(0); !ok || got != at(monday, 14) {
		t.Fatalf("原卡行0 SoftDueFinish=%s (%t)，应为 d0 14:00", boundClock(got), ok)
	}
	if got, ok := relaxed.SoftDueFinish(0); !ok || got != at(monday+1, 14) {
		t.Fatalf("松弛卡行0 SoftDueFinish=%s (%t)，应为 d1 14:00", boundClock(got), ok)
	}
	if _, ok := card.FinishBy(0); ok {
		t.Fatal("跨组逆推不应改变固定后道闭截止")
	}
}

// TestSoftDueFinishPropagation 核工序级软交期逆推：
// ① 排他交期减 1µs 初值、同批 33h 合并外协组跨 CalFirstUs 折算（精确落到 calFirstUs - 5h）、无交期批返回 (NoDueUs, false)、不污染 FinishBy/LatestFinish；
// ② 五日窗口中前四日普通+急件（32h）、第五日仅许急件（急件共 40h），优先读普通轴（32/120）折算为 calFirstUs - 4h 而非急件轴（40/120）；
// ③ 纯急件窗口（普通轴 0、急件轴 8h/24h）回退急件轴折算；
// ④ 全局普通与急件均无班段时按 1:1 折算；
// ⑤ 全卡无有限交期时返回 (NoDueUs, false)。
func TestSoftDueFinishPropagation(t *testing.T) {
	calFirstUs := at(monday, 0)
	makeReq := func(windowEnd int64) wire.SolveRequest {
		req := boundRequest([]wire.SolveOpRow{
			{Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 3, External: true, HasExtGroup: true},
			{Role: wire.SolveOpPending, Seq: 4, External: true, HasExtGroup: true},
			{Role: wire.SolveOpPending, Seq: 5, External: true, WorkUs: 6 * hourUs},
			{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 1, External: true, WorkUs: hourUs},
		}, [][]uint32{nil, {0}, {1}, {2}, {3}, nil})
		req.WindowEndExclUs = windowEnd
		req.SolveBatches[0].HasDueDay, req.SolveBatches[0].DueDay = true, monday
		req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 33 * hourUs}}
		return req
	}

	// ① 5 工作日窗口（workRef=40h, wallRef=120h, 比值 1/3）：
	// 行4 初值 d1 00:00 - 1µs，逆推 6h 得 d0 18:00 - 1µs；同批合并组{2,3} 33h 跨界溢出 15h+1µs，按 1/3 折算得 calFirstUs - 5h；
	// 行1 在 <=calFirstUs 处线性倒推 1h 得 calFirstUs - 6h。
	t.Run("normal_window_33h_group_spill", func(t *testing.T) {
		f := boundAdmit(t, makeReq(at(monday+5, 0)))
		if f.CalFirstUs() != calFirstUs {
			t.Fatalf("CalFirstUs=%d，应为 %d", f.CalFirstUs(), calFirstUs)
		}
		card := f.Card(CardSpec{})
		wants := []struct {
			op int
			us int64
		}{
			{4, at(monday+1, 0) - 1},
			{3, at(monday, 18) - 1},
			{2, at(monday, 18) - 1},
			{1, calFirstUs - 5*hourUs},
			{0, calFirstUs - 6*hourUs},
		}
		for _, w := range wants {
			if got, ok := card.SoftDueFinish(w.op); !ok || got != w.us {
				t.Fatalf("行%d SoftDueFinish=(%d, %t)，应为 (%d, true)", w.op, got, ok, w.us)
			}
		}
		if got, ok := card.SoftDueFinish(5); ok || got != NoDueUs {
			t.Fatalf("无交期行5 SoftDueFinish=(%d, %t)，应为 (NoDueUs, false)", got, ok)
		}
		for i := range 6 {
			if _, ok := card.FinishBy(i); ok {
				t.Fatalf("行%d FinishBy 不应被软交期污染", i)
			}
			if _, ok := card.LatestFinish(i); ok {
				t.Fatalf("行%d LatestFinish 不应被软交期污染", i)
			}
		}
	})

	// ② 五日窗口中前四日普通+急件（32h）、第五日仅许急件（急件共 40h）：优先读普通轴 32/120=4/15，
	// 15h+1µs 折算为 4h 得 calFirstUs - 4h（若误读急件轴 40/120 则落 calFirstUs - 5h）。
	t.Run("mixed_normal_preferred_over_urgent", func(t *testing.T) {
		req := makeReq(at(monday+5, 0))
		req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: monday + 4, AllowNormal: false, AllowUrgent: true, EffBp: 10000}}
		f := boundAdmit(t, req)
		card := f.Card(CardSpec{})
		if got, ok := card.SoftDueFinish(1); !ok || got != calFirstUs-4*hourUs {
			t.Fatalf("混合五日窗口行1 SoftDueFinish=(%d, %t)，应按普通轴 32/120 得 (%d, true)", got, ok, calFirstUs-4*hourUs)
		}
		if got, ok := card.SoftDueFinish(0); !ok || got != calFirstUs-5*hourUs {
			t.Fatalf("混合五日窗口行0 SoftDueFinish=(%d, %t)，应为 (%d, true)", got, ok, calFirstUs-5*hourUs)
		}
	})

	// ③ 纯急件窗口：周一仅许急件（普通轴 workRef=0，急件轴 workRef=8h，wallRef=24h -> 1/3），仍折算为 calFirstUs - 5h。
	t.Run("urgent_only_window_fallback", func(t *testing.T) {
		req := makeReq(at(monday+1, 0))
		req.SolveBatches[0].Priority = wire.SolvePriorityUrgent
		req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: monday, AllowNormal: false, AllowUrgent: true, EffBp: 10000}}
		f := boundAdmit(t, req)
		card := f.Card(CardSpec{})
		if got, ok := card.SoftDueFinish(1); !ok || got != calFirstUs-5*hourUs {
			t.Fatalf("纯急件窗口行1 SoftDueFinish=(%d, %t)，应为 (%d, true)", got, ok, calFirstUs-5*hourUs)
		}
	})

	// ④ 全局普通与急件在窗口内均无班段（人员 0 靠个人日历出勤），外协溢出按 1:1 折算：calFirstUs - (15h + 1µs)。
	t.Run("global_empty_window_one_to_one", func(t *testing.T) {
		req := makeReq(at(monday+1, 0))
		req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: monday, Holiday: true, EffBp: 10000}}
		req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 0, Day: monday, AllowNormal: true, AllowUrgent: true, EffBp: 10000}}
		f := boundAdmit(t, req)
		card := f.Card(CardSpec{})
		want := calFirstUs - 15*hourUs - 1
		if got, ok := card.SoftDueFinish(1); !ok || got != want {
			t.Fatalf("全局空窗行1 SoftDueFinish=(%d, %t)，应为 (%d, true)", got, ok, want)
		}
	})

	// ⑤ 无有限交期卡 SoftDueFinish 返回 (NoDueUs, false)。
	t.Run("no_finite_due", func(t *testing.T) {
		req := boundRequest([]wire.SolveOpRow{
			{Role: wire.SolveOpPending, Seq: 1, External: true, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs},
		}, [][]uint32{nil, {0}})
		f := boundAdmit(t, req)
		card := f.Card(CardSpec{})
		for i := range 2 {
			if got, ok := card.SoftDueFinish(i); ok || got != NoDueUs {
				t.Fatalf("无有限交期卡行%d SoftDueFinish=(%d, %t)，应为 (NoDueUs, false)", i, got, ok)
			}
		}
	})
}

// TestLatestFinishBoundaries 核最迟完工逆推的分叉收紧、前置种子跳过、预隔离节点跳过、多候选人部分截止前不可行及无固定后道卡。
func TestLatestFinishBoundaries(t *testing.T) {
	// 分叉图（一紧一松后继、前置种子与预隔离节点）：
	// 行0（前置固定种子）→ 行1（待排外协 1h）分叉到：
	//   行2（1h → 固定种子行6 d1 13:00，逆推 d1 12:00）
	//   行3（1h → 固定种子行7 d1 11:00，逆推 d1 10:00，最紧）
	//   行4（1h → 固定种子行8 d1 15:00，逆推 d1 14:00，最松）
	//   行5（40h → 固定种子行9 d1 16:00，越过截止被预隔离，跳过不逆推）
	t.Run("fork_seed_and_excluded", func(t *testing.T) {
		req := boundRequest([]wire.SolveOpRow{
			{Role: wire.SolveOpHardSeed, Seq: 1, External: true},
			{Role: wire.SolveOpPending, Seq: 2, External: true, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 3, External: true, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 4, External: true, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 5, External: true, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 6, External: true, WorkUs: 40 * hourUs},
			{Role: wire.SolveOpHardSeed, Seq: 7, External: true},
			{Role: wire.SolveOpHardSeed, Seq: 8, External: true},
			{Role: wire.SolveOpHardSeed, Seq: 9, External: true},
			{Role: wire.SolveOpHardSeed, Seq: 10, External: true},
		}, [][]uint32{nil, {0}, {1}, {1}, {1}, {1}, {2}, {3}, {4}, {5}})
		req.SolveSeeds = []wire.SolveSeedRow{
			{OpIdx: 0, Kind: wire.SolveSeedPinned, StartUs: at(monday, 8), EndUs: at(monday, 9)},
			{OpIdx: 6, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 13), EndUs: at(monday+1, 14)},
			{OpIdx: 7, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 11), EndUs: at(monday+1, 12)},
			{OpIdx: 8, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 15), EndUs: at(monday+1, 16)},
			{OpIdx: 9, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 16), EndUs: at(monday+1, 17)},
		}
		f := boundAdmit(t, req)
		card := f.Card(CardSpec{})
		if ex := card.PreExclusions(); len(ex) != 1 || ex[0].OpIdx != 5 {
			t.Fatalf("应仅预隔离行5，实际 %+v", ex)
		}
		if got, ok := card.LatestFinish(1); !ok || got != at(monday+1, 10) {
			t.Fatalf("行1 最迟完工 %s (%t)，应取最紧后继逆推 d1 10:00", boundClock(got), ok)
		}
		if got, ok := card.LatestFinish(0); ok {
			t.Fatalf("前置种子行0 不应写最迟完工，实际 %s", boundClock(got))
		}
		if got, ok := card.LatestFinish(5); ok {
			t.Fatalf("预隔离行5 不应有最迟完工，实际 %s", boundClock(got))
		}
	})

	// 多候选人中部分人截止前不可行（仍在视界内有班段，不从候选扣掉）：
	// 人员 0 周一二休（周三起有班，截止 d1 12:00 前不可行），人员 2 周二休（最迟 d0 14:00），人员 1 全勤（最迟 d1 10:00）。
	t.Run("partial_infeasible_candidates", func(t *testing.T) {
		req := boundRequest([]wire.SolveOpRow{
			{Role: wire.SolveOpPending, Seq: 1, External: true, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 2, WorkUs: 2 * hourUs},
			{Role: wire.SolveOpHardSeed, Seq: 3, External: true},
		}, [][]uint32{nil, {0}, {1}})
		req.SolveSeeds = []wire.SolveSeedRow{
			{OpIdx: 2, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 12), EndUs: at(monday+1, 13)},
		}
		req.CalPersonalDays = append(proveHoliday(0, monday, monday+1), proveHoliday(2, monday+1, monday+1)...)
		f := boundAdmit(t, req)
		card := f.Card(CardSpec{})
		if len(card.Candidates(1)) == 0 || len(card.Candidates(1)[0].Operators) != 3 {
			t.Fatalf("三名候选人员在视界内均有班段，不应被扣掉：%+v", card.Candidates(1))
		}
		if got, ok := card.LatestFinish(1); !ok || got != at(monday+1, 12) {
			t.Fatalf("行1 最迟完工 %s (%t)，应为 d1 12:00", boundClock(got), ok)
		}
		if got, ok := card.LatestFinish(0); !ok || got != at(monday+1, 10) {
			t.Fatalf("行0 最迟完工 %s (%t)，应取可行候选里最晚开工 d1 10:00", boundClock(got), ok)
		}
	})

	// 无固定后道卡不建立 latestFinish，LatestFinish 返回 false。
	t.Run("no_fixed_successor", func(t *testing.T) {
		req := boundRequest([]wire.SolveOpRow{
			{Role: wire.SolveOpPending, Seq: 1, External: true, WorkUs: hourUs},
			{Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs},
		}, [][]uint32{nil, {0}})
		f := boundAdmit(t, req)
		card := f.Card(CardSpec{})
		if card.latestFinish != nil {
			t.Fatalf("无固定后道卡 latestFinish 应为 nil，实际长度 %d", len(card.latestFinish))
		}
		for i := range 2 {
			if got, ok := card.LatestFinish(i); ok {
				t.Fatalf("无固定后道卡行%d LatestFinish 应返回 false，实际 %s", i, boundClock(got))
			}
		}
	})
}

// proveGroupRequest：批次 0：行0 是已完工外协种子 [d0 08:00, d0 12:00)；行1、行2 是待排合并外协组 0 成员（整组 2 小时），行2 物料
// d1 到齐；行3 是行1 的后道钉死种子，首开 deadline；行4 是行2 后的 1 小时待排外协，后道行5 是钉死种子 [d1 02:59, d1 04:00)。
// 批次 1：行6、行7 自制预设全休的人员 1；行8、行9 是待排合并外协组 1 成员，前道分别是行6、行7，行9 的序号（于是 OrderRank）排在
// 行8 前。
func proveGroupRequest(deadline int64) wire.SolveRequest {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpHardSeed, External: true, Seq: 1, HasFirstStart: true, FirstStartUs: at(monday, 8)},
		{Role: wire.SolveOpPending, External: true, Seq: 2, HasExtGroup: true},
		{Role: wire.SolveOpPending, External: true, Seq: 3, HasExtGroup: true, HasMaterialDay: true, MaterialDay: monday + 1},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 4},
		{Role: wire.SolveOpPending, External: true, Seq: 5, WorkUs: hourUs},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 6},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs, HasMachine: true, HasOperator: true, OperatorIdx: 1},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs, HasMachine: true, HasOperator: true, OperatorIdx: 1},
		{BatchIdx: 1, Role: wire.SolveOpPending, External: true, Seq: 4, HasExtGroup: true, ExtGroupIdx: 1},
		{BatchIdx: 1, Role: wire.SolveOpPending, External: true, Seq: 3, HasExtGroup: true, ExtGroupIdx: 1},
	}, [][]uint32{nil, {0}, {0}, {1}, {2}, {4}, nil, nil, {6}, {7}})
	req.SolveExtGroups = []wire.SolveExtGroupRow{{TotalUs: 2 * hourUs}, {TotalUs: hourUs}}
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 0, Kind: wire.SolveSeedCompleted, StartUs: at(monday, 8), EndUs: at(monday, 12)},
		{OpIdx: 3, Kind: wire.SolveSeedPinned, StartUs: deadline, EndUs: deadline + hourUs},
		{OpIdx: 5, Kind: wire.SolveSeedPinned, StartUs: at(monday+1, 3) - hourUs/60, EndUs: at(monday+1, 4)},
	}
	req.CalPersonalDays = proveHoliday(1, monday-1, monday+13)
	return req
}

// TestProveGroups：可移动合并外协组整组推进——下界取各成员下界之大者，完工 = 下界 + 整组周期，截止取各成员截止之最早者，越界时各
// 成员各自是源头；组的外部前道里按成员 OrderRank × 宿主前道序首个被隔离者是级联源头。
func TestProveGroups(t *testing.T) {
	f := boundAdmit(t, proveGroupRequest(at(monday+1, 1)))
	boundExpect(t, "整组越过截止", proveFormat(&f, proveRun(&f, nil, proveCandidates(&f), proveResult{})), strings.Join([]string{
		"行1 越过截止d1 01:00 估算完工d1 02:00",
		"行2 越过截止d1 01:00 估算完工d1 02:00",
		"行4 前道已隔离 源头行2",
		"行6 视界内无工作时间",
		"行7 视界内无工作时间",
		"行9 前道已隔离 源头行7",
		"行8 前道已隔离 源头行7",
	}, "\n"))
	f = boundAdmit(t, proveGroupRequest(at(monday+1, 2)))
	boundExpect(t, "整组恰在截止完工", proveFormat(&f, proveRun(&f, nil, proveCandidates(&f), proveResult{})), strings.Join([]string{
		"行4 越过截止d1 02:59 估算完工d1 03:00",
		"行6 视界内无工作时间",
		"行7 视界内无工作时间",
		"行9 前道已隔离 源头行7",
		"行8 前道已隔离 源头行7",
	}, "\n"))
}

// TestProveUrgent：周一只许急件开工时，普通批次的自制工序推到周二、越过截止，急件批次照常在周一完工。
func TestProveUrgent(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs, HasMachine: true, HasOperator: true},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 2},
		{BatchIdx: 1, Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs, HasMachine: true, HasOperator: true},
		{BatchIdx: 1, Role: wire.SolveOpHardSeed, External: true, Seq: 2},
	}, [][]uint32{nil, {0}, nil, {2}})
	req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: monday, AllowUrgent: true, EffBp: 10000}}
	req.SolveSeeds = []wire.SolveSeedRow{
		{OpIdx: 1, Kind: wire.SolveSeedPinned, StartUs: at(monday, 16), EndUs: at(monday, 17)},
		{OpIdx: 3, Kind: wire.SolveSeedPinned, StartUs: at(monday, 16), EndUs: at(monday, 17)},
	}
	f := boundAdmit(t, req)
	boundExpect(t, "急件许可", proveFormat(&f, proveRun(&f, nil, proveCandidates(&f), proveResult{})),
		"行0 越过截止d0 16:00 估算完工d1 09:00")
}

// TestProveInactivePred：待料跳过的前道不是证明的活跃行，不挡后道推进。
func TestProveInactivePred(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpInactive, Seq: 1},
		{Role: wire.SolveOpPending, External: true, Seq: 2, WorkUs: hourUs},
		{Role: wire.SolveOpHardSeed, External: true, Seq: 3},
	}, [][]uint32{nil, {0}, {1}})
	req.SolveSeeds = []wire.SolveSeedRow{{OpIdx: 2, Kind: wire.SolveSeedPinned, StartUs: at(monday, 8) + hourUs/2, EndUs: at(monday, 10)}}
	f := boundAdmit(t, req)
	boundExpect(t, "跳过的前道", proveFormat(&f, proveRun(&f, nil, proveCandidates(&f), proveResult{})),
		"行1 越过截止d0 08:30 估算完工d0 09:00")
}

// TestProveHorizon：证明视界是排产起日起 3660 个自然日（末日 = 起日 + 3659），与工序自己的下界无关。日历只有两天有班：起日 + 3659
// 与起日 + 3660；人员 1 在前一天个人休息。行0（人员 0）在视界末日完工；行1（人员 1，物料晚一周到齐）只能在视界外开工。
func TestProveHorizon(t *testing.T) {
	req := boundRequest([]wire.SolveOpRow{
		{Role: wire.SolveOpPending, Seq: 1, WorkUs: hourUs, HasMachine: true, HasOperator: true},
		{Role: wire.SolveOpPending, Seq: 2, WorkUs: hourUs, HasMachine: true, HasOperator: true, OperatorIdx: 1,
			HasMaterialDay: true, MaterialDay: monday + 7},
	}, nil)
	req.CalLastDay = monday + 3661
	req.CalPeriodSets = []wire.CalPeriodSetRow{{Count: 1}, {Count: 0}}
	req.CalDefaultPeriodSet = 1
	edge := monday + 3659
	req.CalGlobalDays = []wire.CalGlobalDayRow{
		{Day: edge, AllowNormal: true, AllowUrgent: true, EffBp: 10000},
		{Day: edge + 1, AllowNormal: true, AllowUrgent: true, EffBp: 10000},
	}
	req.CalPersonalDays = proveHoliday(1, edge, edge)
	f := boundAdmit(t, req)
	boundExpect(t, "视界末日", proveFormat(&f, proveRun(&f, nil, proveCandidates(&f), proveResult{})), "行1 视界内无工作时间")
}

// proveReferenceTopology 是证明拓扑的参照：节点按行号建、成员排成 OrderRank 序，每步线性挑外部前道节点都已交出的名次最小节点。
func proveReferenceTopology(f *Frame, active, movable []bool) []Supernode {
	ops := f.Request().SolveOps
	var nodes []Supernode
	nodeOf := map[int]int{}
	for row := range ops {
		if !active[row] {
			continue
		}
		k := len(nodes)
		for j, nd := range nodes {
			if movable[row] && nd.Group && f.Group(nd.Members[0]).Idx == f.Group(row).Idx {
				k = j
			}
		}
		if k == len(nodes) {
			nodes = append(nodes, Supernode{Group: movable[row]})
		}
		nodes[k].Members = append(nodes[k].Members, row)
		nodeOf[row] = k
	}
	rank := make([]uint32, len(nodes))
	for k := range nodes {
		slices.SortFunc(nodes[k].Members, func(a, b int) int { return int(ops[a].OrderRank) - int(ops[b].OrderRank) })
		rank[k] = ^uint32(0)
		for _, m := range nodes[k].Members {
			rank[k] = min(rank[k], ops[m].RefRank)
			for _, p := range f.Preds(m) {
				if active[p] && nodeOf[int(p)] != k && !slices.Contains(nodes[k].Outside, int(p)) {
					nodes[k].Outside = append(nodes[k].Outside, int(p))
				}
			}
		}
	}
	emitted := make([]bool, len(nodes))
	var out []Supernode
	for {
		best := -1
		for k, nd := range nodes {
			ready := !emitted[k] && !slices.ContainsFunc(nd.Outside, func(p int) bool { return !emitted[nodeOf[p]] })
			if ready && (best < 0 || rank[k] < rank[best]) {
				best = k
			}
		}
		if best < 0 {
			return out
		}
		emitted[best] = true
		out = append(out, nodes[best])
	}
}

// proveRandom 是一帧随机请求（boundRandom 之上）：人员 0 全勤，人员 1 两周全休，人员 2 周一至周三休息；活动的自制与单道外协工时
// 1～40 小时，活动自制行一半预设人员；候选是一到三名随机人员。
func proveRandom(next func(int) int, n int) (wire.SolveRequest, func(f *Frame) [][]MachineCandidate) {
	req := boundRandom(next, n)
	for i := range req.SolveOps {
		op := &req.SolveOps[i]
		if op.Role == wire.SolveOpInactive {
			continue
		}
		if !op.HasExtGroup {
			op.WorkUs = int64(1+next(40)) * hourUs
		}
		if !op.External && next(2) == 0 {
			op.HasMachine, op.HasOperator, op.OperatorIdx = true, true, uint32(next(3))
		}
	}
	req.CalPersonalDays = append(proveHoliday(1, monday-1, monday+13), proveHoliday(2, monday, monday+2)...)
	picks := make([][]uint32, n)
	for i := range picks {
		picks[i] = []uint32{uint32(next(3)), uint32(next(3)), uint32(next(3))}[:1+next(3)]
	}
	return req, func(f *Frame) [][]MachineCandidate {
		out := proveCandidates(f)
		for i, op := range f.Request().SolveOps {
			if out[i] != nil && !op.HasOperator {
				out[i] = proveCand(f, 0, picks[i]...)
			}
		}
		return out
	}
}

// TestProveTopologyReference：随机工艺图、合并外协组、保留底盘与预隔离上，证明拓扑（活跃行 = 本卡固定安排与未隔离的待排行，活跃
// 非固定的外协组成员收缩；成员按 OrderRank、外部活跃前道去重保序）与名次最小优先的拓扑序同线性参照一致；收缩后成环的节点及其下游
// 不出现。
func TestProveTopologyReference(t *testing.T) {
	next := boundNext(99)
	groups, cycles, isolated := 0, 0, 0
	for round := 0; round < 400; round++ {
		req := boundRandom(next, 1+next(14))
		for i, rank := range boundRand(next, len(req.SolveOps)) {
			req.SolveOps[i].RefRank = uint32(rank)
		}
		f := boundAdmit(t, req)
		var fills []uint32
		for k := range req.SolveFills {
			if next(2) == 0 {
				fills = append(fills, uint32(k))
			}
		}
		windows := f.boundWindows(fills)
		n := f.OpCount()
		pending, excluded := make([]bool, n), make([]bool, n)
		active, movable := make([]bool, n), make([]bool, n)
		for i, op := range req.SolveOps {
			seeded := windows.rows[i].seeded
			pending[i] = op.Role == wire.SolveOpPending && !seeded
			excluded[i] = pending[i] && next(5) == 0
			active[i] = seeded || pending[i] && !excluded[i]
			movable[i] = active[i] && !seeded && op.External && op.HasExtGroup
			if excluded[i] {
				isolated++
			}
		}
		got := f.proveNodes(proveInput{pending: pending, windows: windows}, excluded)
		want := proveReferenceTopology(&f, active, movable)
		if !slices.EqualFunc(got, want, supernodeEqual) {
			t.Fatalf("第 %d 轮：得 %s，参照 %s", round, supernodeFormat(got), supernodeFormat(want))
		}
		total, live := 0, 0
		for _, nd := range want {
			total += len(nd.Members)
			if nd.Group && len(nd.Members) > 1 {
				groups++
			}
		}
		for _, a := range active {
			if a {
				live++
			}
		}
		if total < live {
			cycles++
		}
	}
	if groups == 0 || cycles == 0 || isolated == 0 {
		t.Fatalf("随机样本没有覆盖多成员组、收缩成环或预隔离：%d %d %d", groups, cycles, isolated)
	}
}

// TestProveInvariants：随机卡与随机再证起点上，证明结论满足：隔离集恰是起点隔离集与本次新增行；新增行只隔离本卡尚未隔离的待排行、
// 各行至多一次；级联行的源头是更早的自身失败行，且就是它所在超节点外部前道（OrderRank × 宿主序）里首个被隔离者的源头；外部前道有
// 被隔离者的超节点整体被级联隔离；自身失败行的外部前道都未被隔离。
func TestProveInvariants(t *testing.T) {
	next := boundNext(4242)
	cascades, selfFails, relaxed := 0, 0, 0
	for round := 0; round < 300; round++ {
		req, cands := proveRandom(next, 1+next(14))
		f := boundAdmit(t, req)
		var fills []uint32
		for k := range req.SolveFills {
			if next(2) == 0 {
				fills = append(fills, uint32(k))
			}
		}
		prior := proveResult{}
		if next(2) == 0 {
			prior = proveRun(&f, fills, cands(&f), proveResult{})
			relaxed += len(prior.rows)
		}
		res := proveRun(&f, fills, cands(&f), prior)
		windows := f.boundWindows(fills)
		n := f.OpCount()
		if !slices.Equal(res.rows[:len(prior.rows)], prior.rows) {
			t.Fatalf("第 %d 轮：起点的预隔离行被改写", round)
		}
		excluded := slices.Clone(prior.excluded)
		if excluded == nil {
			excluded = make([]bool, n)
		}
		active, movable := make([]bool, n), make([]bool, n)
		for i, op := range req.SolveOps {
			pending := op.Role == wire.SolveOpPending && !windows.rows[i].seeded
			active[i] = windows.rows[i].seeded || pending && !excluded[i]
			movable[i] = active[i] && !windows.rows[i].seeded && op.External && op.HasExtGroup
		}
		at := map[uint32]int{}
		for k, r := range res.rows[len(prior.rows):] {
			if !active[r.OpIdx] || windows.rows[r.OpIdx].seeded || excluded[r.OpIdx] {
				t.Fatalf("第 %d 轮：隔离了非活跃待排行或重复隔离 %+v", round, r)
			}
			excluded[r.OpIdx] = true
			at[r.OpIdx] = k
		}
		if !slices.Equal(excluded, res.excluded) {
			t.Fatalf("第 %d 轮：隔离集 %v 与预隔离行 %v 不符", round, res.excluded, res.rows)
		}
		root := func(q int) uint32 {
			if r := res.rows[len(prior.rows)+at[uint32(q)]]; r.HasRootOp {
				return r.RootOpIdx
			}
			return uint32(q)
		}
		for _, nd := range proveReferenceTopology(&f, active, movable) {
			first := slices.IndexFunc(nd.Outside, func(q int) bool { return res.excluded[q] })
			if windows.rows[nd.Members[0]].seeded {
				continue
			}
			for _, m := range nd.Members {
				k, hit := at[uint32(m)]
				if first < 0 {
					if hit && res.rows[len(prior.rows)+k].Code == wire.SolvePreExcludePredecessorExcluded {
						t.Fatalf("第 %d 轮：行 %d 没有被隔离的外部前道却被级联", round, m)
					}
					if hit {
						selfFails++
					}
					continue
				}
				r := res.rows[len(prior.rows)+k]
				q := nd.Outside[first]
				if !hit || r.Code != wire.SolvePreExcludePredecessorExcluded || r.RootOpIdx != root(q) || at[uint32(q)] >= k {
					t.Fatalf("第 %d 轮：行 %d 应按外部前道 %d 级联（源头 %d），得 %+v", round, m, q, root(q), r)
				}
				cascades++
			}
		}
	}
	if cascades == 0 || selfFails == 0 || relaxed == 0 {
		t.Fatalf("随机样本覆盖不足：级联 %d、自身失败 %d、再证起点行 %d", cascades, selfFails, relaxed)
	}
}
