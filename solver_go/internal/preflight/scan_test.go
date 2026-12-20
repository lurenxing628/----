package preflight

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

const minuteUs = hourUs / 60

func planned(blamed, other int, startUs, endUs int64, resource uint32) wire.PfScanConflictRow {
	return wire.PfScanConflictRow{BlamedIdx: uint32(blamed), OtherIdx: uint32(other), OtherStartUs: startUs, OtherEndUs: endUs, ResourceIdx: resource}
}

func history(blamed int, startUs, endUs int64, resource uint32) wire.PfScanConflictRow {
	return wire.PfScanConflictRow{BlamedIdx: uint32(blamed), OtherIsHistory: true, OtherStartUs: startUs, OtherEndUs: endUs, ResourceIdx: resource}
}

func expectScan(t *testing.T, w *world, want []wire.PfScanConflictRow) {
	t.Helper()
	if got := run(t, w).ScanConflicts; !slices.Equal(got, want) {
		t.Fatalf("重叠冲突\n%+v\n期望\n%+v", got, want)
	}
}

// TestScanBlamesEachOpOnceAndKeepsActiveWitness：续占 10 与范围外实占都在机台 0、人员 0 上，历史实占在两轴各撞一次续占 10，只在
// 先扫的设备轴记一条；续占 10 已取证但 08:00–12:00 仍活跃，接着在机台 0 撞出同机同人的保留安排 20（人员轴不再记），再在人员 0 的
// 时间轴（ResourceIdx 2）撞出换到机台 1 的保留安排 30——它只与续占共用人员。
func TestScanBlamesEachOpOnceAndKeepsActiveWitness(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 2, 1)
	cont, held20, held30 := w.op(), w.op(), w.op()
	w.mandatory(cont)
	w.ledger(cont, wire.PfLedgerContinuation, at(monday, 8), at(monday, 12), 0, 0)
	w.seed(held20, wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 10), hourUs, 0, 0)
	w.seed(held30, wire.PfSeedFreezeWindow, at(monday, 10), at(monday, 11), hourUs, 1, 0)
	w.outside(99, at(monday, 8), at(monday, 9), 0, 0)
	expectScan(t, w, []wire.PfScanConflictRow{
		history(cont, at(monday, 8), at(monday, 9), 0),
		planned(held20, cont, at(monday, 8), at(monday, 12), 0),
		planned(held30, cont, at(monday, 8), at(monday, 12), 2),
	})
}

// TestScanHeldBlamedBeforeContinuation：保留安排先到、续占后到时，归责的是仍未归责的保留安排、对照段是这条续占；续占本身仍未归责，
// 随后被历史实占撞出；保留安排在止点到期，不再作对照。
func TestScanHeldBlamedBeforeContinuation(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 3)
	held, cont := w.op(), w.op()
	w.seed(held, wire.PfSeedFreezeWindow, at(monday, 8), at(monday, 10), 2*hourUs, 0, 2)
	w.mandatory(cont)
	w.ledger(cont, wire.PfLedgerContinuation, at(monday, 9), at(monday, 11), 0, 0)
	w.outside(99, at(monday, 10)+30*minuteUs, at(monday, 10)+45*minuteUs, 0, 1)
	expectScan(t, w, []wire.PfScanConflictRow{
		planned(held, cont, at(monday, 9), at(monday, 11), 0),
		history(cont, at(monday, 10)+30*minuteUs, at(monday, 10)+45*minuteUs, 0),
	})
}

// TestScanWithoutHeldSeeds：没有保留安排时续占之间按插入先后的活跃段对照；首尾相接不算重叠；已在设备轴归责的工序在人员轴不再记。
func TestScanWithoutHeldSeeds(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 2, 4)
	rows := []int{w.op(), w.op(), w.op(), w.op()}
	for _, row := range rows {
		w.mandatory(row)
	}
	w.ledger(rows[0], wire.PfLedgerContinuation, at(monday, 8), at(monday, 10), 0, 0)
	w.ledger(rows[1], wire.PfLedgerContinuation, at(monday, 9), at(monday, 11), 0, 0)
	w.ledger(rows[2], wire.PfLedgerContinuation, at(monday, 10), at(monday, 12), 1, 2)
	w.ledger(rows[3], wire.PfLedgerContinuation, at(monday, 11), at(monday, 12), 0, 3)
	expectScan(t, w, []wire.PfScanConflictRow{planned(rows[1], rows[0], at(monday, 8), at(monday, 10), 0)})
}

// TestScanTimelineMembership：处置的报工历史段入设备与人员两轴；被准入阻断去掉保留标记的种子、外协种子与零时长种子不入轴（rows[3]
// 与零时长的 rows[2] 都落在机台 0 的在制续占 rows[0] 尾段里，rows[2] 还与它同用人员 1，两条轴上都有活跃的续占段，入轴就会报
// 冲突）；仍保留的自制种子照样与在制续占按活跃段对照。
func TestScanTimelineMembership(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 2, 5)
	w.req.ResourceAdmission = true
	w.unproven(nil, []uint32{0})
	rows := []int{w.op(), w.op(), w.op(), w.op(), w.op(), w.op(), w.op()}
	// rows[0] 在制续占机台 0、人员 1，尾段 08:00–10:00；处置按工序主键升序，它排在其余处置之前。
	w.mandatory(rows[0])
	w.ledger(rows[0], wire.PfLedgerContinuation, at(monday, 8), at(monday, 10), 0, 1)
	w.externalSeed(w.seed(rows[1], wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 10), hourUs, 0, 1), hourUs)
	w.seed(rows[2], wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 9), 0, 0, 1)
	w.seed(rows[3], wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 10), hourUs, 0, 0)
	w.seed(rows[4], wire.PfSeedFreezeWindow, at(monday, 9)+30*minuteUs, at(monday, 10), 30*minuteUs, 1, 3)
	// rows[5] 在制续占机台 1、人员 4，尾段 09:00–09:45 与保留安排 rows[4] 在机台 1 上重叠。
	w.mandatory(rows[5])
	w.ledger(rows[5], wire.PfLedgerContinuation, at(monday, 9), at(monday, 9)+45*minuteUs, 1, 4)
	w.mandatory(rows[6])
	w.ledger(rows[6], wire.PfLedgerCompleted, at(monday, 8)+30*minuteUs, at(monday, 9)+15*minuteUs, 0, 0,
		wire.PfFrozenSegRow{StartUs: at(monday, 8) + 30*minuteUs, EndUs: at(monday, 9) + 15*minuteUs, MachineIdx: 1})
	resp := run(t, w)
	if resp.RowStates[rows[3]] != (wire.PfRowStateRow{Status: wire.PfBlocked}) {
		t.Fatalf("种子人员未证的行应被阻断并去掉保留标记：%+v", resp.RowStates[rows[3]])
	}
	want := []wire.PfScanConflictRow{
		history(rows[5], at(monday, 8)+30*minuteUs, at(monday, 9)+15*minuteUs, 1),
		planned(rows[4], rows[5], at(monday, 9), at(monday, 9)+45*minuteUs, 1),
	}
	if !slices.Equal(resp.ScanConflicts, want) {
		t.Fatalf("重叠冲突\n%+v\n期望\n%+v", resp.ScanConflicts, want)
	}
}

// TestScanHistoryLatest：历史实占按止点留最晚一条作后到计划段的对照，止点并列时先到的胜（后到的只在止点严格更晚时替换）；
// 计划段恰在历史止点开工不算重叠。
func TestScanHistoryLatest(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 2, 5)
	held, touching := w.op(), w.op()
	w.seed(held, wire.PfSeedFreezeWindow, at(monday, 11), at(monday, 13), 2*hourUs, 0, 3)
	w.seed(touching, wire.PfSeedFreezeWindow, at(monday, 12), at(monday, 13), hourUs, 1, 4)
	w.outside(97, at(monday, 9), at(monday, 12), 1, 0)
	w.outside(98, at(monday, 9), at(monday, 12), 0, 1)
	w.outside(99, at(monday, 10), at(monday, 12), 0, 2)
	expectScan(t, w, []wire.PfScanConflictRow{history(held, at(monday, 9), at(monday, 12), 0)})
}

// TestScanTouchingSegments：同一资源上首尾相接不算重叠——机台 0 两条在制续占、机台 1 续占尾段之后的保留安排、机台 2 保留安排之后的
// 范围外实占都恰在 09:00 交接，不报冲突；后到的一段各提前 1µs 才各报一条（续占对照最早活跃续占，保留安排对照最早活跃计划段，历史段
// 归责仍活跃的保留安排）。
func TestScanTouchingSegments(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 3, 5)
	a, b, cont, d, e := w.op(), w.op(), w.op(), w.op(), w.op()
	for _, r := range []struct{ row, machine, operator int }{{a, 0, 0}, {b, 0, 1}, {cont, 1, 2}, {d, 1, 3}, {e, 2, 4}} {
		w.internal(r.row, hourUs, r.machine, r.operator)
	}
	for _, r := range []struct {
		row               int
		startUs           int64
		machine, operator int
	}{{a, at(monday, 8), 0, 0}, {b, at(monday, 9), 0, 1}, {cont, at(monday, 8), 1, 2}} {
		w.mandatory(r.row)
		w.ledger(r.row, wire.PfLedgerContinuation, r.startUs, r.startUs+hourUs, r.machine, r.operator)
	}
	// 保留种子按开工升序。
	w.seed(e, wire.PfSeedFreezeWindow, at(monday, 8), at(monday, 9), hourUs, 2, 4)
	dSeed := w.seed(d, wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 10), hourUs, 1, 3)
	w.outside(99, at(monday, 9), at(monday, 10), 2, 4)
	expectScan(t, w, nil)
	// 处置按行号追加，b 的续占是第 1 条处置；它没有历史段，首开就是尾段起点。
	w.req.PfLedger[1].FirstStartUs--
	w.req.PfLedger[1].StartUs--
	w.req.PfLedger[1].EndUs--
	w.req.PfSeeds[dSeed].StartUs--
	w.req.PfSeeds[dSeed].EndUs--
	w.req.PfOutside[0].StartUs--
	expectScan(t, w, []wire.PfScanConflictRow{
		planned(b, a, at(monday, 8), at(monday, 9), 0),
		planned(d, cont, at(monday, 8), at(monday, 9), 1),
		history(e, at(monday, 9)-1, at(monday, 10), 2),
	})
}

// TestScanMultiMachineCapacityPriority：人员容量 K=2 下，2 条并行保留安排不冲突；续占到达时挤出第 2 条保留安排（留第 1 条与续占并行）；
// 历史实占到达时优先挤出保留安排，第 2 条历史实占到达使 L=0 才归责续占；第 3 条并行保留安排到达时归责自身。
func TestScanMultiMachineCapacityPriority(t *testing.T) {
	// 1. 两条保留安排并行在人员 0（K=2）无冲突；续占到达后仅归责第 2 条保留安排。
	w := newWorld(wire.PreflightModeEvaluate, 3, 1)
	w.req.CalOperators[0].MaxMachines = 2
	h1, h2, cont := w.op(), w.op(), w.op()
	w.seed(h1, wire.PfSeedFreezeWindow, at(monday, 8), at(monday, 11), 3*hourUs, 0, 0)
	w.seed(h2, wire.PfSeedFreezeWindow, at(monday, 8), at(monday, 11), 3*hourUs, 1, 0)
	expectScan(t, w, nil)

	w.mandatory(cont)
	w.ledger(cont, wire.PfLedgerContinuation, at(monday, 9), at(monday, 10), 2, 0)
	// 人员 0 的 ResourceIdx 为 MachineCount(3) + 0 = 3。
	expectScan(t, w, []wire.PfScanConflictRow{
		planned(h2, cont, at(monday, 9), at(monday, 10), 3),
	})

	// 2. 1 条历史 + 1 条续占 + 1 条保留安排在 K=2 下：历史(1) => L=1，续占安全、保留安排归责历史；
	//    再加第 2 条历史 => L=0，续占归责第 2 条历史。
	w2 := newWorld(wire.PreflightModeEvaluate, 4, 1)
	w2.req.CalOperators[0].MaxMachines = 2
	c1, h3 := w2.op(), w2.op()
	w2.mandatory(c1)
	w2.ledger(c1, wire.PfLedgerContinuation, at(monday, 8), at(monday, 12), 0, 0)
	w2.seed(h3, wire.PfSeedFreezeWindow, at(monday, 8), at(monday, 12), 4*hourUs, 1, 0)
	w2.outside(90, at(monday, 9), at(monday, 11), 2, 0)
	expectScan(t, w2, []wire.PfScanConflictRow{
		history(h3, at(monday, 9), at(monday, 11), 4),
	})
	w2.outside(91, at(monday, 9)+30*minuteUs, at(monday, 10)+30*minuteUs, 3, 0)
	expectScan(t, w2, []wire.PfScanConflictRow{
		history(h3, at(monday, 9), at(monday, 11), 4),
		history(c1, at(monday, 9)+30*minuteUs, at(monday, 10)+30*minuteUs, 4),
	})

	// 3. K=2 下 1 条续占 + 1 条保留安排已占满容量，再到达第 2 条保留安排（activeCont=1, activeHeld=1, limit=2）应归责自身。
	w3 := newWorld(wire.PreflightModeEvaluate, 3, 1)
	w3.req.CalOperators[0].MaxMachines = 2
	c3, ha, hb := w3.op(), w3.op(), w3.op()
	w3.mandatory(c3)
	w3.ledger(c3, wire.PfLedgerContinuation, at(monday, 8), at(monday, 12), 0, 0)
	w3.seed(ha, wire.PfSeedFreezeWindow, at(monday, 8), at(monday, 12), 4*hourUs, 1, 0)
	w3.seed(hb, wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 11), 2*hourUs, 2, 0)
	expectScan(t, w3, []wire.PfScanConflictRow{
		planned(hb, c3, at(monday, 8), at(monday, 12), 3),
	})
}
