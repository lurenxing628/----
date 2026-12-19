package search

import (
	"math/bits"

	"aps/solver_go/internal/wire"
)

// rngRoot 是全部搜索随机流的根：编译期常量，同一请求在任何机器、任何 GOMAXPROCS 下派生出同一组流。
const rngRoot uint64 = 0x7F4A_7C15_9E37_79B9

// splitMixGamma 是 SplitMix64 的状态增量（2^64 / 黄金比，取奇数）。
const splitMixGamma uint64 = 0x9E37_79B9_7F4A_7C15

// igAcceptSalt 分离同方向同代迭代贪心的提案随机流与退火接受随机流。
const igAcceptSalt uint32 = 0x9E37_79B9

// rng 是一条 SplitMix64 随机流（Steele、Lea、Flood 2014）：状态每步加 splitMixGamma，输出经 splitMix 混合。按值复制即得到
// 一条从同一点继续的独立副本。
type rng struct{ state uint64 }

// igRngs 是迭代贪心方向 dir 第 gen 代的一对独立随机流：prop 供拆除重建提案，acc 经 igAcceptSalt 扰动供对数域模拟退火接受。
func igRngs(dir wire.SolveObjective, gen uint32) (prop, acc rng) {
	return igRng(dir, gen), igRng(dir, gen^igAcceptSalt)
}

// igRng 按 (SolveStageIteratedGreedy, 方向, 代) 打包键派生单条迭代贪心随机流：状态 = splitMix(rngRoot ^ 打包键)。
func igRng(dir wire.SolveObjective, gen uint32) rng {
	key := uint64(wire.SolveStageIteratedGreedy)<<56 | uint64(dir)<<48 | uint64(gen)
	return rng{state: splitMix(rngRoot ^ key)}
}

// splitMix 是 SplitMix64 的输出混合（两轮异或移位与乘法，再异或移位）。
func splitMix(z uint64) uint64 {
	z = (z ^ z>>30) * 0xBF58_476D_1CE4_E5B9
	z = (z ^ z>>27) * 0x94D0_49BB_1331_11EB
	return z ^ z>>31
}

// next 是流的下一个 64 位输出。
func (r *rng) next() uint64 {
	r.state += splitMixGamma
	return splitMix(r.state)
}

// below 是 [0, n) 里的整数（调用方保证 n ≥ 1）：取 next·n 的高 64 位（Lemire 乘法映射，不做拒绝采样；偏差不超过 n/2^64，与
// 候选规模相比可以忽略）。
func (r *rng) below(n int) int {
	hi, _ := bits.Mul64(r.next(), uint64(n))
	return int(hi)
}

// unit 是退火判定的均匀抽样 U ∈ (0, 1) 的分子（分母 2^32）：取输出高 32 位并置最低位，落在 [1, 2^32) 的奇数上，
// −log2(U/2^32) 恒为正。
func (r *rng) unit() uint64 { return r.next()>>32 | 1 }
