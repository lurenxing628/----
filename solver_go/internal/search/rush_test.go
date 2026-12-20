package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// rushDueUs 是交期 09-09 的排他时刻（09-10 零点）。
const rushDueUs = dayBase + dayUs

// rushDelivery 准入 chassisRequest(batches)（edit 可再改请求）并交出它的整批交付口径。批次交期日相对 09-09，工序按批次连续编号。
func rushDelivery(t *testing.T, batches []chassisBatch, edit func(*wire.SolveRequest)) delivery {
	t.Helper()
	req := chassisRequest(batches)
	edit(&req)
	f, rejection, ok := model.AdmitFrame(&req)
	if !ok {
		t.Fatalf("交付口径样例被准入拒绝: code=%d subject=%d", rejection.Code, rejection.SubjectIdx)
	}
	return newDelivery(&f)
}

// opsOf 是 n 道 1 小时工种 0 的串行工序。
func opsOf(n int) []chassisOp { return slices.Repeat([]chassisOp{{0, 1}}, n) }

func keepRequest(*wire.SolveRequest) {}

func resultAt(op uint32, endUs int64) wire.SolveResultRow {
	return wire.SolveResultRow{OpIdx: op, StartUs: endUs - 1, EndUs: endUs}
}

// TestDeliveryVerdict 核整批交付判定：整批工序都有安排（种子与新排结果合计）且交期已知才可判；最晚完工恰在排他交期时刻算逾期、拖
// 期 0；完工取全部安排的最大值而不是最后一条。
func TestDeliveryVerdict(t *testing.T) {
	n := wire.SolvePriorityNormal
	d := rushDelivery(t, []chassisBatch{
		{n, 0, false, opsOf(2)}, {n, 0, false, opsOf(2)}, {n, 0, false, opsOf(2)}, {n, 0, false, opsOf(2)},
		{n, 0, false, opsOf(1)}, {n, 0, false, opsOf(1)}, {n, 0, false, nil},
	}, func(req *wire.SolveRequest) {
		req.SolveBatches[4].HasDueDay, req.SolveBatches[4].DueDay = false, 0
		req.SolveBatches[5].DueDay = model.NoDueDay
	})
	// 工序行：批 0 = {0,1}，批 1 = {2,3}，批 2 = {4,5}，批 3 = {6,7}，批 4 = {8}，批 5 = {9}。
	seeds := []model.CardSeed{{OpIdx: 0, StartUs: 0, EndUs: rushDueUs + 50}, {OpIdx: 9, StartUs: 0, EndUs: 1}}
	results := []wire.SolveResultRow{
		resultAt(1, rushDueUs-10),                        // 批 0：种子 +50 是最大完工，晚于后来的结果
		resultAt(2, rushDueUs), resultAt(3, rushDueUs-5), // 批 1：恰在排他交期
		resultAt(4, rushDueUs-1), resultAt(5, rushDueUs-2), // 批 2：按期
		resultAt(6, rushDueUs-1),  // 批 3：工序 7 没有安排
		resultAt(8, rushDueUs+99), // 批 4：没有交期
	}
	tl := d.tally(seeds, results)
	want := []verdict{
		{known: true, overdue: true, delayUs: 50},
		{known: true, overdue: true, delayUs: 0},
		{known: true, overdue: false, delayUs: 0},
		{},
		{},
		{},
		{},
	}
	for b := range want {
		if got := d.verdict(&tl, uint32(b)); got != want[b] {
			t.Errorf("批 %d：verdict = %+v，期望 %+v", b, got, want[b])
		}
	}
}

// TestRushStats 核急单统计：只看紧急与特急批次，未达标批次按 BatchIdx 升序，无从判定的标 Unknown；拖期只累计交付已知而逾期的批
// 次。
func TestRushStats(t *testing.T) {
	d := rushDelivery(t, []chassisBatch{
		{wire.SolvePriorityCritical, 0, false, opsOf(1)}, // 0：逾期 30
		{wire.SolvePriorityNormal, 0, false, opsOf(1)},   // 1：普通批次逾期，不计
		{wire.SolvePriorityUrgent, 0, false, opsOf(1)},   // 2：按期
		{wire.SolvePriorityUrgent, 0, false, opsOf(2)},   // 3：有待料未排工序
		{wire.SolvePriorityCritical, 0, false, opsOf(1)}, // 4：逾期 7
	}, keepRequest)
	if !slices.Equal(d.rush, []uint32{0, 2, 3, 4}) {
		t.Fatalf("急单批次 = %v", d.rush)
	}
	tl := d.tally(nil, []wire.SolveResultRow{
		resultAt(0, rushDueUs+30), resultAt(1, rushDueUs+1000), resultAt(2, rushDueUs-1), resultAt(3, rushDueUs-1),
		resultAt(5, rushDueUs+7),
	})
	st := d.rushOf(&tl)
	if !slices.Equal(st.onTime, []uint32{2}) || st.unknown != 1 || st.tardinessUs != 37 {
		t.Fatalf("按期 %v、无从判定 %d、拖期 %d", st.onTime, st.unknown, st.tardinessUs)
	}
	wantUnmet := []wire.SolveCardRushBatchRow{{BatchIdx: 0}, {BatchIdx: 3, Unknown: true}, {BatchIdx: 4}}
	if !slices.Equal(st.unmet, wantUnmet) {
		t.Fatalf("未达标 = %v，期望 %v", st.unmet, wantUnmet)
	}
}

// TestRushWorse 核松弛卡急单三元组的比较：按期更多就不劣；同按期时无从判定更多即劣；三者前两项相同时拖期超过原卡 3600 微秒才劣。
func TestRushWorse(t *testing.T) {
	orig := rushStats{onTime: []uint32{1}, unknown: 1, tardinessUs: 1000}
	cases := []struct {
		name    string
		relaxed rushStats
		worse   bool
	}{
		{"拖期恰好放宽到 +3600", rushStats{onTime: []uint32{1}, unknown: 1, tardinessUs: 4600}, false},
		{"拖期 +3601", rushStats{onTime: []uint32{1}, unknown: 1, tardinessUs: 4601}, true},
		{"拖期更少", rushStats{onTime: []uint32{1}, unknown: 1, tardinessUs: 0}, false},
		{"无从判定多一批", rushStats{onTime: []uint32{1}, unknown: 2, tardinessUs: 0}, true},
		{"无从判定少一批", rushStats{onTime: []uint32{1}, unknown: 0, tardinessUs: 99999}, false},
		{"按期多一批", rushStats{onTime: []uint32{1, 2}, unknown: 5, tardinessUs: 99999}, false},
		{"按期少一批", rushStats{unknown: 0, tardinessUs: 0}, true},
	}
	for _, c := range cases {
		if got := rushWorse(&c.relaxed, &orig); got != c.worse {
			t.Errorf("%s：rushWorse = %v", c.name, got)
		}
	}
}

// TestOldRelief 核在用底盘老批次的逾期统计与松弛判定：只数交付已知而逾期的在用底盘批次；逾期批次更少即减轻，同数时
// 拖期须少 3600 微秒以上。
func TestOldRelief(t *testing.T) {
	normal := wire.SolvePriorityNormal
	d := rushDelivery(t, []chassisBatch{
		{normal, 0, true, opsOf(1)}, {normal, 0, true, opsOf(1)}, {normal, 0, false, opsOf(1)}, {normal, 0, true, opsOf(2)},
	}, keepRequest)
	base := d.tally(nil, []wire.SolveResultRow{
		resultAt(0, rushDueUs+10000), resultAt(1, rushDueUs+5000), resultAt(2, rushDueUs+77777), resultAt(3, rushDueUs+1),
	})
	relief := func(ends ...int64) bool {
		rows := make([]wire.SolveResultRow, len(ends))
		for i, e := range ends {
			rows[i] = resultAt(uint32(i), e)
		}
		relaxed := d.tally(nil, rows)
		return d.oldRelieved(&relaxed, &base)
	}
	cases := []struct {
		name string
		ok   bool
		ends []int64
	}{
		{"少一个逾期批次", true, []int64{rushDueUs - 1, rushDueUs + 50000}},
		{"同数、拖期少 3601", true, []int64{rushDueUs + 6399, rushDueUs + 5000}},
		{"同数、拖期恰少 3600", false, []int64{rushDueUs + 6400, rushDueUs + 5000}},
		{"多一个逾期批次", false, []int64{rushDueUs + 1, rushDueUs + 1, rushDueUs, rushDueUs, rushDueUs}},
	}
	for _, c := range cases {
		if got := relief(c.ends...); got != c.ok {
			t.Errorf("%s：oldRelieved = %v", c.name, got)
		}
	}
}

// 即使逾期总数和拖期都下降，也不能把损失转给原本按期的另一批；定向切点同时拦截 over<0&&delay>0 与 known->unknown；
// 松弛口径保留在用底盘急单的减负判定。
func TestProtectedOldIdentity(t *testing.T) {
	normal := chassisBatch{wire.SolvePriorityNormal, 0, true, opsOf(1)}
	d := rushDelivery(t, []chassisBatch{normal, normal, normal}, keepRequest)
	early, late := rushDueUs-8*hourUs, rushDueUs+9*hourUs
	base := d.tally(nil, []wire.SolveResultRow{resultAt(0, early), resultAt(1, late), resultAt(2, late)})
	swap := d.tally(nil, []wire.SolveResultRow{resultAt(0, late), resultAt(1, early), resultAt(2, early)})
	if d.protectedOldIntact(&swap, &base) || d.oldRelieved(&swap, &base) {
		t.Fatal("两批恢复按期却新增批 0 逾期，定向切点和松弛都应拒绝")
	}

	// over < 0 && delay > 0：救回批 1（少 1 批逾期），但批 2 拖期暴涨使总拖期增加，定向切点必须拦截。
	delayBlowup := d.tally(nil, []wire.SolveResultRow{resultAt(0, early), resultAt(1, early), resultAt(2, rushDueUs+25*hourUs)})
	if d.protectedOldIntact(&delayBlowup, &base) {
		t.Fatal("over < 0 且 delay > 0 时 protectedOldIntact 应拒绝")
	}
	// 正对照：over < 0 且 delay <= 0 时放行。
	delayBound := d.tally(nil, []wire.SolveResultRow{resultAt(0, early), resultAt(1, early), resultAt(2, rushDueUs+18*hourUs)})
	if !d.protectedOldIntact(&delayBound, &base) {
		t.Fatal("over < 0 且 delay <= 0 时 protectedOldIntact 应放行")
	}
	// known -> unknown：原本交付已知（即使逾期）的批 1 丢失覆盖，定向切点与松弛都必须拒绝。
	lostCover := d.tally(nil, []wire.SolveResultRow{resultAt(0, early), resultAt(2, early)})
	if d.protectedOldIntact(&lostCover, &base) || d.oldRelieved(&lostCover, &base) {
		t.Fatal("非急老单 known -> unknown 时定向切点和松弛都应拒绝")
	}

	// 在用底盘急单：松弛口径 includeRush=true 认可在用底盘急单逾期减轻，而不计入非在用底盘急单。
	dr := rushDelivery(t, []chassisBatch{
		{wire.SolvePriorityNormal, 0, true, opsOf(1)},
		{wire.SolvePriorityUrgent, 0, true, opsOf(1)},
		{wire.SolvePriorityUrgent, 0, false, opsOf(1)},
	}, keepRequest)
	rushBase := dr.tally(nil, []wire.SolveResultRow{resultAt(0, early), resultAt(1, rushDueUs+2*hourUs), resultAt(2, rushDueUs+2*hourUs)})
	chassisRushBetter := dr.tally(nil, []wire.SolveResultRow{resultAt(0, early), resultAt(1, rushDueUs+hourUs), resultAt(2, rushDueUs+2*hourUs)})
	if !dr.oldRelieved(&chassisRushBetter, &rushBase) {
		t.Fatal("在用底盘急单拖期减轻时 oldRelieved 应放行")
	}
	nonChassisRushBetter := dr.tally(nil, []wire.SolveResultRow{resultAt(0, early), resultAt(1, rushDueUs+2*hourUs), resultAt(2, early)})
	if dr.oldRelieved(&nonChassisRushBetter, &rushBase) {
		t.Fatal("仅非底盘急单改善不应触发 oldRelieved")
	}
}

// TestBaselineOnTime 核受挤批次的底盘基准：底盘版本最晚完工须严格早于排他交期。
func TestBaselineOnTime(t *testing.T) {
	n := wire.SolvePriorityNormal
	d := rushDelivery(t, []chassisBatch{{n, 0, true, opsOf(1)}, {n, 0, true, opsOf(1)}, {n, 0, true, opsOf(1)}},
		func(req *wire.SolveRequest) {
			for b, finish := range []int64{rushDueUs - 1, rushDueUs} {
				req.SolveBatches[b].HasBaselineFinish, req.SolveBatches[b].BaselineFinishUs = true, finish
			}
		})
	for b, want := range []bool{true, false, false} {
		if got := d.baselineOnTime(uint32(b)); got != want {
			t.Errorf("批 %d：baselineOnTime = %v，期望 %v", b, got, want)
		}
	}
}

// TestSqueezedOps 核受挤老批次的松弛工序：受挤批次是在用底盘里交付已知且逾期、底盘版本按期的批次，收它带有效预设（设备或人员）的
// 本卡待排工序；没有预设的自制工序与外协清空前后候选相同，不收。按期、底盘版本本就逾期或不在底盘的批次不算受挤。
func TestSqueezedOps(t *testing.T) {
	n := wire.SolvePriorityNormal
	req := chassisRequest([]chassisBatch{
		{n, 0, true, opsOf(4)},  // 批 0（工序 0-3）：受挤
		{n, 0, true, opsOf(1)},  // 批 1（工序 4）：按期
		{n, 0, true, opsOf(1)},  // 批 2（工序 5）：逾期，底盘版本也逾期
		{n, 0, false, opsOf(1)}, // 批 3（工序 6）：逾期，不在底盘
	})
	ops := req.SolveOps
	ops[0].HasMachine, ops[0].MachineIdx = true, 0
	ops[1].HasOperator, ops[1].OperatorIdx = true, 1
	ops[3].External, ops[3].HasWorkType = true, false
	for _, i := range []int{4, 5, 6} {
		ops[i].HasMachine, ops[i].MachineIdx = true, 1
	}
	for b, finish := range []int64{rushDueUs - 1, rushDueUs - 1, rushDueUs} {
		req.SolveBatches[b].HasBaselineFinish, req.SolveBatches[b].BaselineFinishUs = true, finish
	}
	_, r := chassisSolver(t, req)
	var results []wire.SolveResultRow
	for op, end := range []int64{rushDueUs, rushDueUs, rushDueUs, rushDueUs, rushDueUs - 1, rushDueUs, rushDueUs} {
		results = append(results, resultAt(uint32(op), end))
	}
	tl := r.del.tally(nil, results)
	if got := r.del.squeezedOps(&tl, &r.cards[0]); !slices.Equal(got, []uint32{0, 1}) {
		t.Errorf("受挤松弛工序 = %v，期望 [0 1]", got)
	}
}
