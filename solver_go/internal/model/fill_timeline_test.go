package model

import (
	"cmp"
	"math/rand/v2"
	"slices"
	"testing"
)

// fillSweep 是执行实占冲突扫描线在一种资源上的朴素对照实现：计划段与实占段按 (起, 止, 工序, 是否实占) 合排后扫描，返回每道冲突计
// 划工序的首个冲突实占段。
func fillSweep(planned, history []fillSeg) map[int64]fillSeg {
	type event struct {
		seg     fillSeg
		history bool
	}
	var events []event
	for _, p := range planned {
		events = append(events, event{p, false})
	}
	for _, h := range history {
		events = append(events, event{h, true})
	}
	slices.SortFunc(events, func(a, b event) int {
		return cmp.Or(fillCompare(a.seg, b.seg.startUs, b.seg.endUs, b.seg.opID), cmp.Compare(boolInt(a.history), boolInt(b.history)))
	})
	conflicts := map[int64]fillSeg{}
	var latest fillSeg
	hasLatest := false
	var active []fillSeg // 未过期的计划段
	for _, ev := range events {
		active = slices.DeleteFunc(active, func(p fillSeg) bool { return p.endUs <= ev.seg.startUs })
		if ev.history {
			for _, p := range active {
				conflicts[p.opID] = ev.seg
			}
			active = nil
			if !hasLatest || ev.seg.endUs > latest.endUs {
				latest, hasLatest = ev.seg, true
			}
			continue
		}
		if hasLatest && latest.endUs > ev.seg.startUs {
			conflicts[ev.seg.opID] = latest
		} else {
			active = append(active, ev.seg)
		}
	}
	return conflicts
}

func boolInt(b bool) int {
	if b {
		return 1
	}
	return 0
}

// TestFillHistoryHitMatchesSweep 是随机差分：多种资源上的计划段逐条按 historyHit 查得的首个冲突实占段，与扫描线对照实现逐条相同。
// 时刻取小整数制造大量同起、同止与同键平局；计划工序与实占工序编号不相交（底盘候选是未报工的待排工序）。
func TestFillHistoryHitMatchesSweep(t *testing.T) {
	rng := rand.New(rand.NewPCG(3, 5))
	hits, misses := 0, 0
	for range 2000 {
		const resources = 3
		var placed []fillPlaced
		history := make([][]fillSeg, resources)
		for r := range resources {
			for range rng.IntN(5) {
				s := int64(rng.IntN(10))
				h := fillSeg{startUs: s, endUs: s + 1 + int64(rng.IntN(4)), opID: 100 + int64(rng.IntN(6))}
				history[r] = append(history[r], h)
				placed = append(placed, fillPlaced{ResourceID(r), h})
			}
		}
		tl := fillTimelinesOf(resources, placed)
		r := ResourceID(rng.IntN(resources))
		var planned []fillSeg
		for op := range int64(1 + rng.IntN(4)) {
			s := int64(rng.IntN(10))
			planned = append(planned, fillSeg{startUs: s, endUs: s + 1 + int64(rng.IntN(4)), opID: 1 + op})
		}
		want := fillSweep(planned, history[r])
		for _, p := range planned {
			got, hit := tl.historyHit(r, p.startUs, p.endUs, p.opID)
			w, wantHit := want[p.opID]
			if hit != wantHit || got != w {
				t.Fatalf("资源 %d 计划段 %+v：命中 %v %+v，扫描线 %v %+v（实占 %+v）", r, p, hit, got, wantHit, w, history[r])
			}
			if hit {
				hits++
			} else {
				misses++
			}
		}
	}
	if hits < 500 || misses < 500 {
		t.Fatalf("命中 %d 次、未命中 %d 次，随机样本没有覆盖两种结论", hits, misses)
	}
}

// TestFillHistoryHitGolden 是 historyHit 的可读黄金（资源 1，资源 0 与 2 上的段不得串入）。
func TestFillHistoryHitGolden(t *testing.T) {
	seg := func(s, e, op int64) fillSeg { return fillSeg{startUs: s, endUs: e, opID: op} }
	tl := fillTimelinesOf(3, []fillPlaced{
		{0, seg(0, 100, 90)},
		{1, seg(10, 20, 50)}, {1, seg(12, 20, 51)}, {1, seg(30, 40, 52)}, {1, seg(30, 45, 99)},
		{2, seg(0, 100, 91)},
	})
	cases := []struct {
		name     string
		s, e, op int64
		want     fillSeg
		wantHit  bool
	}{
		{"首尾相接于实占完工不算", 20, 30, 1, fillSeg{}, false},
		{"首尾相接于实占开工不算", 5, 10, 1, fillSeg{}, false},
		{"之前的实占取完工最晚者、同完工取先到者", 15, 25, 1, seg(10, 20, 50), true},
		{"之前没有实占时取之后首段", 0, 11, 1, seg(10, 20, 50), true},
		{"同起时更短的实占排在前面", 30, 42, 1, seg(30, 40, 52), true},
		{"同起同止时工序编号小的实占排在前面", 30, 40, 60, seg(30, 40, 52), true},
		{"同起同止时工序编号大的实占排在后面", 30, 40, 1, seg(30, 40, 52), true},
		{"晚于全部实占", 50, 60, 1, fillSeg{}, false},
		{"之后首段完工更晚", 25, 31, 1, seg(30, 40, 52), true},
	}
	for _, tc := range cases {
		got, hit := tl.historyHit(1, tc.s, tc.e, tc.op)
		if hit != tc.wantHit || got != tc.want {
			t.Errorf("%s：命中 %v %+v，期望 %v %+v", tc.name, hit, got, tc.wantHit, tc.want)
		}
	}
}

// TestFillOverlapsGolden 是硬底占用严格相交的黄金：首尾相接不算；资源 0 与 2 的长段不串入资源 1。
func TestFillOverlapsGolden(t *testing.T) {
	seg := func(s, e int64) fillSeg { return fillSeg{startUs: s, endUs: e} }
	tl := fillTimelinesOf(3, []fillPlaced{{0, seg(0, 100)}, {1, seg(10, 20)}, {1, seg(30, 40)}, {2, seg(0, 100)}})
	cases := []struct {
		s, e int64
		want bool
	}{
		{0, 10, false}, {20, 30, false}, {40, 50, false}, {0, 11, true}, {19, 30, true}, {25, 31, true}, {39, 41, true},
		{12, 18, true}, {5, 45, true},
	}
	for _, tc := range cases {
		if got := tl.overlaps(1, tc.s, tc.e); got != tc.want {
			t.Errorf("[%d, %d) 与资源 1 相交 = %v，期望 %v", tc.s, tc.e, got, tc.want)
		}
	}
	if tl.overlaps(1, 50, 60) || !tl.overlaps(0, 50, 60) || !tl.overlaps(2, 50, 60) {
		t.Fatal("资源分组串位")
	}
}
