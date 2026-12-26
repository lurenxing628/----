package search

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// graphReady 按全局档案下标保存本卡三个方向用到的工序秩，未用档案留 nil。
type graphReady struct {
	ranks [][]uint32
	sgs   decode.Decision
}

// proposal 是档案 p 在批次次序 order 上的候选（order 只读共享）。
func (g *graphReady) proposal(p uint16, order []uint32) proposal {
	d := g.sgs
	d.BatchOrder, d.GraphRanks = order, g.ranks[p]
	return proposal{dec: d, hasProfile: true, profile: p}
}

// feature 是 GraphReady v2 的一个特征（公共秩特征加图加分与扰动）。除 featJitter 取原值外，键里的特征一律取等价类秩 index+end
// （rankOf）。
type feature uint8

const (
	featDueDeadline feature = iota
	featDueBudget
	featDuePressure
	featSlack
	featRemaining
	featSaveability
	featProcessing
	featSacrifice
	featCriticalRatio
	featGate
	featWeightedProcessing
	featWeightedDuePressure
	featFamily
	featGraphBonus
	featJitter
	featureCount
)

// basis 是特征视图：后继工作量（operation_successor_v1）或整批工作量（batch_workload_v1）。
type basis uint8

const (
	basisSuccessor basis = iota
	basisBatch
	basisCount
)

// term 是键里的一项：特征与是否取负。
type term struct {
	f   feature
	neg bool
}

// profileSpec 是一个档案：v1 是权重网格档案（键 = (−加分, 关键路径位次)）；其余是 v2 公式档案，键按 terms 逐项取特征秩，basis 是
// 它读的特征视图，micro 是扰动取种子档（只有 micro_perturbation）。w 是加分权重的 2 倍（关键路径、后继数、下游工时、瓶颈机；权重
// 都是 0.5 的倍数，2 倍后是整数）。
type profileSpec struct {
	v1    bool
	w     [4]int64
	terms []term
	basis basis
	micro bool
}

func up(f feature) term   { return term{f: f} }
func down(f feature) term { return term{f: f, neg: true} }

// v2 公式：各公式按项取特征秩比较。
var (
	formulaEdd         = []term{up(featDueDeadline), up(featSacrifice), up(featProcessing), up(featJitter)}
	formulaSpt         = []term{up(featProcessing), up(featDueBudget), up(featDueDeadline), up(featSacrifice), up(featJitter)}
	formulaMinSlack    = []term{up(featSlack), up(featSacrifice), up(featProcessing), up(featJitter)}
	formulaCr          = []term{up(featCriticalRatio), up(featSacrifice), up(featProcessing), up(featJitter)}
	formulaAtcLike     = []term{down(featDuePressure), up(featSacrifice), down(featSaveability), up(featProcessing), up(featJitter)}
	formulaSaveability = []term{down(featSaveability), up(featSacrifice), down(featDuePressure), up(featRemaining),
		up(featProcessing), up(featJitter)}
	formulaSacrifice = []term{up(featSacrifice), up(featRemaining), down(featSaveability), up(featDueBudget),
		up(featProcessing), up(featJitter)}
	formulaHybrid     = []term{down(featGraphBonus), down(featDuePressure), up(featSacrifice), up(featProcessing), up(featJitter)}
	formulaGated      = []term{down(featGate), up(featSacrifice), down(featDuePressure), up(featProcessing), up(featJitter)}
	formulaMicro      = []term{up(featSacrifice), down(featDuePressure), up(featJitter), up(featProcessing)}
	formulaWeightSpt  = []term{up(featWeightedProcessing), up(featDueDeadline), up(featSlack), up(featJitter)}
	formulaWeightAtc  = []term{down(featWeightedDuePressure), up(featWeightedProcessing), up(featSlack), up(featJitter)}
	formulaTypeGroup  = []term{up(featFamily), up(featDueDeadline), up(featProcessing), up(featJitter)}
	formulaTypeAntiGr = []term{down(featFamily), up(featDueDeadline), up(featProcessing), up(featJitter)}
)

// hybridWeights 是 graph_due_hybrid 的图加分权重 ×2（critical_path 1、successor_count 0.5、downstream_work_hours 0.5）。
var hybridWeights = [4]int64{2, 1, 1, 0}

// v2Formula 是 v2 排序公式及其扰动档声明（显式标明 micro，不靠在数组里的下标位置约定）。
type v2Formula struct {
	terms []term
	micro bool
}

// v2Ordering 是 v2 的十个排序公式。
var v2Ordering = [...]v2Formula{
	{terms: formulaMicro, micro: true}, {terms: formulaEdd}, {terms: formulaSpt}, {terms: formulaMinSlack}, {terms: formulaCr},
	{terms: formulaAtcLike}, {terms: formulaSaveability}, {terms: formulaSacrifice}, {terms: formulaHybrid}, {terms: formulaGated},
}

// profileSpecs 是全局档案表，下标即协议的 ProfileIdx：
//
//	0–8   v1 权重网格：balanced、critical_path_first、successor_fanout_first、downstream_work_first、bottleneck_relief、
//	      critical_bottleneck、fanout_downstream、bottleneck_downstream、graph_neutral
//	9–18  v2 整批视图（v2Ordering 序：micro_perturbation、edd、spt、min_slack、critical_ratio、atc_like、saveability、
//	      sacrifice_long、graph_due_hybrid、bottleneck_due_gated）
//	19–28 v2 后继视图（同上序）
//	29–30 v2 后继视图 weighted_spt、weighted_atc（加权拖期方向）
//	31–32 v2 后继视图 type_group、type_group_reverse（换型方向）
var profileSpecs = func() []profileSpec {
	out := []profileSpec{
		{v1: true, w: [4]int64{4, 2, 2, 2}}, {v1: true, w: [4]int64{8, 2, 2, 1}}, {v1: true, w: [4]int64{2, 6, 2, 1}},
		{v1: true, w: [4]int64{2, 2, 6, 1}}, {v1: true, w: [4]int64{2, 1, 2, 6}}, {v1: true, w: [4]int64{6, 1, 2, 4}},
		{v1: true, w: [4]int64{1, 4, 4, 1}}, {v1: true, w: [4]int64{1, 2, 4, 4}}, {v1: true},
	}
	for _, b := range [...]basis{basisBatch, basisSuccessor} {
		for _, f := range v2Ordering {
			out = append(out, profileSpec{terms: f.terms, basis: b, micro: f.micro})
		}
	}
	for _, f := range [...][]term{formulaWeightSpt, formulaWeightAtc, formulaTypeGroup, formulaTypeAntiGr} {
		out = append(out, profileSpec{terms: f, basis: basisSuccessor})
	}
	return out
}()

// 各方向的档案池（v1 首档与两个整批父档在前，后继档、其余 v1 与其余整批档轮流交错，再把方向偏好的两个后继公式提到最前），按池序逐
// 档解码。
var (
	poolOverdue    = []uint16{20, 22, 0, 9, 10, 19, 1, 11, 2, 12, 21, 3, 13, 4, 14, 23, 5, 15, 24, 6, 16, 25, 7, 17, 26, 8, 18, 27, 28}
	poolTardiness  = []uint16{21, 22, 0, 9, 10, 1, 11, 2, 12, 20, 3, 13, 24, 4, 14, 19, 5, 15, 23, 6, 16, 25, 7, 17, 26, 8, 18, 27, 28}
	poolWeighted   = []uint16{29, 30, 0, 9, 10, 1, 11, 2, 12, 19, 3, 13, 20, 4, 14, 21, 5, 15, 22, 6, 16, 23, 7, 17, 24, 8, 18, 25, 26, 27, 28}
	poolChangeover = []uint16{31, 32, 0, 9, 10, 1, 11, 2, 12, 19, 3, 13, 20, 4, 14, 21, 5, 15, 22, 6, 16, 23, 7, 17, 24, 8, 18, 25, 26, 27, 28}
)

// poolOf 是方向 dir 的档案池。
func poolOf(dir wire.SolveObjective) []uint16 {
	var p []uint16
	switch dir {
	case wire.SolveObjMinOverdue:
		p = poolOverdue
	case wire.SolveObjMinTardiness:
		p = poolTardiness
	case wire.SolveObjMinWeightedTardiness:
		p = poolWeighted
	case wire.SolveObjMinChangeover:
		p = poolChangeover
	}
	return p
}

func (o *ops) activePool(dir wire.SolveObjective) []uint16 {
	pool := poolOf(dir)
	if !o.card.PieceGraph() && o.card.Request().Objective != wire.SolveObjMinChangeover && dir != wire.SolveObjMinChangeover {
		return pool[:4]
	}
	return pool
}

// rankOf 是 n 个对象按 compare 升序的等价类秩：相等的一类取它在排序里的首末下标之和 index+end。归一化秩 ((index+end)/2)/(n−1) 对
// 全部对象同除一个正数，键只比较大小，于是整数 index+end 与它的次序与并列完全相同。
func rankOf(n int, compare func(a, b int) int) []uint32 {
	idx := make([]int, n)
	for i := range idx {
		idx[i] = i
	}
	slices.SortFunc(idx, compare)
	ranks := make([]uint32, n)
	for lo := 0; lo < n; {
		hi := lo
		for hi+1 < n && compare(idx[hi+1], idx[lo]) == 0 {
			hi++
		}
		for _, i := range idx[lo : hi+1] {
			ranks[i] = uint32(lo + hi)
		}
		lo = hi + 1
	}
	return ranks
}

// profileRanks 把特征表 f 上档案 spec 的键排成工序行的图优先秩：键相同的工序同秩，秩从 0 起连续（稠密）。
func (f *graphFeatures) profileRanks(spec profileSpec, rows []uint32, opCount int) []uint32 {
	n := len(rows)
	width := len(spec.terms)
	if spec.v1 {
		width = 2
	}
	flat := make([]int64, n*width)
	keys := make([][]int64, n)
	for k := range keys {
		dst := flat[k*width : (k+1)*width]
		f.writeKey(spec, k, dst)
		keys[k] = dst
	}
	order := make([]int, n)
	for k := range order {
		order[k] = k
	}
	slices.SortFunc(order, func(a, b int) int { return slices.Compare(keys[a], keys[b]) })
	out := make([]uint32, opCount)
	rank := uint32(0)
	for j, k := range order {
		if j > 0 && !slices.Equal(keys[k], keys[order[j-1]]) {
			rank++
		}
		out[rows[k]] = rank
	}
	return out
}

// writeKey 把档案 spec 下第 k 道工序的键写入 dst：v1 是 (−加分, 关键路径位次)；v2 逐项取特征秩（取负项取相反数），扰动取原值。
func (f *graphFeatures) writeKey(spec profileSpec, k int, dst []int64) {
	if spec.v1 {
		dst[0], dst[1] = -f.bonus(spec.w, k), f.critRank[k]
		return
	}
	for j, t := range spec.terms {
		var v int64
		switch {
		case t.f != featJitter:
			v = int64(f.ranks[spec.basis][t.f][k])
		case spec.micro:
			v = f.microJitter[k]
		default:
			v = f.jitter[k]
		}
		if t.neg {
			v = -v
		}
		dst[j] = v
	}
}

// jitterOf 是扰动特征的确定性整数散列：取 mixed mod 10^6，同值同序。
func jitterOf(opID int64, seed uint64) int64 {
	mixed := uint64(opID)*0x45D9F3B ^ (seed+1)*0x9E3779B1
	mixed ^= mixed >> 16
	mixed = mixed * 0x45D9F3B & 0xFFFFFFFF
	mixed ^= mixed >> 16
	return int64(mixed % 1_000_000)
}

// compareInt64s 按升序比较两个 int64 表的元素。
func compareInt64s(xs []int64) func(a, b int) int {
	return func(a, b int) int { return cmp.Compare(xs[a], xs[b]) }
}
