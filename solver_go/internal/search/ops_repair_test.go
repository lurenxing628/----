package search

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// TestCandidatePairs：候选配对按 (授权秩, 设备, 人员) 升序；只有一对时没有可改的资源；恰两对时两对都在。
func TestCandidatePairs(t *testing.T) {
	o := capOps(t)
	m0, m1, p0, p1 := model.ResourceID(0), model.ResourceID(1), model.ResourceID(2), model.ResourceID(3)
	want := []decode.Pin{{Op: 1, Machine: m0, Operator: p0}, {Op: 1, Machine: m1, Operator: p1}, {Op: 1, Machine: m0, Operator: p1}}
	if got := o.pairs[1]; !slices.Equal(got, want) {
		t.Errorf("工序 1 的候选配对 %v，应为 %v", got, want)
	}
	one := []model.MachineCandidate{{Machine: m1, Operators: []model.RankedOperator{{Operator: p1}}}}
	if got := candidatePairs(5, one); got != nil {
		t.Errorf("只有一对时应没有可改资源：%v", got)
	}
	two := []model.MachineCandidate{{Machine: m1, Operators: []model.RankedOperator{{Operator: p0, Rank: 3}, {Operator: p1, Rank: 2}}}}
	if got := candidatePairs(5, two); !slices.Equal(got, []decode.Pin{{Op: 5, Machine: m1, Operator: p1}, {Op: 5, Machine: m1, Operator: p0}}) {
		t.Errorf("两对时 %v", got)
	}
	if o.pairs[3] != nil || o.pairs[0] != nil {
		t.Error("外协与种子没有候选配对")
	}
}

// capResults 是剩余产能车间上手工排的结果：工序 1 在 (设备 0, 人员 0) 到 15:00，工序 4 在 (设备 0, 人员 1) 到 15:00，工序 2 在
// (设备 1, 人员 1) 到 12:00，外协 3 到周二。
func capResults(card *model.CardEnv) []wire.SolveResultRow {
	return []wire.SolveResultRow{
		card.BuildSolveResultRow(2, 1, 3, fxAt(fxMonday, 10), fxAt(fxMonday, 12)),
		card.BuildSolveResultRow(1, 0, 2, fxAt(fxMonday, 12), fxAt(fxMonday, 15)),
		card.BuildSolveResultRow(4, 0, 3, fxAt(fxMonday, 14), fxAt(fxMonday, 15)),
		card.BuildSolveResultRow(3, model.NoResource, model.NoResource, fxAt(fxMonday, 12), fxAt(fxMonday+1, 12)),
	}
}

// TestInheritedPinsAndResourceRepairs：继承钉选是可改工序在当前解里用的配对（按工序升序）；资源修补按完工降序（同完工按工序）逐道把
// 那一道的钉选换成第一对不同的候选配对。资源号：设备 0、1，人员 0、1 是 2、3。
func TestInheritedPinsAndResourceRepairs(t *testing.T) {
	req := fxCapShop()
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	cur := attempt{seq: 1, dec: fxConfigured(&card), out: decode.Outcome{Results: capResults(&card)}}
	pins := o.inheritedPins(&cur)
	if want := []decode.Pin{{Op: 1, Machine: 0, Operator: 2}, {Op: 2, Machine: 1, Operator: 3}, {Op: 4, Machine: 0, Operator: 3}}; !slices.Equal(pins, want) {
		t.Fatalf("继承钉选 %v，应为 %v", pins, want)
	}
	got := o.resourceRepairs(&cur, pins)
	want := []repairMove{{at: 0, alt: decode.Pin{Op: 1, Machine: 1, Operator: 3}}, {at: 2, alt: decode.Pin{Op: 4, Machine: 0, Operator: 2}},
		{at: 1, alt: decode.Pin{Op: 2, Machine: 0, Operator: 2}}}
	if !slices.Equal(got, want) {
		t.Fatalf("资源修补 %+v，应为 %+v", got, want)
	}
}

// TestResourceRepairsCappedAtEight：可改工序多于 resourceRepair 道时只取完工最晚的那几道，换上的配对在本卡候选里、与原配对不同。
func TestResourceRepairsCappedAtEight(t *testing.T) {
	o, card := flowOps(t)
	cur := fxAttempt(&card, fxConfigured(&card), 1)
	pins := o.inheritedPins(&cur)
	moves := o.resourceRepairs(&cur, pins)
	if len(pins) <= resourceRepair || len(moves) != resourceRepair {
		t.Fatalf("可改工序 %d 道、资源修补 %d 条，应恰为 %d 条", len(pins), len(moves), resourceRepair)
	}
	end := map[uint32]int64{}
	for _, r := range cur.out.Results {
		end[r.OpIdx] = r.EndUs
	}
	var ends []int64
	for _, r := range cur.out.Results {
		if len(o.pairs[r.OpIdx]) > 0 {
			ends = append(ends, r.EndUs)
		}
	}
	slices.Sort(ends)
	slices.Reverse(ends)
	for i, m := range moves {
		op := pins[m.at].Op
		if m.alt.Op != op || m.alt == pins[m.at] || end[op] != ends[i] {
			t.Fatalf("第 %d 条资源修补 %+v 换的不是第 %d 晚完工的工序、或没换配对", i, m, i+1)
		}
		if !slices.ContainsFunc(card.Candidates(int(op)), func(c model.MachineCandidate) bool {
			return c.Machine == m.alt.Machine && slices.ContainsFunc(c.Operators, func(p model.RankedOperator) bool { return p.Operator == m.alt.Operator })
		}) {
			t.Fatalf("换上的配对 %+v 不在候选里", m.alt)
		}
	}
}

// tardyFacts 是按批次拖期 tardy（微秒，0 为按期）的批次完工事实：交期都在 0 时之后的同一刻，按期的提前一微秒完工。
func tardyFacts(tardy []int64) []batchFact {
	facts := make([]batchFact, len(tardy))
	for b, d := range tardy {
		facts[b] = batchFact{hasDue: true, hasFinish: true, dueUs: fxAt(fxMonday, 0), finishUs: fxAt(fxMonday, 0) + max(d, -1)}
		if d == 0 {
			facts[b].finishUs--
		}
	}
	return facts
}

// TestBatchRepairs：风险批是拖期最大的 3 个（同拖期按位置在前）；相邻交换挨着风险批的在前、各组按位置升序；单批插入按风险次序插到
// 队首、前移两位、后移两位、队尾（去重、去掉原位）；两张表逐条交错，较长的余下部分接在末尾。
func TestBatchRepairs(t *testing.T) {
	order := []uint32{5, 3, 7, 0, 1, 6, 2, 4}
	tardy := []int64{0, 0, 8, 0, 1, 8, 0, 3}
	want := [][]uint32{
		{3, 5, 7, 0, 1, 6, 2, 4}, {3, 7, 5, 0, 1, 6, 2, 4}, {5, 7, 3, 0, 1, 6, 2, 4}, {3, 7, 0, 1, 6, 2, 4, 5},
		{5, 3, 0, 7, 1, 6, 2, 4}, {2, 5, 3, 7, 0, 1, 6, 4}, {5, 3, 7, 0, 1, 2, 6, 4}, {5, 3, 7, 0, 2, 1, 6, 4},
		{5, 3, 7, 0, 1, 6, 4, 2}, {5, 3, 7, 0, 1, 6, 4, 2}, {5, 3, 7, 1, 0, 6, 2, 4}, {7, 5, 3, 0, 1, 6, 2, 4},
		{5, 3, 7, 0, 6, 1, 2, 4}, {5, 3, 0, 1, 7, 6, 2, 4}, {5, 3, 0, 1, 6, 2, 4, 7},
	}
	var got [][]uint32
	for _, m := range batchRepairs(order, tardyFacts(tardy)) {
		got = append(got, moved(order, m.from, m.to))
	}
	if !slices.EqualFunc(got, want, slices.Equal[[]uint32]) {
		t.Fatalf("批次修补\n%v\n应为\n%v", got, want)
	}
	if got := batchRepairs([]uint32{1, 0}, tardyFacts([]int64{0, 0})); !slices.Equal(got, []repairMove{{batch: true, from: 0, to: 1}}) {
		t.Errorf("没有风险批时只有相邻交换：%+v", got)
	}
}

// TestBatchRanks：按批次次序（可移动批次的排列）的图优先秩——待排工序取所在批次的名次，种子等非待排行为 0。混合剩余产能车间的批次 2
// 是种子批，次序只有 7 个批次、最大批次下标是 7。
func TestBatchRanks(t *testing.T) {
	o := capOps(t)
	ranks := make([]uint32, o.card.OpCount())
	o.batchRanks(ranks, []uint32{7, 6, 5, 4, 3, 2, 1, 0})
	if want := []uint32{0, 7, 6, 6, 5, 4, 3, 2, 1, 0}; !slices.Equal(ranks, want) {
		t.Fatalf("批次名次秩 %v，应为 %v", ranks, want)
	}
	mixed := fxMixedCapShop()
	mcard := fxCard(t, &mixed)
	mo := newOps(&mcard, fxConfigured(&mcard))
	ranks = make([]uint32, mo.card.OpCount())
	mo.batchRanks(ranks, []uint32{7, 6, 5, 4, 3, 1, 0})
	if want := []uint32{0, 6, 5, 5, 0, 4, 3, 2, 1, 0}; !slices.Equal(ranks, want) {
		t.Fatalf("混合卡的批次名次秩 %v，应为 %v", ranks, want)
	}
}

// TestRepairNeedsTwoMovableBatches：批次修补只在可移动批次至少两个时才有，资源修补照常。三批小车间（每道自制四个候选配对，种子让
// 设备 0、人员 0 先有负荷，首道自制派到设备 1、人员 1；资源号：设备 0、1，人员 0、1 是 2、3）：
//   - 批次 1 是种子（可移动批次 0、2）：相邻交换把批次 2 换到前面，再接两道工序的资源修补；
//   - 批次 0、2 是种子（只有批次 1 可移动）：只有工序 1 的资源修补。
func TestRepairNeedsTwoMovableBatches(t *testing.T) {
	for _, c := range []struct {
		name   string
		seeded []uint32
		want   string
	}{
		{"两个可移动批次", []uint32{1}, "batch [2 0] ranks=false profile=false\nres op0 m0/r2 ranks=false profile=false\n" +
			"res op2 m1/r3 ranks=false profile=false\n"},
		{"一个可移动批次", []uint32{0, 2}, "res op1 m0/r2 ranks=false profile=false\n"},
	} {
		req := fxTrioShop(c.seeded...)
		card := fxCard(t, &req)
		base := fxConfigured(&card)
		o := newOps(&card, base)
		cur := fxAttempt(&card, base, 1)
		var reused uint32
		ps := fxPropose(&o, fxSeen(&card, base), &reused, improveRepair, wire.SolveObjMinOverdue, &cur, 0, 64)
		if got := renderRepairs(ps, o.inheritedPins(&cur)); got != c.want || reused != 0 {
			t.Errorf("%s的修补候选（复用 %d 次）：\n%s应为：\n%s", c.name, reused, got, c.want)
		}
	}
}

// renderRepairs 把修补候选铺成文本：批次修补写新次序，资源修补写换上的钉选；末尾标出带不带秩与档案。
func renderRepairs(ps []proposal, inherited []decode.Pin) string {
	var b strings.Builder
	for _, p := range ps {
		if i := slices.IndexFunc(p.dec.Pins, func(q decode.Pin) bool { return !slices.Contains(inherited, q) }); i >= 0 {
			q := p.dec.Pins[i]
			fmt.Fprintf(&b, "res op%d m%d/r%d", q.Op, q.Machine, q.Operator)
		} else {
			fmt.Fprintf(&b, "batch %v", p.dec.BatchOrder)
		}
		fmt.Fprintf(&b, " ranks=%t profile=%t\n", p.dec.GraphRanks != nil, p.hasProfile)
	}
	return b.String()
}

// TestRepairProposals：分件车间构造解（线性）与 GraphReady 档案解（带秩）上的全部修补候选。批次修补钉在当前解的资源上、不带档案，
// 当前解带秩时秩是新次序的批次名次；资源修补沿用当前解的批次次序、秩与档案，只换一道钉选（资源号：设备 0..2，人员 0、1 是 3、4）。
// 批次次序是 0 1 2、风险批只有批次 1：相邻交换 (0,1)、(1,2) 与插入 1→0、1→2 交错，插入与交换排出同一次序而计复用；资源修补取完工
// 最晚的 8 道可改工序，接在批次修补后面。
func TestRepairProposals(t *testing.T) {
	req := fxPieceShop()
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	linear := fxAttempt(&card, base, 1)
	var none uint32
	gr := newOps(&card, base)
	p := fxPropose(&gr, fxSeen(&card, base), &none, improveGraphReady, wire.SolveObjMinOverdue, &linear, 0, 1)[0]
	ranked := fxAttempt(&card, p.dec, 2)
	ranked.hasProfile, ranked.profile = p.hasProfile, p.profile
	for _, c := range []struct {
		name string
		cur  attempt
		want string
	}{
		{"线性当前解", linear, `batch [1 0 2] ranks=false profile=false
res op11 m2/r4 ranks=false profile=false
res op8 m0/r3 ranks=false profile=false
batch [0 2 1] ranks=false profile=false
res op3 m2/r3 ranks=false profile=false
res op5 m1/r4 ranks=false profile=false
res op1 m0/r3 ranks=false profile=false
res op2 m2/r4 ranks=false profile=false
res op0 m1/r4 ranks=false profile=false
res op7 m0/r3 ranks=false profile=false
`},
		{"带秩当前解", ranked, `batch [1 0 2] ranks=true profile=false
res op11 m2/r3 ranks=true profile=true
res op3 m2/r4 ranks=true profile=true
batch [0 2 1] ranks=true profile=false
res op1 m0/r3 ranks=true profile=true
res op7 m1/r4 ranks=true profile=true
res op5 m1/r4 ranks=true profile=true
res op2 m2/r3 ranks=true profile=true
res op0 m0/r3 ranks=true profile=true
res op4 m2/r3 ranks=true profile=true
`},
	} {
		o := newOps(&card, base)
		var reused uint32
		ps := fxPropose(&o, fxSeen(&card, base), &reused, improveRepair, wire.SolveObjMinOverdue, &c.cur, 0, 64)
		inherited := o.inheritedPins(&c.cur)
		if got := renderRepairs(ps, inherited); got != c.want {
			t.Errorf("%s的修补候选：\n%s\n应为：\n%s", c.name, got, c.want)
		}
		order := decode.BatchSequence(&card, &c.cur.dec)
		for _, q := range ps {
			if q.hasProfile && !c.cur.hasProfile || len(q.dec.Pins) != len(inherited) {
				t.Fatalf("%s：候选 %+v 的档案或钉选数不对", c.name, q)
			}
			if !slices.Equal(q.dec.BatchOrder, order) {
				for _, row := range o.pending {
					if c.cur.dec.GraphRanks != nil && q.dec.GraphRanks[row] != uint32(slices.Index(q.dec.BatchOrder, req.SolveOps[row].BatchIdx)) {
						t.Fatalf("%s：批次修补 %v 上工序 %d 的秩不是它批次的名次", c.name, q.dec.BatchOrder, row)
					}
				}
			} else if !slices.Equal(q.dec.GraphRanks, c.cur.dec.GraphRanks) || q.hasProfile != c.cur.hasProfile || q.profile != c.cur.profile {
				t.Fatalf("%s：资源修补 %+v 应沿用当前解的秩与档案", c.name, q)
			}
		}
	}
}

// TestRepairCursorFollowsParent：修补游标绑定当前解：同一当前解上逐页接着推进，分页连起来与一次取完相同；换到另一当前解（原当前解的
// 首条修补）就为它从头生成，已见的候选计复用、后面的照样补上；换回原当前解时从头生成，候选都已解码过，全部计复用。
func TestRepairCursorFollowsParent(t *testing.T) {
	req := fxFlowShop()
	req.DispatchMode = wire.SolveDispatchBatchOrder
	card := fxCard(t, &req)
	base := fxConfigured(&card)
	curA := fxAttempt(&card, base, 1)
	dir := wire.SolveObjMinTardiness
	whole := func(cur *attempt) []proposal {
		o := newOps(&card, base)
		var none uint32
		return fxPropose(&o, fxSeen(&card), &none, improveRepair, dir, cur, 0, 64)
	}
	allA := whole(&curA)
	curB := fxAttempt(&card, allA[0].dec, 2)
	allB := whole(&curB)
	if len(allA) < 10 || len(allB) < 10 {
		t.Fatalf("两个当前解上的修补候选只有 %d、%d 条", len(allA), len(allB))
	}
	o := newOps(&card, base)
	seen := fxSeen(&card)
	var reused uint32
	var paged []proposal
	for k := uint32(0); ; k++ {
		page := fxPropose(&o, seen, &reused, improveRepair, dir, &curA, k, 3)
		if len(page) == 0 {
			break
		}
		paged = append(paged, page...)
	}
	if !slices.EqualFunc(paged, allA, sameProposal) || reused != 0 {
		t.Fatalf("逐页取 %d 条（复用 %d 次），应与一次取完的 %d 条相同", len(paged), reused, len(allA))
	}
	for _, k := range []int{0, 2} {
		seen[decisionKey(&card, &allB[k].dec)] = true
	}
	wantB := append([]proposal{allB[1]}, allB[3:]...)
	onB := fxPropose(&o, seen, &reused, improveRepair, dir, &curB, 9, 64)
	if !slices.EqualFunc(onB, wantB, sameProposal) || reused != 2 {
		t.Fatalf("另一当前解上收 %d 条、复用 %d 次，应为它的修补去掉已见的两条", len(onB), reused)
	}
	before := reused
	if back := fxPropose(&o, seen, &reused, improveRepair, dir, &curA, 10, 64); len(back) != 0 || int(reused-before) != len(allA) {
		t.Fatalf("换回原当前解时收 %d 条、新增复用 %d 次，应全部计复用", len(back), reused-before)
	}
}
