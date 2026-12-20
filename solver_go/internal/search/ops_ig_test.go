package search

import (
	"fmt"
	"slices"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// TestSample：部分 Fisher–Yates 抽出 k 个互不相同、落在 [0, n) 的数；黄金值钉住随机流的用法。
func TestSample(t *testing.T) {
	r := igRng(wire.SolveObjMinOverdue, 3)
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
		r := igRng(wire.SolveObjMinOverdue, 4)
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

// TestDispatchOrder：分件车间中早派的工序可以晚开工，窗口截短后未排工序按拓扑序追加。
func TestDispatchOrder(t *testing.T) {
	for _, c := range []struct {
		name   string
		short  bool
		failed []uint32
		want   []int
	}{
		{"构造解", false, nil, []int{4, 5, 6, 0, 1, 2, 3, 7, 8, 10, 9, 11}},
		{"末道越出窗口", true, []uint32{6, 11}, []int{4, 5, 0, 1, 2, 3, 7, 8, 10, 9, 6, 11}},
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
		if got := o.dispatchOrder(&cur); !slices.Equal(got, c.want) {
			t.Errorf("%s：派工次序 %v，应为 %v", c.name, got, c.want)
		}
	}
}

// TestDispatchOrderReplay：对完整 SGS 父解只按派工顺序赋秩，逐行复核工序、时间和机人配对。
func TestDispatchOrderReplay(t *testing.T) {
	var linear, piece, partial int
	for seed := range uint64(128) {
		req := searchFuzzRequest(seed)
		req.DispatchMode, req.GraphSearchEnabled = wire.SolveDispatchSgs, true
		card := fxCard(t, &req)
		base := fxConfigured(&card)
		o := newOps(&card, base)
		cur := fxAttempt(&card, base, 1)
		seq := o.dispatchOrder(&cur)
		dec := o.withDispatchOrder(cur.dec, seq)
		checkTopological(t, &o, dec.GraphRanks, fmt.Sprintf("seed=%d", seed))
		for i, r := range cur.out.Results {
			if o.pending[seq[i]] != r.OpIdx {
				t.Fatalf("seed=%d 第%d道工序不是实际派出的 %d", seed, i, r.OpIdx)
			}
		}
		if !cur.out.Scope.IsComplete {
			if len(cur.out.Results) < len(seq) {
				partial++
			}
			continue
		}
		if len(cur.out.Results) == 0 {
			continue
		}
		if card.PieceGraph() {
			piece++
		} else {
			linear++
		}
		replay := fxAttempt(&card, dec, 2)
		if !slices.Equal(cur.out.Results, replay.out.Results) {
			t.Fatalf("seed=%d 派工回放漂移：%v → %v", seed, cur.out.Results, replay.out.Results)
		}
	}
	if linear == 0 || piece == 0 || partial == 0 {
		t.Fatalf("覆盖不足：线性 %d，分件 %d，未排补序 %d", linear, piece, partial)
	}
}

// TestTardyPick：拖期降序，同拖期按派工次序。一半取拖期工序，不足时随机补足。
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
		{"分件车间 d=6", piece, 6, []int{4, 5, 6, 10, 1, 3}}, {"剩余产能 d=5", capacity, 5, []int{5, 7, 6, 8, 2}},
		{"剩余产能 d=4", capacity, 4, []int{5, 7, 4, 1}}, {"只有一道拖期 d=6", onlyOne, 6, []int{5, 7, 2, 0, 3, 4}},
	} {
		card := fxCard(t, &c.req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, fxConfigured(&card), 1)
		r := igRng(wire.SolveObjMinTardiness, 9)
		if got := o.critical(wire.SolveObjMinTardiness, &cur).tardyPick(&r, c.d); !slices.Equal(got, c.want) {
			t.Errorf("%s：取 %v，应为 %v", c.name, got, c.want)
		}
	}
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
	checkWaveOrder(t, o, ranks, where)
}

func checkWaveOrder(t *testing.T, o *ops, ranks []uint32, where string) {
	t.Helper()
	for k, ss := range o.flow.succ {
		for _, s := range ss {
			if ranks[o.pending[k]] > ranks[o.pending[s]] {
				t.Fatalf("%s：秩违反派工图 %d → %d：%v", where, o.pending[k], o.pending[s], ranks)
			}
		}
	}
}

// 批 0 的分件工序 0 汇合到同批外协工序 2（恰在交期排他点完工，缩短窗口则失败）；批 1 为独立 8h 特急竞争工序。
// 槽 0（CR）：减逾期双波次把批 0 提前首派 0，减换型单波次由 CR 选特急批 1 首派 1；槽 1（SLACK）：单波次由 SLACK 选余量更紧的 0。
func TestWaveCompetition(t *testing.T) {
	shop := fxShop{
		machines: 2, operators: 2,
		types: [][2]uint32{{0, 1}, {1, 1}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}, {0, 1, 11}, {1, 0, 11}},
	}
	for _, short := range []bool{false, true} {
		req := shop.request()
		req.DispatchMode = wire.SolveDispatchSgs
		req.DispatchRule = wire.SolveRuleCr
		req.SolveBatches = []wire.SolveBatchRow{
			fxBatch(wire.SolvePriorityNormal, fxMonday),
			fxBatch(wire.SolvePriorityCritical, fxMonday),
		}
		req.SolveOps = []wire.SolveOpRow{
			fxPiece(fxInternal(0, 10, 1, 1, fxHour), 0),
			fxInternal(1, 20, 1, 1, 8*fxHour),
			fxExternal(0, 30, 2, 15*fxHour),
		}
		fxFinalize(&req, map[uint32][]uint32{2: {0}})
		if short {
			req.WindowEndExclUs = fxAt(fxMonday, 17)
		}
		card := fxCard(t, &req)
		o := newOps(&card, fxConfigured(&card))
		cur := fxAttempt(&card, o.base, 1)
		chain := o.critical(wire.SolveObjMinOverdue, &cur)
		f := &chain.facts[0]
		if f.failed != short || f.overdue() == short || f.tardinessUs() != 0 {
			t.Fatalf("批 0 预期零拖期逾期或失败，short=%v，实际 %+v", short, f)
		}
		r := igRng(wire.SolveObjMinOverdue, 1)
		if got := chain.tardyPick(&r, 1); !slices.Equal(got, []int{0}) {
			t.Fatalf("应优先抽出批 0 首道工序 0，实际 %v", got)
		}
		for _, dir := range []wire.SolveObjective{wire.SolveObjMinOverdue, wire.SolveObjMinChangeover} {
			var reused uint32
			ps := fxPropose(&o, fxSeen(&card, cur.dec), &reused, improveIteratedGreedy, dir, &cur, 0, 2)
			if len(ps) != 2 {
				t.Fatalf("方向 %v 只取到 %d 个候选", dir, len(ps))
			}
			for i, p := range ps {
				var wantRule wire.SolveDispatchRule
				var wantRanks []uint32
				var first uint32
				switch i {
				case 0:
					wantRule = wire.SolveRuleCr
					if dir == wire.SolveObjMinOverdue {
						wantRanks, first = []uint32{0, 1, 0}, 0
					} else {
						wantRanks, first = []uint32{0, 0, 0}, 1
					}
				case 1:
					wantRule, wantRanks, first = wire.SolveRuleSlack, []uint32{0, 0, 0}, 0
				}
				child := fxAttempt(&card, p.dec, uint32(2+i))
				if p.dec.Rule != wantRule || !slices.Equal(p.dec.GraphRanks, wantRanks) || child.out.Results[0].OpIdx != first {
					t.Fatalf("方向 %v 槽 %d 应为规则 %v 赋秩 %v 先派 %d，实际规则 %v 赋秩 %v 结果 %v",
						dir, i, wantRule, wantRanks, first, p.dec.Rule, p.dec.GraphRanks, child.out.Results)
				}
			}
		}
	}
}

// 全卡按期时每个连续窗内只有一波，窗外保留父解的顺序和资源。
func TestLinearSgsWindows(t *testing.T) {
	req := fxTrioShop()
	req.DispatchMode, req.GraphSearchEnabled = wire.SolveDispatchSgs, true
	for b := uint32(3); b < 128; b++ {
		req.SolveBatches = append(req.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday+8))
		req.SolveOps = append(req.SolveOps, fxInternal(b, int64(b+1)*10, 1, 1, 5*fxMinute))
	}
	// 最后一道下周一才放行，单独决定跨度。
	req.SolveOps[127].HasExecRelease, req.SolveOps[127].ExecReleaseUs = true, fxAt(fxMonday+7, 8)
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	initial := fxAttempt(&card, o.base, 1)
	d := o.base
	d.Pins = o.inheritedPins(&initial)
	cur := fxAttempt(&card, d, 2)
	if len(d.Pins) != len(o.pending) || !cur.out.Scope.IsComplete || cur.out.Metrics.OverdueCount != 0 {
		t.Fatal("父解应全部钉选且按期")
	}
	// 固定随机流的首窗应多数命中跨度链，同时仍有离链探索。
	const dir = wire.SolveObjMinOverdue

	hits := 0
	for gen := range uint32(64) {
		var reused uint32
		first := fxPropose(&o, fxSeen(&card, cur.dec), &reused, improveIteratedGreedy, dir, &cur, gen, 1)[0]
		if !slices.Contains(first.dec.Pins, d.Pins[127]) {
			hits++
		}
	}
	if hits <= 32 || hits == 64 {
		t.Fatalf("64 个首窗中 %d 个覆盖跨度链", hits)
	}
	var reused uint32
	ps := fxPropose(&o, fxSeen(&card, cur.dec), &reused, improveIteratedGreedy, wire.SolveObjMinOverdue, &cur, 3, genSlots)
	var widths []int
	strict := 0
	for _, p := range ps {
		w := len(d.Pins) - len(p.dec.Pins)
		if w <= 6 {
			checkTopological(t, &o, p.dec.GraphRanks, "宽窗重插")
			strict++
			continue
		}
		widths = append(widths, w)
		at := slices.IndexFunc(cur.out.Results, func(row wire.SolveResultRow) bool {
			return !slices.Contains(p.dec.Pins, d.Pins[row.OpIdx])
		})
		for i, row := range cur.out.Results {
			op := row.OpIdx
			fixed := slices.Contains(p.dec.Pins, d.Pins[op])
			want := at
			if i < at {
				want = i
			} else if i >= at+w {
				want = i - w + 2
			}
			if fixed != (i < at || i >= at+w) || p.dec.GraphRanks[op] != uint32(want) {
				t.Fatalf("宽 %d 起点 %d 第 %d 步钉选 %t，秩 %d，期望秩 %d", w, at, i, fixed, p.dec.GraphRanks[op], want)
			}
		}
	}
	if strict == 0 || len(widths) < 8 || !slices.Equal(widths[:8], []int{24, 48, 80, 32, 64, 120, 16, 96}) {
		t.Fatalf("窗口宽度 %v，严格重插 %d 次", widths, strict)
	}
}

// TestRuinsBatchModeUsesActualBatchOrder：非图模式下的 ruins() 对 SGS 父解采用 actualBatchOrder 而非静态 BatchSequence，
// 两者次序不同时产出与 actualBatchOrder 完全一致、与静态 BatchSequence 不同的批次级拆除候选。
func TestRuinsBatchModeUsesActualBatchOrder(t *testing.T) {
	o, card := flowOps(t)
	sgs := fxConfigured(&card)
	sgs.Mode = wire.SolveDispatchSgs
	// 构造与静态 BatchSequence（[3 1 0 2 4 5]）不同的 SGS 实际开工顺序：[5 4 2 0 1 3]。
	cur := attempt{
		seq: 1,
		dec: sgs,
		out: decode.Outcome{Results: []wire.SolveResultRow{
			row(&card, 14, 0, 3, 8, 9),  // 批 5
			row(&card, 11, 0, 3, 9, 10), // 批 4
			row(&card, 5, 0, 3, 10, 11), // 批 2
			row(&card, 0, 0, 3, 11, 12), // 批 0
			row(&card, 2, 0, 3, 12, 13), // 批 1
			row(&card, 7, 0, 3, 13, 14), // 批 3
		}},
	}
	staticOrder := decode.BatchSequence(&card, &cur.dec)
	actualOrder := o.actualBatchOrder(&cur)
	if slices.Equal(staticOrder, actualOrder) {
		t.Fatalf("夹具需使 actualBatchOrder(%v) 与静态 BatchSequence(%v) 不同", actualOrder, staticOrder)
	}
	rGot := igRng(wire.SolveObjMinOverdue, 7)
	g := gather{seen: map[string]bool{}, n: 4}
	o.ruins(wire.SolveObjMinOverdue, &cur, &rGot, &g)
	rActual := igRng(wire.SolveObjMinOverdue, 7)
	rStatic := igRng(wire.SolveObjMinOverdue, 7)
	diffFromStatic := false
	for j, p := range g.props {
		d := destroySizes[j%len(destroySizes)]
		wantActual := o.batchRuin(&cur, actualOrder, &rActual, d)
		wantStatic := o.batchRuin(&cur, staticOrder, &rStatic, d)
		if !slices.Equal(p.dec.BatchOrder, wantActual.BatchOrder) {
			t.Fatalf("第 %d 条 ruins 候选次序 %v != actualBatchOrder 拆除 %v", j, p.dec.BatchOrder, wantActual.BatchOrder)
		}
		if !slices.Equal(p.dec.BatchOrder, wantStatic.BatchOrder) {
			diffFromStatic = true
		}
	}
	if len(g.props) == 0 || !diffFromStatic {
		t.Fatalf("ruins 应基于 actualBatchOrder 产出区别于静态 BatchSequence 的候选（收 %d 条）", len(g.props))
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
		anchor := make([]int, len(seq))
		for i, k := range seq {
			anchor[k] = i
		}
		for _, removed := range removals {
			for gen := range uint32(64) {
				r := igRng(wire.SolveObjMinOverdue, gen)
				kept := o.reinsert(seq, anchor, removed, &r)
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
	ordered := []int{0, 1, 2, 3, 4}
	for gen := range uint32(64) {
		r := igRng(wire.SolveObjMinOverdue, gen)
		outcomes[fmt.Sprint(o.reinsert(ordered, ordered, []int{2, 1}, &r))] = true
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

// TestRuins：启用派工图的 SGS 父解做工序级（带秩），否则做批次级（批次序、不带秩）；候选都不带来源档案。一代恰做 n
// 次尝试：收下的与撞去重表计复用的合起来是 n。工序或批次不足两个时没有尝试，恰两个时有。
func TestRuins(t *testing.T) {
	creq := fxCapShop()
	ccard := fxCard(t, &creq)
	cbase := fxConfigured(&ccard)
	capacity := newOps(&ccard, cbase)
	linear := fxAttempt(&ccard, cbase, 1)
	batch := cbase
	batch.Mode = wire.SolveDispatchBatchOrder
	bo := fxAttempt(&ccard, batch, 2)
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
	}{{"启用图搜索、批次序", &capacity, &bo, false}, {"启用图搜索、线性无秩 SGS", &capacity, &linear, true}, {"启用图搜索、带秩当前解", &capacity, &ranked, true}, {"分件卡", &piece, &pcur, true}} {
		var reused uint32
		ps := fxPropose(c.o, fxSeen(&c.o.card, c.cur.dec), &reused, improveIteratedGreedy, wire.SolveObjMinOverdue, c.cur, 3, 7)
		if len(ps) < 4 || len(ps)+int(reused) != 7 {
			t.Fatalf("%s：收 %d 个、复用 %d 次，应合起来恰为 7 次尝试", c.name, len(ps), reused)
		}
		for _, p := range ps {
			if (p.dec.GraphRanks != nil) != c.ranked || p.hasProfile {
				t.Fatalf("%s：候选 %+v 的秩与档案不对", c.name, p)
			}
			if c.ranked {
				checkProposal(t, &c.o.card, p, c.name)
				checkWaveOrder(t, c.o, p.dec.GraphRanks, c.name)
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

// 窗内无风险批时，双波次与单波次归一到完全相同的窗内秩并命中去重表；窗内含风险批时保持双波次分化。
func TestWaveDecisionDualNormalizesWithoutRiskyOps(t *testing.T) {
	req := fxTrioShop()
	req.DispatchMode, req.GraphSearchEnabled = wire.SolveDispatchSgs, true
	req.SolveBatches[0].DueDay = fxMonday + 5
	req.SolveBatches[1].DueDay = fxMonday + 5
	req.SolveOps[2].HasExecRelease, req.SolveOps[2].ExecReleaseUs = true, fxAt(fxMonday+2, 8)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	cur := fxAttempt(&card, o.base, 1)
	chain := o.critical(wire.SolveObjMinOverdue, &cur)
	if !chain.risky || !slices.Equal(chain.order, []int{2, 0, 1}) {
		t.Fatalf("夹具期望批 2 逾期且派工序为 [2 0 1]：risky=%v order=%v", chain.risky, chain.order)
	}

	single := o.waveDecision(cur.dec, chain, 1, 3, false)
	dual := o.waveDecision(cur.dec, chain, 1, 3, true)
	if !slices.Equal(single.GraphRanks, dual.GraphRanks) {
		t.Fatalf("窗内无风险批时双波次应归一为单波次秩：single=%v dual=%v", single.GraphRanks, dual.GraphRanks)
	}
	g := gather{seen: map[string]bool{}, n: 2}
	o.offer(&g, proposal{dec: single})
	o.offer(&g, proposal{dec: dual})
	if len(g.props) != 1 || g.reused != 1 {
		t.Fatalf("归一后双波次应被去重命中：props=%d reused=%d", len(g.props), g.reused)
	}

	fullSingle := o.waveDecision(cur.dec, chain, 0, 3, false)
	fullDual := o.waveDecision(cur.dec, chain, 0, 3, true)
	if slices.Equal(fullSingle.GraphRanks, fullDual.GraphRanks) || fullDual.GraphRanks[2] != 0 || fullDual.GraphRanks[0] != 1 {
		t.Fatalf("窗内含风险批 2 时双波次应保留两波分化：single=%v dual=%v", fullSingle.GraphRanks, fullDual.GraphRanks)
	}
}

// 工序级迭代贪心宽窗重插的拆点数覆盖 1..6 全部奇偶值，同秩波次精确 1:1 交替单双波。
func TestOpRuinsReinsertSizesAndWaveParity(t *testing.T) {
	req := fxTrioShop()
	req.DispatchMode, req.GraphSearchEnabled = wire.SolveDispatchSgs, true
	for b := range req.SolveBatches {
		req.SolveBatches[b].DueDay = fxMonday + 5
	}
	for b := uint32(3); b < 16; b++ {
		req.SolveBatches = append(req.SolveBatches, fxBatch(wire.SolvePriorityNormal, fxMonday+5))
		req.SolveOps = append(req.SolveOps, fxInternal(b, int64(b+1)*10, 1, 1, 10*fxMinute))
	}
	req.SolveBatches[15].DueDay = fxMonday
	req.SolveOps[15].HasExecRelease, req.SolveOps[15].ExecReleaseUs = true, fxAt(fxMonday+2, 8)
	fxFinalize(&req, nil)
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	initCur := fxAttempt(&card, o.base, 1)
	dec := o.base
	dec.Pins = o.inheritedPins(&initCur)
	cur := fxAttempt(&card, dec, 2)
	if len(dec.Pins) != 16 || !o.critical(wire.SolveObjMinOverdue, &cur).risky {
		t.Fatalf("夹具期望 16 道全钉选且含风险批：pins=%d", len(dec.Pins))
	}

	var reused uint32
	ps := fxPropose(&o, fxSeen(&card, cur.dec), &reused, improveIteratedGreedy, wire.SolveObjMinOverdue, &cur, 0, 24)
	var reinsertSizes []int
	var waveDual []bool
	for _, p := range ps {
		unpinned := len(dec.Pins) - len(p.dec.Pins)
		if unpinned <= 6 {
			reinsertSizes = append(reinsertSizes, unpinned)
			continue
		}
		// n=16 <= min(waveSizes)=16，所有波次窗都覆盖全量 16 道（含按期与逾期批）：双波次最大秩为 1，单波次全 0。
		waveDual = append(waveDual, slices.Max(p.dec.GraphRanks) == 1)
	}
	if !slices.Equal(reinsertSizes, []int{1, 2, 3, 4, 5, 6}) {
		t.Fatalf("宽窗重插拆点数应覆盖全部奇偶 1..6，实际 %v", reinsertSizes)
	}
	if len(waveDual) < 6 || !slices.Equal(waveDual[:6], []bool{true, false, true, false, true, false}) {
		t.Fatalf("同秩波次应精确 1:1 交替双波/单波，实际 %v", waveDual)
	}
}
