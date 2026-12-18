package search

import (
	"cmp"
	"fmt"
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// TestSample：部分 Fisher–Yates 抽出 k 个互不相同、落在 [0, n) 的数；黄金值钉住随机流的用法。
func TestSample(t *testing.T) {
	r := newRng(wire.SolveStageIteratedGreedy, wire.SolveObjMinOverdue, 3)
	if got := sample(&r, 10, 4); !slices.Equal(got, []int{2, 0, 8, 3}) {
		t.Errorf("sample(10, 4) = %v", got)
	}
	if got := sample(&r, 5, 5); !slices.Equal(got, []int{0, 4, 1, 2, 3}) {
		t.Errorf("sample(5, 5) = %v", got)
	}
	if got := sample(&r, 3, 0); len(got) != 0 {
		t.Errorf("sample(3, 0) = %v", got)
	}
	for trial := range 500 {
		n := 1 + trial%20
		k := trial % (n + 1)
		got := sample(&r, n, k)
		seen := map[int]bool{}
		for _, x := range got {
			if x < 0 || x >= n || seen[x] {
				t.Fatalf("sample(%d, %d) = %v 越界或重复", n, k, got)
			}
			seen[x] = true
		}
		if len(got) != k {
			t.Fatalf("sample(%d, %d) 取了 %d 个", n, k, len(got))
		}
	}
}

// TestBatchRuin：批次级拆除重建换成批次序 + SLACK（k 为 0）、不带秩；从可移动批次的次序里拆出 min(d, 批次数 − 1) 个批次再插回，留存
// 批次保持原相对次序；钉选恰是留存批次工序的当前钉选。黄金值钉住同一随机流上四次拆除拆出的批次与新次序；混合流水车间的可移动批次是
// 0、2、3、4、5（批次 1 是种子批），拆出的批次下标可以不小于可移动批次数。
func TestBatchRuin(t *testing.T) {
	type ruin struct {
		d              int
		removed, order []uint32
	}
	for _, c := range []struct {
		name  string
		req   wire.SolveRequest
		ruins []ruin
	}{
		{"流水车间", fxFlowShop(), []ruin{{3, []uint32{0, 1, 5}, []uint32{3, 0, 2, 4, 1, 5}}, {2, []uint32{1, 3}, []uint32{3, 0, 1, 2, 4, 5}},
			{6, []uint32{0, 1, 2, 4, 5}, []uint32{0, 2, 1, 4, 3, 5}}, {9, []uint32{1, 2, 3, 4, 5}, []uint32{5, 2, 0, 1, 4, 3}}}},
		{"混合流水车间", fxMixedFlowShop(), []ruin{{3, []uint32{0, 2, 5}, []uint32{3, 2, 4, 0, 5}}, {2, []uint32{0, 3}, []uint32{3, 0, 2, 4, 5}},
			{6, []uint32{0, 2, 4, 5}, []uint32{0, 5, 2, 3, 4}}, {9, []uint32{0, 2, 3, 5}, []uint32{2, 4, 3, 0, 5}}}},
	} {
		card := fxCard(t, &c.req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, fxConfigured(&card), 1)
		cur.dec.Pins = o.inheritedPins(&cur)
		cur.dec.Rule, cur.dec.AtcKNum, cur.dec.AtcKDen = wire.SolveRuleAtc, 4, 1
		order := decode.BatchSequence(&card, &cur.dec)
		r := newRng(wire.SolveStageIteratedGreedy, wire.SolveObjMinOverdue, 4)
		for _, w := range c.ruins {
			gone := func(b uint32) bool { return slices.Contains(w.removed, b) }
			want := slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(p decode.Pin) bool { return gone(c.req.SolveOps[p.Op].BatchIdx) })
			if len(want) == 0 || len(want) == len(cur.dec.Pins) {
				t.Fatalf("%s d = %d：夹具应让拆除去掉一部分钉选、留下一部分（留下 %d 条）", c.name, w.d, len(want))
			}
			dec := o.batchRuin(&cur, order, &r, w.d)
			if !slices.Equal(dec.BatchOrder, w.order) || !slices.Equal(dec.Pins, want) {
				t.Errorf("%s d = %d：次序 %v、钉选 %v，应为 %v、%v", c.name, w.d, dec.BatchOrder, dec.Pins, w.order, want)
			}
			if kept := slices.DeleteFunc(slices.Clone(dec.BatchOrder), gone); !slices.Equal(kept, slices.DeleteFunc(slices.Clone(order), gone)) {
				t.Errorf("%s d = %d：留存批次的相对次序变了：%v", c.name, w.d, dec.BatchOrder)
			}
			if dec.Mode != wire.SolveDispatchBatchOrder || dec.Rule != wire.SolveRuleSlack || dec.AtcKNum != 0 || dec.AtcKDen != 0 ||
				dec.GraphRanks != nil {
				t.Errorf("%s d = %d：决策 %+v 应是批次序 + SLACK、k 为 0、不带秩", c.name, w.d, dec)
			}
		}
	}
}

// TestDecodedOrder：排出工序按 (开工, 完工, 下标)，没排出的按下标排在后面，再做稳定拓扑整理。分件车间构造解的排出（时刻是周一起的
// 小时）：4 [8,9)、0 [8,10)、7 [9,10)、2 [10,11)、1 [10,13)、9 [10,16)、5 [11,15)、3 [13,15)、8 [15,16)、6 [15,次日15)、10 [16,22)、
// 11 次日 [8,11)。窗口截在周二 08:00 时排出 4 [8,9)、7 [8,9)、0 [9,11)、5 [9,13)、9 [9,15)、1 [11,14)、2 [13,14)、8 [14,15)、
// 3 [14,16)、10 [15,21)，两道末道 6（外协越出窗口）、11（自动派工越出窗口）没排出，按下标排在最后。
func TestDecodedOrder(t *testing.T) {
	for _, c := range []struct {
		name   string
		short  bool
		failed []uint32
		want   []int
	}{
		{"构造解", false, nil, []int{4, 0, 7, 2, 1, 9, 5, 3, 8, 6, 10, 11}},
		{"末道越出窗口", true, []uint32{6, 11}, []int{4, 7, 0, 5, 9, 1, 2, 8, 3, 10, 6, 11}},
	} {
		req := fxPieceShop()
		if c.short {
			req.WindowEndExclUs = fxAt(fxMonday+1, 8)
		}
		card := fxCard(t, &req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, fxConfigured(&card), 1)
		var failed []uint32
		for _, f := range cur.out.Failures {
			failed = append(failed, f.OpIdx)
		}
		if !slices.Equal(failed, c.failed) {
			t.Fatalf("%s：没排出的工序 %v，应为 %v", c.name, failed, c.failed)
		}
		if got := o.decodedOrder(&cur); !slices.Equal(got, c.want) {
			t.Errorf("%s：解码次序 %v，应为 %v", c.name, got, c.want)
		}
	}
}

// TestTardyPick：一半（向上取整）取拖期批次的工序（拖期降序、同拖期按解码次序），其余从剩下的工序（解码次序）里随机抽不重复样本；
// 拖期工序不足一半时只取拖期的那几道。分件车间只有批次 1（工序 4、5、6）拖期；剩余产能车间拖期的是批次 4（工序 6，拖期 33h）、批次 6
// （工序 8，9.6h）、批次 5（工序 7，9h），待排下标是工序行减一，解码次序里它们按 8、7、6 出现。黄金值的拖期部分是确定的，其余钉住
// 同一随机流的抽样。
func TestTardyPick(t *testing.T) {
	piece := fxPieceShop()
	capacity := fxCapShop()
	onlyOne := fxCapShop()
	onlyOne.SolveBatches[5], onlyOne.SolveBatches[6] = fxNoDue(wire.SolvePriorityNormal), fxNoDue(wire.SolvePriorityNormal)
	for _, c := range []struct {
		name string
		req  wire.SolveRequest
		d    int
		want []int
	}{
		{"分件车间 d=1", piece, 1, []int{4}}, {"分件车间 d=2", piece, 2, []int{4, 8}}, {"分件车间 d=3", piece, 3, []int{4, 5, 8}},
		{"分件车间 d=6", piece, 6, []int{4, 5, 6, 8, 7, 1}}, {"剩余产能 d=5", capacity, 5, []int{5, 7, 6, 2, 3}},
		{"剩余产能 d=4", capacity, 4, []int{5, 7, 2, 3}}, {"只有一道拖期 d=6", onlyOne, 6, []int{5, 7, 3, 0, 6, 1}},
	} {
		card := fxCard(t, &c.req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, fxConfigured(&card), 1)
		r := newRng(wire.SolveStageIteratedGreedy, wire.SolveObjMinTardiness, 9)
		if got := o.tardyPick(o.decodedOrder(&cur), o.batchFacts(&cur), &r, c.d); !slices.Equal(got, c.want) {
			t.Errorf("%s：取 %v，应为 %v", c.name, got, c.want)
		}
	}
}

// rankedOrder 是图优先秩 ranks 在待排工序上排出的次序（工序行）。
func rankedOrder(o *ops, ranks []uint32) []uint32 {
	out := slices.Clone(o.pending)
	slices.SortFunc(out, func(a, b uint32) int { return cmp.Compare(ranks[a], ranks[b]) })
	return out
}

// checkTopological 核 ranks 是待排工序上 0..P−1 的排列，且派工图的每条边都从小秩指向大秩。
func checkTopological(t *testing.T, o *ops, ranks []uint32, where string) {
	t.Helper()
	var got []uint32
	for _, row := range o.pending {
		got = append(got, ranks[row])
	}
	if slices.Sort(got); !slices.Equal(got, seqTo(len(o.pending))) {
		t.Fatalf("%s：秩不是待排工序上的排列：%v", where, ranks)
	}
	for k, ss := range o.flow.succ {
		for _, s := range ss {
			if ranks[o.pending[k]] >= ranks[o.pending[s]] {
				t.Fatalf("%s：秩违反派工图 %d → %d：%v", where, o.pending[k], o.pending[s], rankedOrder(o, ranks))
			}
		}
	}
}

// TestOpRuin：工序级拆除重建给出待排工序上的拓扑序，只改秩与钉选：未拆工序保持原相对次序，钉选恰是未拆工序的当前钉选。黄金值是分件
// 车间构造解（解码次序 4 0 7 2 1 9 5 3 8 6 10 11）上一代六次尝试拆出的工序与排出的次序：规模按 destroySizes 轮换、偶数次拆时间窗、
// 奇数次按拖期取，钉住两种拆法、重插位置与尝试次序的随机流用法。
func TestOpRuin(t *testing.T) {
	o := pieceOps(t)
	req := fxPieceShop()
	card := fxCard(t, &req)
	cur := fxAttempt(&card, fxConfigured(&card), 1)
	cur.dec.Pins = o.inheritedPins(&cur)
	seq := []uint32{4, 0, 7, 2, 1, 9, 5, 3, 8, 6, 10, 11}
	want := []struct{ removed, order []uint32 }{
		{[]uint32{7, 2, 1}, []uint32{7, 4, 0, 2, 9, 1, 5, 3, 8, 6, 10, 11}},
		{[]uint32{4, 11}, []uint32{0, 7, 2, 1, 9, 4, 5, 3, 8, 6, 10, 11}},
		{[]uint32{4, 0, 7, 2}, []uint32{0, 2, 4, 7, 1, 9, 5, 3, 8, 6, 10, 11}},
		{[]uint32{4}, []uint32{4, 0, 7, 2, 1, 9, 5, 3, 8, 6, 10, 11}},
		{[]uint32{7, 2, 1, 9, 5}, []uint32{7, 4, 0, 1, 2, 5, 3, 8, 9, 6, 10, 11}},
		{[]uint32{4, 5, 6, 11, 0, 2}, []uint32{0, 4, 7, 5, 1, 9, 2, 3, 8, 10, 11, 6}},
	}
	var reused uint32
	ps := fxPropose(&o, fxSeen(&card, cur.dec), &reused, improveIteratedGreedy, wire.SolveObjMinOverdue, &cur, 5, len(destroySizes))
	if len(ps) != len(want) || reused != 0 {
		t.Fatalf("一代收 %d 个、复用 %d 次，应收 %d 个", len(ps), reused, len(want))
	}
	for j, d := range destroySizes {
		dec, w := ps[j].dec, want[j]
		where := fmt.Sprintf("第 %d 次（d = %d）", j, d)
		gone := func(row uint32) bool { return slices.Contains(w.removed, row) }
		pins := slices.DeleteFunc(slices.Clone(cur.dec.Pins), func(p decode.Pin) bool { return gone(p.Op) })
		if len(pins) == len(cur.dec.Pins) {
			t.Fatalf("%s：夹具应拆到带钉选的工序", where)
		}
		checkTopological(t, &o, dec.GraphRanks, where)
		got := rankedOrder(&o, dec.GraphRanks)
		if !slices.Equal(got, w.order) || !slices.Equal(dec.Pins, pins) {
			t.Errorf("%s：排出 %v、钉选 %v，应为 %v、%v", where, got, dec.Pins, w.order, pins)
		}
		if kept := slices.DeleteFunc(slices.Clone(got), gone); !slices.Equal(kept, slices.DeleteFunc(slices.Clone(seq), gone)) {
			t.Errorf("%s：未拆工序的相对次序变了：%v", where, got)
		}
		if dec.Mode != cur.dec.Mode || dec.Rule != cur.dec.Rule || !slices.Equal(dec.BatchOrder, cur.dec.BatchOrder) {
			t.Errorf("%s：改了秩与钉选之外的字段：%+v", where, dec)
		}
	}
}

// TestReinsertKeepsTopology：被拆工序逐道从完整拓扑序里抽出、在前后道之间重插，任何拆除次序（含后道先于前道拆）都给出拓扑序。车间
// 是一条 A→B→C 链（批次 0）加两道独立工序 D、E：穷举链与独立工序的全部拓扑序、全部至多三道的拆除次序与 64 条随机流；在拓扑序
// A B C D E 上先拆 C 再拆 B，64 条随机流重插出不止一种次序。
func TestReinsertKeepsTopology(t *testing.T) {
	shop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	req := shop.request()
	req.GraphSearchEnabled = true
	req.SolveBatches = []wire.SolveBatchRow{fxBatch(wire.SolvePriorityNormal, fxMonday), fxNoDue(wire.SolvePriorityNormal),
		fxNoDue(wire.SolvePriorityNormal)}
	req.SolveOps = []wire.SolveOpRow{fxInternal(0, 10, 1, 1, fxHour), fxInternal(0, 20, 2, 1, fxHour), fxInternal(0, 30, 3, 1, fxHour),
		fxInternal(1, 40, 1, 1, fxHour), fxInternal(2, 50, 1, 1, fxHour)}
	fxFinalize(&req, fxChain(&req))
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	if !slices.Equal(o.flow.succ[0], []int{1}) || !slices.Equal(o.flow.succ[1], []int{2}) || len(o.flow.succ[3])+len(o.flow.succ[4]) != 0 {
		t.Fatalf("派工图应是 A→B→C 加两道独立工序：%v", o.flow.succ)
	}
	var seqs [][]int
	for _, p := range permutations([]int{0, 1, 2, 3, 4}) {
		if slices.Index(p, 0) < slices.Index(p, 1) && slices.Index(p, 1) < slices.Index(p, 2) {
			seqs = append(seqs, p)
		}
	}
	var removals [][]int
	for k := 1; k <= 3; k++ {
		for _, p := range permutations([]int{0, 1, 2, 3, 4}) {
			if !slices.ContainsFunc(removals, func(q []int) bool { return slices.Equal(q, p[:k]) }) {
				removals = append(removals, slices.Clone(p[:k]))
			}
		}
	}
	if len(seqs) != 20 || len(removals) != 5+20+60 {
		t.Fatalf("穷举了 %d 个拓扑序、%d 个拆除次序", len(seqs), len(removals))
	}
	for _, seq := range seqs {
		for _, removed := range removals {
			for gen := range uint32(64) {
				r := newRng(wire.SolveStageIteratedGreedy, wire.SolveObjMinOverdue, gen)
				kept := o.reinsert(seq, removed, &r)
				pos := make([]int, len(kept))
				for i, k := range kept {
					pos[k] = i
				}
				if got := slices.Sorted(slices.Values(kept)); !slices.Equal(got, []int{0, 1, 2, 3, 4}) || pos[0] > pos[1] || pos[1] > pos[2] {
					t.Fatalf("拓扑序 %v 上拆 %v（第 %d 条流）重插成 %v，违反 A→B→C", seq, removed, gen, kept)
				}
			}
		}
	}
	outcomes := map[string]bool{}
	for gen := range uint32(64) {
		r := newRng(wire.SolveStageIteratedGreedy, wire.SolveObjMinOverdue, gen)
		outcomes[fmt.Sprint(o.reinsert([]int{0, 1, 2, 3, 4}, []int{2, 1}, &r))] = true
	}
	if len(outcomes) < 2 {
		t.Fatalf("A B C D E 上先拆 C 再拆 B，64 条随机流只重插出 %d 种次序", len(outcomes))
	}
}

// permutations 是 xs 的全部排列（字典序）。
func permutations(xs []int) [][]int {
	if len(xs) <= 1 {
		return [][]int{slices.Clone(xs)}
	}
	var out [][]int
	for i, x := range xs {
		rest := slices.Delete(slices.Clone(xs), i, i+1)
		for _, p := range permutations(rest) {
			out = append(out, append([]int{x}, p...))
		}
	}
	return out
}

// TestRuins：分件卡或当前解带图优先秩时做工序级（带秩、模式照旧），否则做批次级（批次序、不带秩）；候选都不带来源档案。一代恰做 n
// 次尝试：收下的与撞去重表计复用的合起来是 n。工序或批次不足两个时没有尝试，恰两个时有。
func TestRuins(t *testing.T) {
	creq := fxCapShop()
	ccard := fxCard(t, &creq)
	cbase := fxConfigured(&ccard)
	capacity := newOps(&ccard, cbase)
	linear := fxAttempt(&ccard, cbase, 1)
	var none uint32
	first := fxPropose(&capacity, fxSeen(&ccard, cbase), &none, improveGraphReady, wire.SolveObjMinOverdue, &linear, 0, 1)
	if len(first) != 1 {
		t.Fatalf("GraphReady 首页应收下一档：%d 个", len(first))
	}
	p := first[0]
	ranked := fxAttempt(&ccard, p.dec, 2)
	ranked.hasProfile, ranked.profile = true, p.profile
	preq := fxPieceShop()
	pcard := fxCard(t, &preq)
	piece := newOps(&pcard, fxConfigured(&pcard))
	pcur := fxAttempt(&pcard, fxConfigured(&pcard), 1)
	for _, c := range []struct {
		name   string
		o      *ops
		cur    *attempt
		ranked bool
	}{{"启用图搜索、线性当前解", &capacity, &linear, false}, {"启用图搜索、带秩当前解", &capacity, &ranked, true}, {"分件卡", &piece, &pcur, true}} {
		var reused uint32
		ps := fxPropose(c.o, fxSeen(&c.o.card, c.cur.dec), &reused, improveIteratedGreedy, wire.SolveObjMinOverdue, c.cur, 3, 7)
		if len(ps) < 4 || len(ps)+int(reused) != 7 {
			t.Fatalf("%s：收 %d 个、复用 %d 次，应合起来恰为 7 次尝试", c.name, len(ps), reused)
		}
		for _, p := range ps {
			if (p.dec.GraphRanks != nil) != c.ranked || p.hasProfile {
				t.Fatalf("%s：候选 %+v 的秩与档案不对", c.name, p)
			}
			if !c.ranked && (p.dec.Mode != wire.SolveDispatchBatchOrder || p.dec.BatchOrder == nil) {
				t.Fatalf("%s：批次级候选应是批次序：%+v", c.name, p.dec)
			}
		}
	}

	shop := fxShop{machines: 1, operators: 1, types: [][2]uint32{{0, 1}}, auths: [][3]int32{{0, 0, 0}}}
	for _, c := range []struct {
		name    string
		batches int
		piece   bool
		tries   bool
	}{{"一个批次", 1, false, false}, {"两个批次", 2, false, true}, {"分件卡一道工序", 1, true, false}, {"分件卡两道工序", 2, true, true}} {
		req := shop.request()
		for b := range c.batches {
			req.SolveBatches = append(req.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday))
			op := fxInternal(uint32(b), int64(10+b), 1, 1, fxHour)
			if c.piece {
				op = fxPiece(op, 0)
			}
			req.SolveOps = append(req.SolveOps, op)
		}
		fxFinalize(&req, nil)
		card := fxCard(t, &req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, fxConfigured(&card), 1)
		var reused uint32
		ps := fxPropose(&o, fxSeen(&card), &reused, improveIteratedGreedy, wire.SolveObjMinOverdue, &cur, 0, 3)
		if got := len(ps)+int(reused) == 3; got != c.tries || !c.tries && len(ps)+int(reused) != 0 {
			t.Errorf("%s：收 %d 个、复用 %d 次", c.name, len(ps), reused)
		}
	}
}
