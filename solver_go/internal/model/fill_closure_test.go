package model

import (
	"math/rand/v2"
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// TestInsertOnlyFillsGolden 是 A 集的可读黄金：从暂停工序沿直接后道释放，可穿过钉死种子与待料行，遇确认完工与在制续占截断；
// 不向前道传播；合并外协组任一成员被释放时整组释放，再沿成员的后道继续。
func TestInsertOnlyFillsGolden(t *testing.T) {
	c := newFillCase()
	p := c.paused()
	a := c.pending(p)                                                                 // 暂停工序的直接后道：释放
	pin := c.seed(wire.SolveSeedPinned, 1, 1, at(monday, 12), at(monday, 13), nil, a) // 钉死种子不截断
	b := c.pending(pin)                                                               // 穿过钉死种子：释放
	done := c.seed(wire.SolveSeedCompleted, 2, 2, at(monday, 8), at(monday, 9),
		[]wire.SolveSeedSegRow{fillSeg1(2, 2, at(monday, 8), at(monday, 9))}, b)
	kept := c.pending(done) // 确认完工截断：保留
	wait := c.inactive(p)
	viaWait := c.pending(wait) // 穿过待料行：释放
	before := c.pending()
	join := c.pending(before, p) // 暂停工序的后道：释放；它的前道 before 保留
	g := c.group(hourUs)
	m1 := c.member(g, wire.SolveOpPending, 0, 0, 0, p) // 暂停工序的后道
	m2 := c.member(g, wire.SolveOpPending, 0, 0, 0)    // 同组：随 m1 释放
	afterM2 := c.pending(m2)                           // 组成员的后道：释放
	cont := c.seed(wire.SolveSeedContinuation, 0, 0, at(monday, 8), at(monday, 10),
		[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 8), at(monday, 10))}, p)
	afterCont := c.pending(cont) // 在制续占截断：保留
	free := c.pending()          // 与暂停工序无关：保留
	c.fillHours([]uint32{a, b, kept, viaWait, before, join, m1, m2, afterM2, afterCont, free})
	f := c.frame(t)
	got := f.InsertOnlyFills()
	want := []uint32{2, 4, 9, 10} // kept、before、afterCont、free
	if !slices.Equal(got, want) {
		t.Fatalf("A 集 = %v，期望 %v", got, want)
	}
}

// TestInsertOnlyFillsGroupDerivedStops 核合并外协组实绩派生成员截断：暂停工序的后道是派生成员时，它与它的后道都不释放。
func TestInsertOnlyFillsGroupDerivedStops(t *testing.T) {
	c := newFillCase()
	p := c.paused()
	g := c.group(hourUs)
	derived := c.member(g, wire.SolveOpHardSeed, wire.SolveSeedGroupDerived, at(monday, 10), at(monday, 11), p)
	after := c.pending(derived)
	direct := c.pending(p)
	c.fill(after, at(monday, 12), at(monday, 13), 0, 0)
	c.fill(direct, at(monday, 12), at(monday, 13), 1, 1)
	f := c.frame(t)
	if got := f.InsertOnlyFills(); !slices.Equal(got, []uint32{0}) {
		t.Fatalf("A 集 = %v，期望 [0]（派生成员截断，直接后道释放）", got)
	}
}

// TestReleaseFillsGolden 是 B 集/切点释放的可读黄金：不截断（穿过确认完工），起点所在合并外协组整组释放，剩余保持原序且只在
// retained 里取。
func TestReleaseFillsGolden(t *testing.T) {
	c := newFillCase()
	g := c.group(hourUs)
	m1 := c.member(g, wire.SolveOpPending, 0, 0, 0)
	m2 := c.member(g, wire.SolveOpPending, 0, 0, 0)
	done := c.seed(wire.SolveSeedCompleted, 0, 0, at(monday, 8), at(monday, 9),
		[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 8), at(monday, 9))}, m2)
	afterDone := c.pending(done)
	pred := c.pending()
	x := c.pending(pred)
	other := c.pending()
	c.fillHours([]uint32{m1, m2, afterDone, pred, x, other})
	f := c.frame(t)
	all := []uint32{0, 1, 2, 3, 4, 5}
	cases := []struct {
		name            string
		retained, roots []uint32
		want            []uint32
	}{
		{"起点所在组整组释放并穿过确认完工", all, []uint32{0}, []uint32{3, 4, 5}},
		{"只向后道", all, []uint32{4}, []uint32{0, 1, 2, 3, 5}},
		{"前道释放带走后道", all, []uint32{3}, []uint32{0, 1, 2, 5}},
		{"没有起点", all, nil, all},
		{"只在保留集里取", []uint32{2, 3, 5}, []uint32{5}, []uint32{2, 3}},
	}
	for _, tc := range cases {
		if got := f.ReleaseFills(tc.retained, tc.roots); !slices.Equal(got, tc.want) {
			t.Errorf("%s：剩余 = %v，期望 %v", tc.name, got, tc.want)
		}
	}
}

// TestFillClosureMatchesDefinition 是随机工艺图上的属性测试：A 集与任意释放的剩余，等于按定义求不动点的释放集之外的候选——
// 释放集含起点，对释放行的每个非截断直接后道与每个非截断同组成员封闭。
func TestFillClosureMatchesDefinition(t *testing.T) {
	rng := rand.New(rand.NewPCG(7, 11))
	checked := 0
	for round := range 300 {
		c, roots, stop := fillRandomGraph(rng)
		f := c.frame(t)
		fills := c.req.SolveFills
		all := make([]uint32, len(fills))
		for k := range all {
			all[k] = uint32(k)
		}
		want := fillRemainingByDefinition(&f, all, roots, stop)
		if got := f.InsertOnlyFills(); !slices.Equal(got, want) {
			t.Fatalf("第 %d 轮 A 集 = %v，按定义 %v", round, got, want)
		}
		var picked []uint32
		var pickedRows []int
		for _, k := range all {
			if rng.IntN(4) == 0 {
				picked, pickedRows = append(picked, k), append(pickedRows, int(fills[k].OpIdx))
			}
		}
		want = fillRemainingByDefinition(&f, all, pickedRows, make([]bool, f.OpCount()))
		if got := f.ReleaseFills(all, picked); !slices.Equal(got, want) {
			t.Fatalf("第 %d 轮释放 %v 剩余 = %v，按定义 %v", round, picked, got, want)
		}
		if len(want) < len(all) {
			checked++
		}
	}
	if checked < 100 {
		t.Fatalf("真正释放了候选的轮次只有 %d 轮，随机图过于稀疏", checked)
	}
}

// fillRandomGraph 生成一张随机未裁剪工艺图：前道只指向更早的行；行随机是待排自制（部分暂停）、待排合并外协组成员、待料、钉死、
// 确认完工或在制续占种子；一半待排行带底盘候选。返回暂停起点与 A 集截断行。
func fillRandomGraph(rng *rand.Rand) (*fillCase, []int, []bool) {
	c := newFillCase()
	groups := []uint32{c.group(hourUs), c.group(hourUs)}
	n := 6 + rng.IntN(14)
	var roots []int
	stop := make([]bool, n)
	var fillOps []uint32
	for i := range n {
		var preds []uint32
		for p := range i {
			if rng.IntN(4) == 0 {
				preds = append(preds, uint32(p))
			}
		}
		var op uint32
		switch rng.IntN(7) {
		case 0:
			op = c.paused(preds...)
			roots = append(roots, int(op))
		case 1:
			op = c.member(groups[rng.IntN(2)], wire.SolveOpPending, 0, 0, 0, preds...)
		case 2:
			op = c.inactive(preds...)
		case 3:
			op = c.seed(wire.SolveSeedPinned, 0, 0, at(monday, 8), at(monday, 9), nil, preds...)
		case 4:
			op = c.seed(wire.SolveSeedCompleted, 0, 0, at(monday, 8), at(monday, 9),
				[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 8), at(monday, 9))}, preds...)
			stop[op] = true
		case 5:
			op = c.seed(wire.SolveSeedContinuation, 0, 0, at(monday, 8), at(monday, 9),
				[]wire.SolveSeedSegRow{fillSeg1(0, 0, at(monday, 8), at(monday, 9))}, preds...)
			stop[op] = true
		default:
			op = c.pending(preds...)
		}
		if role := c.req.SolveOps[op].Role; role == wire.SolveOpPending && !c.req.SolveOps[op].HasExecRelease && rng.IntN(2) == 0 {
			fillOps = append(fillOps, op)
		}
	}
	c.fillHours(fillOps)
	return c, roots, stop
}

// fillHours 给 ops（工序行升序）各追加一条一小时的底盘候选，自周一 08:00 起按工序行逐小时排开：自制候选在设备 0、人员 0 上、互不
// 重叠；合并外协组成员不占资源，同组成员共用组里先排到的那一小时。追加完按 (StartUs, OpIdx) 升序。
func (c *fillCase) fillHours(ops []uint32) {
	next := at(monday, 8)
	groupStart := make([]int64, len(c.req.SolveExtGroups)) // 0 是组里还没排到候选
	for _, op := range ops {
		row := &c.req.SolveOps[op]
		start := next
		if row.HasExtGroup && groupStart[row.ExtGroupIdx] != 0 {
			start = groupStart[row.ExtGroupIdx]
		} else {
			next += hourUs
		}
		if row.HasExtGroup {
			groupStart[row.ExtGroupIdx] = start
		}
		if row.External {
			c.extFill(op, start, start+hourUs)
		} else {
			c.fill(op, start, start+hourUs, 0, 0)
		}
	}
	slices.SortFunc(c.req.SolveFills, func(a, b wire.SolveFillRow) int { return compareFill(&a, &b) })
}

// fillRemainingByDefinition 按定义迭代到不动点求释放集，再返回 retained 里未释放的候选。
func fillRemainingByDefinition(f *Frame, retained []uint32, roots []int, stop []bool) []uint32 {
	n := f.OpCount()
	released := make([]bool, n)
	for _, r := range roots {
		released[r] = true
	}
	ops := f.Request().SolveOps
	for changed := true; changed; {
		changed = false
		for x := range n {
			if !released[x] {
				continue
			}
			for y := range n {
				linked := slices.Contains(f.Preds(y), uint32(x)) ||
					ops[x].HasExtGroup && ops[y].HasExtGroup && ops[x].ExtGroupIdx == ops[y].ExtGroupIdx
				if linked && !released[y] && !stop[y] {
					released[y], changed = true, true
				}
			}
		}
	}
	var out []uint32
	for _, k := range retained {
		if !released[f.Request().SolveFills[k].OpIdx] {
			out = append(out, k)
		}
	}
	return out
}
