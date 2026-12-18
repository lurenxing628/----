package search

import (
	"math"
	"testing"

	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// annealScore 是未安排工序数 failed、主指标 primary、次指标 second 的三分量评分。
func annealScore(failed, primary, second uint64) score {
	return score{n: 3, v: [6]num.U128{{Lo: failed}, {Lo: primary}, {Lo: second}}}
}

// TestAnnealOrderRules：未安排工序数从不拿来交换；主指标更优即接受；主指标相等时其余分量不劣即接受（平移），更劣即拒绝。这些
// 判定不抽随机数。
func TestAnnealOrderRules(t *testing.T) {
	var o ops
	cases := []struct {
		name      string
		cand, cur score
		want      bool
	}{
		{"少一道未安排、主指标差很多也接受", annealScore(0, 1<<40, 0), annealScore(1, 0, 0), true},
		{"多一道未安排、主指标好很多也拒绝", annealScore(1, 0, 0), annealScore(0, 1<<40, 0), false},
		{"主指标更优", annealScore(2, 5, 9), annealScore(2, 6, 0), true},
		{"主指标相等、次指标更优", annealScore(0, 6, 1), annealScore(0, 6, 2), true},
		{"完全相等（平移）", annealScore(0, 6, 2), annealScore(0, 6, 2), true},
		{"主指标相等、次指标更劣", annealScore(0, 6, 3), annealScore(0, 6, 2), false},
	}
	for _, c := range cases {
		r := newRng(wire.SolveStageIteratedGreedy, wire.SolveObjMinOverdue, 1)
		before := r
		if got := o.anneal(wire.SolveObjMinOverdue, c.cand, c.cur, &r, 1<<31); got != c.want {
			t.Errorf("%s：anneal = %v，应为 %v", c.name, got, c.want)
		}
		if r != before {
			t.Errorf("%s：确定性判定不应消费随机流", c.name)
		}
	}
}

// TestAnnealScale：计数类主指标的尺度是 1，拖期是本卡平均工时，加权拖期再乘 2。
func TestAnnealScale(t *testing.T) {
	req := fxFlowShop()
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	avg := uint64(card.AvgProcUs())
	want := map[wire.SolveObjective]uint64{
		wire.SolveObjMinOverdue: 1, wire.SolveObjMinChangeover: 1,
		wire.SolveObjMinTardiness: avg, wire.SolveObjMinWeightedTardiness: 2 * avg,
	}
	for dir, w := range want {
		if got := o.annealScale(dir); got != w {
			t.Errorf("方向 %d 的退火尺度 = %d，应为 %d", dir, got, w)
		}
	}
}

// TestAnnealMatchesExponential：主指标差 Δ > 0 时的接受频率与 OR-Tools 模拟退火的 e^{−Δ/T} 一致（T = 尺度·100^{−p}，p 是已用
// 配额占比；尺度：超期 1、拖期是本卡平均工时、加权拖期是它的 2 倍）。每个格点用 6000 条不同的流各判一次，频率与理论值之差不超过
// 4 个标准差加整数对数的截断余量。
func TestAnnealMatchesExponential(t *testing.T) {
	req := fxFlowShop()
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	avg := float64(card.AvgProcUs())
	const trials = 6000
	for dir, s := range map[wire.SolveObjective]float64{
		wire.SolveObjMinOverdue: 1, wire.SolveObjMinTardiness: avg, wire.SolveObjMinWeightedTardiness: 2 * avg,
	} {
		for _, temp := range []uint64{1 << 32, 3 << 30, 1 << 31, 1 << 29, 0} {
			p := 1 - float64(temp)/(1<<32)
			for _, mul := range []float64{0.25, 1, 3} {
				delta := uint64(math.Max(1, math.Round(mul*s*math.Pow(100, -p))))
				expect := math.Exp(-float64(delta) / (s * math.Pow(100, -p)))
				hits := 0
				for gen := range uint32(trials) {
					r := newRng(wire.SolveStageIteratedGreedy, dir, gen)
					if o.anneal(dir, annealScore(0, 1000+delta, 0), annealScore(0, 1000, 0), &r, temp) {
						hits++
					}
				}
				freq := float64(hits) / trials
				if tol := 4*math.Sqrt(expect*(1-expect)/trials) + 0.004; math.Abs(freq-expect) > tol {
					t.Errorf("方向 %d、剩余占比 %d/2^32、Δ = %d：接受频率 %.4f，理论 %.4f（容差 %.4f）", dir, temp, delta, freq, expect, tol)
				}
			}
		}
	}
}

// TestAnnealStrictAtBoundary：对数域判定是严格小于——在左右两边恰好相等的 Δ 上拒绝，在它之下第一个左边更小的 Δ 上接受。边界由
// 判定式 log2 Δ + log2(log2 e) < log2 尺度 + log2(−log2 U) 反解（只用 num 的整数对数；加权拖期的尺度是本卡平均工时的 2 倍），在起温
// （冷却项为 0）下逐条流找出存在精确相等 Δ 的抽样。
func TestAnnealStrictAtBoundary(t *testing.T) {
	req := fxFlowShop()
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	dir := wire.SolveObjMinWeightedTardiness
	scale := 2 * uint64(card.AvgProcUs())
	logOf := func(d uint64) int64 { return num.U128{Lo: d}.Log2Q32() }
	checked := 0
	for gen := uint32(0); checked < 20; gen++ {
		r := newRng(wire.SolveStageIteratedGreedy, dir, gen)
		probe := r
		q := uint64(-num.Log2Q32(probe.unit(), 1<<32))
		target := num.Log2Q32(scale, 1) + num.Log2Q32(q, 1<<32) - num.Log2Q32(num.Log2EQ32, 1<<32)
		lo, hi := uint64(1), uint64(1)<<62
		for lo < hi {
			mid := lo + (hi-lo)/2
			if logOf(mid) >= target {
				hi = mid
			} else {
				lo = mid + 1
			}
		}
		if logOf(lo) != target {
			continue
		}
		checked++
		reject, accept := r, r
		if o.anneal(dir, annealScore(0, 7+lo, 0), annealScore(0, 7, 0), &reject, 1<<32) {
			t.Fatalf("第 %d 代：Δ = %d 时两边相等，严格小于应拒绝", gen, lo)
		}
		if !o.anneal(dir, annealScore(0, 7+lo-1, 0), annealScore(0, 7, 0), &accept, 1<<32) {
			t.Fatalf("第 %d 代：Δ = %d 时左边更小，应接受", gen, lo-1)
		}
	}
}
