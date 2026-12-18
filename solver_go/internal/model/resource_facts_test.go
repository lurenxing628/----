package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// TestResourceFactsGolden 是 5 项资源事实的可读黄金：计入硬底种子的正长自制分段、保留底盘整段、新排的正长自制结果与结果工序的范围外
// 历史段；点事件（种子与结果）、外协（种子与结果）、未保留的底盘候选与非结果工序的范围外段不计。内部跨度取全部计入段的包络，使用数
// 按不同资源去重，忙时逐段相加；Fill 只写卡头这 5 列。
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
	row := wire.SolveCardRow{FailedOps: 7}
	facts.Fill(&row)
	want := wire.SolveCardRow{
		FailedOps: 7, MakespanInternalUs: at(monday+1, 10) - at(monday, 7), MachineUsedCount: 2, OperatorUsedCount: 2,
		MachineBusyUsTotal: 7 * hourUs, OperatorBusyUsTotal: 7 * hourUs,
	}
	if row != want {
		t.Fatalf("卡头资源事实\n  得 %+v\n  期望 %+v", row, want)
	}
}

// TestResourceFactsPointOnly 核只有点事件结果、没有计入占用时 5 项全为 0。
func TestResourceFactsPointOnly(t *testing.T) {
	c := newFillCase()
	pt := c.point()
	f := c.frame(t)
	card := f.Card(CardSpec{})
	row := wire.SolveCardRow{}
	facts := card.ResourceFacts([]wire.SolveResultRow{card.BuildSolveResultRow(pt, 0, 3, at(monday, 9), at(monday, 9))})
	facts.Fill(&row)
	if row != (wire.SolveCardRow{}) {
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
	var row wire.SolveCardRow
	facts.Fill(&row)
	want := wire.SolveCardRow{
		MakespanInternalUs: at(monday+1, 10) - at(monday, 7), MachineUsedCount: 2, OperatorUsedCount: 1,
		MachineBusyUsTotal: 2 * hourUs, OperatorBusyUsTotal: 2 * hourUs,
	}
	if row != want {
		t.Fatalf("卡头资源事实\n  得 %+v\n  期望 %+v", row, want)
	}
}
