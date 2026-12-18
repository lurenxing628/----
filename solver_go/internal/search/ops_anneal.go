package search

import (
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// anneal 是迭代贪心的模拟退火接受判定（同 OR-Tools routing_ils 的 SimulatedAnnealingAcceptanceCriterion：candidate + T·ln U <
// reference），全程在 Log2Q32 对数域里做整数判定：
//   - 未安排工序数（评分首分量）从不拿来交换：不等时按它定。
//   - 主指标（第二分量）更优即接受；相等时按其余分量字典序不劣即接受（允许平移）。
//   - 主指标差 Δ > 0 时，接受 ⇔ Δ < T·(−ln U)，U 取 rng.unit。两边取 log2：
//     log2 Δ + log2(log2 e) + p·log2 100 < log2 s + log2(−log2 U)，
//     其中温度 T = s·100^(−p)（指数降温，起止比 1 与 0.01），p = 1 − temperature/2^32 是本方向配额的已用占比，
//     s 是方向主指标的退火尺度（annealScale）。各项都是 Q32 定点：log2 用 num.Log2Q32（从不高估），p·log2 100 先把进度截成 Q16。
func (o *ops) anneal(dir wire.SolveObjective, cand, cur score, r *rng, temperature uint64) bool {
	if cand.v[0] != cur.v[0] {
		return cand.v[0].Less(cur.v[0])
	}
	switch cand.v[1].Cmp(cur.v[1]) {
	case -1:
		return true
	case 0:
		return !cur.less(cand)
	}
	delta := cand.v[1].Sub(cur.v[1])
	q := uint64(-num.Log2Q32(r.unit(), 1<<32))
	cool := int64((1<<32-temperature)>>16*uint64(num.Log2Q32(100, 1))) >> 16
	lhs := delta.Log2Q32() + num.Log2Q32(num.Log2EQ32, 1<<32) + cool
	return lhs < num.Log2Q32(o.annealScale(dir), 1)+num.Log2Q32(q, 1<<32)
}

// annealScale 是方向主指标的退火尺度（逻辑常量，只由卡与方向决定）：计数类主指标（超期批次、换型次数）是 1；拖期类是本卡平均工时
// （加权拖期再乘平均优先级权重 2）。于是起温下比当前解差一个尺度的候选以 e^−1 接受。
func (o *ops) annealScale(dir wire.SolveObjective) uint64 {
	var s uint64
	switch dir {
	case wire.SolveObjMinOverdue, wire.SolveObjMinChangeover:
		s = 1
	case wire.SolveObjMinTardiness:
		s = uint64(o.card.AvgProcUs())
	case wire.SolveObjMinWeightedTardiness:
		s = 2 * uint64(o.card.AvgProcUs())
	}
	return s
}
