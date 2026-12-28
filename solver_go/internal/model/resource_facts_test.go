package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// TestResourceFactsGolden 是 7 项资源事实的可读黄金：计入硬底种子的正长自制分段、保留底盘整段、新排的正长自制结果与结果工序的范围外
// 历史段；点事件（种子与结果）、外协（种子与结果）、未保留的底盘候选与非结果工序的范围外段不计。内部跨度取全部计入段的包络，使用数
// 按不同资源去重，忙时逐段相加；Fill 只写方案行这 7 列。
func TestResourceFactsGolden(t *testing.T) {
	c := newFillCase()
	c.seed(wire.SolveSeedCompleted, 0, 0, at(monday, 9), at(monday, 12),
		[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 9), at(monday, 10)), fillSeg1(0, 0, at(monday, 11), at(monday, 12))})
	c.seed(wire.SolveSeedContinuation, 1, 1, at(monday, 14), at(monday, 15),
		[]wire.SolveSeedSegRow{fillSeg1(1, 1, at(monday, 12), at(monday, 13)), fillSeg1(1, 1, at(monday, 14), at(monday, 15))})
	c.seed(wire.SolveSeedPinned, 2, 2, at(monday, 8), at(monday, 8), nil)
	extSeed := c.add(wire.SolveOpRow{Role: wire.SolveOpHardSeed, External: true, WorkUs: hourUs})
	c.req.SolveSeeds = append(c.req.SolveSeeds, wire.SolveSeedRow{OpIdx: extSeed, Kind: wire.SolveSeedPinned, StartUs: at(monday, 9), EndUs: at(monday, 10)})
	kept, dropped, paused, pt, ext, idle := c.pending(), c.pending(), c.paused(), c.point(), c.external(hourUs), c.pending()
	c.fill(kept, at(monday, 13), at(monday, 14), 0, 1)
	c.fill(dropped, at(monday, 15), at(monday, 16), 2, 2)
	c.req.SolveOutside = []wire.SolveOutsideRow{
		{OpID: c.req.SolveOps[paused].OpID, MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday, 7), EndUs: at(monday, 8)},
		{OpID: c.req.SolveOps[idle].OpID, MachineIdx: 2, OperatorIdx: 2, StartUs: at(monday, 6), EndUs: at(monday, 7)},
		{OpID: 999, MachineIdx: 2, OperatorIdx: 2, StartUs: at(monday, 6), EndUs: at(monday, 7)},
	}
	f := c.frame(t)
	card := f.Card(CardSpec{Fills: []uint32{0}})
	machine1, operator0, machine2, operator2 := ResourceID(1), ResourceID(3), ResourceID(2), ResourceID(5)
	results := []wire.SolveResultRow{
		card.BuildSolveResultRow(paused, machine1, operator0, at(monday+1, 9), at(monday+1, 10)),
		card.BuildSolveResultRow(pt, machine2, operator2, at(monday+1, 11), at(monday+1, 11)),
		card.BuildSolveResultRow(ext, NoResource, NoResource, at(monday+1, 12), at(monday+1, 13)),
	}
	facts := card.ResourceFacts(results)
	row := wire.SolvePlanRow{FailedOps: 7}
	facts.Fill(&row)
	want := wire.SolvePlanRow{
		FailedOps: 7, MakespanInternalUs: at(monday+1, 10) - at(monday, 7), MachineUsedCount: 2, OperatorUsedCount: 2,
		OperatorUsedCapacityTotal: 2, MachineBusyUsTotal: 7 * hourUs, OperatorBusyUsTotal: 7 * hourUs,
		OperatorEffectiveBusyUsTotal: 7 * hourUs,
	}
	if row != want {
		t.Fatalf("卡头资源事实\n  得 %+v\n  期望 %+v", row, want)
	}
}

// TestResourceFactsPointOnly 核只有点事件结果、没有计入占用时 7 项全为 0。
func TestResourceFactsPointOnly(t *testing.T) {
	c := newFillCase()
	pt := c.point()
	f := c.frame(t)
	card := f.Card(CardSpec{})
	row := wire.SolvePlanRow{}
	facts := card.ResourceFacts([]wire.SolveResultRow{card.BuildSolveResultRow(pt, 0, 3, at(monday, 9), at(monday, 9))})
	facts.Fill(&row)
	if row != (wire.SolvePlanRow{}) {
		t.Errorf("卡头 %+v，期望全 0", row)
	}
}

// TestResourceFactsOutsideOfFirstRow 核范围外历史段归属第 0 行工序时同样计入：暂停工序是第 0 行，它的范围外段（设备 0/人员 0，周一
// 7–8 点）与它的新排结果（设备 1/人员 0，周二 9–10 点）都计入。
func TestResourceFactsOutsideOfFirstRow(t *testing.T) {
	c := newFillCase()
	paused := c.paused()
	c.req.SolveOutside = []wire.SolveOutsideRow{
		{OpID: c.req.SolveOps[paused].OpID, MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday, 7), EndUs: at(monday, 8)},
	}
	f := c.frame(t)
	card := f.Card(CardSpec{})
	facts := card.ResourceFacts([]wire.SolveResultRow{card.BuildSolveResultRow(paused, 1, 3, at(monday+1, 9), at(monday+1, 10))})
	var row wire.SolvePlanRow
	facts.Fill(&row)
	want := wire.SolvePlanRow{
		MakespanInternalUs: at(monday+1, 10) - at(monday, 7), MachineUsedCount: 2, OperatorUsedCount: 1,
		OperatorUsedCapacityTotal: 1, MachineBusyUsTotal: 2 * hourUs, OperatorBusyUsTotal: 2 * hourUs,
		OperatorEffectiveBusyUsTotal: 2 * hourUs,
	}
	if row != want {
		t.Fatalf("卡头资源事实\n  得 %+v\n  期望 %+v", row, want)
	}
}

// TestResourceFactsMultiMachineAndOverCapClamp：人员 0 容量 K=2，09:00-11:00 有 3 条同时发生的已完工历史实绩段（现场历史
// 允许超容 3 层），11:00-12:00 有 1 段合法新排结果；人员 1 容量 K=3 在 11:00-12:00 有 1 段合法新排结果。核
// OperatorUsedCapacityTotal=5、OperatorBusyUsTotal=8h，而有效忙时按 min(layers, K_o) 在 09:00-11:00 截顶为 2 层得
// 2h*2 + 1h*1 + 1h*1 = 6h。
func TestResourceFactsMultiMachineAndOverCapClamp(t *testing.T) {
	c := newFillCase()
	c.req.CalOperators[0].MaxMachines = 2
	c.req.CalOperators[1].MaxMachines = 3
	c.seed(wire.SolveSeedCompleted, 0, 0, at(monday, 9), at(monday, 11),
		[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 9), at(monday, 11))})
	c.seed(wire.SolveSeedCompleted, 1, 0, at(monday, 9), at(monday, 11),
		[]wire.SolveSeedSegRow{fillSeg1(1, 0, at(monday, 9), at(monday, 11))})
	c.seed(wire.SolveSeedCompleted, 2, 0, at(monday, 9), at(monday, 11),
		[]wire.SolveSeedSegRow{fillSeg1(2, 0, at(monday, 9), at(monday, 11))})
	opC, opD := c.pending(), c.pending()
	f := c.frame(t)
	card := f.Card(CardSpec{})
	m1, m2, op0, op1 := ResourceID(1), ResourceID(2), ResourceID(3), ResourceID(4)
	results := []wire.SolveResultRow{
		card.BuildSolveResultRow(opC, m1, op0, at(monday, 11), at(monday, 12)),
		card.BuildSolveResultRow(opD, m2, op1, at(monday, 11), at(monday, 12)),
	}
	var row wire.SolvePlanRow
	facts := card.ResourceFacts(results)
	facts.Fill(&row)
	want := wire.SolvePlanRow{
		MakespanInternalUs:           3 * hourUs,
		MachineUsedCount:             3,
		OperatorUsedCount:            2,
		OperatorUsedCapacityTotal:    5,
		MachineBusyUsTotal:           8 * hourUs,
		OperatorBusyUsTotal:          8 * hourUs,
		OperatorEffectiveBusyUsTotal: 6 * hourUs,
	}
	if row != want {
		t.Fatalf("一人多机资源事实不符\n  得 %+v\n  期望 %+v", row, want)
	}
}

// TestAddDemandMaskStaticExclusivityAndNormalizedBusy：人员容量 > 1 时不登记人员单侧与涉人精确配对掩码，设备侧照旧登记；
// CompareNormalizedBusy 精确比较 m + o/K，覆盖同机台比 o/K 与不同机台忙时联合改变破平排序。
func TestAddDemandMaskStaticExclusivityAndNormalizedBusy(t *testing.T) {
	c := newFillCase()
	c.req.AutoAssign = true
	c.req.CalOperators[0].MaxMachines = 2
	c.req.CalOperators[1].MaxMachines = 1
	// opFixedOp0：预设人员 0（K=2），可选机台 0/1/2；机台不唯一且人员 K=2，单侧与精确掩码均不应写入。
	opFixedOp0 := c.pending()
	c.req.SolveOps[opFixedOp0].HasOperator, c.req.SolveOps[opFixedOp0].OperatorIdx = true, 0
	// opFixedBoth：预设机台 0 + 人员 0（K=2），仅机台 0 记单侧掩码，人员 0 不记。
	opFixedBoth := c.pending()
	c.req.SolveOps[opFixedBoth].HasMachine, c.req.SolveOps[opFixedBoth].MachineIdx = true, 0
	c.req.SolveOps[opFixedBoth].HasOperator, c.req.SolveOps[opFixedBoth].OperatorIdx = true, 0
	// opFixedOp1：预设机台 1 + 人员 1（K=1），两侧均记。
	opFixedOp1 := c.pending()
	c.req.SolveOps[opFixedOp1].HasMachine, c.req.SolveOps[opFixedOp1].MachineIdx = true, 1
	c.req.SolveOps[opFixedOp1].HasOperator, c.req.SolveOps[opFixedOp1].OperatorIdx = true, 1

	f := c.frame(t)
	card := f.Card(CardSpec{})
	mask := make([]uint64, card.ResourceCount())
	exactCount := 0
	card.AddDemandMask(opFixedOp0, 1<<0, mask, func(ResourceID, ResourceID, uint64) { exactCount++ })
	card.AddDemandMask(opFixedBoth, 1<<1, mask, func(ResourceID, ResourceID, uint64) { exactCount++ })
	card.AddDemandMask(opFixedOp1, 1<<2, mask, func(ResourceID, ResourceID, uint64) { exactCount++ })
	if exactCount != 0 || mask[0] != 1<<1 || mask[1] != 1<<2 || mask[3] != 0 || mask[4] != 1<<2 {
		t.Fatalf("静态独占掩码不符：exact=%d mask=%b", exactCount, mask)
	}

	// 归一化忙时：同机台忙时下 10h + 30h/3 (=20h) < 10h + 21h/2 (=20.5h)，10h + 20h/2 == 10h + 30h/3。
	if CompareNormalizedBusy(10*hourUs, 30*hourUs, 3, 10*hourUs, 21*hourUs, 2) != -1 {
		t.Fatal("10h+30h/3 应小于 10h+21h/2")
	}
	if CompareNormalizedBusy(10*hourUs, 20*hourUs, 2, 10*hourUs, 30*hourUs, 3) != 0 {
		t.Fatal("10h+20h/2 应等于 10h+30h/3")
	}
	// 不同机台忙时与 K>1 人员归一化忙时联合破平：
	// 3h + 14h/3 (=7.67h) < 5h + 6h/2 (=8h) == 4h + 8h/2 (=8h) < 4h + 9h/2 (=8.5h)。
	// （若忽略机台忙时只比 o/K，14/3 > 6/2 会判反；若忽略 K 直接加总，3+14=17 > 5+6=11 也会判反。）
	if CompareNormalizedBusy(3*hourUs, 14*hourUs, 3, 5*hourUs, 6*hourUs, 2) != -1 ||
		CompareNormalizedBusy(5*hourUs, 6*hourUs, 2, 3*hourUs, 14*hourUs, 3) != 1 {
		t.Fatal("3h+14h/3 应小于 5h+6h/2")
	}
	if CompareNormalizedBusy(5*hourUs, 6*hourUs, 2, 4*hourUs, 8*hourUs, 2) != 0 {
		t.Fatal("5h+6h/2 应等于 4h+8h/2")
	}
	if CompareNormalizedBusy(5*hourUs, 6*hourUs, 2, 4*hourUs, 9*hourUs, 2) != -1 ||
		CompareNormalizedBusy(4*hourUs, 9*hourUs, 2, 5*hourUs, 6*hourUs, 2) != 1 {
		t.Fatal("5h+6h/2 应小于 4h+9h/2")
	}
}
