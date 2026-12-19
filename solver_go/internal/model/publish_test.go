package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// pubRows 把工序行逐道写成 [startUs, endUs) 的无资源结果行（发布复核只读工序与起止）。
func pubRows(startUs, endUs int64, ops ...uint32) []wire.SolveResultRow {
	var rows []wire.SolveResultRow
	for _, op := range ops {
		rows = append(rows, wire.SolveResultRow{OpIdx: op, StartUs: startUs, EndUs: endUs})
	}
	return rows
}

// TestCheckPublicationPointAndEmpty 核点见证、空方案与零种子短路：首个排成零时长却不是零工时自制工序的结果行（如暂停已报满
// 余量为 0 而原定额非零）被拒，正长行、合法零工时点事件与真实顺排前缀部分结果放过；硬底种子、保留底盘与结果三者都空才是空方案。
func TestCheckPublicationPointAndEmpty(t *testing.T) {
	c := newFillCase()
	p := c.pending()
	a := c.pending(p)
	pt := c.point(a)
	pausedZero := func(preds ...uint32) uint32 {
		return c.add(wire.SolveOpRow{
			Role: wire.SolveOpPending, HasWorkType: true, WorkUs: 0, PointEligible: false,
			HasExecRelease: true, ExecReleaseUs: at(monday, 10),
		}, preds...)
	}
	d := pausedZero(pt)
	e := pausedZero(d)
	c.fill(p, at(monday, 8), at(monday, 9), 1, 1)
	f := c.frame(t)
	hard, kept := f.Card(CardSpec{}), f.Card(CardSpec{Fills: []uint32{0}})
	if len(hard.Seeds()) != 0 {
		t.Fatalf("硬底卡应为零种子，实际种子数 %d", len(hard.Seeds()))
	}
	prefix := append(pubRows(at(monday, 8), at(monday, 9), p), pubRows(at(monday, 9), at(monday, 10), a)...)
	withPoint := append(slices.Clone(prefix), pubRows(at(monday, 10), at(monday, 10), pt)...)
	withIllegalPoints := append(slices.Clone(withPoint), pubRows(at(monday, 10), at(monday, 10), d, e)...)
	cases := []struct {
		name    string
		card    *CardEnv
		results []wire.SolveResultRow
		want    wire.SolveCardRejectionRow
		reject  bool
	}{
		{"零种子首个暂停报满零时长非零工时结果行仍拒", &hard, withIllegalPoints,
			wire.SolveCardRejectionRow{Code: wire.SolveRejectPointDurationNonzero, OpIdx: d}, true},
		{"零种子正长与合法零工时结果行通过", &hard, withPoint, wire.SolveCardRejectionRow{}, false},
		{"零种子真实顺排前缀部分结果通过", &hard, prefix, wire.SolveCardRejectionRow{}, false},
		{"零种子三者都空仍拒", &hard, nil, wire.SolveCardRejectionRow{Code: wire.SolveRejectEmptyPlan}, true},
		{"只有保留底盘不算空", &kept, nil, wire.SolveCardRejectionRow{}, false},
	}
	for _, tc := range cases {
		got, reject := tc.card.CheckPublication(tc.results)
		if got != tc.want || reject != tc.reject {
			t.Errorf("%s：得 %+v %v，期望 %+v %v", tc.name, got, reject, tc.want, tc.reject)
		}
	}

	only := newFillCase()
	only.seed(wire.SolveSeedPinned, 0, 0, at(monday, 9), at(monday, 10), nil)
	fo := only.frame(t)
	seedOnly := fo.Card(CardSpec{})
	if got, reject := seedOnly.CheckPublication(nil); reject {
		t.Errorf("只有硬底种子不算空：得 %+v", got)
	}
}

// TestCheckPublicationPredBlocked 核固定安排前道悬空：按处置行序取首个前道悬空的固定安排（保留底盘与硬底种子同等，不按种子表序），
// 取它按宿主前道序首个未排入的前道，拒绝行带该前道在本卡的最早异组固定后继；点见证先于它。
func TestCheckPublicationPredBlocked(t *testing.T) {
	c := newFillCase()
	other, p0, p1 := c.pending(), c.pending(), c.pending()
	s1 := c.seed(wire.SolveSeedPinned, 0, 0, at(monday, 14), at(monday, 15), nil, p1, p0)
	r0, r1 := c.pending(), c.pending()
	q := c.pending(r1)
	s2 := c.seed(wire.SolveSeedHoldWindow, 2, 2, at(monday, 13), at(monday, 14), nil, r0, p1)
	c.fill(q, at(monday, 12), at(monday, 13), 1, 1)
	f := c.frame(t)
	hard, kept := f.Card(CardSpec{}), f.Card(CardSpec{Fills: []uint32{0}})
	blocked := func(op, succ uint32, succStartUs int64, basis wire.FixedBasis) wire.SolveCardRejectionRow {
		return wire.SolveCardRejectionRow{
			Code: wire.SolveRejectPredBlockedByFixed, OpIdx: op, SuccOpIdx: succ, SuccStartUs: succStartUs, SuccBasis: basis,
		}
	}
	rows := func(ops ...uint32) []wire.SolveResultRow { return pubRows(at(monday, 9), at(monday, 10), ops...) }
	cases := []struct {
		name    string
		card    *CardEnv
		results []wire.SolveResultRow
		want    wire.SolveCardRejectionRow
		reject  bool
	}{
		{"宿主前道序首个未排前道，最早固定后继是不重排时段", &hard, rows(other), blocked(p1, s2, at(monday, 13), wire.FixedBasisHoldWindow), true},
		{"跳过已排前道", &hard, rows(other, p1), blocked(p0, s1, at(monday, 14), wire.FixedBasisBatchPinned), true},
		{"下一道固定安排", &hard, rows(other, p1, p0), blocked(r0, s2, at(monday, 13), wire.FixedBasisHoldWindow), true},
		{"固定安排的前道都排入后放过", &hard, rows(other, p1, p0, r0), wire.SolveCardRejectionRow{}, false},
		{"保留底盘按处置行序先于硬底种子", &kept, rows(p1, p0), blocked(r1, q, at(monday, 12), wire.FixedBasisBaselineFill), true},
		{"保留底盘的前道排入后放过", &kept, rows(p1, p0, r0, r1), wire.SolveCardRejectionRow{}, false},
		{"点见证先于前道悬空", &hard, pubRows(at(monday, 9), at(monday, 9), p0),
			wire.SolveCardRejectionRow{Code: wire.SolveRejectPointDurationNonzero, OpIdx: p0}, true},
	}
	for _, tc := range cases {
		got, reject := tc.card.CheckPublication(tc.results)
		if got != tc.want || reject != tc.reject {
			t.Errorf("%s：得 %+v %v，期望 %+v %v", tc.name, got, reject, tc.want, tc.reject)
		}
	}
}

// TestCheckPublicationPredBlockedFollowsTopoOrder 核前道悬空按处置行序（TopoOrder，即 OrderRank 的 (批次, 序号, OpID)）而不按工序行
// （OpID）序找首个固定安排：后建的批次 0 工序 OpID 更大、处置行序却在先建的批次 1 之前，两批都有前道悬空的钉死安排时先报批次 0
// 的；它的前道排入后才轮到批次 1。
func TestCheckPublicationPredBlockedFollowsTopoOrder(t *testing.T) {
	c := newFillCase()
	p1 := c.pending()
	s1 := c.seed(wire.SolveSeedPinned, 0, 0, at(monday, 14), at(monday, 15), nil, p1)
	p0 := c.pending()
	s0 := c.seed(wire.SolveSeedPinned, 1, 1, at(monday, 12), at(monday, 13), nil, p0)
	for rank, i := range []uint32{p0, s0, p1, s1} {
		c.req.SolveOps[i].OrderRank = uint32(rank)
	}
	c.req.SolveOps[p1].BatchIdx, c.req.SolveOps[s1].BatchIdx = 1, 1
	f := c.frame(t)
	card := f.Card(CardSpec{})
	if p1 >= p0 || !slices.Equal(card.TopoOrder(), []int{int(p0), int(s0), int(p1), int(s1)}) {
		t.Fatalf("夹具应让处置行序与工序行序相反：工序行 p1=%d p0=%d，处置行序 %v", p1, p0, card.TopoOrder())
	}
	blocked := func(op, succ uint32, succStartUs int64) wire.SolveCardRejectionRow {
		return wire.SolveCardRejectionRow{
			Code: wire.SolveRejectPredBlockedByFixed, OpIdx: op, SuccOpIdx: succ, SuccStartUs: succStartUs, SuccBasis: wire.FixedBasisBatchPinned,
		}
	}
	cases := []struct {
		name    string
		results []wire.SolveResultRow
		want    wire.SolveCardRejectionRow
	}{
		{"两批都悬空时先报处置行序在前的批次 0", nil, blocked(p0, s0, at(monday, 12))},
		{"批次 0 的前道排入后报批次 1", pubRows(at(monday, 9), at(monday, 10), p0), blocked(p1, s1, at(monday, 14))},
	}
	for _, tc := range cases {
		if got, reject := card.CheckPublication(tc.results); got != tc.want || !reject {
			t.Errorf("%s：得 %+v %v，期望 %+v true", tc.name, got, reject, tc.want)
		}
	}
}
