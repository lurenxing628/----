package model

import (
	"math/rand/v2"
	"testing"

	"aps/solver_go/internal/calendar"
)

// TestCapProfileMatchesGridOracle：随机多资源与容量 cap ∈ [1..5] 上，buildCapProfiles / firstFull / add 与逐格离散计数的朴素对照
// 逐段完全一致。
func TestCapProfileMatchesGridOracle(t *testing.T) {
	rng := rand.New(rand.NewPCG(7, 11))
	const horizon = 32
	hits, misses := 0, 0
	for range 1500 {
		const resources = 3
		var placed []capPlaced
		grid := make([][horizon]int32, resources)
		for r := range resources {
			for range rng.IntN(6) {
				s := rng.IntN(horizon - 1)
				e := s + 1 + rng.IntN(min(8, horizon-s))
				placed = append(placed, capPlaced{ResourceID(r), int64(s), int64(e)})
				for x := s; x < e; x++ {
					grid[r][x]++
				}
			}
		}
		profiles := buildCapProfiles(resources, placed)
		for range 8 {
			r := rng.IntN(resources)
			cap := int32(1 + rng.IntN(5))
			s := rng.IntN(horizon - 1)
			e := s + 1 + rng.IntN(min(10, horizon-s))
			got, ok := profiles[r].firstFull(int64(s), int64(e), cap)
			wantSpan, wantOK := gridFirstFull(grid[r][:], s, e, cap)
			if ok != wantOK || got != wantSpan {
				t.Fatalf("资源 %d cap=%d [%d,%d)：得 %v %+v，期望 %v %+v", r, cap, s, e, ok, got, wantOK, wantSpan)
			}
			if ok {
				hits++
			} else {
				misses++
				profiles[r].add(int64(s), int64(e))
				for x := s; x < e; x++ {
					grid[r][x]++
				}
			}
		}
	}
	if hits < 500 || misses < 500 {
		t.Fatalf("命中 %d 次、未命中 %d 次，覆盖不足", hits, misses)
	}
}

func gridFirstFull(depth []int32, s, e int, cap int32) (calendar.Span, bool) {
	for x := s; x < e; x++ {
		if depth[x] >= cap {
			hi := x + 1
			for hi < e && depth[hi] >= cap {
				hi++
			}
			return calendar.Span{StartUs: int64(x), EndUs: int64(hi)}, true
		}
	}
	return calendar.Span{}, false
}

// TestSaturatedSpansGolden 核纯历史满载段：K=1 首尾相接段各自独立；K=2 仅两段及以上重合部分满载（3→2 不中断满载段）；cap=0 容量未知不产出满载段；资源之间不串位。
func TestSaturatedSpansGolden(t *testing.T) {
	caps := []uint8{1, 2, 0}
	s := buildSaturatedSpans(3, []capPlaced{
		{0, 10, 20}, {0, 20, 30},
		{1, 10, 30}, {1, 12, 20}, {1, 15, 25}, {1, 40, 50},
		{2, 0, 100}, {2, 10, 90},
	}, func(r ResourceID) uint8 { return caps[r] })
	if got, hit := s.firstHit(0, 10, 20); !hit || got != (calendar.Span{StartUs: 10, EndUs: 20}) {
		t.Fatalf("资源 0 首段应保持独立：hit=%v got=%+v", hit, got)
	}
	if got, hit := s.firstHit(0, 20, 30); !hit || got != (calendar.Span{StartUs: 20, EndUs: 30}) {
		t.Fatalf("资源 0 次段应保持独立：hit=%v got=%+v", hit, got)
	}
	if _, hit := s.firstHit(1, 10, 12); hit {
		t.Fatal("资源 1 cap=2 仅 1 层不应满载")
	}
	if got, hit := s.firstHit(1, 11, 22); !hit || got != (calendar.Span{StartUs: 12, EndUs: 25}) {
		t.Fatalf("资源 1 cap=2 在 3→2 过渡后应保持整段 [12,25)：hit=%v got=%+v", hit, got)
	}
	if _, hit := s.firstHit(1, 40, 50); hit {
		t.Fatal("资源 1 单段不应满载")
	}
	if _, hit := s.firstHit(2, 0, 100); hit {
		t.Fatal("资源 2 cap=0 容量未知不应产出满载段")
	}
}
